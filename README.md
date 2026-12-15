# MobaXstream

A small TCP relay for MobaXterm-style workflows: it listens on a local port and
forwards every accepted connection to a target `host:port`, copying bytes
unchanged in both directions (a "local port forward").

## Design assumptions (v1)

* **Relay only.** One listening socket, one upstream connection per client,
  no protocol awareness (no SSH/Telnet/RDP parsing) — anything that speaks TCP
  over the relay works, and the transport can be tested with plain sockets.
* **Blocking sockets.** Backpressure is left to TCP; `sendall()` blocking is
  the flow control. Half-close is propagated: EOF on one side becomes
  `shutdown(SHUT_WR)` on the other, and the reverse direction keeps flowing.
* **One thread per connection.** Simple, adequate for interactive use.
* **The UI is a terminal.** Log lines on stderr, Ctrl-C/SIGTERM to stop.
  `core.py` prints nothing, so it can be reused by a GUI later.
* **Runs with no arguments.** Defaults in `config.py` are
  `127.0.0.1:2222 -> 127.0.0.1:22`.

## Requirements

Python 3.8+ and the standard library only. There are no third-party
dependencies; `requirements.txt` is empty on purpose.

## Install

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt   # no-op, keeps the workflow explicit
# optional, to get the `mobaxstream` command on PATH:
python -m pip install -e .
