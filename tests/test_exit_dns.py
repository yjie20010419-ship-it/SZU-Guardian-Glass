"""Per-address, unbound application checks without opening a socket."""
import socket
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

import requests
from urllib3.util import connection

from exit_lab import Desktop
from szu_guardian import paths


class TunnelAddressTests(unittest.TestCase):
    def test_all_addresses_receive_the_last_recovery_veto_on_the_original_route(self):
        for kind in ("timeout", "fifth-only", "slow-headers", "remote", "cancel"):
            with self.subTest(kind=kind):
                try:
                    desk = Desktop(self)
                    lab = desk.lab
                    desk.prefs["ProxyEnable"] = lab.proxy_port = 0
                    desk.flags, desk.port_live = 1, False
                    lab.run(4)
                    first_round = ["refresh", "logout", "login"]
                    self.assertEqual(lab.actions, first_round)
                    answers = {h: tuple(f"198.18.{idx}.{n}" for n in range(1, 6))
                               for idx, h in enumerate(paths.DOMESTIC, start=1)}
                    lab.status_delay = lab.portal_delay = 1.2
                    lab.snapshot_delay, lab.cli_delay, lab.gpu_delay = .089, .13, .15
                    lab.direct = "ok"
                    lab.app = "timeout"
                    lab.app_address_count = 5
                    attempts = []
                    def send(session, request, **kw):
                        url = urlsplit(request.url)
                        if url.hostname not in answers or kw["timeout"][0] >= 1:
                            return lab.send(session, request, **kw)
                        self.assertFalse(session.trust_env or session.proxies)
                        self.assertIs(session.verify, True)
                        adapter = session.get_adapter(request.url)
                        cls = adapter.poolmanager.pool_classes_by_scheme[url.scheme].ConnectionCls
                        obj = cls(url.hostname, timeout=kw["timeout"][0])
                        try:
                            obj._new_conn()
                        except Exception as exc:
                            from urllib3.exceptions import ConnectTimeoutError
                            if not isinstance(exc, ConnectTimeoutError):
                                raise
                            raise requests.ConnectTimeout() from None
                        finally:
                            self.assertEqual(obj.host, url.hostname)
                        read = .60
                        self.assertGreater(kw["timeout"][1], read)
                        lab.clock.sleep(read)
                        response = requests.Response()
                        response.status_code, response._content, response._content_consumed = 204, b"", True
                        return response

                    def connect(target, timeout, source_address=None, **kw):
                        self.assertIsNone(source_address)
                        name, port = target
                        # A connection resolving a hostname here (old code)
                        # would consume its connect cap on each address.
                        for dest in answers.get(name, (name,)):
                            attempts.append((dest, port))
                            if ((kind == "fifth-only" and dest.endswith(".5"))
                                    or (kind == "slow-headers" and dest.endswith(".1"))):
                                self.assertGreater(timeout, .08)
                                lab.clock.sleep(.08)
                                return object()
                            lab.clock.sleep(timeout)
                        raise socket.timeout()

                    def before():
                        if kind == "cancel":
                            lab.controller._stop_event.set()
                        if kind == "remote":
                            lab.rdp = True
                    desk.before_action = before
                    lab.clock.sleep(20)
                    start = lab.clock()
                    with patch.object(paths, "_app_addresses", new=answers.__getitem__), (
                            patch.object(requests.Session, "send", new=send)
                    ), patch.object(connection, "create_connection", new=connect):
                        report = lab.tick()
                    self.assertEqual({(a, p) for group in answers.values() for a in group for p in (80, 443)},
                                     set(attempts))
                    self.assertTrue(12.5 <= lab.clock() - start < 45)
                    self.assertEqual(lab.actions, first_round + (["close"] if kind == "timeout" else []),
                                     report.message)
                    if kind == "timeout":
                        self.assertEqual(len(desk.terminations), 1)
                        lab.direct = lab.app = "ok"
                        lab.run(5)
                        self.assertEqual(lab.actions, first_round + ["close"])
                    self.assertFalse(desk.writes)
                    self.assertFalse(lab.violations)
                finally:
                    self.doCleanups()
