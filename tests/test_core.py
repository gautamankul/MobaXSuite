"""Unit tests for the transport layer (no CLI, no config file involved)."""

import socket
import threading
import time
import unittest

from MobaXSuite.core import (
    Relay,
    RelayStats,
    pump_bidirectional,
    shutdown_write,
)


def read_exact(sock, count, timeout=5.0):
    """Read up to `count` bytes, returning early on EOF."""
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
    """Poll `predicate` until it returns truthy or the timeout expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def free_port():
    """Return a port that was free a moment ago (racy but good enough)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def start_echo_server():
    """Start a tiny TCP echo server. Returns (server_socket, stop_event)."""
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
            threading.Thread(target=echo_connection, args=(conn,), daemon=True).start()

    thread = threading.Thread(target=accept_loop, daemon=True)
    thread.start()
    return server, stop


class PumpTests(unittest.TestCase):
    def test_pump_copies_both_directions_and_propagates_eof(self):
        local_a, local_b = socket.socketpair()
        remote_a, remote_b = socket.socketpair()
        self.addCleanup(local_b.close)
        self.addCleanup(remote_b.close)

        done = threading.Event()
        counts = {}

        def run_pump():
            counts["result"] = pump_bidirectional(local_a, remote_a, chunk_size=1024)
            done.set()

        thread = threading.Thread(target=run_pump, daemon=True)
        thread.start()

        # client -> target
        local_b.sendall(b"hello upstream")
        self.assertEqual(read_exact(remote_b, 14), b"hello upstream")

        # target -> client
        remote_b.sendall(b"hello downstream")
        self.assertEqual(read_exact(local_b, 16), b"hello downstream")

        # EOF from the client must reach the target as a half-close.
        local_b.close()
        self.assertEqual(read_exact(remote_b, 1), b"")

        remote_b.close()
        self.assertTrue(done.wait(5.0), "pump did not finish")
        self.assertEqual(counts["result"], (14, 16))

    def test_pump_stops_when_stop_event_is_set(self):
        local_a, local_b = socket.socketpair()
        remote_a, remote_b = socket.socketpair()
        self.addCleanup(local_b.close)
        self.addCleanup(remote_b.close)

        stop = threading.Event()
        done = threading.Event()

        def run_pump():
            pump_bidirectional(local_a, remote_a, stop_event=stop)
            done.set()

        threading.Thread(target=run_pump, daemon=True).start()
        time.sleep(0.1)
        stop.set()
        self.assertTrue(done.wait(5.0), "pump ignored the stop event")

    def test_pump_survives_a_closed_peer(self):
        local_a, local_b = socket.socketpair()
        remote_a, remote_b = socket.socketpair()
        self.addCleanup(remote_b.close)

        done = threading.Event()

        def run_pump():
            pump_bidirectional(local_a, remote_a)
            done.set()

        threading.Thread(target=run_pump, daemon=True).start()
        local_b.sendall(b"ping")
        self.assertEqual(read_exact(remote_b, 4), b"ping")

        local_b.close()          # client vanished without a clean shutdown
        remote_b.close()         # target vanished too
        self.assertTrue(done.wait(5.0), "pump did not notice the closed peers")

    def test_shutdown_write_is_safe_on_dead_socket(self):
        local_a, local_b = socket.socketpair()
        local_b.close()
        shutdown_write(local_a)  # must not raise
        local_a.close()


class RelayStatsTests(unittest.TestCase):
    def test_counters(self):
        stats = RelayStats()
        stats.connection_opened()
        stats.connection_opened()
        stats.connection_closed(10, 20)
        stats.connection_closed(0, 0, failed=True)
        snap = stats.snapshot()
        self.assertEqual(snap["connections"], 2)
        self.assertEqual(snap["active"], 0)
        self.assertEqual(snap["bytes_to_target"], 10)
        self.assertEqual(snap["bytes_from_target"], 20)
        self.assertEqual(snap["errors"], 1)


