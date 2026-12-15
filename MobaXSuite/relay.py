"""Alias module: the relay implementation lives in mobaxstream.core.

Assumption: some notes and muscle memory say "relay.py", so this module
re-exports the same objects instead of keeping a second copy of the code.
`from mobaxstream.relay import Relay` and `from mobaxstream.core import Relay`
therefore return the identical class, and `isinstance` checks agree.
"""

from .core import (  # noqa: F401  (re-exported for convenience)
    ACCEPT_POLL_INTERVAL,
    DEFAULT_CHUNK_SIZE,
    LOGGER_NAME,
    PUMP_POLL_INTERVAL,
    STOP_JOIN_TIMEOUT,
    Relay,
    RelaySession,
    RelayStats,
    close_quietly,
    get_logger,
    pump_bidirectional,
    shutdown_both,
    shutdown_write,
)

__all__ = [
    "ACCEPT_POLL_INTERVAL",
    "DEFAULT_CHUNK_SIZE",
    "LOGGER_NAME",
    "PUMP_POLL_INTERVAL",
    "STOP_JOIN_TIMEOUT",
    "Relay",
    "RelaySession",
    "RelayStats",
    "close_quietly",
    "get_logger",
    "pump_bidirectional",
    "shutdown_both",
    "shutdown_write",
]
