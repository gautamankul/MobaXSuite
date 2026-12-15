"""Decode a terminal byte stream into render operations.

ASSUMPTIONS
-----------
* The window paints remote output into a Tk ``Text`` widget, which is a
  flowing text area, not a character grid.  So rather than emulating a
  VT100 screen this module emits *line-oriented* operations: styled text,
  carriage return (rewrite the line in place), newline, backspace, clear.
  Sequences that only mean something on a real grid (absolute cursor
  addressing, scroll regions, insert/delete line) are dropped instead of
  being mis-rendered.
* No Tk and no paramiko imports here, so the whole thing is unit-testable
  on its own.
"""

import codecs
import urllib.parse
from dataclasses import dataclass, replace
from typing import List, Optional

# VS Code's dark-terminal palette; index 0-7 normal, 8-15 bright.
BASIC_COLORS = (
    "#000000", "#cd3131", "#0dbc79", "#e5e510",
    "#2472c8", "#bc3fbc", "#11a8cd", "#e5e5e5",
    "#666666", "#f14c4c", "#23d18b", "#f5f543",
    "#3b8eea", "#d670d6", "#29b8db", "#ffffff",
)
_CUBE_STEPS = (0, 95, 135, 175, 215, 255)


def _clamp(value, low=0, high=255):
    return max(low, min(high, int(value)))


def color_256(index):
    """Map an xterm-256 palette index to a ``#rrggbb`` string."""
    index = _clamp(index, 0, 255)
    if index < 16:
        return BASIC_COLORS[index]
    if index < 232:
        index -= 16
        red, green, blue = index // 36, (index % 36) // 6, index % 6
        return "#{:02x}{:02x}{:02x}".format(
            _CUBE_STEPS[red], _CUBE_STEPS[green], _CUBE_STEPS[blue]
        )
    level = 8 + (index - 232) * 10
    return "#{:02x}{:02x}{:02x}".format(level, level, level)


@dataclass(frozen=True)
class Style:
    bold: bool = False
    dim: bool = False
    italic: bool = False
    underline: bool = False
    reverse: bool = False
    fg: Optional[str] = None
    bg: Optional[str] = None

    def key(self):
        return (
            self.bold, self.dim, self.italic, self.underline,
            self.reverse, self.fg, self.bg,
        )


PLAIN = Style()


@dataclass
class Op:
    kind: str                   # write|cr|lf|bs|bell|clear|erase_to_eol|cwd
    text: str = ""
    style: Style = PLAIN


