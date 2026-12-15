"""
mobaxstream.ssh — key-based SSH connection and remote directory listing.

Assumptions (v1)
----------------
* Public-key authentication only.  ``allow_agent`` / ``look_for_keys`` are
  explicitly disabled, so if the key does not work the connection fails with a
  clear error instead of silently falling back to a password prompt.  That
  failure mode is the whole point of asking for key auth.
* paramiko is used rather than shelling out to ``ssh``: we need structured exit
  status, stdout/stderr as data, and SFTP attributes, none of which survive a
  subprocess cleanly.  paramiko is imported inside ``_paramiko()`` and nowhere
  at module level, so importing this module (and the GUI) never requires it.
* Host keys are verified against ``known_hosts`` by default.  Set
  ``strict_host_key = false`` to trust-on-first-use instead; a warning is logged
  every time that happens.
* Home listing prefers SFTP (structured attributes, no parsing).  Servers with
  the SFTP subsystem disabled fall back to ``LC_ALL=C ls -la -- <path>`` and a
  best-effort parser.
* SSH settings live in their own ``[ssh]`` INI section and their own dataclass,
  so ``config.py`` (relay settings) stays untouched.  A file may contain both
  sections; either may be absent.
* Exceptions are translated by *class name*, never by ``isinstance`` against
  paramiko types, so a fake backend can be exercised in tests without paramiko
  installed.
"""

from __future__ import annotations

import configparser
import getpass
import logging
import os
import shlex
import socket
import stat
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, List, Optional, Tuple

from .core import LOGGER_NAME

__all__ = [
    "SSHConfig",
    "SSHConfigError",
    "SSHConnectError",
    "SSHAuthError",
    "SSHError",
    "SSHKeyError",
    "SSHCommandError",
    "SSHSession",
    "HomeListing",
    "DirectoryListing",
    "RemoteEntry",
    "CommandResult",
    "SSH_SECTION",
    "format_listing",
    "load_ssh_config",
    "parse_ls_listing",
]

SSH_SECTION = "ssh"
DEFAULT_KEY_NAMES = ("id_ed25519", "id_ecdsa", "id_rsa")
_AUTH_EXCEPTIONS = {
    "AuthenticationException",
    "BadAuthenticationType",
    "PasswordRequiredException",
    "PartialAuthentication",
}


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------

class SSHError(Exception):
    """Base class for every SSH-side failure."""


class SSHConfigError(SSHError):
    """Bad or missing settings (bad port, unreadable config file, no paramiko)."""


class SSHKeyError(SSHError):
    """The private key is missing, unreadable, encrypted, or unsupported."""


class SSHConnectError(SSHError):
    """TCP connect, host key, or protocol handshake failed."""


class SSHAuthError(SSHError):
    """The server rejected the key."""


class SSHCommandError(SSHError):
    """A remote command could not be started or its output could not be read."""


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

def _expand(path: str) -> str:
    return os.path.expanduser(path.strip()) if path and path.strip() else ""


