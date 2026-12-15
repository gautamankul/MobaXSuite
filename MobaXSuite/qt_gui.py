"""MobaXstream - modern Qt 6 (PySide6) window: SFTP browser + SSH terminal.

ASSUMPTIONS
-----------
* Same engine as the Tk window: ``SSHSession`` for transport/SFTP,
  ``InteractiveShell`` for the PTY, ``ansi.TerminalModel`` for parsing.
  Only the presentation layer is Qt.
* Every widget call happens on the GUI thread.  Network work runs on plain
  Python threads, which hand results back through ``MainWindow.post`` - a
  Qt signal, so delivery is a queued (thread-safe) connection.
* The terminal is a QPlainTextEdit fed by a real remote PTY.  Like the Tk
  version it is a line-oriented renderer, not a full VT100 grid; full-screen
  apps (vim, htop) are usable but will not draw perfectly.
* Settings that are remembered between runs (QSettings): host, user, port,
  key path, strict-host-key.  The passphrase is never stored.
"""

import argparse
import logging
import os
import shlex
import sys
import threading
import time

from PySide6.QtCore import QObject, QPoint, QRect, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction, QColor, QFont, QFontDatabase, QGuiApplication, QIcon, QKeySequence,
    QPainter, QPalette, QPixmap, QTextCharFormat, QTextCursor, QTextFormat,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QFileDialog, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
    QPlainTextEdit, QPushButton, QSizePolicy, QSpinBox, QSplitter, QStackedWidget,
    QStatusBar, QStyle, QTabWidget, QTextEdit, QToolBar, QToolButton, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from . import ansi, browser
from .ssh import SSHConfig, SSHConfigError, SSHSession, load_ssh_config
from .uicommon import Credentials, banner, decode_for_edit, encode_from_edit

log = logging.getLogger("MobaXsuite")

APP_NAME = "MobaXsuite"

# -- palette (VS Code "Dark+") -------------------------------------------------
BG = "#1e1e1e"          # editor / window background
SURFACE = "#252526"     # sidebar, tab strip, toolbars
ELEVATED = "#3c3c3c"    # inputs, buttons
BORDER = "#3c3c3c"      # separators
TEXT = "#cccccc"
MUTED = "#858585"
ACCENT = "#007acc"      # status bar, focus, active-tab line
ACCENT_HOVER = "#1177bb"
BUTTON = "#0e639c"      # primary button
SUCCESS = "#89d185"
WARNING = "#cca700"
DANGER = "#f48771"
TERM_BG = "#1e1e1e"
TERM_FG = "#cccccc"
SELECTION = "#264f78"
LIST_ACTIVE = "#094771"     # selected row in lists/trees
LIST_HOVER = "#2a2d2e"
LINE_HIGHLIGHT = "#282828"
GUTTER_BG = "#1e1e1e"
GUTTER_FG = "#858585"
GUTTER_FG_ACTIVE = "#c6c6c6"
FOLDER = "#dcb67a"
SYMLINK = "#4ec9b0"
STATUS_BG = "#007acc"
STATUS_FG = "#ffffff"
STATUS_ERROR = "#ffd0c8"

STYLESHEET = f"""
* {{ font-size: 10pt; }}
QMainWindow, QWidget#root {{ background: {BG}; color: {TEXT}; }}
QWidget {{ color: {TEXT}; }}
QToolTip {{ background: #252526; color: {TEXT}; border: 1px solid #454545;
            padding: 3px 6px; }}

QFrame#card {{ background: {SURFACE}; border: none; border-bottom: 1px solid #2b2b2b; }}
QFrame#panel {{ background: {SURFACE}; border: none; }}
QLabel#brand {{ font-size: 10pt; font-weight: 600; color: {TEXT}; }}
QLabel#brandDot {{ color: {ACCENT}; font-size: 12pt; }}
QLabel#fieldLabel {{ color: {MUTED}; font-size: 8pt; font-weight: 600; }}
QLabel#muted {{ color: {MUTED}; }}
QLabel#sectionTitle {{ color: {TEXT}; font-size: 8.5pt; font-weight: 400; }}
QLabel#emptyTitle {{ font-size: 18pt; font-weight: 300; color: #6e6e6e; }}
QLabel#emptyText {{ color: {MUTED}; font-size: 10pt; }}

QLineEdit, QSpinBox {{
    background: {ELEVATED}; border: 1px solid {ELEVATED}; border-radius: 2px;
    padding: 4px 6px; selection-background-color: {SELECTION}; color: {TEXT};
}}
QLineEdit:focus, QSpinBox:focus {{ border: 1px solid #007fd4; }}
QLineEdit:disabled {{ color: {MUTED}; }}
QSpinBox::up-button, QSpinBox::down-button {{ width: 0; border: none; }}

QPushButton {{
    background: #3a3d41; border: 1px solid transparent; border-radius: 2px;
    padding: 5px 14px; color: {TEXT};
}}
QPushButton:hover {{ background: #45494e; }}
QPushButton:pressed {{ background: #2f3236; }}
QPushButton:disabled {{ color: {MUTED}; }}
QPushButton#primary {{ background: {BUTTON}; border: 1px solid {BUTTON}; color: white;
                       padding: 5px 18px; }}
QPushButton#primary:hover {{ background: {ACCENT_HOVER}; border-color: {ACCENT_HOVER}; }}
QPushButton#ghost {{ background: transparent; border: 1px solid transparent; color: {MUTED}; }}
QPushButton#ghost:hover {{ background: #2a2d2e; color: {TEXT}; }}

QToolButton {{ background: transparent; border: 1px solid transparent; border-radius: 3px;
               padding: 3px; }}
QToolButton:hover {{ background: #2a2d2e; border-color: transparent; }}
QToolButton:pressed {{ background: #37373d; }}

QCheckBox {{ spacing: 6px; color: {TEXT}; }}
QCheckBox::indicator {{ width: 14px; height: 14px; border: 1px solid #6b6b6b;
                        background: {ELEVATED}; border-radius: 2px; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}

QToolButton#tabClose {{ color: {MUTED}; border-radius: 3px; padding: 0 3px;
                        font-size: 9pt; }}
QToolButton#tabClose:hover {{ background: #4b4b4d; color: white; }}

QTabWidget::pane {{ border: none; background: {BG}; }}
QTabBar {{ background: {SURFACE}; }}
QTabBar::tab {{
    background: #2d2d2d; color: #969696; padding: 7px 14px; margin: 0;
    border: none; border-right: 1px solid {SURFACE};
    border-top: 1px solid transparent;
}}
QTabBar::tab:hover {{ color: {TEXT}; }}
QTabBar::tab:selected {{ color: #ffffff; background: {BG}; border-top: 1px solid {ACCENT}; }}
QTabBar::close-button {{ subcontrol-position: right; margin-left: 6px; }}

QTreeWidget {{
    background: {SURFACE}; border: none; outline: 0;
    alternate-background-color: {SURFACE};
}}
QTreeWidget::item {{ padding: 2px 2px; border: none; }}
QTreeWidget::item:hover {{ background: {LIST_HOVER}; }}
QTreeWidget::item:selected {{ background: {LIST_ACTIVE}; color: white; }}
QHeaderView::section {{
    background: {SURFACE}; color: {MUTED}; border: none;
    border-bottom: 1px solid #2b2b2b; padding: 4px 6px; font-weight: 400;
}}

QSplitter::handle {{ background: #2b2b2b; }}
QSplitter::handle:horizontal {{ width: 1px; }}

QScrollBar:vertical {{ background: transparent; width: 12px; margin: 0; }}
QScrollBar::handle:vertical {{ background: #424242; min-height: 30px; margin: 0 1px; }}
QScrollBar::handle:vertical:hover {{ background: #4f4f4f; }}
QScrollBar::handle:vertical:pressed {{ background: #5a5a5a; }}
QScrollBar:horizontal {{ background: transparent; height: 12px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: #424242; min-width: 30px; margin: 1px 0; }}
QScrollBar::handle:horizontal:hover {{ background: #4f4f4f; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}

QMenu {{ background: #252526; border: 1px solid #454545; padding: 4px 0; }}
QMenu::item {{ padding: 5px 24px 5px 20px; }}
QMenu::item:selected {{ background: {LIST_ACTIVE}; color: white; }}
QMenu::separator {{ height: 1px; background: #454545; margin: 4px 0; }}

QStatusBar {{ background: {STATUS_BG}; color: {STATUS_FG}; border: none; }}
QMenuBar {{ background: #3c3c3c; color: {TEXT}; border: none; }}
QMenuBar::item {{ padding: 4px 9px; background: transparent; }}
QMenuBar::item:selected {{ background: #505050; }}
QStatusBar::item {{ border: none; }}
QStatusBar QLabel {{ color: {STATUS_FG}; padding: 0 8px; }}
QToolBar {{ background: {SURFACE}; border: none; border-bottom: 1px solid #2b2b2b;
            spacing: 4px; padding: 3px 6px; }}
QPlainTextEdit {{ selection-background-color: {SELECTION}; selection-color: white; }}
QMessageBox {{ background: {SURFACE}; }}
QDialog {{ background: {SURFACE}; }}
"""