class TerminalModel:
    """Feed bytes in, get a list of ``Op`` objects out."""

    def __init__(self, tab_width=8):
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.tab_width = tab_width
        self.style = PLAIN
        self.col = 0
        self.bracketed_paste = False
        self.cwd = None

    # -- public ------------------------------------------------------------

    def reset(self):
        self.style = PLAIN
        self.col = 0

    def feed(self, data):
        if isinstance(data, str):
            return self.feed_text(data)
        return self.feed_text(self._decoder.decode(data))

    def feed_text(self, text: str) -> List[Op]:
        ops: List[Op] = []
        pending: List[str] = []

        def flush():
            if pending:
                ops.append(Op("write", "".join(pending), self.style))
                pending.clear()

        index = 0
        length = len(text)
        while index < length:
            char = text[index]
            if char == "\x1b":
                flush()
                index = self._escape(text, index, ops)
                continue
            if char == "\r":
                flush()
                self.col = 0
                ops.append(Op("cr"))
                index += 1
                continue
            if char == "\n":
                flush()
                self.col = 0
                ops.append(Op("lf"))
                index += 1
                continue
            if char == "\b":
                flush()
                if self.col > 0:
                    self.col -= 1
                ops.append(Op("bs"))
                index += 1
                continue
            if char == "\t":
                flush()
                width = self.tab_width - (self.col % self.tab_width)
                self.col += width
                ops.append(Op("write", " " * width, self.style))
                index += 1
                continue
            if char == "\a":
                flush()
                ops.append(Op("bell"))
                index += 1
                continue
            if char < " " or char == "\x7f":
                index += 1          # other C0 controls are not printable
                continue
            pending.append(char)
            self.col += 1
            index += 1
        flush()
        return ops

    # -- escape sequences --------------------------------------------------

    def _escape(self, text, i, ops):
        """Consume one escape sequence starting at text[i]; return new index."""
        if i + 1 >= len(text):
            return len(text)
        kind = text[i + 1]

        if kind == "[":
            j = i + 2
            while j < len(text) and text[j] in "0123456789;?<=>!":
                j += 1
            if j >= len(text):
                return len(text)
            self._csi(text[j], text[i + 2:j], ops)
            return j + 1

        if kind == "]":                      # OSC ... BEL or ESC \
            j = i + 2
            while j < len(text):
                if text[j] == "\a":
                    self._osc(text[i + 2:j], ops)
                    return j + 1
                if text[j] == "\x1b" and j + 1 < len(text) and text[j + 1] == "\\":
                    self._osc(text[i + 2:j], ops)
                    return j + 2
                j += 1
            return len(text)                 # unterminated: drop it

        if kind in "()#":                    # charset designation
            return min(i + 3, len(text))
        if kind in "=>":                     # keypad modes
            return i + 2
        return i + 2

    def _csi(self, final, params, ops):
        private = params.startswith("?")
        if private:
            params = params[1:]
        numbers = []
        for part in params.split(";"):
            try:
                numbers.append(int(part))
            except ValueError:
                numbers.append(0)
        first = numbers[0] if numbers else 0

        if final == "m":
            self._sgr(params, ops)
            return
        if final == "K":
            if first in (1, 2):
                self.col = 0
                ops.append(Op("cr"))
            # cursor already sits at end of line, so erase-to-eol is a no-op
            ops.append(Op("erase_to_eol"))
            return
        if final == "J":
            if first in (2, 3):
                self.col = 0
                ops.append(Op("clear"))
            return
        if final == "H" or final == "f":
            if (numbers[:2] or [1, 1]) == [1, 1]:
                self.col = 0
                ops.append(Op("cr"))
            return
        if final == "G":
            target = max(1, first or 1) - 1
            if target < self.col:
                self.col = 0
                ops.append(Op("cr"))
            if target > self.col:
                spaces = " " * (target - self.col)
                self.col = target
                ops.append(Op("write", spaces, self.style))
            return
        if final == "C":
            count = max(1, first or 1)
            self.col += count
            ops.append(Op("write", " " * count, self.style))
            return
        if final == "D":
            count = max(1, first or 1)
            self.col = max(0, self.col - count)
            for _ in range(count):
                ops.append(Op("bs"))
            return
        if final in "hl":
            if private and 2004 in numbers:
                self.bracketed_paste = final == "h"
            return
        # 'A'/'B' (up/down), 'n' (device status), scroll regions and the rest
        # need a real grid or a reply we do not send; ignoring them is safe.

    def _osc(self, payload, ops):
        if payload.startswith("7;"):
            path = payload[2:]
            mark = path.find("//")
            if mark != -1:
                after = path[mark + 2:]
                slash = after.find("/")
                path = after[slash:] if slash != -1 else "/"
            path = urllib.parse.unquote(path) or "/"
            self.cwd = path
            ops.append(Op("cwd", path))
        # window titles and other OSC payloads are ignored

    # -- SGR ---------------------------------------------------------------

    def _sgr(self, params, ops):
        codes = params.split(";") if params else ["0"]
        style = self.style
        i = 0
        while i < len(codes):
            raw = codes[i]
            try:
                code = int(raw) if raw else 0
            except ValueError:
                i += 1
                continue
            if code == 0:
                style = PLAIN
            elif code == 1:
                style = replace(style, bold=True)
            elif code == 2:
                style = replace(style, dim=True)
            elif code == 3:
                style = replace(style, italic=True)
            elif code == 4:
                style = replace(style, underline=True)
            elif code == 7:
                style = replace(style, reverse=True)
            elif code == 22:
                style = replace(style, bold=False, dim=False)
            elif code == 23:
                style = replace(style, italic=False)
            elif code == 24:
                style = replace(style, underline=False)
            elif code == 27:
                style = replace(style, reverse=False)
            elif 30 <= code <= 37:
                style = replace(style, fg=BASIC_COLORS[code - 30])
            elif code == 39:
                style = replace(style, fg=None)
            elif 40 <= code <= 47:
                style = replace(style, bg=BASIC_COLORS[code - 40])
            elif code == 49:
                style = replace(style, bg=None)
            elif 90 <= code <= 97:
                style = replace(style, fg=BASIC_COLORS[code - 90 + 8])
            elif 100 <= code <= 107:
                style = replace(style, bg=BASIC_COLORS[code - 100 + 8])
            elif code in (38, 48):
                color, consumed = self._extended_color(codes, i)
                if color:
                    if code == 38:
                        style = replace(style, fg=color)
                    else:
                        style = replace(style, bg=color)
                i += max(1, consumed)
                continue
            i += 1
        self.style = style

    @staticmethod
    def _extended_color(codes, i):
        try:
            kind = int(codes[i + 1])
        except (IndexError, ValueError):
            return None, 1
        if kind == 5:
            try:
                index = int(codes[i + 2])
            except (IndexError, ValueError):
                return None, 2
            return color_256(index), 3
        if kind == 2:
            try:
                red, green, blue = (
                    int(codes[i + 2]), int(codes[i + 3]), int(codes[i + 4])
                )
            except (IndexError, ValueError):
                return None, 4
            return ("#{:02x}{:02x}{:02x}".format(
                _clamp(red), _clamp(green), _clamp(blue)
            ), 5)
        return None, 2
