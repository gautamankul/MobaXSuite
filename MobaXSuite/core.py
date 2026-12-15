"""
mobaxstream.core — the transport layer.

Design assumptions (v1, kept deliberately small)
-----------------------------------------------
* "Stream or relay a connection" is implemented as a TCP port relay, which is
  exactly what MobaXterm calls a "local port forward": we accept TCP
  connections on listen_host:listen_port, open one connection to
  target_host:target_port per accepted client, and copy bytes verbatim in both
  directions.  No SSH/Telnet/RDP parsing happens here, so the whole transport
  can be exercised with plain sockets in unit tests.
* Sockets stay in blocking mode; flow control is left to TCP.  sendall() may
  therefore block, which is the backpressure we want; a stop request tears the
  sockets down and that unblocks it.
* Half-close is honoured: when one direction reaches EOF we shutdown(SHUT_WR)
  on the other socket and keep pumping the remaining direction, so protocols
  that rely on EOF still work through the relay.
* One thread per accepted connection; only the accept loop touches the
  listening socket.  Requesting a stop only sets a threading.Event (safe to
  call from a signal handler); Relay.stop() does the socket work.
* Nothing in this module prints or configures logging; the caller supplies a
  logger.  That keeps the core importable from tests and from any UI.
"""

from __future__ import annotations

import logging
import selectors
import socket
import threading
import time
from typing import Dict, List, Optional, Tuple

DEFAULT_CHUNK_SIZE = 64 * 1024
LOGGER_NAME = "mobaxstream"

#: How long select()/accept() wait before re-checking the stop event.
PUMP_POLL_INTERVAL = 0.5
ACCEPT_POLL_INTERVAL = 0.5

#: How long Relay.stop() waits for session threads to finish.
STOP_JOIN_TIMEOUT = 5.0


def get_logger() -> logging.Logger:
    """Return the MobaXstream logger (never adds handlers; the UI configures it)."""
    return logging.getLogger(LOGGER_NAME)


def _format_addr(addr: object) -> str:
    """Format an accept() address tuple defensively."""
    try:
        host, port = addr[0], addr[1]  # type: ignore[index]
        return "{}:{}".format(host, port)
    except (TypeError, IndexError, KeyError):
        return str(addr)


def shutdown_write(sock: Optional[socket.socket]) -> None:
    """Half-close the write side; harmless if the socket is already gone."""
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def shutdown_both(sock: Optional[socket.socket]) -> None:
    """Tear the socket down without closing it; used to unblock a pump."""
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def close_quietly(sock: Optional[socket.socket]) -> None:
    """Close a socket and ignore errors (double close, already reset, ...)."""
    if sock is None:
        return
    try:
        sock.close()
    except OSError:
        pass