class RelayTests(unittest.TestCase):
    def start_relay(self, target_port, listen_port=0):
        relay = Relay(
            "127.0.0.1",
            listen_port,
            "127.0.0.1",
            target_port,
            connect_timeout=5.0,
            chunk_size=4096,
        )
        relay.bind()
        thread = threading.Thread(target=relay.serve_forever, daemon=True)
        thread.start()

        def cleanup():
            relay.stop()
            thread.join(5.0)

        self.addCleanup(cleanup)
        return relay, relay.bound_port

    def test_round_trip_through_relay(self):
        echo_server, echo_stop = start_echo_server()
        self.addCleanup(echo_stop.set)
        self.addCleanup(echo_server.close)
        echo_port = echo_server.getsockname()[1]

        relay, port = self.start_relay(echo_port)

        client = socket.create_connection(("127.0.0.1", port), timeout=5.0)
        self.addCleanup(client.close)
        client.sendall(b"round trip")
        self.assertEqual(read_exact(client, 10), b"round trip")

        self.assertTrue(wait_for(lambda: relay.stats.snapshot()["connections"] == 1))
        client.close()
        self.assertTrue(
            wait_for(lambda: relay.stats.snapshot()["active"] == 0),
            "session was not cleaned up",
        )
        snap = relay.stats.snapshot()
        self.assertEqual(snap["bytes_to_target"], 10)
        self.assertEqual(snap["bytes_from_target"], 10)

    def test_two_concurrent_clients(self):
        echo_server, echo_stop = start_echo_server()
        self.addCleanup(echo_stop.set)
        self.addCleanup(echo_server.close)
        echo_port = echo_server.getsockname()[1]

        relay, port = self.start_relay(echo_port)

        first = socket.create_connection(("127.0.0.1", port), timeout=5.0)
        second = socket.create_connection(("127.0.0.1", port), timeout=5.0)
        self.addCleanup(first.close)
        self.addCleanup(second.close)

        first.sendall(b"aaa")
        second.sendall(b"bbbb")
        self.assertEqual(read_exact(first, 3), b"aaa")
        self.assertEqual(read_exact(second, 4), b"bbbb")
        self.assertTrue(wait_for(lambda: relay.stats.snapshot()["connections"] == 2))

    def test_unreachable_target_keeps_relay_running(self):
        dead_port = free_port()
        relay, port = self.start_relay(dead_port)

        client = socket.create_connection(("127.0.0.1", port), timeout=5.0)
        self.addCleanup(client.close)
        client.settimeout(5.0)
        try:
            # The relay accepts, fails to dial, then closes our connection.
            self.assertEqual(client.recv(16), b"")
        except OSError:
            pass  # ECONNRESET is an acceptable way for that to show up

        self.assertTrue(
            wait_for(lambda: relay.stats.snapshot()["errors"] >= 1),
            "connect failure was not recorded",
        )
        # The listener is still up: a second connection is still accepted.
        second = socket.create_connection(("127.0.0.1", port), timeout=5.0)
        self.addCleanup(second.close)
        self.assertTrue(wait_for(lambda: relay.stats.snapshot()["connections"] >= 2))

    def test_stop_closes_the_listener(self):
        echo_server, echo_stop = start_echo_server()
        self.addCleanup(echo_stop.set)
        self.addCleanup(echo_server.close)
        echo_port = echo_server.getsockname()[1]

        relay, port = self.start_relay(echo_port)
        relay.stop()
        time.sleep(0.1)

        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1.0).close()

    def test_stop_is_idempotent(self):
        echo_server, echo_stop = start_echo_server()
        self.addCleanup(echo_stop.set)
        self.addCleanup(echo_server.close)
        relay, _port = self.start_relay(echo_server.getsockname()[1])
        relay.stop()
        relay.stop()  # must not raise


if __name__ == "__main__":
    unittest.main()
