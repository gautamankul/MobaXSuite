"""
mobaxstream.config — settings, config file and precedence.

Assumptions
-----------
* The configuration format is INI (stdlib ``configparser``) because it needs no
  dependency and is easy to hand-edit.
* Precedence is: built-in defaults < config file < command-line flags.
* The config file is located, in order: ``--config PATH`` (an error if it does
  not exist), ``$MOBAXSTREAM_CONFIG``, ``./mobaxstream.ini``,
  ``~/.config/mobaxstream/config.ini``.  If none exists the built-in defaults
  are used, which is what makes ``mobaxstream`` runnable with no arguments:
  listen on 127.0.0.1:2222 and forward to 127.0.0.1:22.
* ``listen_port = 0`` is allowed and means "let the OS choose"; the real port
  is logged at startup.
"""

from __future__ import annotations

import configparser
import os
from dataclasses import dataclass, replace
from typing import Dict, List, Optional

SECTION = "relay"
ENV_VAR = "MOBAXSTREAM_CONFIG"
CWD_CONFIG_NAME = "mobaxstream.ini"
USER_CONFIG_NAME = os.path.join(".config", "mobaxstream", "config.ini")

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

#: Flags that override config values, mapped by Settings field name.
CLI_FIELDS = (
    "listen_host",
    "listen_port",
    "target_host",
    "target_port",
    "connect_timeout",
    "chunk_size",
    "backlog",
    "log_level",
    "log_file",
)


class ConfigError(Exception):
    """Raised when configuration cannot be read or makes no sense."""


@dataclass
class Settings:
    """Everything the app needs to run."""

    listen_host: str = "127.0.0.1"
    listen_port: int = 2222
    target_host: str = "127.0.0.1"
    target_port: int = 22
    connect_timeout: float = 10.0
    chunk_size: int = 65536
    backlog: int = 16
    log_level: str = "INFO"
    log_file: str = ""


def candidate_paths(explicit: Optional[str] = None) -> List[str]:
    """List config locations to try, in priority order."""
    if explicit:
        return [explicit]
    paths: List[str] = []
    env_path = os.environ.get(ENV_VAR)
    if env_path:
        paths.append(env_path)
    paths.append(os.path.join(os.getcwd(), CWD_CONFIG_NAME))
    paths.append(os.path.expanduser(os.path.join("~", USER_CONFIG_NAME)))
    return paths


def find_config(explicit: Optional[str] = None) -> Optional[str]:
    """Return the first existing config path, or None for built-in defaults."""
    for path in candidate_paths(explicit):
        if os.path.isfile(path):
            return path
        if explicit:
            raise ConfigError("config file not found: {}".format(explicit))
    return None


def _get_str(section: configparser.SectionProxy, key: str, default: str, source: str) -> str:
    try:
        return section.get(key, default).strip()
    except configparser.Error as exc:  # pragma: no cover - defensive
        raise ConfigError("{}: cannot read '{}': {}".format(source, key, exc)) from exc


def _get_int(section: configparser.SectionProxy, key: str, default: int, source: str) -> int:
    raw = section.get(key, None)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ConfigError(
            "{}: '{}' must be an integer, got {!r}".format(source, key, raw.strip())
        ) from exc


def _get_float(
    section: configparser.SectionProxy, key: str, default: float, source: str
) -> float:
    raw = section.get(key, None)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ConfigError(
            "{}: '{}' must be a number, got {!r}".format(source, key, raw.strip())
        ) from exc


def settings_from_parser(
    parser: configparser.ConfigParser, source: str = "<config>"
) -> Settings:
    """Build Settings from a parsed INI file (no validation)."""
    if not parser.has_section(SECTION):
        raise ConfigError("{}: missing [{}] section".format(source, SECTION))

    section = parser[SECTION]
    settings = Settings()
    settings.listen_host = _get_str(section, "listen_host", settings.listen_host, source)
    settings.listen_port = _get_int(section, "listen_port", settings.listen_port, source)
    settings.target_host = _get_str(section, "target_host", settings.target_host, source)
    settings.target_port = _get_int(section, "target_port", settings.target_port, source)
    settings.connect_timeout = _get_float(
        section, "connect_timeout", settings.connect_timeout, source
    )
    settings.chunk_size = _get_int(section, "chunk_size", settings.chunk_size, source)
    settings.backlog = _get_int(section, "backlog", settings.backlog, source)
    settings.log_level = _get_str(section, "log_level", settings.log_level, source).upper()
    settings.log_file = _get_str(section, "log_file", settings.log_file, source)
    return settings


def load_settings(path: Optional[str] = None) -> Settings:
    """Load validated settings from a config file, or the built-in defaults."""
    resolved = find_config(path)
    if resolved is None:
        return validate(Settings())

    parser = configparser.ConfigParser()
    try:
        with open(resolved, "r", encoding="utf-8") as handle:
            parser.read_file(handle)
    except OSError as exc:
        raise ConfigError("cannot read {}: {}".format(resolved, exc)) from exc
    except configparser.Error as exc:
        raise ConfigError("cannot parse {}: {}".format(resolved, exc)) from exc

    return validate(settings_from_parser(parser, source=resolved))


def apply_overrides(settings: Settings, args: object) -> Settings:
    """Return a copy of settings with any non-None CLI values applied."""
    updates: Dict[str, object] = {}
    for field in CLI_FIELDS:
        value = getattr(args, field, None)
        if value is not None:
            updates[field] = value
    if "log_level" in updates and isinstance(updates["log_level"], str):
        updates["log_level"] = updates["log_level"].upper()
    if not updates:
        return settings
    return replace(settings, **updates)  # type: ignore[arg-type]


def validate(settings: Settings) -> Settings:
    """Sanity-check settings, raising ConfigError with a readable message."""
    if not settings.listen_host:
        raise ConfigError("listen_host must not be empty")
    if not settings.target_host:
        raise ConfigError("target_host must not be empty")
    if not 0 <= settings.listen_port <= 65535:
        raise ConfigError(
            "listen_port must be between 0 and 65535, got {}".format(settings.listen_port)
        )
    if not 1 <= settings.target_port <= 65535:
        raise ConfigError(
            "target_port must be between 1 and 65535, got {}".format(settings.target_port)
        )
    if settings.connect_timeout <= 0:
        raise ConfigError(
            "connect_timeout must be greater than 0, got {}".format(settings.connect_timeout)
        )
    if settings.chunk_size < 512:
        raise ConfigError(
            "chunk_size must be at least 512 bytes, got {}".format(settings.chunk_size)
        )
    if settings.backlog < 1:
        raise ConfigError("backlog must be at least 1, got {}".format(settings.backlog))
    if settings.log_level.upper() not in LOG_LEVELS:
        raise ConfigError(
            "log_level must be one of {}, got {!r}".format(
                ", ".join(LOG_LEVELS), settings.log_level
            )
        )
    settings.log_level = settings.log_level.upper()
    return settings
