"""Escape-sequence decoding. No display, no paramiko."""

import unittest

from MobaXSuite.ansi import (
    BASIC_COLORS, Style, TerminalModel, color_256,
)


def kinds(ops):
    return [op.kind for op in ops]


def written(ops):
    return "".join(op.text for op in ops if op.kind == "write")


class PlainTextTests(unittest.TestCase):
    def setUp(self):
        self.model = TerminalModel()

    def test_plain_text_is_one_write(self):
        ops = self.model.feed(b"hello")
        self.assertEqual(kinds(ops), ["write"])
        self.assertEqual(ops[0].text, "hello")
        self.assertEqual(ops[0].style, Style())

    def test_crlf_ordering(self):
        self.assertEqual(kinds(self.model.feed(b"a\r\nb")),
                         ["write", "cr", "lf", "write"])

    def test_column_tracking(self):
        self.model.feed(b"12345")
        self.assertEqual(self.model.col, 5)
        self.model.feed(b"\r")
        self.assertEqual(self.model.col, 0)
        self.model.feed(b"ab\b")
        self.assertEqual(self.model.col, 1)

    def test_backspace_emits_op(self):
        self.model.feed(b"abc")
        self.assertEqual(kinds(self.model.feed(b"\b")), ["bs"])

    def test_tab_expands_to_next_stop(self):
        ops = self.model.feed(b"ab\t")
        self.assertEqual(ops[-1].text, " " * 6)
        self.assertEqual(self.model.col, 8)

    def test_multibyte_split_across_feeds(self):
        payload = "héllo".encode("utf-8")
        first = self.model.feed(payload[:2])
        second = self.model.feed(payload[2:])
        self.assertEqual(written(first + second), "héllo")

    def test_bell(self):
        self.assertEqual(kinds(self.model.feed(b"\a")), ["bell"])


class ColourTests(unittest.TestCase):
    def setUp(self):
        self.model = TerminalModel()

    def test_basic_red_and_reset(self):
        ops = self.model.feed(b"\x1b[31mred\x1b[0mplain")
        self.assertEqual(ops[0].style.fg, BASIC_COLORS[1])
        self.assertEqual(ops[1].text, "plain")
        self.assertEqual(ops[1].style, Style())

    def test_bold_bright(self):
        ops = self.model.feed(b"\x1b[1;91mx")
        self.assertTrue(ops[0].style.bold)
        self.assertEqual(ops[0].style.fg, BASIC_COLORS[9])

    def test_background(self):
        ops = self.model.feed(b"\x1b[44mx")
        self.assertEqual(ops[0].style.bg, BASIC_COLORS[4])

    def test_256_palette(self):
        ops = self.model.feed(b"\x1b[38;5;208mx")
        self.assertEqual(ops[0].style.fg, "#ff8700")

    def test_256_grayscale(self):
        self.assertEqual(color_256(232), "#080808")
        self.assertEqual(color_256(255), "#eeeeee")

    def test_truecolor(self):
        ops = self.model.feed(b"\x1b[38;2;10;20;30mx")
        self.assertEqual(ops[0].style.fg, "#0a141e")

    def test_reverse_and_underline(self):
        ops = self.model.feed(b"\x1b[4;7mx")