@dataclass
class SSHConfig:
    """Everything needed to open one key-authenticated session."""

    host: str = "127.0.0.1"
    port: int = 22
    user: str = ""
    key_path: str = ""
    passphrase: str = ""
    known_hosts: str = "~/.ssh/known_hosts"
    strict_host_key: bool = True
    timeout: float = 10.0
    command_timeout: float = 20.0

    # -- derived values ----------------------------------------------------

    def resolve_user(self) -> str:
        """The login name: explicit, else this machine's user, else 'root'."""
        user = (self.user or "").strip()
        if user:
            return user
        try:
            return getpass.getuser()
        except Exception:  # pragma: no cover - no pwd entry, no env, etc.
            return "root"

    def resolve_key_path(self) -> str:
        """
        Absolute path of the private key to try.

        An explicit key_path must exist (typo = hard error).  With no key_path,
        the usual filenames are searched in ~/.ssh and the first hit wins.
        """
        explicit = _expand(self.key_path)
        if explicit:
            if not os.path.isfile(explicit):
                raise SSHKeyError("private key not found: {}".format(explicit))
            return explicit

        ssh_dir = os.path.join(os.path.expanduser("~"), ".ssh")
        for name in DEFAULT_KEY_NAMES:
            candidate = os.path.join(ssh_dir, name)
            if os.path.isfile(candidate):
                return candidate

        raise SSHKeyError(
            "no private key specified and none of {} exist in {} "
            "(pass a key path explicitly, e.g. --ssh-key ~/.ssh/id_ed25519)".format(
                ", ".join(DEFAULT_KEY_NAMES), ssh_dir
            )
        )

    def resolve_known_hosts(self) -> str:
        return _expand(self.known_hosts)

    def validate(self) -> "SSHConfig":
        """Return self if sane, else raise SSHConfigError."""
        host = (self.host or "").strip()
        if not host:
            raise SSHConfigError("SSH host must not be empty")
        if not isinstance(self.port, int) or not 1 <= self.port <= 65535:
            raise SSHConfigError(
                "SSH port must be 1-65535, got {!r}".format(self.port)
            )
        if not isinstance(self.timeout, (int, float)) or self.timeout <= 0:
            raise SSHConfigError("connect timeout must be > 0")
        if not isinstance(self.command_timeout, (int, float)) or self.command_timeout <= 0:
            raise SSHConfigError("command timeout must be > 0")
        return self

    def describe(self) -> str:
        return "{}@{}:{}".format(
            self.resolve_user(), (self.host or "").strip(), self.port
        )


def _as_bool(text: str, key: str) -> bool:
    value = str(text).strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise SSHConfigError(
        "{} must be true/false in the [{}] section, got {!r}".format(
            key, SSH_SECTION, text
        )
    )


def _as_int(text: str, key: str) -> int:
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        raise SSHConfigError(
            "{} must be an integer in the [{}] section, got {!r}".format(
                key, SSH_SECTION, text
            )
        )


def _as_float(text: str, key: str) -> float:
    try:
        return float(str(text).strip())
    except (TypeError, ValueError):
        raise SSHConfigError(
            "{} must be a number in the [{}] section, got {!r}".format(
                key, SSH_SECTION, text
            )
        )


def load_ssh_config(path: Optional[str] = None) -> SSHConfig:
    """
    Read the [ssh] section of an INI file.

    No path, or a file without an [ssh] section, yields the defaults so the
    application still starts with no arguments.  An explicitly named file that
    does not exist is an error, because the user clearly meant it.
    """
    config = SSHConfig()
    if not path:
        return config
    if not os.path.isfile(path):
        raise SSHConfigError("config file not found: {}".format(path))

    parser = configparser.ConfigParser()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            parser.read_file(handle)
    except (OSError, configparser.Error) as exc:
        raise SSHConfigError("cannot read {}: {}".format(path, exc))

    if not parser.has_section(SSH_SECTION):
        return config

    section = parser[SSH_SECTION]
    changes = {}

    for key in ("host", "user", "key_path", "passphrase", "known_hosts"):
        if key in section:
            changes[key] = section[key].strip()
    if "port" in section:
        changes["port"] = _as_int(section["port"], "port")
    if "connect_timeout" in section:
        changes["timeout"] = _as_float(section["connect_timeout"], "connect_timeout")
    if "command_timeout" in section:
        changes["command_timeout"] = _as_float(
            section["command_timeout"], "command_timeout"
        )
    if "strict_host_key" in section:
        changes["strict_host_key"] = _as_bool(
            section["strict_host_key"], "strict_host_key"
        )

    return replace(config, **changes).validate()


