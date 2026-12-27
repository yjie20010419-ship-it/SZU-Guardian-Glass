"""Exercise the unbound Requests/urllib3 path with a socket made of bytes."""
import io
import socket
from http.client import HTTPConnection as StdlibHTTP
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.util import connection

from exit_lab import Desktop
from szu_guardian import paths

SEND = requests.Session.send


class ExitTimingTests(TestCase):
    def test_each_application_address_can_veto_within_the_shared_deadline(self):
        for size in (3, 4, 5):
            for kind in ("no-connect", "no-header", "last-only", "remote", "cancel"):
                with self.subTest(size=size, kind=kind):
                    try:
                        self.simulate(size, kind)
                    finally:
                        self.doCleanups()

    def simulate(self, size, kind):
        desk = Desktop(self)
        lab = desk.lab
        desk.prefs["ProxyEnable"] = lab.proxy_port = 0
        desk.flags, desk.port_live = 1, False
        lab.run(4)
        original = ["refresh", "logout", "login"]
        self.assertEqual(lab.actions, original)
        answers = {h: tuple(f"198.18.{idx}.{n}" for n in range(1, size + 1))
                   for idx, h in enumerate(paths.DOMESTIC, start=1)}
        lab.status_delay = lab.portal_delay = 1.2
        lab.snapshot_delay, lab.cli_delay, lab.gpu_delay = .089, .13, .15
        lab.direct, lab.app = "ok", "timeout"
        lab.app_address_count = size
        attempts, caps, sent = [], [], []

        class Wire:
            def __init__(self, target):
                self.target = target

            def settimeout(self, seconds):
                self.cap = seconds

            def sendall(self, data):
                assert data.startswith(b"GET ") and b"Connection: close" in data
                host = data.split(b"Host: ", 1)[1].split(b"\r\n", 1)[0].decode("ascii")
                assert self.target[0] in answers[host]
                sent.append(self.target)

            def makefile(self, *_):
                caps.append(self.cap)
                if kind == "last-only" and self.target == (answers[paths.DOMESTIC[-1]][-1], 80) and self.cap > .60:
                    lab.clock.sleep(.60)
                    return io.BytesIO(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n")
                class Silent(io.BytesIO):
                    def readline(stream, size=-1):
                        lab.clock.sleep(self.cap)
                        raise socket.timeout("no synthetic headers")
                return Silent()

            def close(self):
                pass

        def connect(target, timeout, source_address=None, **kw):
            self.assertIsNone(source_address)
            self.assertIn(target[1], (80, 443))
            self.assertTrue(.08 < timeout <= .4)
            attempts.append(target)
            if kind == "no-connect":
                lab.clock.sleep(timeout)
                raise socket.timeout()
            lab.clock.sleep(.08)
            return Wire(target)

        def tls(conn):
            self.assertIn(conn.host, answers)
            conn.sock = conn._new_conn()
            conn.is_verified = True
            self.assertIn(conn.sock.target[0], answers[conn.host])

        def send(session, request, **kw):
            if urlsplit(request.url).hostname not in answers or kw["timeout"][0] >= 1:
                return lab.send(session, request, **kw)
            self.assertFalse(session.trust_env or session.proxies or kw["allow_redirects"])
            self.assertIs(session.verify, True)
            return SEND(session, request, **kw)

        def before():
            if kind == "remote":
                lab.rdp = True
            if kind == "cancel":
                lab.controller._stop_event.set()

        desk.before_action = before
        lab.clock.sleep(20)
        with (
            patch.object(paths, "_app_addresses", new=answers.__getitem__),
            patch.object(requests.Session, "send", new=send),
            patch.object(connection, "create_connection", new=connect),
            patch.object(HTTPSConnection, "connect", new=tls),
            patch.object(HTTPConnection, "send", new=StdlibHTTP.send),
            patch.object(HTTPSConnection, "send", new=StdlibHTTP.send),
        ):
            report = lab.tick()
        self.assertCountEqual(attempts, [(a, p) for group in answers.values() for a in group for p in (80, 443)])
        if kind != "no-connect":
            self.assertCountEqual(attempts, sent)
            self.assertEqual(len(caps), len(attempts))
            self.assertTrue(all(.60 < cap <= .85 for cap in caps))
        expected = kind in ("no-connect", "no-header")
        self.assertEqual(lab.actions, original + ["close"] * expected, report.message)
        self.assertEqual(len(desk.terminations), int(expected))
        self.assertFalse(lab.violations or desk.writes)
