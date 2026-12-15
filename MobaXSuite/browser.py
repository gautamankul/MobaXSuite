"""Remote (POSIX) path helpers for the SFTP browser panel.

The remote side is always POSIX, even when this client runs on Windows, so
``posixpath`` is used instead of ``os.path``.  Pure functions, no I/O.
"""

import posixpath


def normalize(path):
    """Absolute, collapsed POSIX path: '' -> '/', 'a//b/../c' -> '/a/c'."""
    text = str(path or "").strip().replace("\\", "/")
    if not text.startswith("/"):
        text = "/" + text
    result = posixpath.normpath(text)
    # normpath keeps a leading '//' (POSIX allows it); collapse it.
    if result.startswith("//"):
        result = "/" + result.lstrip("/")
    return result


def is_root(path):
    return normalize(path) == "/"


def parent(path):
    """Parent directory; the parent of '/' is '/'."""
    return posixpath.dirname(normalize(path)) or "/"


def join(base, name):
    """Join an entry name onto a directory and normalise the result."""
    return normalize(posixpath.join(normalize(base), str(name)))


def expand_user(text, home):
    """Expand '~' / '~/x' against the remote home; relative paths are made
    relative to the home directory as well."""
    text = str(text or "").strip()
    home = normalize(home or "/")
    if text == "~":
        return home
    if text.startswith("~/"):
        return join(home, text[2:])
    if not text.startswith("/"):
        return join(home, text)
    return normalize(text)