# --------------------------------------------------------------------------
# remote entries
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class RemoteEntry:
    """One directory entry, independent of how it was obtained."""

    name: str
    size: int = 0
    mode: int = 0
    mtime: float = 0.0

    @property
    def is_dir(self) -> bool:
        return stat.S_ISDIR(self.mode)

    @property
    def is_link(self) -> bool:
        return stat.S_ISLNK(self.mode)

    @property
    def kind(self) -> str:
        if self.is_dir:
            return "dir"
        if self.is_link:
            return "link"
        return "file"

    def mode_string(self) -> str:
        """`ls -l`-style permission string, e.g. ``drwxr-xr-x``."""
        head = {"dir": "d", "link": "l"}.get(self.kind, "-")
        chars = []
        for shift in (6, 3, 0):
            bits = (self.mode >> shift) & 0o7
            chars.append("r" if bits & 0o4 else "-")
            chars.append("w" if bits & 0o2 else "-")
            chars.append("x" if bits & 0o1 else "-")
        return head + "".join(chars)

    def size_text(self) -> str:
        if self.is_dir:
            return "<dir>"
        value = float(self.size)
        for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
            if value < 1024.0 or unit == "TiB":
                if unit == "B":
                    return "{:,.0f} {}".format(value, unit)
                return "{:,.1f} {}".format(value, unit)
            value /= 1024.0
        return "{:,.1f} PiB".format(value)  # pragma: no cover

    def modified_text(self) -> str:
        if not self.mtime:
            return "-"
        try:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(self.mtime))
        except (OverflowError, OSError, ValueError):
            return "-"

    @classmethod
    def from_sftp_attr(cls, attr: Any) -> "RemoteEntry":
        """Build from an SFTPAttributes-like object (duck typed for tests)."""
        filename = getattr(attr, "filename", "") or ""
        return cls(
            name=filename,
            size=int(getattr(attr, "st_size", 0) or 0),
            mode=int(getattr(attr, "st_mode", 0) or 0),
            mtime=float(getattr(attr, "st_mtime", 0) or 0),
        )


@dataclass
class HomeListing:
    """The result of listing a remote home directory."""

    path: str = ""
    entries: List[RemoteEntry] = field(default_factory=list)
    source: str = "sftp"
    raw_text: str = ""
    fetched_at: float = field(default_factory=time.time)

    @property
    def directories(self) -> List[RemoteEntry]:
        return [entry for entry in self.entries if entry.is_dir]

    @property
    def files(self) -> List[RemoteEntry]:
        return [entry for entry in self.entries if not entry.is_dir]


# Any directory listing has the same shape as the home listing.
DirectoryListing = HomeListing


@dataclass
class CommandResult:
    """What a remote command produced."""

    command: str
    status: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.status == 0

    def text(self) -> str:
        parts = [self.stdout]
        if self.stderr.strip():
            parts.append("[stderr]\n" + self.stderr)
        if self.status != 0:
            parts.append("[exit status {}]".format(self.status))
        return "\n".join(part for part in parts if part).rstrip()


def _mode_from_string(perms: str) -> int:
    """Translate ``drwxr-xr-x`` into a st_mode integer (best effort)."""
    if len(perms) < 10:
        return 0
    mode = 0
    for index, char in enumerate(perms[1:10]):
        if char != "-":
            mode |= 1 << (8 - index)
    head = perms[0]
    if head == "d":
        mode |= stat.S_IFDIR
    elif head == "l":
        mode |= stat.S_IFLNK
    else:
        mode |= stat.S_IFREG
    return mode


def parse_ls_listing(text: str, path: str) -> HomeListing:
    """
    Best-effort parser for ``LC_ALL=C ls -la`` output.

    Used only when the SFTP subsystem is unavailable.  Lines that do not look
    like an entry are skipped rather than raising: a listing with holes beats an
    exception in a UI.
    """
    entries: List[RemoteEntry] = []
    for line in text.splitlines():
        if not line.strip() or line.startswith("total "):
            continue
        parts = line.split(None, 8)
        if len(parts) < 9:
            continue
        perms, _links, _owner, _group, size, month, day, clock, name = parts
        if not perms or perms[0] not in "-dlcbps":
            continue
        if " -> " in name:
            name = name.split(" -> ", 1)[0]
        if name in (".", ".."):
            continue
        try:
            size_value = int(size)
        except ValueError:
            size_value = 0
        mtime = 0.0
        try:
            stamp = "{} {} {}".format(month, day, clock)
            if ":" in clock:
                parsed = time.strptime(
                    "{} {}".format(stamp, time.localtime().tm_year),
                    "%b %d %H:%M %Y",
                )
            else:
                parsed = time.strptime(stamp, "%b %d %Y")
            mtime = time.mktime(parsed)
        except (ValueError, OverflowError):
            mtime = 0.0
        entries.append(
            RemoteEntry(
                name=name,
                size=size_value,
                mode=_mode_from_string(perms),
                mtime=mtime,
            )
        )
    entries.sort(key=lambda item: (not item.is_dir, item.name.lower()))
    return HomeListing(path=path, entries=entries, source="ls", raw_text=text)


