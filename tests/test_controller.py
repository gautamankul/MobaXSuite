"""Tests for the Tk-free controller that drives the GUI. No display needed."""

import socket
import sys
import threading
import time
import unittest

from MobaXSuite.config import ConfigError, Settings
from MobaXSuite.controller import ERROR, IDLE, LISTENING, RelayController


def read_exact(sock, count, timeout=5.0):
    sock.settimeout(timeout)
    chunks = []
    remaining = count
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def wait_for(predicate, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def start_echo_server():
    """Tiny TCP echo server: returns (socket, stop_event)."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    server.settimeout(0.2)
    stop = threading.Event()

    def echo_connection(conn):
        try:
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                conn.sendall(data)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def accept_loop():
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=echo_connection, args=(conn,), daemon=True
            ).start()

    threading.Thread(target=accept_loop, daemon=True).start()
    return server, stop


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.controller = RelayController()
        self.states = []
        self.controller.add_listener(
            lambda state, detail: self.states.append(state)
        )

    def tearDown(self):
        self.controller.stop()

    def settings_for(self, target_port, listen_port=0):
        return Settings(
            listen_host="127.0.0.1",
            listen_port=listen_port,
            target_host="127.0.0.1",
            target_port=target_port,
            connect_timeout=5.0,
            chunk_size=4096,
        )

    def echo_target(self):
        server, stop = start_echo_server()
        self.addCleanup(stop.set)
        self.addCleanup(server.close)
        return server.getsockname()[1]

    def test_start_relays_traffic_and_reports_stats(self):
        target_port = self.echo_target()
        host, port = self.controller.start(self.settings_for(target_port))

        self.assertNotEqual(port, 0)
        self.assertEqual(self.controller.state, LISTENING)
        self.assertTrue(self.controller.is_running)

        client = socket.create_connection((host, port), timeout=5.0)
        self.addCleanup(client.close)
        client.sendall(b"through the ui")
        self.assertEqual(read_exact(client, 14), b"through the ui")

        self.assertTrue(
            wait_for(lambda: self.controller.stats()["connections"] == 1)
        )
        client.close()
        self.assertTrue(wait_for(lambda: self.controller.stats()["active"] == 0))
        stats = self.controller.stats()
        self.assertEqual(stats["bytes_to_target"], 14)
        self.assertEqual(stats["bytes_from_target"], 14)

    def test_stop_is_idempotent_and_returns_to_idle(self):
        target_port = self.echo_target()
        self.controller.start(self.settings_for(target_port))
        self.controller.stop()
        self.assertEqual(self.controller.state, IDLE)
        self.assertFalse(self.controller.is_running)
        self.controller.stop()  # must not raise
        self.assertIn(IDLE, self.states)

    def test_stop_without_start_is_harmless(self):
        self.controller.stop()
        self.assertEqual(self.controller.state, IDLE)
        self.assertEqual(self.controller.stats()["connections"], 0)

    def test_start_twice_raises(self):
        target_port = self.echo_target()
        self.controller.start(self.settings_for(target_port))
        with self.assertRaises(RuntimeError):
            self.controller.start(self.settings_for(target_port))

    def test_invalid_settings_raise_config_error(self):
        with self.assertRaises(ConfigError):
            self.controller.start(self.settings_for(0))
        self.assertEqual(self.controller.state, IDLE)

    def test_listen_port_zero_is_replaced_by_a_real_port(self):
        target_port = self.echo_target()
        _host, port = self.controller.start(
            self.settings_for(target_port, listen_port=0)
        )
        self.assertGreater(port, 0)
        self.assertEqual(self.controller.address[1], port)

    @unittest.skipIf(
        sys.platform.startswith("win"),
        "SO_REUSEADDR allows double binding on Windows",
    )
    def test_port_in_use_raises_oserror(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        busy_port = blocker.getsockname()[1]

        with self.assertRaises(OSError):
            self.controller.start(self.settings_for(22, listen_port=busy_port))
        self.assertEqual(self.controller.state, IDLE)

    def test_unreachable_target_ends_session_without_killing_relay(self):
        target_port = self.echo_target()
        _host, port = self.controller.start(self.settings_for(target_port))

        # Stop the echo server, then reconnect: the relay must survive and
        # record the failure as an error.
        self.controller.stop()
        self.controller.start(self.settings_for(target_port + 1))

        client = socket.create_connection(("127.0.0.1", self.controller.address[1]), timeout=5.0)
        self.addCleanup(client.close)
        client.settimeout(5.0)
        try:
            client.recv(16)
        except OSError:
            pass

        self.assertTrue(wait_for(lambda: self.controller.stats()["errors"] >= 1))
        self.assertTrue(self.controller.is_running)
        self.assertNotEqual(self.controller.state, ERROR)


if __name__ == "__main__":
    unittest.main()
