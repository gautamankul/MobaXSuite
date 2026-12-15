"""Interactive SSH shell plumbing.

ASSUMPTIONS
-----------
* Output crosses the thread boundary through a ``queue.Queue`` rather than
  a callback: the reader thread must never touch Tk, and a queue lets the
  owning thread drain on its own schedule (the GUI ticks every 25 ms).
* ``invoke_shell`` gives us a real server-side PTY, so echo, line editing
  and prompts behave exactly as they do under ``ssh``.  We are not writing
  a shell of our own.
* On EOF the sentinel ``EOF`` (None) is pushed, so ``read()`` can report a
  clean close separately from "nothing arrived yet".
"""

import logging
import queue
import socket
import threading

log = logging.getLogger("mobaxstream")

EOF = None


class InteractiveShell:
    def __init__(self, client, term="xterm-256color", width=80, height=24,
                 logger=None):
        self._client = client
        self._term = term
        self._width = width
        self._height = height
        self._chan = None
        self._thread = None
        self._queue = queue.Queue()
        self._closing = threading.Event()
        self.log = logger or log

    # -- lifecycle ---------------------------------------------------------

    def open(self):
        if self._chan is not None:
            return self
        self._chan = self._client.invoke_shell(
            term=self._term, width=self._width, height=self._height
        )
        self._chan.settimeout(0.2)
        self._thread = threading.Thread(
            target=self._read_loop, name="shell-reader", daemon=True
        )
        self._thread.start()
        self.log.debug("shell opened (%sx%s, %s)", self._width, self._height,
                       self._term)
        return self

    @property
    def closed(self):
        chan = self._chan
        return self._closing.is_set() or chan is None or chan.closed

    def close(self):
        """Idempotent: closes the channel and wakes up the reader."""
        self._closing.set()
        chan, self._chan = self._chan, None
        if chan is not None:
            try:
                chan.close()
            except Exception as exc:            # noqa: BLE001
                self.log.debug("channel close failed: %s", exc)
        self._queue.put(EOF)

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc_info):
        self.close()
        return False

    # -- data --------------------------------------------------------------

    def _read_loop(self):
        chan = self._chan
        try:
            while not self._closing.is_set():
                try:
                    data = chan.recv(8192)
                except socket.timeout:
                    continue
                except OSError as exc:
                    self.log.debug("shell read stopped: %s", exc)
                    break
                if not data:
                    self.log.info("remote shell closed the connection")
                    break
                self._queue.put(data)
        finally:
            self._queue.put(EOF)

    def read(self, limit=128):
        """Drain the queue. Returns ``(data, eof)``."""
        chunks = []
        eof = False
        for _ in range(limit):
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is EOF:
                eof = True
                break
            chunks.append(item)
        return b"".join(chunks), eof

    def write(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        if not data:
            return True
        chan = self._chan
        if chan is None or chan.closed:
            return False
        try:
            chan.sendall(data)
            return True
        except (OSError, EOFError) as exc:
            self.log.error("send failed: %s", exc)
            return False

    def resize(self, width, height):
        width, height = int(width), int(height)
        chan = self._chan
        if chan is None or chan.closed:
            return
        if (width, height) == (self._width, self._height):
            return
        self._width, self._height = width, height
        try:
            chan.resize_pty(width=width, height=height)
        except Exception as exc:                # noqa: BLE001
            self.log.debug("pty resize ignored: %s", exc)
