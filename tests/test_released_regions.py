"""A spent FlClash round cannot authorise a second region or reuse an old outage."""
from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

from exit_lab import Desktop
from szu_guardian import network
from szu_guardian.models import ZONE_AUTO

DONE = ["refresh", "logout", "login", "close", "manual-off"]


class RegionTests(TestCase):
    def test_both_regions_and_https_fallback_are_rechecked_before_and_at_the_wire(self):
        cases = ("mixed", "mixed-live", "mixed-live-restart", "https-good", "dorm", "office",
                 "partial", "blip", "mixed-after-dorm", "late-dorm", "late-office")
        for mode in cases:
            with self.subTest(mode=mode):
                try:
                    d = Desktop(self)
                    lab = d.lab
                    lab.config = replace(lab.config, zone=ZONE_AUTO)
                    lab.store.save(lab.config)
                    d.on_close = d.leave_proxy
                    def recovered():
                        lab.online = False
                        lab.direct = lab.app = "ok"
                    d.after_write = recovered
                    app = None
                    if mode.startswith("mixed-"):
                        from test_relogin_outage_stats import ReloginOutageTests
                        app = ReloginOutageTests.preview(self, lab)
                    def poll(_):
                        if app:
                            app._poll()
                            app._refresh_stats()
                    lab.run(8, poll)
                    self.assertEqual(lab.actions, DONE)
                    self.assertEqual(lab.state.journal.load().extra, "spent")
                    lab.clock.sleep(800)
                    if mode.endswith("restart"):
                        lab.restart()
                        lab.controller.event_callback = app.events.put
                    lab.ordinary = {"error": "ok"}
                    lab.direct = lab.app = "timeout"
                    if mode in ("mixed-live", "mixed-live-restart", "mixed-after-dorm", "https-good", "blip"):
                        lab.direct = lab.app = "ok"
                    if mode == "partial":
                        lab.app = "ok"
                    if mode == "late-office":
                        lab.before_ordinary = recovered
                    hits = []
                    stage = []
                    def send(session, request, **kwargs):
                        url = urlsplit(request.url)
                        if request.url.startswith(network.DORMITORY_LOGIN_URL):
                            stage.append(True)
                            adapter = session.get_adapter(request.url)
                            cls = adapter.poolmanager.pool_classes_by_scheme["http"].ConnectionCls
                            conn = cls(url.hostname, port=url.port)
                            conn.sock = SimpleNamespace(getsockname=lambda: (lab.source, 60000),
                                                        getpeername=lambda: (url.hostname, url.port))
                            if mode == "late-dorm":
                                recovered()
                            conn.send(("GET " + request.path_url + " HTTP/1.1\r\n\r\n").encode("ascii"))
                            lab.record("dorm")
                            lab.direct = lab.app = "ok"
                            return reply(200, b'callback({"result":1})')
                        if (url.hostname in network.PROBE_HOSTS and kwargs["timeout"] == (3, 5)
                                and mode not in ("office", "late-office") and "dorm" not in lab.actions):
                            index = network.PROBE_HOSTS.index(url.hostname)
                            if index == 0 and url.scheme == "http":
                                hits.append("dorm")
                                return reply(302, location=network.DORMITORY_LOGIN_URL)
                            if mode.startswith("mixed") or mode == "https-good":
                                if index == 1 and (url.scheme == "http" or mode != "https-good"):
                                    hits.append("campus-" + url.scheme)
                                    return reply(302, location="https://net.szu.edu.cn")
                                if index == 2 and mode != "mixed":
                                    hits.append("success")
                                    return reply(204)
                        return lab.send(session, request, **kwargs)
                    def reply(code, body=b"", location=""):
                        r = requests.Response()
                        r.status_code, r._content, r._content_consumed = code, body, True
                        if location:
                            r.headers["Location"] = location
                        return r
                    prior = len(lab.probes)
                    with patch.object(requests.Session, "send", new=send):
                        result = lab.tick()
                        if mode.startswith("mixed"):
                            self.assertTrue({"campus-http", "campus-https", "dorm"} <= set(hits))
                            if mode != "mixed":
                                self.assertIn("success", hits)
                                self.assertTrue(result.connected)
                            lab.run(8, poll)
                            if app:
                                from test_relogin_outage_stats import BASE, outage_stats
                                self.assertNotIn("仍未恢复", app.stats_today.text())
                                self.assertEqual(outage_stats.compute_day(
                                    BASE.date(), app.local_log.read_entries()).count, 1)
                    actions = DONE + {"dorm": ["dorm"], "office": ["ordinary"]}.get(mode, [])
                    self.assertEqual(lab.actions, actions, lab.summary()[-300:])
                    self.assertEqual(bool(stage), mode in ("dorm", "late-dorm"))
                    self.assertEqual({row[0] for row in lab.probes[prior:]}, {"app", "direct"})
                    self.assertFalse(lab.uu_calls)
                    if mode not in ("dorm", "office"):
                        self.assertFalse(result.check_uu)
                        self.assertFalse(result.login_attempted)
                finally:
                    self.doCleanups()