def format_listing(listing: HomeListing) -> str:
    """Plain-text rendering used by the CLI and the GUI's output pane."""
    lines = [
        "{}  ({} entr{}, via {})".format(
            listing.path or "?",
            len(listing.entries),
            "y" if len(listing.entries) == 1 else "ies",
            listing.source,
        )
    ]
    if not listing.entries:
        lines.append("  (empty)")
        return "\n".join(lines)

    lines.append("")
    lines.append("{:<11} {:>12}  {:<16} {}".format("MODE", "SIZE", "MODIFIED", "NAME"))
    lines.append("-" * 72)
    for entry in listing.entries:
        name = entry.name + ("/" if entry.is_dir else "")
        lines.append(
            "{:<11} {:>12}  {:<16} {}".format(
                entry.mode_string(),
                entry.size_text(),
                entry.modified_text(),
                name,
            )
        )
    return "\n".join(lines)


# --------------------------------------------------------------------------
# the session
# --------------------------------------------------------------------------

def _paramiko():
    try:
        import paramiko  # noqa: F401  (imported for its side effect here)
    except ImportError as exc:
        raise SSHConfigError(
            "paramiko is required for SSH sessions; install it with "
            "`python -m pip install paramiko`"
        ) from exc
    return paramiko


class SSHSession:
    """
    One key-authenticated connection.

    Lifecycle: ``connect()`` → ``run()`` / ``list_home()`` → ``close()``.
    Double ``connect()`` returns self; double ``close()`` is a no-op, so callers
    may be careless on the error path.
    """

    def __init__(
        self,
        config: SSHConfig,
        logger: Optional[logging.Logger] = None,
        client_factory: Optional[Callable[[SSHConfig], Any]] = None,
        key_loader: Optional[Callable[[SSHConfig], Any]] = None,
        passphrase_prompt: Optional[Callable[[str], str]] = None,
    ) -> None:
        self.config = config.validate()
        self._log = logger if logger is not None else logging.getLogger(LOGGER_NAME)
        self._client_factory = client_factory
        self._key_loader = key_loader
        self._passphrase_prompt = passphrase_prompt
        self._client: Optional[Any] = None
        self._sftp: Optional[Any] = None
        self._sftp_failed = False
        self._home: Optional[str] = None
        self._closed = False

    # -- state -------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._client is not None and not self._closed

    def __enter__(self) -> "SSHSession":
        return self.connect()

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # -- connecting --------------------------------------------------------

    def connect(self) -> "SSHSession":
        if self._client is not None:
            return self

        config = self.config
        client = self._make_client()
        private_key = self._load_private_key()
        key_path = config.resolve_key_path()
        user = config.resolve_user()

        self._log.info(
            "connecting to %s:%d as %s using key %s",
            config.host,
            config.port,
            user,
            key_path,
        )

        try:
            client.connect(
                hostname=config.host,
                port=config.port,
                username=user,
                pkey=private_key,
                timeout=config.timeout,
                auth_timeout=config.timeout,
                banner_timeout=config.timeout,
                allow_agent=False,     # key auth only, no agent fallback
                look_for_keys=False,   # key auth only, no ~/.ssh sweep by hand
                compress=False,
            )
        except Exception as exc:  # translated by class name, see module docstring
            name = type(exc).__name__
            if name in _AUTH_EXCEPTIONS:
                raise SSHAuthError(
                    "{} rejected the key {} (server said: {})".format(
                        config.describe(), key_path, exc
                    )
                ) from exc
            if name == "BadHostKeyException":
                raise SSHConnectError(
                    "host key mismatch for {}:{} — the server is not the one in "
                    "known_hosts".format(config.host, config.port)
                ) from exc
            if isinstance(exc, (socket.timeout, TimeoutError)):
                raise SSHConnectError(
                    "timed out after {:g}s connecting to {}".format(
                        config.timeout, config.describe()
                    )
                ) from exc
            if json_is_host_key_problem(str(exc)):
                raise SSHConnectError(
                    "host key for {}:{} is not trusted. Verify it, then add it:\n"
                    "  ssh-keyscan -p {port} {host} >> ~/.ssh/known_hosts\n"
                    "or set strict_host_key = false to trust it on first use".format(
                        config.host, config.port, port=config.port, host=config.host
                    )
                ) from exc
            raise SSHConnectError(
                "cannot connect to {}: {}".format(config.describe(), exc)
            ) from exc

        self._client = client
        self._closed = False
        self._log.info("connected to %s (%s)", config.describe(), self._fingerprint())
        return self


    def _make_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory(self.config)

        paramiko = _paramiko()
        client = paramiko.SSHClient()

        if self.config.strict_host_key:
            # Strict mode: load and verify trusted host keys.
            try:
                client.load_system_host_keys()
            except (OSError, IOError) as exc:
                self._log.debug(
                    "cannot read system host keys: %s", exc
                )

            known_hosts = self.config.resolve_known_hosts()

            if known_hosts and os.path.isfile(known_hosts):
                try:
                    client.load_host_keys(known_hosts)
                except (OSError, IOError, ValueError) as exc:
                    self._log.warning(
                        "cannot read %s: %s", known_hosts, exc
                    )

            client.set_missing_host_key_policy(
                paramiko.RejectPolicy()
            )

            self._log.info("SSH host-key verification enabled")

        else:
            # Insecure mode: do not load system or custom known_hosts.
            # Unknown server keys are accepted in memory only.
            client.set_missing_host_key_policy(
                paramiko.AutoAddPolicy()
            )

            self._log.warning(
                "SSH host-key verification disabled for %s:%d",
                self.config.host,
                self.config.port,
            )

        return client


    def _load_private_key(self) -> Any:
        if self._key_loader is not None:
            return self._key_loader(self.config)

        paramiko = _paramiko()
        path = self.config.resolve_key_path()
        passphrase = self.config.passphrase or None

        classes = [
            getattr(paramiko, name)
            for name in ("Ed25519Key", "ECDSAKey", "RSAKey", "DSSKey")
            if hasattr(paramiko, name)
        ]

        needs_passphrase = False
        last_error = ""
        for key_class in classes:
            try:
                return key_class.from_private_key_file(path, password=passphrase)
            except paramiko.PasswordRequiredException:
                needs_passphrase = True
            except paramiko.SSHException as exc:
                last_error = str(exc)
            except (OSError, IOError) as exc:
                raise SSHKeyError("cannot read private key {}: {}".format(path, exc))

        if not needs_passphrase:
            raise SSHKeyError(
                "no usable private key in {} ({})".format(path, last_error or "unknown format")
            )

        prompt = self._passphrase_prompt or _ask_passphrase
        passphrase = prompt(path)
        if not passphrase:
            raise SSHKeyError(
                "{} is encrypted and no passphrase was supplied".format(path)
            )

        for key_class in classes:
            try:
                return key_class.from_private_key_file(path, password=passphrase)
            except paramiko.SSHException as exc:
                last_error = str(exc)
            except (OSError, IOError) as exc:
                raise SSHKeyError("cannot read private key {}: {}".format(path, exc))

        raise SSHKeyError(
            "wrong passphrase or unsupported format for {} ({})".format(path, last_error)
        )

    def _fingerprint(self) -> str:
        try:
            key = self._client.get_transport().get_remote_server_key()
            raw = key.get_fingerprint()
            hexed = raw.hex() if isinstance(raw, (bytes, bytearray)) else str(raw)
            return "{} fingerprint {}".format(key.get_name(), hexed)
        except Exception:
            return "fingerprint unavailable"

    # -- using it ----------------------------------------------------------

    def _require_connected(self) -> None:
        if self._client is None or self._closed:
            raise SSHError("not connected")

    def sftp(self) -> Optional[Any]:
        """The SFTP channel, or None when the server has no SFTP subsystem."""
        self._require_connected()
        if self._sftp is not None:
            return self._sftp
        if self._sftp_failed:
            return None
        try:
            self._sftp = self._client.open_sftp()
        except Exception as exc:
            self._sftp_failed = True
            self._log.info("SFTP unavailable (%s); falling back to ls", exc)
            return None
        return self._sftp

    def home_path(self) -> str:
        """Absolute path of the login home directory, discovered once."""
        self._require_connected()
        if self._home:
            return self._home

        sftp = self.sftp()
        if sftp is not None:
            try:
                self._home = sftp.normalize(".")
                if self._home:
                    return self._home
            except Exception as exc:
                self._log.debug("SFTP normalize('.') failed: %s", exc)

        result = self.run("pwd")
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        self._home = lines[-1].strip() if lines else "~"
        return self._home

    def run(self, command: str, timeout: Optional[float] = None) -> CommandResult:
        """Run a command and collect its output. Raises SSHCommandError on I/O failure."""
        self._require_connected()
        limit = self.config.command_timeout if timeout is None else timeout
        self._log.debug("remote command: %s", command)

        try:
            stdin, stdout, stderr = self._client.exec_command(command, timeout=limit)
        except Exception as exc:
            raise SSHCommandError("cannot run {!r}: {}".format(command, exc)) from exc

        try:
            channel = getattr(stdout, "channel", None)
            if channel is not None:
                try:
                    channel.settimeout(limit)
                except Exception:
                    pass
            out = stdout.read().decode("utf-8", "replace")
            err = stderr.read().decode("utf-8", "replace")
            status = channel.recv_exit_status() if channel is not None else 0
        except Exception as exc:
            raise SSHCommandError(
                "lost the connection while running {!r}: {}".format(command, exc)
            ) from exc
        finally:
            try:
                stdin.close()
            except Exception:
                pass

        if status != 0:
            self._log.debug("command %r exited %d", command, status)
        return CommandResult(command=command, status=status, stdout=out, stderr=err)

    def list_home(self) -> HomeListing:
        """List the login home directory: SFTP first, `ls -la` as a fallback."""
        path = self.home_path()

        sftp = self.sftp()
        if sftp is not None:
            try:
                attributes = sftp.listdir_attr(path)
            except Exception as exc:
                self._log.warning("SFTP listing of %s failed (%s); using ls", path, exc)
            else:
                entries = [
                    RemoteEntry.from_sftp_attr(attr) for attr in attributes
                ]
                entries = [e for e in entries if e.name not in (".", "..", "")]
                entries.sort(key=lambda item: (not item.is_dir, item.name.lower()))
                self._log.info(
                    "home directory %s: %d entr%s (sftp)",
                    path,
                    len(entries),
                    "y" if len(entries) == 1 else "ies",
                )
                return HomeListing(path=path, entries=entries, source="sftp")

        result = self.run("LC_ALL=C ls -la -- {}".format(shlex.quote(path)))
        if result.status != 0 and not result.stdout.strip():
            raise SSHCommandError(
                "cannot list {}: exit {} {}".format(
                    path, result.status, result.stderr.strip()
                )
            )
        listing = parse_ls_listing(result.stdout, path)
        self._log.info(
            "home directory %s: %d entr%s (ls)",
            path,
            len(listing.entries),
            "y" if len(listing.entries) == 1 else "ies",
        )
        return listing

    def close(self) -> None:
        """Close SFTP and the transport. Idempotent, never raises."""
        self._closed = True
        sftp, self._sftp = self._sftp, None
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                pass
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
            self._log.info("disconnected from %s", self.config.describe())

        # -- added for the MobaXterm-style window ------------------------------

    @property
    def client(self):
        """The live paramiko SSHClient; raises if connect() has not run."""
        if self._client is None or not self.connected:
            raise SSHError("not connected")
        return self._client

    def open_shell(self, term="xterm-256color", width=80, height=24):
        """Open an interactive PTY channel backed by shell.InteractiveShell."""
        from .shell import InteractiveShell

        return InteractiveShell(
            self.client, term=term, width=width, height=height, logger=self._log
        ).open()

    def list_dir(self, path=None):
        """List any remote directory: SFTP first, ``ls -la`` as a fallback."""
        target = _remote_normalize(path or self.home_path())
        try:
            sftp = self._sftp
            if sftp is None:
                raise SSHError("no SFTP session")
            entries = [
                RemoteEntry.from_sftp_attr(attr)
                for attr in sftp.listdir_attr(target)
                if attr.filename not in (".", "..")
            ]
        except Exception as exc:                # noqa: BLE001
            self._log.debug("SFTP listing of %s failed (%s); using ls",
                            target, exc)
            result = self.run("LC_ALL=C ls -la -- " + _remote_quote(target))
            if not result.ok:
                raise SSHError("cannot list {}: {}".format(
                    target, result.stderr.strip()))
            listing = parse_ls_listing(result.stdout, target)
            listing.entries.sort(key=lambda entry: (not entry.is_dir,
                                                    entry.name.lower()))
            listing.path = target
            listing.source = "ls"
            return listing

        entries.sort(key=lambda entry: (not entry.is_dir, entry.name.lower()))
        return DirectoryListing(path=target, entries=entries, source="sftp")

    # -- remote file editing -------------------------------------------------

    MAX_EDIT_BYTES = 5 * 1024 * 1024

    def read_file(self, path, max_bytes=None):
        """Return the raw bytes of a remote file over SFTP.

        Refuses directories and anything larger than ``max_bytes`` (default
        5 MiB) so a stray double-click cannot pull a huge log into Tk.
        """
        limit = self.MAX_EDIT_BYTES if max_bytes is None else max_bytes
        target = _remote_normalize(path)
        sftp = self._sftp
        if sftp is None:
            raise SSHError("no SFTP session")
        attr = sftp.stat(target)
        if stat.S_ISDIR(attr.st_mode or 0):
            raise SSHError("{} is a directory".format(target))
        size = int(attr.st_size or 0)
        if size > limit:
            raise SSHError("{} is {:,} bytes; the editor limit is {:,}".format(
                target, size, limit))
        with sftp.open(target, "rb") as handle:
            return handle.read()

    def write_file(self, path, data):
        """Overwrite a remote file in place over SFTP.

        Writing in place (rather than temp file + rename) keeps the file's
        owner, permissions and hard links exactly as they were.
        """
        if isinstance(data, str):
            data = data.encode("utf-8")
        target = _remote_normalize(path)
        sftp = self._sftp
        if sftp is None:
            raise SSHError("no SFTP session")
        with sftp.open(target, "wb") as handle:
            handle.set_pipelined(True)
            handle.write(data)
        self._log.info("saved %s (%d bytes)", target, len(data))
        return len(data)


def _remote_normalize(path):
    """Minimal POSIX normalisation, kept local so ssh.py stays stdlib-only."""
    text = str(path or "/").strip() or "/"
    if not text.startswith("/"):
        text = "/" + text
    parts = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/" + "/".join(parts)


def _remote_quote(text):
    return "'" + text.replace("'", "'\"'\"'") + "'"


def json_is_host_key_problem(message: str) -> bool:
    """
    True when a paramiko message means "this key is not in known_hosts".

    Kept as a tiny helper because the wording lives in paramiko, not here.
    """
    lowered = (message or "").lower()
    return "not found in known_hosts" in lowered or "unknown server" in lowered


def _ask_passphrase(path: str) -> str:
    try:
        return getpass.getpass("passphrase for {}: ".format(path))
    except (KeyboardInterrupt, EOFError):
        return ""


def list_home_once(
    config: SSHConfig, logger: Optional[logging.Logger] = None
) -> HomeListing:
    """Connect, list the home directory, disconnect. Convenience for the CLI."""
    session = SSHSession(config, logger=logger)
    try:
        session.connect()
        return session.list_home()
    finally:
        session.close()
