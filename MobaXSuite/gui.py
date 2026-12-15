"""MobaXterm-style window: SFTP browser on the left, terminal on the right,
one tab per session.

ASSUMPTIONS
-----------
* Key-based SSH only, same as the CLI.  The passphrase box is optional and
  the value is kept in memory for the life of the process; nothing is
  written to disk except which host/user/key you used last.
* The terminal is a Tk ``Text`` widget fed by a real remote PTY.  It is not
  a full VT100 grid -- see ansi.py for exactly what is rendered and what is
  dropped.
* Every Tk call happens on the main thread.  Worker threads only touch the
  queue inside shell.py and hand results back through ``App.post``.
* Layout parity, not feature parity: no macros, no X11 forwarding, no
  remote-monitoring panel.  The left panel has Up / Reload / Home instead of
  the icon strip because icons are drawn here in code, not shipped as files.
* ``Follow terminal folder`` reacts to OSC 7 reports.  Bash does not emit
  them by default; put this in your ~/.bashrc to enable them:
      PROMPT_COMMAND='printf "\033]7;file://%s%s\033\\" "$HOSTNAME" "$PWD"'
"""

import argparse
import dataclasses
import logging
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk

from . import ansi, browser
from .ssh import SSHConfigError, SSHConfig as SSHSettings, SSHSession, load_ssh_config

log = logging.getLogger("mobaxstream")

# -- palette (VS Code dark, close to the screenshot) -----------------------
BG = "#1f1f1f"
PANEL = "#252526"
EDGE = "#3c3c3c"
FG = "#cccccc"
DIM = "#8a8a8a"
TERM_BG = "#0b0b0b"
TERM_FG = "#d4d4d4"
ACCENT = "#0a84ff"
ERROR = "#f14c4c"

SHIFT_MASK = 0x0001
ALT_MASK = 0x0008

KEY_SEQUENCES = {
    "Return": "\r",
    "KP_Enter": "\r",
    "BackSpace": "\x7f",
    "Tab": "\t",
    "ISO_Left_Tab": "\x1b[Z",
    "Escape": "\x1b",
    "Up": "\x1b[A",
    "Down": "\x1b[B",
    "Right": "\x1b[C",
    "Left": "\x1b[D",
    "Home": "\x1b[H",
    "End": "\x1b[F",
    "Insert": "\x1b[2~",
    "Delete": "\x1b[3~",
    "Prior": "\x1b[5~",
    "Next": "\x1b[6~",
    "F1": "\x1bOP",
    "F2": "\x1bOQ",
    "F3": "\x1bOR",
    "F4": "\x1bOS",
    "F5": "\x1b[15~",
    "F6": "\x1b[17~",
    "F7": "\x1b[18~",
    "F8": "\x1b[19~",
    "F9": "\x1b[20~",
    "F10": "\x1b[21~",
    "F11": "\x1b[23~",
    "F12": "\x1b[24~",
}


def key_sequence(keysym, char="", state=0):
    """Translate a Tk key event into the bytes a terminal expects."""
    if keysym in KEY_SEQUENCES:
        return KEY_SEQUENCES[keysym]
    if not char:
        return None
    code = ord(char)
    if code < 32:                    # Ctrl+letter, Enter, Tab arrive like this
        return char
    if code == 127:
        return "\x7f"
    if state & ALT_MASK:
        return "\x1b" + char
    return char


def _mono_font(master, size=10, weight="normal", slant="roman"):
    available = set(tkfont.families(master))
    for family in ("Menlo", "Consolas", "DejaVu Sans Mono",
                   "Liberation Mono", "Courier New"):
        if family in available:
            return tkfont.Font(root=master, family=family, size=size,
                               weight=weight, slant=slant)
    return tkfont.Font(root=master, size=size, weight=weight, slant=slant)


def _icon(rows, palette):
    """Build a small PhotoImage from a character grid (no image files)."""
    image = tk.PhotoImage(width=len(rows[0]), height=len(rows))
    block = " ".join(
        "{" + " ".join(palette.get(char, PANEL) for char in row) + "}"
        for row in rows
    )
    image.put(block)
    return image


FOLDER_ROWS = [
    "................",
    "................",
    "..kkkkk.........",
    ".kyyyyykkkkkkk..",
    ".kyyyyyyyyyyyk..",
    ".kyyyyyyyyyyyk..",
    ".kyyyyyyyyyyyk..",
    ".kyyyyyyyyyyyk..",
    ".kyyyyyyyyyyyk..",
    ".kyyyyyyyyyyyk..",
    ".kyyyyyyyyyyyk..",
    ".kkkkkkkkkkkkk..",
    "................",
    "................",
    "................",
    "................",
]

FILE_ROWS = [
    "................",
    "....kkkkkk......",
    "....kwwwwkk.....",
    "....kwwwwkwk....",
    "....kwwwwkkkk...",
    "....kwwwwwwk....",
    "....kwwwwwwk....",
    "....kwwwwwwk....",
    "....kwwwwwwk....",
    "....kwwwwwwk....",
    "....kwwwwwwk....",
    "....kwwwwwwk....",
    "....kkkkkkkk....",
    "................",
    "................",
    "................",
]

FOLDER_PALETTE = {".": PANEL, "k": "#c9a227", "y": "#e8c45a"}
FILE_PALETTE = {".": PANEL, "k": "#8f8f8f", "w": "#d8d8d8"}