def pump_bidirectional(
    sock_a: socket.socket,
    sock_b: socket.socket,
    *,
    stop_event: Optional[threading.Event] = None,
    logger: Optional[logging.Logger] = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> Tuple[int, int]:
    """
    Copy bytes between two connected sockets until both directions are done.

    Returns ``(bytes_a_to_b, bytes_b_to_a)``.

    Rules:
      * data read from ``sock_a`` is written to ``sock_b`` and vice versa;
      * EOF on one side unregisters it from the selector and half-closes the
        write side of the other socket, then pumping continues in the
        remaining direction;
      * a failed read is treated as EOF, a failed write ends the pump;
      * ``stop_event`` is polled every ``PUMP_POLL_INTERVAL`` seconds so the
        function cannot hang forever.

    Neither socket is closed here; the caller owns them.
    """
    log = logger if logger is not None else get_logger()
    bytes_a_to_b = 0
    bytes_b_to_a = 0
    readable = {"a": True, "b": True}

    selector = selectors.DefaultSelector()
    try:
        selector.register(sock_a, selectors.EVENT_READ, "a")
        selector.register(sock_b, selectors.EVENT_READ, "b")

        while readable["a"] or readable["b"]:
            if stop_event is not None and stop_event.is_set():
                log.debug("stop requested; ending pump")
                break
            try:
                events = selector.select(PUMP_POLL_INTERVAL)
            except (OSError, ValueError) as exc:
                log.debug("selector stopped (%s); ending pump", exc)
                break

            for key, _mask in events:
                side = key.data
                src = sock_a if side == "a" else sock_b
                dst = sock_b if side == "a" else sock_a

                try:
                    chunk = src.recv(chunk_size)
                except (ConnectionResetError, TimeoutError) as exc:
                    log.debug("%s side reset (%s)", side, exc)
                    chunk = b""
                except OSError as exc:
                    log.debug("%s side read failed (%s)", side, exc)
                    chunk = b""

                if chunk:
                    try:
                        dst.sendall(chunk)
                    except OSError as exc:
                        # The destination is gone: nothing more can flow.
                        log.debug("write to the other side failed (%s); ending pump", exc)
                        readable["a"] = False
                        readable["b"] = False
                        break
                    if side == "a":
                        bytes_a_to_b += len(chunk)
                    else:
                        bytes_b_to_a += len(chunk)
                    continue

                # EOF on this side: stop reading it, pass the half-close on.
                readable[side] = False
                try:
                    selector.unregister(src)
                except (KeyError, ValueError):
                    pass
                shutdown_write(dst)
    finally:
        selector.close()

    return bytes_a_to_b, bytes_b_to_a


class RelayStats:
    """Thread-safe counters for logging and tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._connections = 0
        self._active = 0
        self._bytes_to_target = 0
        self._bytes_from_target = 0
        self._errors = 0

    def connection_opened(self) -> None:
        with self._lock:
            self._connections += 1
            self._active += 1

    def connection_closed(
        self, bytes_to_target: int, bytes_from_target: int, failed: bool = False
    ) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)
            self._bytes_to_target += bytes_to_target
            self._bytes_from_target += bytes_from_target
            if failed:
                self._errors += 1

    def record_error(self) -> None:
        with self._lock:
            self._errors += 1

    def snapshot(self) -> Dict[str, int]:
        with self._lock:
            return {
                "connections": self._connections,
                "active": self._active,
                "bytes_to_target": self._bytes_to_target,
                "bytes_from_target": self._bytes_from_target,
                "errors": self._errors,
            }


class RelaySession:
    """One accepted client connection plus its upstream counterpart."""

    def __init__(
        self,
        session_id: int,
        client_sock: socket.socket,
        client_addr: object,
        target_addr: Tuple[str, int],
        *,
        connect_timeout: float,
        chunk_size: int,
        logger: logging.Logger,
        stats: RelayStats,
        stop_event: threading.Event,
    ) -> None:
        self.session_id = session_id
        self.client_addr = client_addr
        self.target_addr = target_addr
        self._client = client_sock
        self._upstream: Optional[socket.socket] = None
        self._connect_timeout = connect_timeout
        self._chunk_size = chunk_size
        self._log = logger
        self._stats = stats
        self._stop_event = stop_event
        self._thread: Optional[threading.Thread] = None

    @property
    def label(self) -> str:
        return "session {}".format(self.session_id)

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run,
            name="mobaxstream-session-{}".format(self.session_id),
            daemon=True,
        )
        self._thread.start()

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def close(self) -> None:
        """Ask the pump to stop by tearing down both sockets (any thread)."""
        shutdown_both(self._client)
        shutdown_both(self._upstream)

    def _run(self) -> None:
        client_label = _format_addr(self.client_addr)
        target_host, target_port = self.target_addr
        sent = 0
        received = 0
        failed = False

        try:
            self._log.info(
                "%s: client %s connected; dialling %s:%d",
                self.label,
                client_label,
                target_host,
                target_port,
            )
            try:
                upstream = socket.create_connection(
                    self.target_addr, timeout=self._connect_timeout
                )
            except OSError as exc:
                failed = True
                self._log.warning(
                    "%s: cannot reach %s:%d (%s); closing client %s",
                    self.label,
                    target_host,
                    target_port,
                    exc,
                    client_label,
                )
                return

            upstream.settimeout(None)
            self._upstream = upstream
            self._log.info("%s: connected to %s:%d", self.label, target_host, target_port)

            # If a stop was requested while we were dialling, pump exits at once.
            sent, received = pump_bidirectional(
                self._client,
                upstream,
                stop_event=self._stop_event,
                logger=self._log,
                chunk_size=self._chunk_size,
            )

            self._log.info(
                "%s: closed (client->target %d bytes, target->client %d bytes)",
                self.label,
                sent,
                received,
            )
        except Exception as exc:  # defensive: a session must never kill the relay
            failed = True
            self._log.error("%s: unexpected error: %s", self.label, exc, exc_info=True)
        finally:
            close_quietly(self._upstream)
            close_quietly(self._client)
            self._stats.connection_closed(sent, received, failed=failed)


class Relay:
    """
    TCP relay: listen locally, forward each connection to a fixed target.

    Typical use::

        relay = Relay("127.0.0.1", 2222, "example.com", 22)
        relay.serve_forever()      # blocks; controlled by request_stop()/stop()
    """

    def __init__(
        self,
        listen_host: str = "127.0.0.1",
        listen_port: int = 2222,
        target_host: str = "127.0.0.1",
        target_port: int = 22,
        *,
        backlog: int = 16,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        connect_timeout: float = 10.0,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.target_addr: Tuple[str, int] = (target_host, target_port)
        self.stats = RelayStats()

        self._backlog = backlog
        self._chunk_size = chunk_size
        self._connect_timeout = connect_timeout
        self._log = logger if logger is not None else get_logger()

        self._listener: Optional[socket.socket] = None
        self._stop_event = threading.Event()
        self._stop_lock = threading.Lock()
        self._stopped = False

        self._sessions: List[RelaySession] = []
        self._sessions_lock = threading.Lock()
        self._next_session_id = 0

    # -- lifecycle ---------------------------------------------------------

    def bind(self) -> Tuple[str, int]:
        """Bind and listen; returns the actual (host, port). Safe to call twice."""
        if self._listener is not None:
            name = self._listener.getsockname()
            return name[0], name[1]

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((self.listen_host, self.listen_port))
            listener.listen(self._backlog)
        except OSError:
            close_quietly(listener)
            raise
        listener.settimeout(ACCEPT_POLL_INTERVAL)
        self._listener = listener
        name = listener.getsockname()
        return name[0], name[1]

    @property
    def bound_port(self) -> Optional[int]:
        """The real listening port (useful when listen_port was 0)."""
        if self._listener is None:
            return None
        return self._listener.getsockname()[1]

    def request_stop(self) -> None:
        """Signal the accept loop and all sessions to stop. Signal-handler safe."""
        self._stop_event.set()

    def serve_forever(self) -> None:
        """Accept connections until stopped. Blocks; always ends with stop()."""
        if self._listener is None:
            self.bind()
        listener = self._listener
        assert listener is not None
        bound_host, bound_port = listener.getsockname()[:2]
        self._log.info(
            "relay listening on %s:%d -> %s:%d",
            bound_host,
            bound_port,
            self.target_addr[0],
            self.target_addr[1],
        )
        try:
            while not self._stop_event.is_set():
                try:
                    client, addr = listener.accept()
                except socket.timeout:
                    self._prune_sessions()
                    continue
                except OSError as exc:
                    if self._stop_event.is_set():
                        break
                    self._log.warning("accept() failed: %s; retrying in 0.1s", exc)
                    time.sleep(0.1)
                    continue
                self._spawn_session(client, addr)
                self._prune_sessions()
        finally:
            self.stop()

    def stop(self) -> None:
        """Close the listener and all sessions, then wait for them. Idempotent."""
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True

        self._stop_event.set()

        listener = self._listener
        self._listener = None
        close_quietly(listener)

        with self._sessions_lock:
            sessions = list(self._sessions)
            self._sessions.clear()

        for session in sessions:
            session.close()

        deadline = time.monotonic() + STOP_JOIN_TIMEOUT
        for session in sessions:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._log.warning("stop: gave up waiting for session threads")
                break
            session.join(remaining)

        snap = self.stats.snapshot()
        self._log.info(
            "relay stopped: %d connection(s), %d byte(s) to target, "
            "%d byte(s) from target, %d error(s)",
            snap["connections"],
            snap["bytes_to_target"],
            snap["bytes_from_target"],
            snap["errors"],
        )

    def __enter__(self) -> "Relay":
        self.bind()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    # -- internals ---------------------------------------------------------

    def _spawn_session(self, client: socket.socket, addr: object) -> None:
        with self._sessions_lock:
            self._next_session_id += 1
            session = RelaySession(
                self._next_session_id,
                client,
                addr,
                self.target_addr,
                connect_timeout=self._connect_timeout,
                chunk_size=self._chunk_size,
                logger=self._log,
                stats=self.stats,
                stop_event=self._stop_event,
            )
            self._sessions.append(session)
        self.stats.connection_opened()
        self._log.info(
            "session %d: accepted from %s", session.session_id, _format_addr(addr)
        )
        session.start()

    def _prune_sessions(self) -> None:
        with self._sessions_lock:
            self._sessions = [s for s in self._sessions if s.is_alive()]
