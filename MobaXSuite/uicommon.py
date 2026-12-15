"""Toolkit-neutral pieces shared by the Qt and Tk front ends.

Nothing here imports a GUI toolkit, so it can be unit-tested anywhere.
"""

import dataclasses


@dataclasses.dataclass
class Credentials:
    host: str
    port: int
    user: str
    key_path: str
    passphrase: str = ""
    label: str = ""
    strict_host_key: bool = True


def banner(host, port, user, key_path, source_dir):
    """Green box printed into the terminal once the session is up."""
    rows = [
        "MobaXstream 0.3  -  key-based SSH session",
        "SSH session to {}@{}:{}".format(user, host, port),
        "key file     : {}".format(key_path),
        "remote home  : {}".format(source_dir or "(resolving)"),
    ]
    width = max(len(row) for row in rows) + 2
    lines = ["\x1b[1;32m+" + "-" * width + "+"]
    for row in rows:
        lines.append("| " + row.ljust(width - 1) + "|")
    lines.append("+" + "-" * width + "+\x1b[0m")
    return "\r\n".join(lines) + "\r\n\r\n"


def decode_for_edit(data):
    """Bytes from the server -> (text, encoding, newline) for an editor.

    Raises ValueError for binary data.  latin-1 is the fallback because it
    maps every byte 1:1, so a non-UTF-8 file is saved back byte-identical.
    """
    if b"\x00" in data[:8192]:
        raise ValueError("binary file (contains NUL bytes)")
    encoding = "utf-8"
    if data.startswith(b"\xef\xbb\xbf"):
        encoding = "utf-8-sig"
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError:
        encoding = "latin-1"
        text = data.decode(encoding)
    newline = "\r\n" if "\r\n" in text else "\n"
    if newline != "\n":
        text = text.replace("\r\n", "\n")
    return text, encoding, newline


def encode_from_edit(text, encoding, newline):
    if newline != "\n":
        text = text.replace("\n", newline)
    return text.encode(encoding)
