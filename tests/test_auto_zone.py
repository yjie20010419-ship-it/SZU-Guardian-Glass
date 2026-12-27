"""A new ordinary expiry must not combine two different captive portals."""
from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

from exit_lab import Desktop
from szu_guardian import direct_network, network
from szu_guardian.models import ZONE_AUTO

DORM = network.DORMITORY_LOGIN_URL
OFFICE = "https://net.szu.edu.cn/"
UNKNOWN = "http://unrecognised.invalid/login"
# Results for the initial three sites, bound domestic sites and unbound apps.
D = ((DORM, None, None), (None, None), (None, None))
T = ((OFFICE, None, None), (None, None), (None, None))
ALL_D = ((DORM,) * 3, (DORM,) * 2, (DORM,) * 2)
ALL_T = ((OFFICE,) * 3, (OFFICE,) * 2, (OFFICE,) * 2)


def response(code, location="", content=b""):
    r = requests.Response()
    r.status_code, r._content, r._content_consumed = code, content, True
    if location:
        r.headers["Location"] = location
    return r


class AutoRegionTests(TestCase):
    def run_case(self, first, wire, expected, *, spent=False, restart=False):
        desktop = Desktop(self)
        lab = desktop.lab
        lab.config = replace(lab.config, zone=ZONE_AUTO)
        lab.store.save(lab.config)
        if spent:
            desktop.on_close = desktop.leave_proxy
            def restored():
                lab.online = False
                lab.direct = lab.app = "ok"
            desktop.after_write = restored
            lab.run(8)
            self.assertEqual(lab.state.journal.load().extra, "spent")
            lab.clock.sleep(800)
        else:
            desktop.release()
            lab.direct = lab.app = "ok"
            self.assertTrue(lab.tick().connected)
        if restart:
            lab.restart()
        lab.online = False
        lab.ordinary = {"error": "ok"}
        lab.direct = lab.app = "timeout"
        before, restarts = len(lab.actions), lab.uu_calls
        on_wire = []
        lab.before_ordinary = lambda: on_wire.append(True)
        seen = []

        def send(session, request, **kw):
            url = urlsplit(request.url)
            if request.url.startswith(DORM):
                self.assertEqual(url._replace(query="").geturl(), DORM)
                self.assertFalse(kw["allow_redirects"])
                on_wire.append(True)
                adapter = session.get_adapter(request.url)
                cls = adapter.poolmanager.pool_classes_by_scheme["http"].ConnectionCls
                conn = cls(url.hostname, port=url.port)
                conn.sock = SimpleNamespace(getsockname=lambda: (lab.source, 60000),
                                            getpeername=lambda: (url.hostname, url.port))
                conn.send(("GET " + request.path_url + " HTTP/1.1\r\n\r\n").encode("ascii"))
                lab.record("dorm")
                lab.online = True
                lab.direct = lab.app = "ok"
                return response(200, content=b'callback({"result":1})')
            if url.hostname in network.PROBE_HOSTS and not lab.online and url.scheme == "http":
                self.assertFalse(kw["allow_redirects"])
                entry = kw["timeout"] == (3, 5)
                bound = isinstance(session.get_adapter(request.url), direct_network.SourceAddressAdapter)
                role = 0 if entry else 1 if bound else 2
                idx = network.PROBE_HOSTS.index(url.hostname) - int(not entry)
                stage = wire if wire and on_wire else first
                answer = stage[role][idx]
                seen.append((bool(on_wire), role, answer))
                if answer == "up":
                    return response(204)
                if answer == "gateway":
                    return response(502)
                if answer:
                    return response(302, answer)
            return lab.send(session, request, **kw)

        with patch.object(requests.Session, "send", new=send):
            result = lab.tick()
        self.assertEqual(lab.actions[before:], [expected] if expected else [], result.message)
        if wire or expected:
            self.assertEqual({role for late, role, _ in seen if late}, {0, 1, 2})
        if not expected:
            self.assertFalse(result.login_attempted or result.check_uu)
            self.assertEqual(lab.uu_calls, restarts)
        self.assertFalse(lab.violations)
        if spent:
            self.assertEqual(lab.state.journal.load().extra, "spent")

    def test_precise_portals_on_both_paths_and_mixed_answers_at_submission(self):
        for history in ("clean", "spent", "restart"):
            for first, last, action in (
                (ALL_D, None, "dorm"), (ALL_T, None, "ordinary"), (D, None, "dorm"),
                ((ALL_D[0], ALL_D[1], D[2]), None, "dorm"),
                ((ALL_D[0], D[1], ALL_D[2]), None, "dorm"),
                (ALL_D, (ALL_D[0], ALL_D[1], D[2]), "dorm"),
                (ALL_D, (ALL_D[0], D[1], ALL_D[2]), "dorm"),
                ((ALL_D[0], D[1], (DORM, OFFICE)), None, None),
                (ALL_D, (ALL_D[0], D[1], (DORM, UNKNOWN)), None),
                (ALL_D, (ALL_D[0], ALL_D[1], ("gateway", None)), None),
                (((DORM, OFFICE, None), D[1], D[2]), None, None),
                ((D[0], D[1], (OFFICE, OFFICE)), None, None),
                ((T[0], T[1], (DORM, DORM)), None, None),
                ((D[0], (DORM, OFFICE), D[2]), None, None),
                ((D[0], D[1], (DORM, UNKNOWN)), None, None),
                ((D[0], ("up", None), D[2]), None, None),
                (D, (D[0], D[1], (OFFICE, None)), None),
                (T, (T[0], (DORM, None), T[2]), None),
                (D, (D[0], D[1], (UNKNOWN, None)), None),
                (D, T, None), (T, D, None),
                (D, ((DORM, OFFICE, None), D[1], D[2]), None),
                (ALL_D, (ALL_D[0], ALL_D[1], (DORM, "up")), None),
            ):
                with self.subTest(history=history, first=first, last=last):
                    try:
                        self.run_case(first, last, action, spent=history != "clean", restart=history == "restart")
                    finally:
                        self.doCleanups()