def banner(host, port, user, key_path, source_dir):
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


@dataclasses.dataclass
class Credentials:
    host: str
    port: int
    user: str
    key_path: str
    passphrase: str = ""
    label: str = ""
    strict_host_key: bool = True


class TerminalView(ttk.Frame):
    """Black pane: remote bytes in, keystrokes out."""

    def __init__(self, master, on_input, on_resize=None, on_cwd=None):
        super().__init__(master, style="Panel.TFrame")
        self._on_input = on_input
        self._on_resize = on_resize
        self._on_cwd = on_cwd
        self._model = ansi.TerminalModel()
        self._tags = {}
        self._size = (80, 24)
        self._follow = True
        self._resize_job = None
        self._pending_cr = False

        self._font = _mono_font(self, 10)
        self._bold = _mono_font(self, 10, weight="bold")
        self._italic = _mono_font(self, 10, slant="italic")
        self._bold_italic = _mono_font(self, 10, weight="bold", slant="italic")

        self.text = tk.Text(
            self, bg=TERM_BG, fg=TERM_FG, insertbackground=TERM_FG,
            selectbackground="#264f78", selectforeground="#ffffff",
            font=self._font, relief="flat", borderwidth=0,
            highlightthickness=0, wrap="char", undo=False, padx=8, pady=6,
            spacing1=0, spacing3=0,
        )
        scroll = ttk.Scrollbar(self, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        self.text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        self.text.mark_set("curline", "1.0")
        self.text.mark_gravity("curline", "left")

        self.text.bind("<Key>", self._on_key)
        self.text.bind("<Control-Shift-C>", self._copy)
        self.text.bind("<<Paste>>", self._on_paste)
        self.text.bind("<<PasteSelection>>", self._on_paste)
        self.text.bind("<Button-2>", lambda event: "break")
        self.text.bind("<Button-3>", self._on_menu)
        self.text.bind("<Configure>", self._on_configure)
        self.text.bind("<Button-4>", self._scrolled_up)
        self.text.bind("<MouseWheel>", self._on_wheel)

        self._menu = tk.Menu(self, tearoff=0)
        self._menu.add_command(label="Copy", command=self._copy)
        self._menu.add_command(label="Paste", command=self._on_paste)
        self._menu.add_separator()
        self._menu.add_command(label="Select all", command=self.select_all)
        self._menu.add_command(label="Clear", command=self.clear)

    # -- public ------------------------------------------------------------

    @property
    def size(self):
        return self._size

    def focus(self):
        self.text.focus_set()

    def clear(self):
        self.text.delete("1.0", "end")
        self.text.mark_set("curline", "1.0")
        self._pending_cr = False
        self._model.reset()

    def feed(self, data):
        for op in self._model.feed(data):
            self._apply(op)
        if self._follow:
            self.text.see("end")

    def send(self, sequence):
        if sequence:
            self._on_input(sequence)

    # -- rendering ---------------------------------------------------------

    def _tag_for(self, style):
        key = style.key()
        tag = self._tags.get(key)
        if tag is not None:
            return tag
        tag = "s{}".format(len(self._tags))
        options = {}
        foreground = style.fg or TERM_FG
        background = style.bg
        if style.reverse:
            foreground, background = background or TERM_BG, foreground
        if foreground:
            options["foreground"] = foreground
        if background:
            options["background"] = background
        if style.bold and style.italic:
            options["font"] = self._bold_italic
        elif style.bold:
            options["font"] = self._bold
        elif style.italic:
            options["font"] = self._italic
        if style.underline:
            options["underline"] = True
        # dim has no Tk equivalent; it renders as normal weight
        self.text.tag_configure(tag, **options)
        self._tags[key] = tag
        return tag

    def _apply(self, op):
        kind = op.kind
        if kind == "write":
            if self._pending_cr:
                # Text after a bare CR overwrites the current line (prompt
                # redraws, progress bars).  Approximated as replace-the-line.
                self.text.delete("curline", "end-1c")
                self._pending_cr = False
            self.text.insert("end", op.text, self._tag_for(op.style))
        elif kind == "lf":
            self._pending_cr = False
            self.text.insert("end", "\n")
            self.text.mark_set("curline", "end-1c")
        elif kind == "cr":
            # Only move the "cursor"; deleting here would wipe every line
            # that ends in CR LF, i.e. all PTY output.
            self._pending_cr = True
        elif kind == "bs":
            if self.text.compare("end-1c", ">", "curline"):
                self.text.delete("end-2c", "end-1c")
        elif kind == "erase_to_eol":
            if self._pending_cr:            # CR + ESC[K: clear the line
                self.text.delete("curline", "end-1c")
                self._pending_cr = False
        elif kind == "clear":
            self._pending_cr = False
            self.text.delete("1.0", "end")
            self.text.mark_set("curline", "1.0")
        elif kind == "bell":
            self.text.bell()
        elif kind == "cwd":
            if self._on_cwd:
                self._on_cwd(op.text)

    # -- input -------------------------------------------------------------

    def _on_key(self, event):
        self._follow = True
        self.send(key_sequence(event.keysym, event.char, event.state))
        return "break"

    def _on_paste(self, _event=None):
        try:
            payload = self.clipboard_get()
        except tk.TclError:
            return "break"
        if not payload:
            return "break"
        if self._model.bracketed_paste:
            payload = "\x1b[200~" + payload + "\x1b[201~"
        self.send(payload)
        return "break"

    def _copy(self, _event=None):
        try:
            selected = self.text.get("sel.first", "sel.last")
        except tk.TclError:
            selected = ""
        if selected:
            self.clipboard_clear()
            self.clipboard_append(selected)
        else:
            self.send("\x03")
        return "break"

    def select_all(self):
        self.text.tag_add("sel", "1.0", "end-1c")
        return "break"

    def _on_menu(self, event):
        try:
            self._menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._menu.grab_release()
        return "break"

    # -- geometry ----------------------------------------------------------

    def _on_configure(self, event):
        char_width = max(1, self._font.measure("M"))
        line_height = self._font.metrics("linespace") or 16
        cols = max(20, (event.width - 20) // char_width)
        rows = max(5, (event.height - 14) // line_height)
        if (cols, rows) == self._size:
            return
        self._size = (cols, rows)
        if self._resize_job is not None:
            try:
                self.after_cancel(self._resize_job)
            except tk.TclError:
                pass
        self._resize_job = self.after(200, self._fire_resize)

    def _fire_resize(self):
        self._resize_job = None
        if self._on_resize:
            self._on_resize(*self._size)

    def _scrolled_up(self, _event=None):
        self._follow = False

    def _on_wheel(self, event):
        if event.delta > 0:
            self._follow = False
        return None


class SessionFrame(ttk.Frame):
    """One tab: an SSH session, its shell, its SFTP browser."""

    def __init__(self, master, app, credentials):
        super().__init__(master, style="TFrame")
        self.app = app
        self.credentials = credentials
        self.session = None
        self.shell = None
        self.home = None
        self.path = None
        self._entries = {}
        self._pump_id = None
        self._history = []
        self._editors = {}
        self._build()

    # -- construction ------------------------------------------------------

    def _build(self):
        paned = ttk.PanedWindow(self, orient="horizontal")
        paned.pack(fill="both", expand=True)

        left = ttk.Frame(paned, style="Panel.TFrame")
        right = ttk.Frame(paned, style="Panel.TFrame")
        paned.add(left, weight=0)
        paned.add(right, weight=1)

        header = ttk.Frame(left, style="Panel.TFrame")
        header.pack(fill="x", padx=8, pady=(8, 2))
        ttk.Label(header, text="SSH browser (SFTP)",
                  style="Panel.TLabel").pack(side="left")
        self.state_label = ttk.Label(header, text="connecting", style="Panel.TLabel",
                                     foreground=DIM)
        self.state_label.pack(side="right")

        toolbar = ttk.Frame(left, style="Panel.TFrame")
        toolbar.pack(fill="x", padx=8, pady=2)
        ttk.Button(toolbar, text="Up", width=4,
                   command=self.go_up).pack(side="left", padx=(0, 4))
        ttk.Button(toolbar, text="Reload", width=7,
                   command=self.refresh).pack(side="left", padx=(0, 4))
        ttk.Button(toolbar, text="Home", width=6,
                   command=self.go_home).pack(side="left")

        self.path_var = tk.StringVar()
        self.path_box = ttk.Combobox(left, textvariable=self.path_var,
                                     values=[], height=12)
        self.path_box.pack(fill="x", padx=8, pady=(4, 6))
        self.path_box.bind("<Return>", self._on_path_entered)

        tree_wrap = ttk.Frame(left, style="Panel.TFrame")
        tree_wrap.pack(fill="both", expand=True, padx=8)
        self.tree = ttk.Treeview(tree_wrap, columns=("size", "modified"),
                                 show="tree headings", selectmode="browse")
        self.tree.heading("#0", text="Name", anchor="w")
        self.tree.heading("size", text="Size", anchor="e")
        self.tree.heading("modified", text="Modified", anchor="w")
        self.tree.column("#0", width=150, stretch=True)
        self.tree.column("size", width=68, anchor="e", stretch=False)
        self.tree.column("modified", width=118, anchor="w", stretch=False)
        self.tree_scroll = ttk.Scrollbar(tree_wrap, orient="vertical",
                                         command=self.tree.yview)
        self.tree.configure(yscrollcommand=self.tree_scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree_scroll.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", self._on_open)
        self.tree.bind("<Return>", self._on_open)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        bottom = ttk.Frame(left, style="Panel.TFrame")
        bottom.pack(fill="x", padx=8, pady=8)
        self.follow_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(bottom, text="Follow terminal folder",
                        variable=self.follow_var,
                        style="Panel.TCheckbutton").pack(side="left")
        ttk.Button(bottom, text="Disconnect",
                   command=lambda: self.app.close_tab(self)).pack(side="right")

        self._icon_folder = _icon(FOLDER_ROWS, FOLDER_PALETTE)
        self._icon_file = _icon(FILE_ROWS, FILE_PALETTE)
        self.tree.tag_configure("dir", foreground="#e8c45a")
        self.tree.tag_configure("link", foreground="#29b8db")

        self.term = TerminalView(right, on_input=self._send_keys,
                                 on_resize=self._resize_pty,
                                 on_cwd=self._on_remote_cwd)
        self.term.pack(fill="both", expand=True)
        self.term.feed(
            b"\x1b[90mOpening key-based SSH session to "
            + self.credentials.host.encode() + b"...\x1b[0m\r\n"
        )

    # -- connecting --------------------------------------------------------

    def connect(self):
        self._state("connecting", DIM)
        cols, rows = self.term.size
        threading.Thread(target=self._connect_worker, args=(cols, rows),
                         name="connect", daemon=True).start()

    def _connect_worker(self, cols, rows):
        creds = self.credentials
        try:
            settings = self.app.settings_for(creds)
            session = SSHSession(settings)
            session.connect()
            shell = session.open_shell(width=cols, height=rows)
            home = session.home_path()
            listing = session.list_dir(home)
        except Exception as exc:                # noqa: BLE001
            message = "{}: {}".format(type(exc).__name__, exc)
            self.app.post(lambda: self._failed(message))
            return
        self.app.post(lambda: self._connected(session, shell, home, listing))

    def _connected(self, session, shell, home, listing):
        self.session = session
        self.shell = shell
        self.home = home
        self._state("connected", ansi.BASIC_COLORS[2])
        self.term.feed(
            banner(self.credentials.host, self.credentials.port,
                   self.credentials.user, self.credentials.key_path, home)
            .encode("utf-8")
        )
        self._render(listing)
        self.term.focus()
        self.app.post(lambda: self.app.set_tab_state(self, "connected"))
        self._pump()

    def _failed(self, message):
        log.error("connection failed: %s", message)
        self._state("error", ERROR)
        self.term.feed(
            ("\r\n\x1b[1;31mconnection failed\x1b[0m\r\n"
             "\x1b[31m{}\x1b[0m\r\n").format(message).encode("utf-8", "replace")
        )
        self.app.set_status("connection failed: " + message, error=True)

    # -- shell I/O ---------------------------------------------------------

    def _pump(self):
        shell = self.shell
        if shell is None:
            return
        data, eof = shell.read()
        if data:
            self.term.feed(data)
        if eof:
            self.shell = None
            self._state("disconnected", DIM)
            self.term.feed(b"\r\n\x1b[90m[connection closed]\x1b[0m\r\n")
            self.app.set_status("session closed: " + self.credentials.host)
            return
        try:
            self._pump_id = self.after(25, self._pump)
        except tk.TclError:
            self._pump_id = None

    def _send_keys(self, sequence):
        if self.shell is None:
            return
        if not self.shell.write(sequence):
            self.term.feed(b"\r\n\x1b[31m[send failed]\x1b[0m\r\n")

    def _resize_pty(self, cols, rows):
        if self.shell is not None:
            self.shell.resize(cols, rows)

    def _on_remote_cwd(self, path):
        if path and self.follow_var.get() and path != self.path:
            self.navigate(path)

    # -- browser -----------------------------------------------------------

    def refresh(self):
        if self.path:
            self.navigate(self.path)

    def go_home(self):
        if self.home:
            self.navigate(self.home)

    def go_up(self):
        if self.path:
            self.navigate(browser.parent(self.path))

    def _on_path_entered(self, _event=None):
        text = self.path_var.get().strip()
        if text:
            self.navigate(browser.expand_user(text, self.home or "/"))
        return "break"

    def navigate(self, path):
        if self.session is None:
            return
        target = browser.normalize(path)
        self.path = target
        self.path_var.set(target)
        threading.Thread(target=self._list_worker, args=(target,),
                         name="list", daemon=True).start()

    def _list_worker(self, path):
        try:
            listing = self.session.list_dir(path)
        except Exception as exc:                # noqa: BLE001
            message = "{}: {}".format(type(exc).__name__, exc)
            self.app.post(lambda: self.app.set_status(
                "cannot list {} - {}".format(path, message), error=True))
            return
        self.app.post(lambda: self._render(listing))

    def _render(self, listing):
        self.path = listing.path
        self.path_var.set(listing.path)
        self._remember(listing.path)
        self.tree.delete(*self.tree.get_children())
        self._entries.clear()

        if not browser.is_root(listing.path):
            item = self.tree.insert("", "end", text=" ..", image=self._icon_folder,
                                    values=("", ""), tags=("dir",))
            self._entries[item] = ("up", "..")

        for entry in listing.entries:
            if entry.is_dir:
                tags = ("dir",)
                image = self._icon_folder
                label = " " + entry.name
            elif entry.is_link:
                tags = ("link",)
                image = self._icon_file
                label = " " + entry.name
            else:
                tags = ()
                image = self._icon_file
                label = " " + entry.name
            try:
                size = entry.size_text()
                modified = entry.modified_text()
            except AttributeError:              # pragma: no cover
                size, modified = "", ""
            item = self.tree.insert("", "end", text=label, image=image,
                                    values=(size, modified), tags=tags)
            self._entries[item] = ("dir" if entry.is_dir else "file", entry.name)

        self._state("%d entries" % len(listing.entries), DIM)
        self.app.set_status("{}  ({} entries, via {})".format(
            listing.path, len(listing.entries), listing.source))

    def _remember(self, path):
        if path in self._history:
            self._history.remove(path)
        self._history.insert(0, path)
        del self._history[20:]
        self.path_box.configure(values=self._history)

    def _on_open(self, _event=None):
        item = self.tree.focus()
        if not item or item not in self._entries:
            return "break"
        kind, name = self._entries[item]
        if kind == "up":
            self.go_up()
        elif kind == "dir":
            self.navigate(browser.join(self.path, name))
        else:
            self.open_editor(browser.join(self.path, name))
        return "break"

    def _on_select(self, _event=None):
        item = self.tree.focus()
        if item in self._entries:
            kind, name = self._entries[item]
            if kind == "file":
                self.app.set_status("file: {}".format(browser.join(self.path, name)))

    # -- teardown ----------------------------------------------------------

    def _state(self, text, color):
        try:
            self.state_label.configure(text=text, foreground=color)
        except tk.TclError:
            pass

    def shutdown(self):
        for editor in list(self._editors.values()):
            editor.close(force=True)
        if self._pump_id is not None:
            try:
                self.after_cancel(self._pump_id)
            except tk.TclError:
                pass
            self._pump_id = None
        shell, self.shell = self.shell, None
        if shell is not None:
            shell.close()
        session, self.session = self.session, None
        if session is not None:
            try:
                session.close()
            except Exception as exc:            # noqa: BLE001
                log.debug("session close failed: %s", exc)

    # -- editors -----------------------------------------------------------

    def open_editor(self, path):
        """Open ``path`` in its own editor window (or raise the existing one)."""
        if self.session is None:
            self.app.set_status("not connected", error=True)
            return
        editor = self._editors.get(path)
        if editor is not None and editor.winfo_exists():
            editor.deiconify()
            editor.lift()
            editor.text.focus_set()
            return
        self._editors[path] = EditorWindow(self, path)

    def editor_closed(self, path):
        self._editors.pop(path, None)

    def close_editors(self):
        """Close every editor of this session. False if the user cancelled."""
        for editor in list(self._editors.values()):
            if not editor.close():
                return False
        return True


def decode_for_edit(data):
    """Bytes from the server -> (text, encoding, newline) for the Text widget.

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


class EditorWindow(tk.Toplevel):
    """A separate window editing one remote file over SFTP.

    Load and save run on worker threads; results come back through
    ``App.post`` so Tk is only touched on the main thread.
    """

    def __init__(self, owner, path):
        super().__init__(owner.app)
        self.owner = owner
        self.app = owner.app
        self.path = path
        self._encoding = "utf-8"
        self._newline = "\n"
        self._busy = False
        self._loaded = False

        self.title(self._title(False))
        self.geometry("900x620")
        self.configure(bg=BG)
        self.protocol("WM_DELETE_WINDOW", self.close)

        bar = ttk.Frame(self, style="Panel.TFrame")
        bar.pack(fill="x")
        ttk.Button(bar, text="Save", style="Accent.TButton",
                   command=self.save).pack(side="left", padx=(8, 4), pady=6)
        ttk.Button(bar, text="Reload", command=self.reload).pack(
            side="left", padx=4, pady=6)
        ttk.Button(bar, text="Close", command=self.close).pack(
            side="right", padx=8, pady=6)
        self.info_var = tk.StringVar(value="loading...")
        ttk.Label(bar, textvariable=self.info_var, style="Panel.TLabel").pack(
            side="left", padx=12)

        body = ttk.Frame(self, style="Panel.TFrame")
        body.pack(fill="both", expand=True)
        self._font = _mono_font(self, 10)
        self.text = tk.Text(
            body, bg=TERM_BG, fg=TERM_FG, insertbackground=TERM_FG,
            selectbackground="#264f78", selectforeground="#ffffff",
            font=self._font, relief="flat", borderwidth=0, highlightthickness=0,
            wrap="none", undo=True, maxundo=-1, autoseparators=True,
            padx=8, pady=6, tabs=(self._font.measure(" " * 4),),
        )
        yscroll = ttk.Scrollbar(body, orient="vertical", command=self.text.yview)
        xscroll = ttk.Scrollbar(body, orient="horizontal", command=self.text.xview)
        self.text.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        yscroll.pack(side="right", fill="y")
        xscroll.pack(side="bottom", fill="x")
        self.text.pack(side="left", fill="both", expand=True)

        self.text.bind("<<Modified>>", self._on_modified)
        for sequence in ("<Control-s>", "<Control-S>"):
            self.bind(sequence, lambda event: self.save() or "break")
        for sequence in ("<Control-w>", "<Control-W>"):
            self.bind(sequence, lambda event: self.close() and "break")
        self.text.configure(state="disabled")
        self.reload()

    # -- helpers -----------------------------------------------------------

    def _title(self, modified):
        return "{}{} - {} - MobaXstream editor".format(
            "*" if modified else "", self.path, self.owner.credentials.label)

    @property
    def modified(self):
        try:
            return bool(self.text.edit_modified())
        except tk.TclError:
            return False

    def _on_modified(self, _event=None):
        try:
            self.title(self._title(self.modified))
        except tk.TclError:
            pass

    def _set_info(self, text, error=False):
        try:
            self.info_var.set(text)
        except tk.TclError:
            return
        if error:
            self.app.set_status("{}: {}".format(self.path, text), error=True)

    # -- load --------------------------------------------------------------

    def reload(self):
        if self._busy:
            return
        if self._loaded and self.modified and not messagebox.askyesno(
                "Reload", "Discard your changes to {}?".format(self.path),
                parent=self):
            return
        session = self.owner.session
        if session is None:
            self._set_info("not connected", error=True)
            return
        self._busy = True
        self._set_info("loading...")
        threading.Thread(target=self._load_worker, args=(session,),
                         name="edit-load", daemon=True).start()

    def _load_worker(self, session):
        try:
            data = session.read_file(self.path)
            text, encoding, newline = decode_for_edit(data)
        except Exception as exc:                # noqa: BLE001
            message = "{}: {}".format(type(exc).__name__, exc)
            self.app.post(lambda: self._load_failed(message))
            return
        self.app.post(lambda: self._loaded_ok(text, encoding, newline, len(data)))

    def _loaded_ok(self, text, encoding, newline, size):
        self._busy = False
        if not self.winfo_exists():
            return
        self._encoding, self._newline = encoding, newline
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", text)
        self.text.edit_reset()
        self.text.edit_modified(False)
        self.text.mark_set("insert", "1.0")
        self.text.see("1.0")
        self.text.focus_set()
        self._loaded = True
        self._on_modified()
        self._set_info("{:,} bytes  |  {}  |  {}".format(
            size, encoding, "CRLF" if newline == "\r\n" else "LF"))

    def _load_failed(self, message):
        self._busy = False
        if not self.winfo_exists():
            return
        self._set_info("cannot open: " + message, error=True)
        if not self._loaded:
            messagebox.showerror("Open file",
                                 "Cannot open {}\n\n{}".format(self.path, message),
                                 parent=self)
            self.close(force=True)

    # -- save --------------------------------------------------------------

    def save(self):
        if self._busy or not self._loaded:
            return
        session = self.owner.session
        if session is None:
            self._set_info("not connected - cannot save", error=True)
            return
        content = self.text.get("1.0", "end-1c")
        try:
            data = encode_from_edit(content, self._encoding, self._newline)
        except UnicodeEncodeError as exc:
            self._set_info("cannot encode as {}: {}".format(self._encoding, exc),
                           error=True)
            return
        self._busy = True
        self._set_info("saving...")
        threading.Thread(target=self._save_worker, args=(session, data),
                         name="edit-save", daemon=True).start()

    def _save_worker(self, session, data):
        try:
            written = session.write_file(self.path, data)
        except Exception as exc:                # noqa: BLE001
            message = "{}: {}".format(type(exc).__name__, exc)
            self.app.post(lambda: self._save_done(None, message))
            return
        self.app.post(lambda: self._save_done(written, None))

    def _save_done(self, written, error):
        self._busy = False
        if not self.winfo_exists():
            return
        if error:
            self._set_info("save failed: " + error, error=True)
            messagebox.showerror("Save", "Could not save {}\n\n{}".format(
                self.path, error), parent=self)
            return
        self.text.edit_modified(False)
        self._on_modified()
        self._set_info("saved {:,} bytes at {}".format(
            written, time.strftime("%H:%M:%S")))
        self.app.set_status("saved " + self.path)
        self.owner.refresh()

    # -- close -------------------------------------------------------------

    def close(self, force=False):
        """Close the window. Returns False if the user chose to keep it."""
        if not force and self._loaded and self.modified:
            answer = messagebox.askyesnocancel(
                "Unsaved changes",
                "Save changes to {} before closing?".format(self.path),
                parent=self)
            if answer is None:
                return False
            if answer:
                # Save synchronously so closing cannot lose the edit.
                try:
                    data = encode_from_edit(self.text.get("1.0", "end-1c"),
                                            self._encoding, self._newline)
                    self.owner.session.write_file(self.path, data)
                except Exception as exc:        # noqa: BLE001
                    messagebox.showerror("Save", "Could not save {}\n\n{}".format(
                        self.path, exc), parent=self)
                    return False
        self.owner.editor_closed(self.path)
        try:
            self.destroy()
        except tk.TclError:
            pass
        return True


class MobaxstreamApp(tk.Tk):
    def __init__(self, ssh_settings, initial=None):
        super().__init__()
        self.title("MobaXstream")
        self.geometry("1240x780")
        self.minsize(900, 560)
        self.configure(bg=BG)
        self._closing = False
        self._tabs = []
        self._counter = 0
        self.ssh_settings = ssh_settings
        self._posts = queue.Queue()
        self._setup_style()
        self._build_form(ssh_settings, initial or {})
        self._build_tabs()
        self._build_status()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.bind("<Control-q>", lambda event: self.on_close())
        self.after(20, self._drain_posts)

    # -- chrome ------------------------------------------------------------

    def _setup_style(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", background=BG, foreground=FG, fieldbackground=PANEL,
                        bordercolor=EDGE, focuscolor=ACCENT)
        style.configure("TFrame", background=BG)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("TLabel", background=BG, foreground=FG)
        style.configure("Panel.TLabel", background=PANEL, foreground="#bbbbbb")
        style.configure("Status.TLabel", background="#2d2d2d", foreground="#cccccc")
        style.configure("TButton", background="#3a3a3a", foreground=FG,
                        borderwidth=0, focusthickness=0, padding=(8, 3))
        style.map("TButton", background=[("active", "#4a4a4a")])
        style.configure("Accent.TButton", background=ACCENT, foreground="#ffffff")
        style.map("Accent.TButton", background=[("active", "#1f8fff")])
        style.configure("TEntry", fieldbackground="#3c3c3c", foreground="#ffffff",
                        insertcolor="#ffffff", bordercolor=EDGE, lightcolor=EDGE,
                        darkcolor=EDGE)
        style.configure("TCombobox", fieldbackground="#3c3c3c", background="#3a3a3a",
                        foreground="#ffffff", arrowcolor=FG)
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                        foreground="#dddddd", rowheight=22, borderwidth=0)
        style.configure("Treeview.Heading", background="#2d2d2d",
                        foreground="#bbbbbb", relief="flat", padding=(4, 2))
        style.map("Treeview", background=[("selected", "#094771")],
                  foreground=[("selected", "#ffffff")])
        style.configure("TCheckbutton", background=PANEL, foreground="#cccccc")
        style.configure("Panel.TCheckbutton", background=PANEL, foreground="#cccccc")
        style.map("Panel.TCheckbutton", background=[("active", PANEL)])
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", background="#2d2d2d", foreground="#bbbbbb",
                        padding=(16, 6), borderwidth=0)
        style.map("TNotebook.Tab", background=[("selected", BG)],
                  foreground=[("selected", "#ffffff")])
        self.option_add("*TCombobox*Listbox.background", PANEL)
        self.option_add("*TCombobox*Listbox.foreground", "#ffffff")
        self.option_add("*TCombobox*Listbox.selectBackground", "#094771")

    def _build_form(self, settings, initial):
        bar = ttk.Frame(self, style="TFrame")
        bar.pack(fill="x", padx=12, pady=(10, 4))

        def label(text):
            ttk.Label(bar, text=text).pack(side="left", padx=(8, 3))

        label("Host")
        self.host_var = tk.StringVar(
            value=initial.get("host") or getattr(settings, "host", "127.0.0.1"))
        ttk.Entry(bar, textvariable=self.host_var, width=22).pack(side="left")

        label("User")
        self.user_var = tk.StringVar(
            value=initial.get("user") or getattr(settings, "user", ""))
        ttk.Entry(bar, textvariable=self.user_var, width=16).pack(side="left")

        label("Port")
        self.port_var = tk.StringVar(
            value=str(initial.get("port") or getattr(settings, "port", 22)))
        ttk.Entry(bar, textvariable=self.port_var, width=6).pack(side="left")

        label("Key")
        default_key = getattr(settings, "key_path", "") or "~/.ssh/id_ed25519"
        self.key_var = tk.StringVar(value=default_key)
        ttk.Entry(bar, textvariable=self.key_var, width=26).pack(side="left")
        ttk.Button(bar, text="Browse", command=self._browse_key).pack(
            side="left", padx=(4, 0))

        label("Passphrase")
        self.pass_var = tk.StringVar()
        ttk.Entry(bar, textvariable=self.pass_var, width=14,
                  show="\u2022").pack(side="left")

        # Checked: host must already be in known_hosts.
        # Unchecked: trust the host key on first use.
        self.strict_var = tk.BooleanVar(
            value=bool(getattr(settings, "strict_host_key", True)))
        ttk.Checkbutton(bar, text="Strict host key", variable=self.strict_var,
                        style="Panel.TCheckbutton").pack(side="left", padx=(10, 0))

        ttk.Button(bar, text="Connect", style="Accent.TButton",
                   command=self._connect_clicked).pack(side="left", padx=(10, 0))

        hint = ttk.Frame(self, style="TFrame")
        hint.pack(fill="x", padx=12)
        ttk.Label(hint, text="SFTP browser on the left, live shell on the right. "
                             "Home directory is listed as soon as the shell opens.",
                  foreground=DIM).pack(side="left")

    def _build_tabs(self):
        strip = ttk.Frame(self, style="TFrame")
        strip.pack(fill="x", padx=8, pady=(6, 0))
        ttk.Button(strip, text="Close all tabs",
                   command=self.close_all_tabs).pack(side="right")
        ttk.Button(strip, text="\u2715 Close tab",
                   command=self.close_current_tab).pack(side="right", padx=(0, 6))
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=8, pady=6)
        # Middle-click a tab header to close that tab.
        self.notebook.bind("<Button-2>", self._on_tab_middle_click)

    def close_current_tab(self):
        try:
            current = self.notebook.select()
        except tk.TclError:
            return
        for frame in self._tabs:
            if str(frame) == current:
                self.close_tab(frame)
                return

    def close_all_tabs(self):
        for frame in list(self._tabs):
            self.close_tab(frame)
            if frame in self._tabs:             # cancelled on unsaved edits
                return

    def _on_tab_middle_click(self, event):
        try:
            index = self.notebook.index("@{},{}".format(event.x, event.y))
        except tk.TclError:
            return
        tabs = self.notebook.tabs()
        if 0 <= index < len(tabs):
            for frame in self._tabs:
                if str(frame) == tabs[index]:
                    self.close_tab(frame)
                    return

    def _build_status(self):
        self.status_var = tk.StringVar(value="ready")
        self.status_label = ttk.Label(self, textvariable=self.status_var,
                                      style="Status.TLabel", anchor="w")
        self.status_label.pack(fill="x", side="bottom")

    # -- actions -----------------------------------------------------------

    def _browse_key(self):
        current = os.path.expanduser(self.key_var.get() or "~/.ssh")
        start = current if os.path.isdir(current) else os.path.dirname(current)
        chosen = filedialog.askopenfilename(
            parent=self, title="Select private key",
            initialdir=start or os.path.expanduser("~"),
            filetypes=[("All files", "*"), ("PEM keys", "id_*"), ("PPK", "*.ppk")],
        )
        if chosen:
            self.key_var.set(chosen)

    def _read_form(self):
        host = self.host_var.get().strip()
        user = self.user_var.get().strip()
        if not host:
            raise ValueError("Host is required.")
        if not user:
            raise ValueError("User is required.")
        try:
            port = int(self.port_var.get().strip() or "22")
        except ValueError:
            raise ValueError("Port must be a number.")
        if not 1 <= port <= 65535:
            raise ValueError("Port must be between 1 and 65535.")
        key_path = os.path.expanduser(self.key_var.get().strip()
                                      or "~/.ssh/id_ed25519")
        if not os.path.isfile(key_path):
            raise ValueError("Key file not found: {}".format(key_path))
        return Credentials(host=host, port=port, user=user, key_path=key_path,
                           passphrase=self.pass_var.get(),
                           label="{}@{}".format(user, host),
                           strict_host_key=bool(self.strict_var.get()))

    def settings_for(self, credentials):
        """Copy the loaded [ssh] settings with the form's values applied."""
        try:
            return dataclasses.replace(
                self.ssh_settings,
                host=credentials.host,
                port=credentials.port,
                user=credentials.user,
                key_path=credentials.key_path,
                passphrase=credentials.passphrase,
                strict_host_key=credentials.strict_host_key,
            )
        except TypeError:                       # pragma: no cover
            log.warning("SSHSettings is not a dataclass; using it unchanged")
            return self.ssh_settings

    def _connect_clicked(self):
        try:
            credentials = self._read_form()
        except ValueError as exc:
            messagebox.showerror("MobaXstream", str(exc), parent=self)
            return
        frame = self.new_tab(credentials)
        frame.connect()
        self.set_status("connecting to {}".format(credentials.label))

    def new_tab(self, credentials):
        self._counter += 1
        frame = SessionFrame(self.notebook, self, credentials)
        title = "{}. {} ({})".format(self._counter, credentials.host,
                                     credentials.user)
        self.notebook.add(frame, text=title)
        self.notebook.select(frame)
        self._tabs.append(frame)
        return frame

    def close_tab(self, frame):
        if not frame.close_editors():           # user cancelled a save prompt
            return
        frame.shutdown()
        try:
            self.notebook.forget(frame)
        except tk.TclError:
            pass
        frame.destroy()
        if frame in self._tabs:
            self._tabs.remove(frame)
        self.set_status("closed session {}".format(frame.credentials.label))

    def set_tab_state(self, frame, state):
        try:
            index = self.notebook.index(frame)
        except tk.TclError:
            return
        self.notebook.tab(index, text="{}. {} ({}) - {}".format(
            self._counter if False else index + 1,
            frame.credentials.host, frame.credentials.user, state))

    def set_status(self, text, error=False):
        if self._closing:
            return
        try:
            self.status_var.set(text)
            self.status_label.configure(foreground=ERROR if error else "#cccccc")
        except tk.TclError:
            pass

    def post(self, function):
        """Schedule ``function`` on the Tk thread. Safe to call from any thread.

        Tk must only be touched from the thread running mainloop(), so worker
        threads drop callables into a queue that ``_drain_posts`` empties.
        """
        if self._closing:
            return
        self._posts.put(function)

    def _drain_posts(self):
        while True:
            try:
                function = self._posts.get_nowait()
            except queue.Empty:
                break
            try:
                function()
            except Exception:                   # noqa: BLE001
                log.exception("UI callback failed")
        if not self._closing:
            try:
                self.after(20, self._drain_posts)
            except tk.TclError:
                pass

    def on_close(self):
        if self._closing:
            return
        for frame in list(self._tabs):          # ask about unsaved edits first
            if not frame.close_editors():
                return
        self._closing = True
        for frame in list(self._tabs):
            try:
                frame.shutdown()
            except Exception as exc:            # noqa: BLE001
                log.debug("shutdown error: %s", exc)
        self.destroy()


def run(relay_settings=None, ssh_settings=None, config_path=None, initial=None):
    """Open the window. ``relay_settings`` is accepted so cli.py can pass the
    relay Settings positionally; the window itself does not need it."""
    if ssh_settings is None:
        try:
            ssh_settings = load_ssh_config(config_path)
        except SSHConfigError as exc:
            print("mobaxstream: ssh configuration error: {}".format(exc),
                  file=sys.stderr)
            return 2
    try:
        app = MobaxstreamApp(ssh_settings, initial=initial)
    except tk.TclError as exc:
        print("mobaxstream: cannot open a window ({})".format(exc),
              file=sys.stderr)
        return 1
    app.mainloop()
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="mobaxstream-gui",
        description="MobaXterm-style SSH window: SFTP browser + terminal.",
    )
    parser.add_argument("--config", help="path to mobaxstream.ini")
    parser.add_argument("--host", help="prefill the host field")
    parser.add_argument("--user", help="prefill the user field")
    parser.add_argument("--port", type=int, help="prefill the port field")
    parser.add_argument("--ssh-key", help="prefill the key path")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    return run(
        config_path=args.config,
        initial={
            "host": args.host,
            "user": args.user,
            "port": args.port,
            "key_path": args.ssh_key,
        },
    )


if __name__ == "__main__":                      # pragma: no cover
    sys.exit(main())