# -- small helpers -------------------------------------------------------------

def mono_font(size=10):
    families = set(QFontDatabase.families())
    for family in ("Cascadia Mono", "JetBrains Mono", "Consolas", "Menlo",
                   "DejaVu Sans Mono", "Liberation Mono", "Courier New"):
        if family in families:
            font = QFont(family, size)
            break
    else:
        font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        font.setPointSize(size)
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setFixedPitch(True)
    return font


def dot_icon(color, size=10):
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color))
    painter.drawEllipse(0, 0, size, size)
    painter.end()
    return QIcon(pixmap)


def app_icon():
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(ACCENT))
    painter.drawRoundedRect(2, 2, 60, 60, 14, 14)
    painter.setPen(QColor("white"))
    font = QFont("Consolas", 22)
    font.setBold(True)
    painter.setFont(font)
    painter.drawText(QRect(0, 0, 64, 62), Qt.AlignmentFlag.AlignCenter, ">_")
    painter.end()
    return QIcon(pixmap)


def std_icon(widget, name):
    return widget.style().standardIcon(getattr(QStyle.StandardPixmap, name))


STATE_COLORS = {
    "connecting": WARNING,
    "connected": SUCCESS,
    "error": DANGER,
    "disconnected": MUTED,
}


# -- key translation -------------------------------------------------------------

K = Qt.Key
KEY_SEQUENCES = {
    K.Key_Return: "\r", K.Key_Enter: "\r", K.Key_Backspace: "\x7f",
    K.Key_Tab: "\t", K.Key_Backtab: "\x1b[Z", K.Key_Escape: "\x1b",
    K.Key_Up: "\x1b[A", K.Key_Down: "\x1b[B", K.Key_Right: "\x1b[C",
    K.Key_Left: "\x1b[D", K.Key_Home: "\x1b[H", K.Key_End: "\x1b[F",
    K.Key_Insert: "\x1b[2~", K.Key_Delete: "\x1b[3~", K.Key_PageUp: "\x1b[5~",
    K.Key_PageDown: "\x1b[6~",
    K.Key_F1: "\x1bOP", K.Key_F2: "\x1bOQ", K.Key_F3: "\x1bOR", K.Key_F4: "\x1bOS",
    K.Key_F5: "\x1b[15~", K.Key_F6: "\x1b[17~", K.Key_F7: "\x1b[18~",
    K.Key_F8: "\x1b[19~", K.Key_F9: "\x1b[20~", K.Key_F10: "\x1b[21~",
    K.Key_F11: "\x1b[23~", K.Key_F12: "\x1b[24~",
}
CTRL_SYMBOLS = {
    K.Key_Space: "\x00", K.Key_At: "\x00", K.Key_BracketLeft: "\x1b",
    K.Key_Backslash: "\x1c", K.Key_BracketRight: "\x1d",
    K.Key_AsciiCircum: "\x1e", K.Key_Underscore: "\x1f", K.Key_Minus: "\x1f",
}


def key_to_sequence(key, text, ctrl=False, alt=False):
    """Translate a Qt key press into the bytes a terminal expects (or None)."""
    if key in KEY_SEQUENCES:
        sequence = KEY_SEQUENCES[key]
        return "\x1b" + sequence if alt and len(sequence) == 1 else sequence
    if ctrl:
        if int(K.Key_A) <= key <= int(K.Key_Z):
            return chr(key - int(K.Key_A) + 1)
        if key in CTRL_SYMBOLS:
            return CTRL_SYMBOLS[key]
    if text and (text >= " " or text in "\r\t\x1b") and text != "\x7f":
        return "\x1b" + text if alt else text
    return None


# -- thread bridge ------------------------------------------------------------

class _Bridge(QObject):
    """Runs callables on the GUI thread; emit() is safe from any thread."""

    call = Signal(object)

    def __init__(self):
        super().__init__()
        self.call.connect(self._run, Qt.ConnectionType.QueuedConnection)

    @staticmethod
    def _run(function):
        try:
            function()
        except Exception:                       # noqa: BLE001
            log.exception("UI callback failed")


# -- terminal ----------------------------------------------------------------

