"""Remote file editing: SSHSession.read_file/write_file and the GUI codecs."""

import io
import stat
import unittest
from types import SimpleNamespace

from MobaXSuite.gui import decode_for_edit, encode_from_edit
from MobaXSuite.ssh import SSHConfig, SSHError, SSHSession


class FakeHandle(io.BytesIO):
    def __init__(self, store, path, mode):
        super().__init__(store.get(path, b"") if "r" in mode else b"")
        self._store, self._path, self._mode = store, path, mode

    def set_pipelined(self, _flag):
        pass

    def close(self):
        if "w" in self._mode:
            self._store[self._path] = self.getvalue()
        super().close()


class FakeSFTP:
    def __init__(self, files, dirs=()):
        self.files = dict(files)
        self.dirs = set(dirs)

    def stat(self, path):
        if path in self.dirs:
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_size=4096)
        if path not in self.files:
            raise FileNotFoundError(path)
        return SimpleNamespace(st_mode=stat.S_IFREG | 0o644,
                               st_size=len(self.files[path]))

    def open(self, path, mode):
        return FakeHandle(self.files, path, mode)


def make_session(sftp):
    session = SSHSession(SSHConfig(host="example.invalid"))
    session._sftp = sftp
    return session


class SessionFileTests(unittest.TestCase):
    def test_read_and_write_roundtrip(self):
        sftp = FakeSFTP({"/home/u/a.txt": b"hello\n"})
        session = make_session(sftp)
        self.assertEqual(session.read_file("/home/u/a.txt"), b"hello\n")
        self.assertEqual(session.write_file("/home/u/a.txt", "bye\n"), 4)
        self.assertEqual(sftp.files["/home/u/a.txt"], b"bye\n")

    def test_read_refuses_directory(self):
        session = make_session(FakeSFTP({}, dirs={"/etc"}))
        with self.assertRaises(SSHError):
            session.read_file("/etc")

    def test_read_refuses_large_file(self):
        session = make_session(FakeSFTP({"/big": b"x" * 100}))
        with self.assertRaises(SSHError):
            session.read_file("/big", max_bytes=10)

    def test_no_sftp(self):
        session = make_session(None)
        with self.assertRaises(SSHError):
            session.read_file("/a")
        with self.assertRaises(SSHError):
            session.write_file("/a", b"")


class EditCodecTests(unittest.TestCase):
    def roundtrip(self, data):
        text, encoding, newline = decode_for_edit(data)
        self.assertEqual(encode_from_edit(text, encoding, newline), data)
        return text, encoding, newline

    def test_utf8_lf(self):
        text, encoding, newline = self.roundtrip("héllo\nworld\n".encode())
        self.assertEqual((encoding, newline), ("utf-8", "\n"))
        self.assertEqual(text, "héllo\nworld\n")

    def test_crlf_shown_as_lf_and_restored(self):
        text, _, newline = self.roundtrip(b"a\r\nb\r\n")
        self.assertEqual(newline, "\r\n")
        self.assertNotIn("\r", text)

    def test_bom_preserved(self):
        _, encoding, _ = self.roundtrip(b"\xef\xbb\xbfkey=1\n")
        self.assertEqual(encoding, "utf-8-sig")

    def test_non_utf8_is_byte_identical(self):
        _, encoding, _ = self.roundtrip(b"caf\xe9\n")
        self.assertEqual(encoding, "latin-1")

    def test_binary_rejected(self):
        with self.assertRaises(ValueError):
            decode_for_edit(b"\x7fELF\x00\x01")


if __name__ == "__main__":
    unittest.main()
