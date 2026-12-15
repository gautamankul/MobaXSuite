"""Qt front end: key translation (pure) and widget smoke tests (offscreen)."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from MobaXSuite import qt_gui
except ImportError:                             # PySide6 is optional
    qt_gui = None


@unittest.skipIf(qt_gui is None, "PySide6 not installed")
class KeyTranslationTests(unittest.TestCase):
    def seq(self, key, text="", **mods):
        return qt_gui.key_to_sequence(int(key), text, **mods)

    def test_special_keys(self):
        K = Qt.Key
        self.assertEqual(self.seq(K.Key_Return), "\r")
        self.assertEqual(self.seq(K.Key_Backspace), "\x7f")
        self.assertEqual(self.seq(K.Key_Up), "\x1b[A")
        self.assertEqual(self.seq(K.Key_F5), "\x1b[15~")

    def test_ctrl_and_alt(self):
        K = Qt.Key
        self.assertEqual(self.seq(K.Key_C, "", ctrl=True), "\x03")
        self.assertEqual(self.seq(K.Key_D, "\x04", ctrl=True), "\x04")
        self.assertEqual(self.seq(K.Key_BracketLeft, "", ctrl=True), "\x1b")
        self.assertEqual(self.seq(K.Key_B, "b", alt=True), "\x1bb")

    def test_plain_text_and_nothing(self):
        K = Qt.Key
        self.assertEqual(self.seq(K.Key_A, "a"), "a")
        self.assertEqual(self.seq(K.Key_Eacute, "\u00e9"), "\u00e9")
        self.assertIsNone(self.seq(K.Key_Shift, ""))


@unittest.skipIf(qt_gui is None, "PySide6 not installed")
class TerminalWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make(self):
        sent = []
        return qt_gui.TerminalWidget(sent.append), sent

    def test_crlf_keeps_lines(self):
        term, _ = self.make()
        term.feed(b"one\r\ntwo\r\n")
        self.assertEqual(term.toPlainText(), "one\ntwo\n")

    def test_bare_cr_overwrites_line(self):
        term, _ = self.make()
        term.feed(b"progress 10%\rprogress 99%\r\n")
        self.assertEqual(term.toPlainText(), "progress 99%\n")

    def test_backspace_and_erase(self):
        term, _ = self.make()
        term.feed(b"abc\x08\x08X")
        self.assertEqual(term.toPlainText(), "aX")
        term.feed(b"\r\x1b[K$ ")
        self.assertEqual(term.toPlainText(), "$ ")

    def test_colors_do_not_leak_into_text(self):
        term, _ = self.make()
        term.feed(b"\x1b[1;32mgreen\x1b[0m plain")
        self.assertEqual(term.toPlainText(), "green plain")

    def test_paste_converts_newlines(self):
        term, sent = self.make()
        self.app.clipboard().setText("ls\nexit\n")
        term.paste()
        self.assertEqual(sent, ["ls\rexit\r"])
    def test_zoom_changes_font_and_clamps(self):
        term, _ = self.make()
        self.assertEqual(term.zoom(2), 12)
        self.assertEqual(term.font().pointSize(), 12)
        self.assertEqual(term.set_font_size(500), 40)
        self.assertEqual(term.set_font_size(1), 6)


@unittest.skipIf(qt_gui is None, "PySide6 not installed")
class NewWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_menu_bar_and_connect_bar_toggle(self):
        from MobaXSuite.ssh import SSHConfig

        window = qt_gui.MainWindow(SSHConfig())
        try:
            titles = [a.text() for a in window.menuBar().actions()]
            self.assertEqual(titles, ["&Session", "&View", "&Help"])
            window.show()
            window.toggle_connect_bar()
            self.assertFalse(window.connect_card.isVisible())
            window.toggle_connect_bar()
            self.assertTrue(window.connect_card.isVisible())
            window.zoom_terminal(1)             # no tab open: must not raise
        finally:
            window.close()
            self.app.processEvents()

    def test_new_window_is_prefilled_and_tracked(self):
        from MobaXSuite.ssh import SSHConfig

        first = qt_gui.MainWindow(SSHConfig())
        first.host_edit.setText("10.1.2.3")
        first.user_edit.setText("alice")
        first.port_spin.setValue(2200)
        first.key_edit.setText("~/.ssh/id_test")
        first.strict_box.setChecked(False)
        second = first.new_window()
        try:
            self.assertIn(second, qt_gui.MainWindow.windows)
            self.assertIsNot(second, first)
            self.assertEqual(second.host_edit.text(), "10.1.2.3")
            self.assertEqual(second.user_edit.text(), "alice")
            self.assertEqual(second.port_spin.value(), 2200)
            self.assertEqual(second.key_edit.text(), "~/.ssh/id_test")
            self.assertFalse(second.strict_box.isChecked())
            self.assertEqual(second._tabs, [])          # independent sessions
        finally:
            second.close()
            first.close()
            self.app.processEvents()
        self.assertNotIn(second, qt_gui.MainWindow.windows)


if __name__ == "__main__":
    unittest.main()