class TerminalWidget(QPlainTextEdit):
    """Remote bytes in (``feed``), keystrokes out (``on_input``)."""

    def __init__(self, on_input, on_resize=None, on_cwd=None, parent=None):
        super().__init__(parent)
        self._on_input = on_input
        self._on_resize = on_resize
        self._on_cwd = on_cwd
        self._model = ansi.TerminalModel()
        self._formats = {}
        self._pending_cr = False
        self._size = (80, 24)
        self._font_size = 10

        self.setReadOnly(True)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.setUndoRedoEnabled(False)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setWordWrapMode(self.wordWrapMode().WrapAnywhere)
        self.setMaximumBlockCount(10000)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFont(mono_font(10))
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet(
            "QPlainTextEdit {{ background: {}; color: {}; padding: 6px 4px 6px 10px;"
            " border: none; }}".format(TERM_BG, TERM_FG))
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._menu)

        self._resize_timer = QTimer(self, singleShot=True, interval=150)
        self._resize_timer.timeout.connect(self._fire_resize)
        self._blink_on = True
        self._blink = QTimer(self, interval=530)
        self._blink.timeout.connect(self._toggle_blink)
        self._blink.start()

    # -- public --------------------------------------------------------------

    @property
    def size(self):
        return self._size

    def feed(self, data):
        ops = self._model.feed(data)
        if not ops:
            return
        bar = self.verticalScrollBar()
        follow = bar.value() >= bar.maximum() - 2
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.beginEditBlock()
        for op in ops:
            self._apply(cursor, op)
        cursor.endEditBlock()
        if follow:
            bar.setValue(bar.maximum())
        self.viewport().update()

    def clear_screen(self):
        self.clear()
        self._pending_cr = False
        self._model.reset()

    # -- rendering -----------------------------------------------------------

    def _format(self, style):
        key = style.key()
        fmt = self._formats.get(key)
        if fmt is not None:
            return fmt
        fmt = QTextCharFormat()
        fg, bg = style.fg or TERM_FG, style.bg
        if style.reverse:
            fg, bg = bg or TERM_BG, fg
        fmt.setForeground(QColor(fg))
        if bg:
            fmt.setBackground(QColor(bg))
        if style.bold:
            fmt.setFontWeight(QFont.Weight.Bold)
        if style.italic:
            fmt.setFontItalic(True)
        if style.underline:
            fmt.setFontUnderline(True)
        if getattr(style, "dim", False):
            color = QColor(fg)
            color.setAlphaF(0.6)
            fmt.setForeground(color)
        self._formats[key] = fmt
        return fmt

    def _clear_line(self, cursor):
        cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock,
                            QTextCursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()

    def _apply(self, cursor, op):
        kind = op.kind
        if kind == "write":
            if self._pending_cr:
                # text after a bare CR overwrites the line (prompt redraws,
                # progress bars) - approximated as replace-the-line
                self._clear_line(cursor)
                self._pending_cr = False
            cursor.insertText(op.text, self._format(op.style))
        elif kind == "lf":
            self._pending_cr = False
            cursor.insertBlock()
        elif kind == "cr":
            self._pending_cr = True
        elif kind == "bs":
            if cursor.positionInBlock() > 0:
                cursor.deletePreviousChar()
        elif kind == "erase_to_eol":
            if self._pending_cr:
                self._clear_line(cursor)
                self._pending_cr = False
        elif kind == "clear":
            self.document().clear()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            self._pending_cr = False
        elif kind == "bell":
            QApplication.beep()
        elif kind == "cwd" and self._on_cwd:
            self._on_cwd(op.text)

    def paintEvent(self, event):
        super().paintEvent(event)
        # read-only editors hide the caret, so draw a block cursor at the end
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        rect = self.cursorRect(cursor)
        rect.setWidth(max(2, self.fontMetrics().horizontalAdvance("M")))
        painter = QPainter(self.viewport())
        color = QColor(ACCENT)
        if self.hasFocus() and self._blink_on:
            color.setAlpha(200)
            painter.fillRect(rect, color)
        else:
            painter.setPen(color)
            painter.drawRect(rect.adjusted(0, 0, -1, -1))
        painter.end()

    def _toggle_blink(self):
        self._blink_on = not self._blink_on
        if self.hasFocus():
            self.viewport().update()

    # -- input ---------------------------------------------------------------

    def keyPressEvent(self, event):
        mods = event.modifiers()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)
        key = event.key()
        if ctrl and shift and key == K.Key_C:
            self.copy()
            return
        if (ctrl and shift and key == K.Key_V) or (shift and key == K.Key_Insert):
            self.paste()
            return
        if ctrl and key == K.Key_Insert:
            self.copy()
            return
        if shift and key in (K.Key_PageUp, K.Key_PageDown):
            bar = self.verticalScrollBar()
            step = bar.pageStep() * (-1 if key == K.Key_PageUp else 1)
            bar.setValue(bar.value() + step)
            return
        sequence = key_to_sequence(key, event.text(), ctrl=ctrl, alt=alt)
        if sequence:
            self._blink_on = True
            bar = self.verticalScrollBar()
            bar.setValue(bar.maximum())
            self._on_input(sequence)

    def focusNextPrevChild(self, _next):
        return False                            # keep Tab inside the terminal

    def paste(self):
        payload = QGuiApplication.clipboard().text()
        if not payload:
            return
        payload = payload.replace("\r\n", "\r").replace("\n", "\r")
        if self._model.bracketed_paste:
            payload = "\x1b[200~" + payload + "\x1b[201~"
        self._on_input(payload)

    def insertFromMimeData(self, source):       # drag & drop / middle click
        if source.hasText():
            self._on_input(source.text())

    def _menu(self, pos):
        menu = QMenu(self)
        copy = menu.addAction("Copy\tCtrl+Shift+C", self.copy)
        copy.setEnabled(self.textCursor().hasSelection())
        menu.addAction("Paste\tCtrl+Shift+V", self.paste)
        menu.addSeparator()
        menu.addAction("Select all", self.selectAll)
        menu.addAction("Clear scrollback", self.clear_screen)
        menu.exec(self.mapToGlobal(pos))

    # -- geometry ------------------------------------------------------------

    def set_font_size(self, points):
        """Zoom: clamp to 6..40 pt and re-fit the PTY to the new cell size."""
        self._font_size = max(6, min(40, int(points)))
        self.setFont(mono_font(self._font_size))
        self._recalc()
        return self._font_size

    def zoom(self, delta):
        return self.set_font_size(self._font_size + delta)

    def wheelEvent(self, event):                # Ctrl+wheel zooms like VS Code
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom(1 if event.angleDelta().y() > 0 else -1)
            event.accept()
            return
        super().wheelEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._recalc()

    def _recalc(self):
        metrics = self.fontMetrics()
        char_w = max(1, metrics.horizontalAdvance("M"))
        line_h = max(1, metrics.lineSpacing())
        viewport = self.viewport().size()
        size = (max(20, (viewport.width() - 16) // char_w),
                max(5, (viewport.height() - 12) // line_h))
        if size != self._size:
            self._size = size
            self._resize_timer.start()

    def _fire_resize(self):
        if self._on_resize:
            self._on_resize(*self._size)


# -- code editor with line numbers ------------------------------------------

class _Gutter(QWidget):
    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor

    def sizeHint(self):
        return QSize(self.editor.gutter_width(), 0)

    def paintEvent(self, event):
        self.editor.paint_gutter(event)


class CodeEditor(QPlainTextEdit):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFont(mono_font(10))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * 4)
        self.setStyleSheet(
            "QPlainTextEdit {{ background: {}; color: {}; border: none;"
            " padding-left: 4px; }}".format(TERM_BG, TERM_FG))
        self._gutter = _Gutter(self)
        self.blockCountChanged.connect(self._update_margin)
        self.updateRequest.connect(self._update_gutter)
        self.cursorPositionChanged.connect(self._highlight_line)
        self._update_margin()
        self._highlight_line()

    def gutter_width(self):
        digits = max(3, len(str(max(1, self.blockCount()))))
        return 18 + self.fontMetrics().horizontalAdvance("9") * digits

    def _update_margin(self, _count=0):
        self.setViewportMargins(self.gutter_width(), 0, 0, 0)

    def _update_gutter(self, rect, dy):
        if dy:
            self._gutter.scroll(0, dy)
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_margin()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        area = self.contentsRect()
        self._gutter.setGeometry(QRect(area.left(), area.top(),
                                       self.gutter_width(), area.height()))

    def paint_gutter(self, event):
        painter = QPainter(self._gutter)
        painter.fillRect(event.rect(), QColor(GUTTER_BG))
        block = self.firstVisibleBlock()
        number = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(
            self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        current = self.textCursor().blockNumber()
        height = self.fontMetrics().height()
        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                painter.setPen(QColor(GUTTER_FG_ACTIVE if number == current else GUTTER_FG))
                painter.drawText(0, top, self._gutter.width() - 10, height,
                                 Qt.AlignmentFlag.AlignRight, str(number + 1))
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            number += 1
        painter.end()

    def _highlight_line(self):
        selection = QTextEdit.ExtraSelection()
        selection.format.setBackground(QColor(LINE_HIGHLIGHT))
        selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
        selection.cursor = self.textCursor()
        selection.cursor.clearSelection()
        self.setExtraSelections([selection])
        self._gutter.update()


class EditorWindow(QMainWindow):
    """Separate window editing one remote file over SFTP."""

    def __init__(self, owner, path):
        super().__init__(None)
        self.owner = owner
        self.app = owner.window
        self.path = path
        self._encoding = "utf-8"
        self._newline = "\n"
        self._busy = False
        self._loaded = False
        self._force = False

        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowIcon(app_icon())
        self.resize(980, 680)
        self.setStyleSheet(STYLESHEET)
        self.setWindowTitle("{}[*] \u2014 {} \u2014 {}".format(
            path.rstrip("/").rsplit("/", 1)[-1] or path, path,
            owner.credentials.label))

        bar = QToolBar("File", self)
        bar.setMovable(False)
        bar.setIconSize(QSize(16, 16))
        bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.addToolBar(bar)
        self.save_action = QAction(std_icon(self, "SP_DialogSaveButton"), "Save", self)
        self.save_action.setShortcut(QKeySequence.StandardKey.Save)
        self.save_action.triggered.connect(self.save)
        reload_action = QAction(std_icon(self, "SP_BrowserReload"), "Reload", self)
        reload_action.setShortcut(QKeySequence("F5"))
        reload_action.triggered.connect(self.reload)
        close_action = QAction(std_icon(self, "SP_DialogCloseButton"), "Close", self)
        close_action.setShortcut(QKeySequence("Ctrl+W"))
        close_action.triggered.connect(self.close)
        bar.addAction(self.save_action)
        bar.addAction(reload_action)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        bar.addWidget(spacer)
        bar.addAction(close_action)

        self.editor = CodeEditor(self)
        self.editor.setReadOnly(True)
        self.editor.document().modificationChanged.connect(self.setWindowModified)
        self.editor.cursorPositionChanged.connect(self._update_position)
        self.setCentralWidget(self.editor)

        status = QStatusBar(self)
        self.setStatusBar(status)
        self.info_label = QLabel("loading\u2026")
        self.pos_label = QLabel("Ln 1, Col 1")
        status.addWidget(self.info_label, 1)
        status.addPermanentWidget(self.pos_label)
        self.reload(confirm=False)

    # -- helpers -------------------------------------------------------------

    @property
    def modified(self):
        return self.editor.document().isModified()

    def _update_position(self):
        cursor = self.editor.textCursor()
        self.pos_label.setText("Ln {}, Col {}".format(
            cursor.blockNumber() + 1, cursor.positionInBlock() + 1))

    def _info(self, text, error=False):
        self.info_label.setText(text)
        self.info_label.setStyleSheet("color: {};".format(DANGER if error else MUTED))
        if error:
            self.app.set_status("{}: {}".format(self.path, text), error=True)

    # -- load ----------------------------------------------------------------

    def reload(self, confirm=True):
        if self._busy:
            return
        if confirm and self._loaded and self.modified:
            answer = QMessageBox.question(
                self, "Reload", "Discard your changes to {}?".format(self.path))
            if answer != QMessageBox.StandardButton.Yes:
                return
        session = self.owner.session
        if session is None:
            self._info("not connected", error=True)
            return
        self._busy = True
        self._info("loading\u2026")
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
        self._encoding, self._newline = encoding, newline
        self.editor.setReadOnly(False)
        self.editor.setPlainText(text)
        self.editor.document().setModified(False)
        self.editor.moveCursor(QTextCursor.MoveOperation.Start)
        self.editor.setFocus()
        self._loaded = True
        self._info("{:,} bytes  \u00b7  {}  \u00b7  {}".format(
            size, encoding.upper(), "CRLF" if newline == "\r\n" else "LF"))

    def _load_failed(self, message):
        self._busy = False
        self._info("cannot open: " + message, error=True)
        if not self._loaded:
            QMessageBox.critical(self, "Open file",
                                 "Cannot open {}\n\n{}".format(self.path, message))
            self.close_editor(force=True)

    # -- save ----------------------------------------------------------------

    def _encoded(self):
        return encode_from_edit(self.editor.toPlainText(), self._encoding,
                                self._newline)

    def save(self):
        if self._busy or not self._loaded:
            return
        session = self.owner.session
        if session is None:
            self._info("not connected \u2013 cannot save", error=True)
            return
        try:
            data = self._encoded()
        except UnicodeEncodeError as exc:
            self._info("cannot encode as {}: {}".format(self._encoding, exc),
                       error=True)
            return
        self._busy = True
        self._info("saving\u2026")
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
        if error:
            self._info("save failed: " + error, error=True)
            QMessageBox.critical(self, "Save",
                                 "Could not save {}\n\n{}".format(self.path, error))
            return
        self.editor.document().setModified(False)
        self._info("saved {:,} bytes at {}".format(written, time.strftime("%H:%M:%S")))
        self.app.set_status("saved " + self.path)
        self.owner.refresh()

    # -- close ---------------------------------------------------------------

    def close_editor(self, force=False):
        """Close the window. Returns False if the user chose to keep it."""
        self._force = force
        return self.close()

    def closeEvent(self, event):
        if not self._force and self._loaded and self.modified:
            buttons = (QMessageBox.StandardButton.Save
                       | QMessageBox.StandardButton.Discard
                       | QMessageBox.StandardButton.Cancel)
            answer = QMessageBox.question(
                self, "Unsaved changes",
                "Save changes to {} before closing?".format(self.path), buttons,
                QMessageBox.StandardButton.Save)
            if answer == QMessageBox.StandardButton.Cancel:
                event.ignore()
                return
            if answer == QMessageBox.StandardButton.Save:
                try:                            # synchronous: never lose the edit
                    self.owner.session.write_file(self.path, self._encoded())
                except Exception as exc:        # noqa: BLE001
                    QMessageBox.critical(self, "Save",
                                         "Could not save {}\n\n{}".format(self.path, exc))
                    event.ignore()
                    return
        self._force = False
        self.owner.editor_closed(self.path)
        event.accept()


# -- SFTP tree ---------------------------------------------------------------

ROLE_KIND = Qt.ItemDataRole.UserRole
ROLE_SORT = Qt.ItemDataRole.UserRole + 1


class _EntryItem(QTreeWidgetItem):
    """Sorts folders first, then by the raw value of the clicked column."""

    def __lt__(self, other):
        tree = self.treeWidget()
        column = tree.sortColumn() if tree else 0
        order = tree.header().sortIndicatorOrder() if tree else Qt.SortOrder.AscendingOrder
        mine, theirs = self.data(0, ROLE_SORT), other.data(0, ROLE_SORT)
        if mine[0] != theirs[0]:                # keep ".." and folders on top
            first = mine[0] < theirs[0]
            return first if order == Qt.SortOrder.AscendingOrder else not first
        values = self.data(column, ROLE_SORT + 1), other.data(column, ROLE_SORT + 1)
        if values[0] is None or values[1] is None:
            return self.text(column).lower() < other.text(column).lower()
        return values[0] < values[1]


class SessionTab(QWidget):
    """One tab: an SSH session, its shell, and its SFTP browser."""

    state_changed = Signal(object, str)

    def __init__(self, window, credentials):
        super().__init__()
        self.window = window
        self.credentials = credentials
        self.session = None
        self.shell = None
        self.home = None
        self.path = None
        self.state = "connecting"
        self._history = []
        self._editors = {}
        self._pump = QTimer(self, interval=25)
        self._pump.timeout.connect(self._pump_shell)
        self._build()

    # -- construction --------------------------------------------------------

    def _build(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.setChildrenCollapsible(False)
        layout.addWidget(splitter)

        side = QFrame(objectName="panel")
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(10, 10, 10, 10)
        side_layout.setSpacing(8)

        head = QHBoxLayout()
        title = QLabel("SFTP BROWSER", objectName="sectionTitle")
        self.state_label = QLabel("connecting\u2026", objectName="muted")
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(self.state_label)
        side_layout.addLayout(head)

        nav = QHBoxLayout()
        nav.setSpacing(4)
        for glyph, tip, slot in (("\u2191", "Parent folder", self.go_up),
                                 ("\u2302", "Home folder", self.go_home),
                                 ("\u27f3", "Reload", self.refresh)):
            button = QToolButton(self)
            button.setText(glyph)
            button.setFixedSize(30, 30)
            button.setStyleSheet("font-size: 13pt; color: {};".format(TEXT))
            button.setToolTip(tip)
            button.setAutoRaise(True)
            button.clicked.connect(slot)
            nav.addWidget(button)
        self.path_edit = QLineEdit(placeholderText="/remote/path")
        self.path_edit.returnPressed.connect(self._on_path_entered)
        nav.addWidget(self.path_edit, 1)
        side_layout.addLayout(nav)

        self.filter_edit = QLineEdit(placeholderText="Filter files\u2026")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.textChanged.connect(self._apply_filter)
        side_layout.addWidget(self.filter_edit)

        self.tree = QTreeWidget(self)
        self.tree.setHeaderLabels(["Name", "Size", "Modified", "Perms"])
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setIconSize(QSize(16, 16))
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.itemActivated.connect(self._on_activated)
        self.tree.itemSelectionChanged.connect(self._on_select)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._tree_menu)
        side_layout.addWidget(self.tree, 1)

        foot = QHBoxLayout()
        self.follow_box = QCheckBox("Follow terminal folder")
        self.follow_box.setChecked(True)
        self.follow_box.setToolTip("Needs OSC 7 from the remote shell (see docs)")
        foot.addWidget(self.follow_box)
        foot.addStretch(1)
        disconnect = QPushButton("Disconnect", objectName="ghost")
        disconnect.clicked.connect(lambda: self.window.close_tab(self))
        foot.addWidget(disconnect)
        side_layout.addLayout(foot)

        self._dir_icon = std_icon(self, "SP_DirIcon")
        self._file_icon = std_icon(self, "SP_FileIcon")
        self._link_icon = std_icon(self, "SP_FileLinkIcon")

        self.term = TerminalWidget(self._send_keys, self._resize_pty,
                                   self._on_remote_cwd, self)
        self.side = side
        splitter.addWidget(side)
        splitter.addWidget(self.term)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([380, 900])
        self.term.feed(
            b"\x1b[90mOpening key-based SSH session to "
            + self.credentials.host.encode() + b"\xe2\x80\xa6\x1b[0m\r\n")

    # -- state ---------------------------------------------------------------

    def _set_state(self, state, detail=None):
        self.state = state
        self.state_label.setText(detail or state)
        self.state_label.setStyleSheet("color: {};".format(
            STATE_COLORS.get(state, MUTED)))
        self.state_changed.emit(self, state)

    # -- connecting ----------------------------------------------------------

    def connect_session(self):
        self._set_state("connecting", "connecting\u2026")
        cols, rows = self.term.size
        threading.Thread(target=self._connect_worker, args=(cols, rows),
                         name="connect", daemon=True).start()

    def _connect_worker(self, cols, rows):
        try:
            settings = self.window.settings_for(self.credentials)
            session = SSHSession(settings)
            session.connect()
            shell = session.open_shell(width=cols, height=rows)
            home = session.home_path()
            listing = session.list_dir(home)
        except Exception as exc:                # noqa: BLE001
            message = "{}: {}".format(type(exc).__name__, exc)
            self.window.post(lambda: self._failed(message))
            return
        self.window.post(lambda: self._connected(session, shell, home, listing))

    def _connected(self, session, shell, home, listing):
        self.session, self.shell, self.home = session, shell, home
        self._set_state("connected")
        creds = self.credentials
        self.term.feed(banner(creds.host, creds.port, creds.user, creds.key_path,
                              home).encode("utf-8"))
        self._render(listing)
        self.term.setFocus()
        self.shell.resize(*self.term.size)
        self._pump.start()
        self.window.set_status("connected to " + creds.label)

    def _failed(self, message):
        log.error("connection failed: %s", message)
        self._set_state("error")
        self.term.feed(("\r\n\x1b[1;31mconnection failed\x1b[0m\r\n"
                        "\x1b[31m{}\x1b[0m\r\n").format(message).encode("utf-8", "replace"))
        self.window.set_status("connection failed: " + message, error=True)

    # -- shell I/O -----------------------------------------------------------

    def _pump_shell(self):
        shell = self.shell
        if shell is None:
            self._pump.stop()
            return
        data, eof = shell.read()
        if data:
            self.term.feed(data)
        if eof:
            self._pump.stop()
            self.shell = None
            self._set_state("disconnected")
            self.term.feed(b"\r\n\x1b[90m[connection closed]\x1b[0m\r\n")
            self.window.set_status("session closed: " + self.credentials.host)

    def _send_keys(self, sequence):
        if self.shell is None:
            return
        if not self.shell.write(sequence):
            self.term.feed(b"\r\n\x1b[31m[send failed]\x1b[0m\r\n")

    def _resize_pty(self, cols, rows):
        if self.shell is not None:
            self.shell.resize(cols, rows)

    def _on_remote_cwd(self, path):
        if path and self.follow_box.isChecked() and path != self.path:
            self.navigate(path)

    # -- browser -------------------------------------------------------------

    def refresh(self):
        if self.path:
            self.navigate(self.path)

    def go_home(self):
        if self.home:
            self.navigate(self.home)

    def go_up(self):
        if self.path:
            self.navigate(browser.parent(self.path))

    def _on_path_entered(self):
        text = self.path_edit.text().strip()
        if text:
            self.navigate(browser.expand_user(text, self.home or "/"))

    def navigate(self, path):
        if self.session is None:
            return
        target = browser.normalize(path)
        self.path = target
        self.path_edit.setText(target)
        self.state_label.setText("loading\u2026")
        threading.Thread(target=self._list_worker, args=(target,),
                         name="list", daemon=True).start()

    def _list_worker(self, path):
        session = self.session
        if session is None:
            return
        try:
            listing = session.list_dir(path)
        except Exception as exc:                # noqa: BLE001
            message = "{}: {}".format(type(exc).__name__, exc)
            self.window.post(lambda: self._list_failed(path, message))
            return
        self.window.post(lambda: self._render(listing))

    def _list_failed(self, path, message):
        self.state_label.setText("error")
        self.window.set_status("cannot list {} \u2013 {}".format(path, message),
                               error=True)

    def _render(self, listing):
        self.path = listing.path
        self.path_edit.setText(listing.path)
        self.tree.setSortingEnabled(False)
        self.tree.clear()
        if not browser.is_root(listing.path):
            item = _EntryItem([".."])
            item.setIcon(0, self._dir_icon)
            item.setData(0, ROLE_KIND, ("up", ".."))
            item.setData(0, ROLE_SORT, (0, ""))
            self.tree.addTopLevelItem(item)
        for entry in listing.entries:
            kind = "dir" if entry.is_dir else "file"
            item = _EntryItem([entry.name, entry.size_text(), entry.modified_text(),
                               entry.mode_string()])
            if entry.is_dir:
                item.setIcon(0, self._dir_icon)
                item.setForeground(0, QColor(FOLDER))
            elif entry.is_link:
                item.setIcon(0, self._link_icon)
                item.setForeground(0, QColor(SYMLINK))
            else:
                item.setIcon(0, self._file_icon)
            for column in (1, 2, 3):
                item.setForeground(column, QColor(MUTED))
            item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight
                                  | Qt.AlignmentFlag.AlignVCenter)
            item.setData(0, ROLE_KIND, (kind, entry.name))
            item.setData(0, ROLE_SORT, (1 if entry.is_dir else 2, ""))
            item.setData(0, ROLE_SORT + 1, entry.name.lower())
            item.setData(1, ROLE_SORT + 1, -1 if entry.is_dir else int(entry.size))
            item.setData(2, ROLE_SORT + 1, float(entry.mtime))
            item.setData(3, ROLE_SORT + 1, entry.mode_string())
            self.tree.addTopLevelItem(item)
        self.tree.setSortingEnabled(True)
        self._apply_filter(self.filter_edit.text())
        count = len(listing.entries)
        self.state_label.setText("{} item{}".format(count, "" if count == 1 else "s"))
        self.state_label.setStyleSheet("color: {};".format(MUTED))
        self.window.set_status("{}  \u00b7  {} entries via {}".format(
            listing.path, count, listing.source))

    def _apply_filter(self, text):
        needle = (text or "").strip().lower()
        for index in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(index)
            kind, name = item.data(0, ROLE_KIND)
            item.setHidden(bool(needle) and kind != "up" and needle not in name.lower())

    def _entry_path(self, item):
        _kind, name = item.data(0, ROLE_KIND)
        return browser.join(self.path or "/", name)

    def _on_activated(self, item, _column=0):
        kind, _name = item.data(0, ROLE_KIND)
        if kind == "up":
            self.go_up()
        elif kind == "dir":
            self.navigate(self._entry_path(item))
        else:
            self.open_editor(self._entry_path(item))

    def _on_select(self):
        items = self.tree.selectedItems()
        if items and items[0].data(0, ROLE_KIND)[0] == "file":
            self.window.set_status("file: " + self._entry_path(items[0]))

    def _tree_menu(self, pos):
        item = self.tree.itemAt(pos)
        menu = QMenu(self)
        if item is not None and item.data(0, ROLE_KIND)[0] != "up":
            kind = item.data(0, ROLE_KIND)[0]
            path = self._entry_path(item)
            if kind == "dir":
                menu.addAction("Open folder", lambda: self.navigate(path))
                menu.addAction("cd here in terminal",
                               lambda: self._send_keys("cd {}\r".format(shlex.quote(path))))
            else:
                menu.addAction("Edit", lambda: self.open_editor(path))
            menu.addAction("Copy path",
                           lambda: QGuiApplication.clipboard().setText(path))
            menu.addSeparator()
        menu.addAction("Reload", self.refresh)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    # -- editors -------------------------------------------------------------

    def open_editor(self, path):
        if self.session is None:
            self.window.set_status("not connected", error=True)
            return
        editor = self._editors.get(path)
        if editor is not None:
            editor.showNormal()
            editor.raise_()
            editor.activateWindow()
            return
        editor = EditorWindow(self, path)
        self._editors[path] = editor
        editor.show()

    def editor_closed(self, path):
        self._editors.pop(path, None)

    def close_editors(self):
        """Close every editor of this session. False if the user cancelled."""
        for editor in list(self._editors.values()):
            if not editor.close_editor():
                return False
        return True

    # -- teardown ------------------------------------------------------------

    def shutdown(self):
        for editor in list(self._editors.values()):
            editor.close_editor(force=True)
        self._pump.stop()
        shell, self.shell = self.shell, None
        if shell is not None:
            shell.close()
        session, self.session = self.session, None
        if session is not None:
            try:
                session.close()
            except Exception as exc:            # noqa: BLE001
                log.debug("session close failed: %s", exc)


# -- main window ---------------------------------------------------------------

class MainWindow(QMainWindow):
    # Every open top-level window. Holding references here keeps secondary
    # windows alive; Qt quits the app when the last one closes.
    windows = []

    def __init__(self, ssh_settings, initial=None):
        super().__init__()
        self.ssh_settings = ssh_settings
        self._bridge = _Bridge()
        self._tabs = []
        self._prefs = QSettings("MobaXSuite", APP_NAME)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        MainWindow.windows.append(self)
        self.destroyed.connect(lambda *_: self._forget(self))

        number = len(MainWindow.windows)
        self.setWindowTitle(APP_NAME if number == 1
                            else "{} ({})".format(APP_NAME, number))
        self.setWindowIcon(app_icon())
        self.resize(1320, 820)
        self.setMinimumSize(960, 600)

        root = QWidget(objectName="root")
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.connect_card = self._build_connect_card(ssh_settings, initial or {})
        layout.addWidget(self.connect_card)
        layout.addWidget(self._build_tabs(), 1)
        self.setCentralWidget(root)

        status = QStatusBar(self)
        self.status_label = QLabel("Ready")
        self.sessions_label = QLabel("0 sessions")
        self.active_label = QLabel("")
        status.addWidget(self.status_label, 1)
        status.addPermanentWidget(self.active_label)
        status.addPermanentWidget(self.sessions_label)
        self.setStatusBar(status)
        self.host_edit.setFocus()

        self._build_menus()
        self.tabs.currentChanged.connect(lambda _i: self._update_active())

    def _build_menus(self):
        """VS Code-style menu bar.  All shortcuts are Ctrl+Shift: plain
        Ctrl+<letter> belongs to the remote shell."""
        def add(menu, text, keys, slot):
            action = QAction(text, self)
            if keys:
                action.setShortcut(QKeySequence(keys))
                action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
            action.triggered.connect(lambda _checked=False: slot())
            menu.addAction(action)
            return action

        session = self.menuBar().addMenu("&Session")
        add(session, "New session tab", "Ctrl+Shift+T", self._connect_clicked)
        add(session, "New window", "Ctrl+Shift+N", self.new_window)
        session.addSeparator()
        add(session, "Close tab", "Ctrl+Shift+W", self.close_current_tab)
        add(session, "Close all tabs", None, self.close_all_tabs)
        session.addSeparator()
        add(session, "Exit", "Alt+F4", self.close)

        view = self.menuBar().addMenu("&View")
        add(view, "Toggle sidebar", "Ctrl+Shift+B", self.toggle_sidebar)
        add(view, "Toggle connection bar", "Ctrl+Shift+K", self.toggle_connect_bar)
        view.addSeparator()
        add(view, "Zoom in", "Ctrl+Shift+=", lambda: self.zoom_terminal(1))
        add(view, "Zoom out", "Ctrl+Shift+-", lambda: self.zoom_terminal(-1))
        add(view, "Reset zoom", "Ctrl+Shift+0", lambda: self.zoom_terminal(0))

        help_menu = self.menuBar().addMenu("&Help")
        add(help_menu, "About", None, lambda: QMessageBox.about(
            self, APP_NAME,
            "{}\nKey-based SSH terminal with SFTP browser.\n\n"
            "Ctrl+Shift+T new tab\nCtrl+Shift+B sidebar\n"
            "Ctrl+wheel in the terminal zooms.".format(APP_NAME)))

    def toggle_sidebar(self):
        tab = self.tabs.currentWidget()
        if tab is not None:
            tab.side.setVisible(not tab.side.isVisible())

    def toggle_connect_bar(self):
        self.connect_card.setVisible(not self.connect_card.isVisible())

    def zoom_terminal(self, delta):
        tab = self.tabs.currentWidget()
        if tab is None:
            return
        size = tab.term.set_font_size(10) if delta == 0 else tab.term.zoom(delta)
        self.set_status("terminal font size {} pt".format(size))

    def _update_active(self):
        tab = self.tabs.currentWidget()
        self.active_label.setText(
            "{}  \u00b7  {}".format(tab.credentials.label, tab.state)
            if tab is not None else "")

    @staticmethod
    def _forget(window):
        if window in MainWindow.windows:
            MainWindow.windows.remove(window)

    def new_window(self):
        """Open another independent window, prefilled from this one's form."""
        window = MainWindow(self.ssh_settings, initial={
            "host": self.host_edit.text().strip(),
            "user": self.user_edit.text().strip(),
            "port": self.port_spin.value(),
            "key_path": self.key_edit.text().strip(),
        })
        window.strict_box.setChecked(self.strict_box.isChecked())
        window.move(self.pos() + QPoint(36, 36))
        window.show()
        window.raise_()
        window.activateWindow()
        self.set_status("opened a new window")
        return window

    # -- thread bridge -------------------------------------------------------

    def post(self, function):
        """Run ``function`` on the GUI thread. Safe to call from any thread."""
        self._bridge.call.emit(function)

    # -- construction --------------------------------------------------------

    def _initial(self, initial, settings, name, default):
        """CLI value > non-default config value > last used > default."""
        value = initial.get(name)
        if value not in (None, ""):
            return value
        configured = getattr(settings, name, None)
        if configured not in (None, "") and configured != getattr(SSHConfig(), name, None):
            return configured
        saved = self._prefs.value(name)
        if saved not in (None, ""):
            return saved
        return configured if configured not in (None, "") else default

    def _field(self, label, widget):
        box = QVBoxLayout()
        box.setSpacing(4)
        box.addWidget(QLabel(label, objectName="fieldLabel"))
        if isinstance(widget, QWidget):
            box.addWidget(widget)
        else:
            box.addLayout(widget)
        return box

    def _build_connect_card(self, settings, initial):
        card = QFrame(objectName="card")
        row = QHBoxLayout(card)
        row.setContentsMargins(12, 8, 12, 8)
        row.setSpacing(12)

        brand = QHBoxLayout()
        brand.setSpacing(6)
        brand.addWidget(QLabel("\u25cf", objectName="brandDot"))
        brand.addWidget(QLabel(APP_NAME, objectName="brand"))
        row.addLayout(brand)
        line = QFrame()
        line.setFrameShape(QFrame.Shape.VLine)
        line.setStyleSheet("color: {};".format(BORDER))
        row.addWidget(line)

        self.host_edit = QLineEdit(str(self._initial(initial, settings, "host", "")))
        self.host_edit.setPlaceholderText("hostname or IP")
        self.host_edit.setMinimumWidth(170)
        self.user_edit = QLineEdit(str(self._initial(initial, settings, "user", "")))
        self.user_edit.setPlaceholderText("ubuntu")
        self.user_edit.setMinimumWidth(110)
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(int(self._initial(initial, settings, "port", 22)))
        self.port_spin.setFixedWidth(72)

        key_wrap = QHBoxLayout()
        key_wrap.setSpacing(4)
        self.key_edit = QLineEdit(str(self._initial(
            initial, settings, "key_path", "~/.ssh/id_ed25519")))
        self.key_edit.setPlaceholderText("~/.ssh/id_ed25519")
        self.key_edit.setMinimumWidth(230)
        browse = QToolButton()
        browse.setIcon(std_icon(self, "SP_DirOpenIcon"))
        browse.setToolTip("Choose private key")
        browse.clicked.connect(self._browse_key)
        key_wrap.addWidget(self.key_edit, 1)
        key_wrap.addWidget(browse)

        self.pass_edit = QLineEdit()
        self.pass_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pass_edit.setPlaceholderText("optional")
        self.pass_edit.setFixedWidth(130)

        strict_default = getattr(settings, "strict_host_key", True)
        saved_strict = self._prefs.value("strict_host_key")
        if strict_default and saved_strict is not None:
            strict_default = str(saved_strict).lower() in ("true", "1")
        self.strict_box = QCheckBox("Strict host key")
        self.strict_box.setChecked(bool(strict_default))
        self.strict_box.setToolTip(
            "Checked: the host must already be in known_hosts.\n"
            "Unchecked: trust the host key on first use.")

        row.addLayout(self._field("HOST", self.host_edit), 3)
        row.addLayout(self._field("USER", self.user_edit), 2)
        row.addLayout(self._field("PORT", self.port_spin))
        row.addLayout(self._field("PRIVATE KEY", key_wrap), 4)
        row.addLayout(self._field("PASSPHRASE", self.pass_edit))
        strict_col = QVBoxLayout()
        strict_col.addStretch(1)
        strict_col.addWidget(self.strict_box)
        row.addLayout(strict_col)

        connect_col = QVBoxLayout()
        connect_col.addStretch(1)
        self.connect_button = QPushButton("Connect", objectName="primary")
        self.connect_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.connect_button.setDefault(True)
        self.connect_button.clicked.connect(self._connect_clicked)
        connect_col.addWidget(self.connect_button)
        row.addLayout(connect_col)

        window_col = QVBoxLayout()
        window_col.addStretch(1)
        new_window = QPushButton("\u29c9  New SSH window")
        new_window.setCursor(Qt.CursorShape.PointingHandCursor)
        new_window.setToolTip("Open another independent MobaXstream window "
                              "(Ctrl+Shift+N)")
        new_window.clicked.connect(self.new_window)
        window_col.addWidget(new_window)
        row.addLayout(window_col)

        for edit in (self.host_edit, self.user_edit, self.key_edit, self.pass_edit):
            edit.returnPressed.connect(self._connect_clicked)
        return card

    def _build_tabs(self):
        self.stack = QStackedWidget()

        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.addStretch(1)
        icon = QLabel()
        icon.setPixmap(app_icon().pixmap(72, 72))
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title = QLabel("No open sessions", objectName="emptyTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        text = QLabel("Fill in the host, user and private key above, then press "
                      "Connect.\nEach session opens in its own tab with an SFTP "
                      "browser and a live shell.", objectName="emptyText")
        text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for widget in (icon, title, text):
            empty_layout.addWidget(widget)
        empty_layout.addStretch(2)
        self.stack.addWidget(empty)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.setMovable(True)
        self.tabs.tabBar().setDrawBase(False)
        self.tabs.setElideMode(Qt.TextElideMode.ElideRight)
        self.tabs.tabCloseRequested.connect(
            lambda index: self.close_tab(self.tabs.widget(index)))
        self.tabs.tabBar().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tabs.tabBar().customContextMenuRequested.connect(self._tab_menu)
        self.tabs.tabBar().installEventFilter(self)
        close_all = QPushButton("Close all", objectName="ghost")
        close_all.setToolTip("Close every session tab")
        close_all.clicked.connect(self.close_all_tabs)
        self.tabs.setCornerWidget(close_all, Qt.Corner.TopRightCorner)
        new_tab = QToolButton(objectName="newTab")
        new_tab.setText("+")
        new_tab.setToolTip("New session tab with the details above (Ctrl+Shift+T)")
        new_tab.setCursor(Qt.CursorShape.PointingHandCursor)
        new_tab.setStyleSheet("font-size: 14pt; padding: 0 8px; color: {};".format(TEXT))
        new_tab.clicked.connect(self._connect_clicked)
        self.tabs.setCornerWidget(new_tab, Qt.Corner.TopLeftCorner)
        self.stack.addWidget(self.tabs)
        return self.stack

    def eventFilter(self, watched, event):
        # middle-click a tab header to close it
        if (watched is self.tabs.tabBar() and event.type() == event.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.MiddleButton):
            index = watched.tabAt(event.position().toPoint())
            if index >= 0:
                self.close_tab(self.tabs.widget(index))
                return True
        return super().eventFilter(watched, event)

    def _tab_menu(self, pos):
        index = self.tabs.tabBar().tabAt(pos)
        if index < 0:
            return
        tab = self.tabs.widget(index)
        menu = QMenu(self)
        menu.addAction("Reconnect (new tab)",
                       lambda: self._open_session(tab.credentials))
        menu.addSeparator()
        menu.addAction("Close tab", lambda: self.close_tab(tab))
        menu.addAction("Close other tabs", lambda: self._close_others(tab))
        menu.addAction("Close all tabs", self.close_all_tabs)
        menu.exec(self.tabs.tabBar().mapToGlobal(pos))

    # -- actions -------------------------------------------------------------

    def _browse_key(self):
        current = os.path.expanduser(self.key_edit.text().strip() or "~/.ssh")
        start = current if os.path.isdir(current) else os.path.dirname(current)
        chosen, _ = QFileDialog.getOpenFileName(
            self, "Select private key", start or os.path.expanduser("~"),
            "All files (*);;OpenSSH keys (id_*);;PEM / key files (*.pem *.key)")
        if chosen:
            self.key_edit.setText(chosen)

    def _read_form(self):
        host = self.host_edit.text().strip()
        user = self.user_edit.text().strip()
        if not host:
            raise ValueError("Host is required.")
        if not user:
            raise ValueError("User is required.")
        key_path = os.path.expanduser(self.key_edit.text().strip() or "~/.ssh/id_ed25519")
        if not os.path.isfile(key_path):
            raise ValueError("Key file not found:\n{}".format(key_path))
        port = self.port_spin.value()
        return Credentials(host=host, port=port, user=user, key_path=key_path,
                           passphrase=self.pass_edit.text(),
                           label="{}@{}".format(user, host),
                           strict_host_key=self.strict_box.isChecked())

    def settings_for(self, credentials):
        """Copy the loaded [ssh] settings with the form's values applied."""
        import dataclasses
        return dataclasses.replace(
            self.ssh_settings, host=credentials.host, port=credentials.port,
            user=credentials.user, key_path=credentials.key_path,
            passphrase=credentials.passphrase,
            strict_host_key=credentials.strict_host_key)

    def _remember(self, credentials):
        self._prefs.setValue("host", credentials.host)
        self._prefs.setValue("user", credentials.user)
        self._prefs.setValue("port", credentials.port)
        self._prefs.setValue("key_path", self.key_edit.text().strip())
        self._prefs.setValue("strict_host_key", credentials.strict_host_key)

    def _connect_clicked(self):
        try:
            credentials = self._read_form()
        except ValueError as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return
        self._remember(credentials)
        self._open_session(credentials)

    def _open_session(self, credentials):
        tab = SessionTab(self, credentials)
        tab.state_changed.connect(self._on_tab_state)
        index = self.tabs.addTab(tab, dot_icon(WARNING), credentials.label)
        # Our own ✕ button: themed, and it closes *its* tab even after moves.
        close = QToolButton(objectName="tabClose")
        close.setText("\u2715")
        close.setToolTip("Close this session")
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setAutoRaise(True)
        close.clicked.connect(lambda: self.close_tab(tab))
        self.tabs.tabBar().setTabButton(index, self.tabs.tabBar().ButtonPosition.RightSide,
                                        close)
        self.tabs.setTabToolTip(index, "{}:{}  \u00b7  key {}".format(
            credentials.label, credentials.port, credentials.key_path))
        self.tabs.setCurrentIndex(index)
        self._tabs.append(tab)
        self.stack.setCurrentIndex(1)
        self._update_count()
        tab.connect_session()
        self.set_status("connecting to " + credentials.label + "\u2026")
        return tab

    def _on_tab_state(self, tab, state):
        index = self.tabs.indexOf(tab)
        if index >= 0:
            self.tabs.setTabIcon(index, dot_icon(STATE_COLORS.get(state, MUTED)))
        self._update_active()

    def close_tab(self, tab):
        if tab is None or tab not in self._tabs:
            return
        if not tab.close_editors():             # user cancelled a save prompt
            return
        tab.shutdown()
        self.tabs.removeTab(self.tabs.indexOf(tab))
        self._tabs.remove(tab)
        tab.deleteLater()
        self._update_count()
        if not self._tabs:
            self.stack.setCurrentIndex(0)
        self.set_status("closed session " + tab.credentials.label)

    def close_current_tab(self):
        self.close_tab(self.tabs.currentWidget())

    def close_all_tabs(self):
        for tab in list(self._tabs):
            self.close_tab(tab)
            if tab in self._tabs:               # cancelled on unsaved edits
                return

    def _close_others(self, keep):
        for tab in list(self._tabs):
            if tab is not keep:
                self.close_tab(tab)
                if tab in self._tabs:
                    return

    def _update_count(self):
        count = len(self._tabs)
        self.sessions_label.setText("{} session{}".format(count, "" if count == 1 else "s"))

    def set_status(self, text, error=False):
        self.status_label.setText(text)
        self.status_label.setStyleSheet(
            "color: {}; font-weight: {};".format(
                STATUS_ERROR if error else STATUS_FG, 600 if error else 400))

    def closeEvent(self, event):
        for tab in list(self._tabs):            # ask about unsaved edits first
            if not tab.close_editors():
                event.ignore()
                return
        for tab in list(self._tabs):
            try:
                tab.shutdown()
            except Exception as exc:            # noqa: BLE001
                log.debug("shutdown error: %s", exc)
        event.accept()


# -- entry points --------------------------------------------------------------

def apply_theme(app):
    app.setStyle("Fusion")
    families = set(QFontDatabase.families())
    for family in ("Segoe UI Variable Text", "Segoe UI", "Inter", "SF Pro Text",
                   "Ubuntu", "Noto Sans", "DejaVu Sans"):
        if family in families:
            app.setFont(QFont(family, 10))
            break
    palette = QPalette()
    roles = QPalette.ColorRole
    for role, color in ((roles.Window, BG), (roles.WindowText, TEXT),
                        (roles.Base, ELEVATED), (roles.AlternateBase, SURFACE),
                        (roles.Text, TEXT), (roles.Button, ELEVATED),
                        (roles.ButtonText, TEXT), (roles.Highlight, SELECTION),
                        (roles.HighlightedText, "#ffffff"),
                        (roles.ToolTipBase, ELEVATED), (roles.ToolTipText, TEXT),
                        (roles.PlaceholderText, "#7a7a7a"), (roles.Link, "#3794ff")):
        palette.setColor(role, QColor(color))
    palette.setColor(QPalette.ColorGroup.Disabled, roles.Text, QColor(MUTED))
    palette.setColor(QPalette.ColorGroup.Disabled, roles.ButtonText, QColor(MUTED))
    app.setPalette(palette)
    app.setStyleSheet(STYLESHEET)


def run(relay_settings=None, ssh_settings=None, config_path=None, initial=None):
    """Open the window (same signature as gui.run so cli.py can swap them)."""
    if ssh_settings is None:
        try:
            ssh_settings = load_ssh_config(config_path)
        except SSHConfigError as exc:
            print("mobaxstream: ssh configuration error: {}".format(exc),
                  file=sys.stderr)
            return 2
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setWindowIcon(app_icon())
    apply_theme(app)
    window = MainWindow(ssh_settings, initial=initial)
    window.show()
    return app.exec()


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="mobaxstream-gui",
        description="MobaXterm-style SSH window (Qt): SFTP browser + terminal.")
    parser.add_argument("--config", help="path to mobaxstream.ini")
    parser.add_argument("--host", help="prefill the host field")
    parser.add_argument("--user", help="prefill the user field")
    parser.add_argument("--port", type=int, help="prefill the port field")
    parser.add_argument("--ssh-key", help="prefill the key path")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    return run(config_path=args.config, initial={
        "host": args.host, "user": args.user, "port": args.port,
        "key_path": args.ssh_key})


if __name__ == "__main__":                      # pragma: no cover
    sys.exit(main())
