"""
mobaxstream.controller — Tk-free glue between the relay core and any UI.

Assumptions (v1)
----------------
* A UI wants exactly four things from the relay: start it with a Settings
  object, stop it, ask "are you running?", and read counters.  This class
  provides those and nothing else, so the window can be closed at any moment
  without leaking a thread or an open listening socket.
* The controller never touches Tk.  It reports state through plain callbacks
  (which may fire on any thread) *and* through pollable properties, because
  Tk widgets must only be touched from the main loop — gui.py polls.
* ``start()`` binds the listening socket synchronously and then runs
  ``Relay.serve_forever()`` on a daemon thread.  Binding first means the caller
  sees ``OSError`` (port in use, bad address) immediately instead of having to
  discover it asynchronously.
* One relay per controller at a time; ``start()`` raises RuntimeError if a
  relay is already running.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, Dict, List, Optional, Tuple

from .config import ConfigError, Settings, validate
from .core import LOGGER_NAME, Relay

IDLE = "idle"
LISTENING = "listening"
STOPPING = "stopping"
ERROR = "error"

EMPTY_STATS = {
    "connections": 0,
    "active": 0,
    "bytes_to_target": 0,
    "bytes_from_target": 0,
    "errors": 0,
}

StateListener = Callable[[str, str], None]


class RelayController:
    """Owns at most one Relay and its serve_forever() thread."""

    def __init__(self, logger: Optional[logging.Logger] = None) -> None:
        self._log = logger if logger is not None else logging.getLogger(LOGGER_NAME)
        self._lock = threading.RLock()
        self._relay: Optional[Relay] = None
        self._thread: Optional[threading.Thread] = None
        self._address: Optional[Tuple[str, int]] = None
        self._state = IDLE
        self._detail = "idle"
        self._listeners: List[StateListener] = []

    # -- observation -------------------------------------------------------

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def detail(self) -> str:
        with self._lock:
            return self._detail

    @property
    def address(self) -> Optional[Tuple[str, int]]:
        """The local (host, port) clients should connect to, once running."""
        with self._lock:
            return self._address

    @property
    def is_running(self) -> bool:
        with self._lock:
            thread = self._thread
        return thread is not None and thread.is_alive()

    def stats(self) -> Dict[str, int]:
        with self._lock:
            relay = self._relay
        if relay is None:
            return dict(EMPTY_STATS)
        return relay.stats.snapshot()

    def add_listener(self, listener: StateListener) -> None:
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_listener(self, listener: StateListener) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def _set_state(self, state: str, detail: str) -> None:
        with self._lock:
            self._state = state
            self._detail = detail
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(state, detail)
            except Exception:  # a broken listener must not break the relay
                self._log.debug("state listener failed", exc_info=True)

    # -- lifecycle ---------------------------------------------------------

    def start(self, settings: Settings) -> Tuple[str, int]:
        """
        Validate settings, bind the listener and start serving.

        Returns the bound ``(host, port)``. Raises ConfigError for bad settings
        and OSError when the address cannot be bound.
        """
        settings = validate(settings)

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("relay is already running")

            relay = Relay(
                listen_host=settings.listen_host,
                listen_port=settings.listen_port,
                target_host=settings.target_host,
                target_port=settings.target_port,
                backlog=settings.backlog,
                chunk_size=settings.chunk_size,
                connect_timeout=settings.connect_timeout,
                logger=self._log,
            )
            host, port = relay.bind()  # OSError propagates to the caller
            thread = threading.Thread(
                target=self._serve,
                args=(relay,),
                name="mobaxstream-relay",
                daemon=True,
            )
            self._relay = relay
            self._thread = thread
            self._address = (host, port)

        self._set_state(
            LISTENING,
            "{}:{} -> {}:{}".format(
                host, port, settings.target_host, settings.target_port
            ),
        )
        self._log.debug(
            "controller: starting relay %s:%d -> %s:%d",
            host,
            port,
            settings.target_host,
            settings.target_port,
        )
        thread.start()
        return host, port

    def stop(self, timeout: float = 5.0) -> None:
        """Close the listener and all sessions. Safe to call when idle."""
        with self._lock:
            relay = self._relay
            thread = self._thread

        if relay is None and thread is None:
            self._set_state(IDLE, "stopped")
            return

        self._set_state(STOPPING, "closing listener")

        if relay is not None:
            relay.request_stop()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        if relay is not None:
            relay.stop()

        with self._lock:
            if self._relay is relay:
                self._relay = None
            if self._thread is thread:
                self._thread = None
            self._address = None

        self._set_state(IDLE, "stopped")

    def stop_async(self) -> None:
        """Stop without blocking the caller (used by the GUI's button)."""
        threading.Thread(
            target=self.stop, name="mobaxstream-stop", daemon=True
        ).start()

    # -- internals ---------------------------------------------------------

    def _serve(self, relay: Relay) -> None:
        failure = ""
        try:
            relay.serve_forever()
        except Exception as exc:  # never let this thread die silently
            failure = str(exc)
            self._log.error("relay loop failed: %s", exc, exc_info=True)
        finally:
            with self._lock:
                if self._relay is relay:
                    self._relay = None
                if self._thread is threading.current_thread():
                    self._thread = None
            if failure:
                self._set_state(ERROR, failure)
            else:
                self._set_state(IDLE, "stopped")
