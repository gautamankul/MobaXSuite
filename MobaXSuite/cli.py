"""
mobaxstream.cli — the command-line entry point.

Assumption: ``--list-home`` selects "SSH mode" (connect with a key, print the
home directory, exit); everything else is the relay from v1, and ``--gui`` opens
the window.  All argument parsing, logging setup and signal handling live here;
``core.py`` and ``ssh.py`` never print and never configure logging, which is what
keeps them testable on their own.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from dataclasses import replace
from typing import Dict, List, Optional

from . import __version__
from . import config as appconfig
from . import ssh as appssh
from .core import LOGGER_NAME, Relay
from .ssh import (
    SSHConfig,
    SSHConfigError,
    SSHError,
    SSHSession,
    format_listing,
    load_ssh_config,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mobaxstream",
        description=(
            "Open a key-authenticated SSH session to a VM (and list its home "
            "directory), or relay a local port to it."
        ),
        epilog=(
            "With no arguments: relay 127.0.0.1:2222 -> 127.0.0.1:22. "
            "Use --list-home to log in with a key instead."
        ),
    )
    parser.add_argument("--config", metavar="PATH", default=None,
                        help="INI file with [relay] and/or [ssh] sections")
    parser.add_argument("--host", dest="target_host", default=None,
                        help="VM host")
    parser.add_argument("--port", dest="target_port", type=int, default=None,
                        help="VM SSH port")

    relay = parser.add_argument_group("relay")
    relay.add_argument("--listen-host", dest="listen_host", default=None,
                       help="local address to listen on (default 127.0.0.1)")
    relay.add_argument("--listen-port", dest="listen_port", type=int, default=None,
                       help="local port to listen on; 0 lets the OS choose")
    relay.add_argument("--connect-timeout", dest="connect_timeout", type=float,
                       default=None, help="upstream connect timeout in seconds")
    relay.add_argument("--chunk-size", dest="chunk_size", type=int, default=None,
                       help="bytes read per socket per iteration")
    relay.add_argument("--backlog", dest="backlog", type=int, default=None,
                       help="listen() backlog")

    ssh = parser.add_argument_group("ssh")
    ssh.add_argument("--user", dest="ssh_user", default=None,
                     help="login name on the VM")
    ssh.add_argument("--ssh-key", dest="ssh_key", default=None, metavar="PATH",
                     help="private key file (default: ~/.ssh/id_ed25519, "
                          "id_ecdsa, id_rsa)")
    ssh.add_argument("--ask-passphrase", action="store_true",
                     help="prompt for the key passphrase instead of failing")
    ssh.add_argument("--no-strict-host-key", dest="strict_host_key",
                     action="store_false", default=None,
                     help="accept an unknown host key (trust on first use)")
    ssh.add_argument("--known-hosts", dest="known_hosts", default=None,
                     help="known_hosts file to verify against")
    ssh.add_argument("--ssh-timeout", dest="ssh_timeout", type=float, default=None,
                     help="connect timeout for the SSH session")
    ssh.add_argument("--list-home", action="store_true",
                     help="log in with the key, print the home directory, exit")

    general = parser.add_argument_group("general")
    general.add_argument("--log-level", dest="log_level", default=None,
                         type=str.upper, choices=list(appconfig.LOG_LEVELS),
                         help="logging verbosity")
    general.add_argument("--log-file", dest="log_file", default=None,
                         help="also append log lines to this file")
    general.add_argument("--gui", action="store_true",
                         help="open the window (Qt/PySide6; falls back to Tk)")
    general.add_argument("--tk", action="store_true",
                         help="with --gui: use the legacy Tkinter window")
    general.add_argument("--version", action="version",
                         version="mobaxstream {}".format(__version__))
    return parser


def configure_logging(level: str, log_file: str = "") -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(
        fmt="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    if log_file:
        try:
            file_handler = logging.FileHandler(log_file, encoding="utf-8")
        except OSError as exc:
            logger.error("cannot open log file %s: %s", log_file, exc)
        else:
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)

    logger.propagate = False
    return logger


def build_ssh_config(args: argparse.Namespace) -> SSHConfig:
    """INI [ssh] section, then CLI flags on top of it."""
    base = load_ssh_config(args.config)
    changes = {}
    if args.target_host is not None:
        changes["host"] = args.target_host
    if args.target_port is not None:
        changes["port"] = args.target_port
    if args.ssh_user is not None:
        changes["user"] = args.ssh_user
    if args.ssh_key is not None:
        changes["key_path"] = args.ssh_key
    if args.known_hosts is not None:
        changes["known_hosts"] = args.known_hosts
    if args.strict_host_key is not None:
        changes["strict_host_key"] = args.strict_host_key
    if args.ssh_timeout is not None:
        changes["timeout"] = args.ssh_timeout
    if args.ask_passphrase:
        changes["passphrase"] = ""      # triggers the prompt inside the session
    return replace(base, **changes).validate() if changes else base


def _install_signal_handlers(relay: Relay, log: logging.Logger) -> Dict[int, object]:
    installed: Dict[int, object] = {}
    if threading.current_thread() is not threading.main_thread():
        log.debug("not the main thread; leaving signal handlers alone")
        return installed

    def _handle(signum: int, _frame: object) -> None:
        try:
            name = signal.Signals(signum).name
        except ValueError:  # pragma: no cover
            name = str(signum)
        log.info("received %s; shutting down", name)
        relay.request_stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            installed[sig] = signal.signal(sig, _handle)
        except (ValueError, OSError, AttributeError):
            log.debug("cannot install handler for signal %s", sig)
    return installed


def _restore_signal_handlers(installed: Dict[int, object]) -> None:
    for sig, previous in installed.items():
        try:
            signal.signal(sig, previous)  # type: ignore[arg-type]
        except (ValueError, OSError, TypeError):
            pass


def _cmd_list_home(config: SSHConfig, log: logging.Logger) -> int:
    """--list-home: connect with the key, print the home directory, exit."""
    try:
        key_path = config.resolve_key_path()
    except SSHConfigError as exc:
        log.error("%s", exc)
        return 2

    log.info("using key %s for %s", key_path, config.describe())
    session = SSHSession(config, logger=log)
    try:
        session.connect()
        listing = session.list_home()
    except SSHError as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        log.info("interrupted")
        return 130
    finally:
        session.close()

    print(format_listing(listing))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        settings = appconfig.load_settings(args.config)
        settings = appconfig.apply_overrides(settings, args)
        appconfig.validate(settings)
    except appconfig.ConfigError as exc:
        print("mobaxstream: configuration error: {}".format(exc), file=sys.stderr)
        return 2

    if args.gui:
        run_gui = None
        if not args.tk:
            try:
                from .qt_gui import run as run_gui
            except ImportError as exc:
                print("mobaxstream: PySide6 not available ({}); using the Tk "
                      "window. Install it with: pip install PySide6==6.12.1"
                      .format(exc), file=sys.stderr)
        if run_gui is None:
            from .gui import run as run_gui

        try:
            ssh_config = build_ssh_config(args)
        except SSHConfigError as exc:
            print("mobaxstream: configuration error: {}".format(exc), file=sys.stderr)
            return 2
        return run_gui(settings, ssh_config)

    log = configure_logging(settings.log_level, settings.log_file)

    try:
        ssh_config = build_ssh_config(args)
    except SSHConfigError as exc:
        log.error("configuration error: %s", exc)
        return 2

    if args.list_home:
        return _cmd_list_home(ssh_config, log)

    log.debug("effective settings: %s", settings)
    relay = Relay(
        listen_host=settings.listen_host,
        listen_port=settings.listen_port,
        target_host=settings.target_host,
        target_port=settings.target_port,
        backlog=settings.backlog,
        chunk_size=settings.chunk_size,
        connect_timeout=settings.connect_timeout,
        logger=log,
    )

    installed = _install_signal_handlers(relay, log)
    exit_code = 0
    try:
        relay.serve_forever()
    except OSError as exc:
        log.error("relay failed: %s", exc)
        exit_code = 1
    except KeyboardInterrupt:
        log.info("interrupted; shutting down")
    finally:
        relay.request_stop()
        relay.stop()
        _restore_signal_handlers(installed)

    snap = relay.stats.snapshot()
    log.info(
        "done: %d connection(s), %d byte(s) to target, %d byte(s) from target, "
        "%d error(s)",
        snap["connections"],
        snap["bytes_to_target"],
        snap["bytes_from_target"],
        snap["errors"],
    )
    return exit_code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
