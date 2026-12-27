"""Run the actual Requests header parser on synthetic in-memory byte streams."""
import io
import socket
import unittest
from unittest.mock import patch

from urllib3.connection import HTTPConnection
from urllib3.poolmanager import pool_classes_by_scheme

from szu_guardian import direct_network, paths


class Headers(io.BytesIO):
    def __init__(self, mode, limit):
        super().__init__()
        self.mode, self.limit, self.reads = mode, limit, 0

    def readline(self, size=-1):
        self.reads += 1
        first = self.reads == 1
        if (self.mode == "silent" or self.mode == "partial" and not first
                or self.mode == "delayed" and not first and self.limit <= .12
                or self.mode == "late" and self.limit <= .12):
            raise socket.timeout("synthetic header delay")
        return b"HTTP/1.1 204 No Content\r\n" if first else b"\r\n"


class Wire:
    def __init__(self, mode):
        self.mode = mode

    def settimeout(self, seconds):
        self.timeout = seconds

    def sendall(self, packet):
        assert packet.startswith(b"GET ") and b"Connection: close" in packet

    def makefile(self, *_):
        return Headers(self.mode, self.timeout)

    def close(self):
        pass


class Bound:
    def each_public(self, host, visit):
        with direct_network.create_bound_session("192.0.2.2", lambda h: "192.0.2.3", if_index=11) as session:
            return [visit(session)]


class HeaderProgressTests(unittest.TestCase):
    def test_partial_status_never_counts_as_full_failure_success_or_anonymous_timeout(self):
        original = dict(pool_classes_by_scheme)
        for direct, proxy in ((True, 0), (False, 0), (False, 8123)):
            routing = paths.Routing(11, "192.0.2.1", proxy_port=proxy)
            for mode, regular, short in (
                    ("silent", paths.Quality.DOWN, None),
                    ("partial", paths.Quality.PARTIAL, paths.Quality.PARTIAL),
                    ("delayed", paths.Quality.UP, paths.Quality.UP),
                    ("late", paths.Quality.UP, paths.Quality.UP)):
                for timeout, expected in ((None, regular), (.07, short), (.40, short)):
                    with self.subTest(direct=direct, proxy=proxy, mode=mode, timeout=timeout), (
                        patch.object(socket.socket, "connect", side_effect=AssertionError("real connection"))
                    ), patch.object(socket, "getaddrinfo", side_effect=AssertionError("real DNS")), (
                        patch.object(HTTPConnection, "_new_conn", side_effect=lambda: Wire(mode))
                    ):
                        actual = paths._one(Bound(), routing, paths.DOMESTIC[0],
                                            direct=direct, tls=False, veto_timeout=timeout)
                        self.assertIs(actual, expected)
                        self.assertEqual(pool_classes_by_scheme, original)

    def test_partial_204_suspends_both_steps_until_rechecked_and_never_verifies_access(self):
        for offline in (True, False):
            rows = [(True, paths.Quality.PARTIAL), (False, paths.Quality.DOWN)]
            with patch.object(paths, "_wire_samples", return_value=rows):
                self.assertFalse(paths.final_paths(None, None, offline=offline))
                self.assertTrue(paths.recovery_seen(None, None, offline=offline, timeout=.07))
            self.assertIs(paths._quality([answer for _, answer in rows]), paths.Quality.UNKNOWN)


if __name__ == "__main__":
    unittest.main()
