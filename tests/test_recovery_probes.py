"""Offline ePortal and SRun. Distinguish ordinary, bound and system-proxy sessions."""
from dataclasses import replace
import json
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

from szu_guardian import direct_network, local_log, network, outage_stats, paths
from szu_guardian.models import ZONE_AUTO, ZONE_DORMITORY, ZONE_OFFICE


class PollEvidenceTests(TestCase):
    def world(self, zone, forced):
        from test_eportal_limits import EportalLimitTests
        lab, received = EportalLimitTests.portal(self, zone, 429, "43200", None, restored=True)
        lab.config = replace(lab.config, direct_mode=forced)
        lab.store.save(lab.config)
        lab.config = lab.store.load()
        lab.intercepted, lab.tunnel, lab.ok_delay = True, 0, 0
        lab.entry = False
        lab.requests = []
        portal = requests.Session.send

        def send(session, request, **kw):
            url = urlsplit(request.url)
            bound = isinstance(session.get_adapter(request.url), direct_network.SourceAddressAdapter)
            if url._replace(query="").geturl() == network.DORMITORY_LOGIN_URL:
                self.assertTrue(bound)
                return portal(session, request, **kw)
            if not bound and url.hostname == paths.PORTAL:
                self.assertEqual(url.path, "/cgi-bin/rad_user_info")
                data = lab.status()
                if isinstance(data, Exception):
                    raise data
                response = requests.Response()
                response.status_code = 200
                response._content = ("_(" + json.dumps(data) + ")").encode()
                response._content_consumed = True
                return response
            if url.hostname in network.PROBE_HOSTS:
                ordinary = not bound and not session.proxies
                lab.requests.append("plain" if ordinary else "bound" if bound else "app")
                if lab.entry and url.scheme == "http":
                    return portal(session, request, **kw)
                if ordinary:
                    # trust_env=False does not follow the simulated system proxy.
                    self.assertFalse(session.trust_env)
                    self.assertEqual(kw["timeout"], (3, 5))
                    text, code = lab.web(request, True, timeout=kw["timeout"])
                    response = requests.Response()
                    response.status_code = code
                    response._content, response._content_consumed = text.encode(), True
                    return response
            return lab.send(session, request, **kw)

        self.enterContext(patch.object(requests.Session, "send", send))
        return lab, received

    def trace(self, zone, forced, portal, side, cold):
        from test_relogin_outage_stats import ReloginOutageTests, BASE
        lab, received = self.world(zone, forced)
        app = ReloginOutageTests.preview(self, lab)
        rows = []

        def stats():
            entries = local_log.LocalLog(app.local_log.directory).read_entries()
            daily = outage_stats.compute_day(BASE.date(), entries)
            return (daily.count, int(daily.total_seconds), bool(daily.longest and daily.longest.ongoing),
                    sum(outage_stats.is_recovery(level, message) for _, level, message in entries))

        def poll(at):
            lab.clock.now = at
            lab.requests.clear()
            # The synthetic stop after each poll is not a real user command.
            lab.controller.event_callback = lambda e: e.state != "stopped" and app.events.put(e)
            lab.run(1)
            app._poll()
            app.qt.processEvents()
            app._refresh_stats()
            record = lab.state.journal.load()
            rows.append(dict(t=round(lab.clock(), 3), title=app.status_title.text(),
                             tray=app.tray.toolTip(), stats=stats(), requests=list(lab.requests),
                             remaining=round(record.service_until - lab.wall(), 3),
                             failures=record.failures, wire=len(lab.actions), uu=lab.uu_calls))

        lab.entry = True
        poll(8.124)
        lab.entry = lab.online = False
        lab.direct = lab.app = "timeout"
        start, middle, end = ((627.663, 657.735, 687.735) if zone == ZONE_DORMITORY
                              else (618.886, 649.125, 679.093))
        poll(start)
        if cold:
            lab.restart()
        lab.online = portal == "online"
        lab.auth_error = {"unknown": {"error": "unknown"}, "timeout": requests.Timeout()}.get(portal)
        setattr(lab, side, "ok")
        poll(middle)
        lab.direct = lab.app = "ok"
        poll(end)
        poll(end + 31)
        lab.clock.sleep(600)
        reread = stats()
        self.assertFalse(lab.violations or lab.challenge_calls)
        self.assertEqual(lab.actions, ["eportal"])
        self.assertFalse(lab.uu_calls)
        self.assertEqual(lab.store.load().direct_mode, forced)
        self.assertGreaterEqual(lab.state.journal.load().service_until - lab.epoch, received[0] + 43199.99)
        return rows, reread

    def test_second_outage_overrides_neither_history_nor_an_unbound_success(self):
        for zone, forced, portal in (
            (ZONE_DORMITORY, False, "offline"), (ZONE_DORMITORY, True, "offline"),
            (ZONE_AUTO, True, "unknown"), (ZONE_AUTO, True, "timeout"),
            (ZONE_AUTO, False, "online"), (ZONE_AUTO, True, "offline"),
            (ZONE_AUTO, True, "online"),
        ):
            for side in ("direct", "app"):
                with self.subTest(zone=zone, forced=forced, portal=portal, side=side):
                    try:
                        rows, reread = self.trace(zone, forced, portal, side, side == "direct")
                        first, dark, half, full, stable = rows
                        self.assertEqual(first["failures"], 0)
                        # Automatic mode confirmed a real expiry and a consistent
                        # pair of redirects before the initial ePortal limit.
                        self.assertEqual(first["stats"][0], int(zone == ZONE_AUTO))
                        self.assertTrue(dark["stats"][2])
                        self.assertTrue({"app", "bound"} <= set(half["requests"]), half)
                        self.assertEqual(half["stats"][2:], dark["stats"][2:])
                        title = "直连可用" if side == "direct" else "应用可用"
                        self.assertEqual(half["title"], title)
                        self.assertIn(title, half["tray"])
                        self.assertNotIn("已连接", half["tray"])
                        self.assertTrue({"app", "bound"} <= set(full["requests"]))
                        self.assertEqual(full["title"], "已连接")
                        self.assertEqual(full["stats"][:3], (first["stats"][0] + 1,
                                                            first["stats"][1] + int(full["t"]) - int(dark["t"]),
                                                            False))
                        self.assertEqual(full["stats"], stable["stats"])
                        self.assertEqual(full["stats"], reread)
                    finally:
                        self.doCleanups()

    def test_first_poll_and_expired_limit_use_new_connections_without_changing_the_mode(self):
        for forced in (True, False):
            with self.subTest(forced=forced):
                try:
                    lab, received = self.world(ZONE_DORMITORY, forced)
                    lab.direct = lab.app = "ok"
                    client = lab.controller._client()
                    ok = client.ensure_connected(lab.config)
                    self.assertIn("网络连接正常", ok.message)
                    self.assertEqual(lab.requests.count("app"), len(paths.DOMESTIC))
                    self.assertEqual(bool(client.direct_route), forced)
                    self.assertEqual("plain" in lab.requests, not forced)
                    self.assertFalse(lab.actions or lab.uu_calls)
                    lab.entry = True
                    lab.direct = lab.app = "timeout"
                    lab.tick(100)
                    lab.restart()
                    lab.entry = False
                    lab.direct, lab.app = "ok", "timeout"
                    half = lab.tick(received[0] + 43201)
                    self.assertFalse(half.check_uu or half.reconnected)
                    self.assertEqual(half.app_state, "direct_only")
                    lab.direct, lab.app = "timeout", "ok"
                    other = lab.tick(received[0] + 43240)
                    self.assertEqual(other.app_state, "app_only")
                    self.assertEqual(lab.actions, ["eportal"])
                    lab.entry, lab.app = True, "timeout"
                    self.assertTrue(lab.tick(received[0] + 43290).reconnected)
                    self.assertEqual(lab.actions, ["eportal", "eportal"])
                    self.assertFalse(lab.violations or lab.challenge_calls)
                finally:
                    self.doCleanups()

    def test_unknown_route_cannot_turn_an_ordinary_success_into_recovery(self):
        for zone, forced in ((ZONE_DORMITORY, True), (ZONE_DORMITORY, False),
                             (ZONE_AUTO, False), (ZONE_OFFICE, False)):
            with self.subTest(zone=zone, forced=forced):
                try:
                    lab, _ = self.world(zone, forced)
                    lab.online = True
                    lab.direct = lab.app = "ok"
                    for missing in ("adapter", "gateway"):
                        lab.hardware = missing != "adapter"
                        lab.route_ok = missing != "gateway"
                        result = lab.tick()
                        self.assertFalse(result.check_uu or result.reconnected)
                        self.assertNotIn("网络连接正常", result.message)
                    lab.route_ok = True
                    self.assertIn("网络连接正常", lab.tick().message)
                    self.assertFalse(lab.actions or lab.uu_calls or lab.violations)
                finally:
                    self.doCleanups()

    def test_expired_or_cancelled_health_sample_does_not_keep_a_success_marker(self):
        from guard_lab import Lab
        lab = Lab(self)
        lab.direct = lab.app = "ok"
        check_paths = lab.flow.paths
        def late(*args, **kw):
            report = check_paths(*args, **kw)
            lab.clock.sleep(46)
            return report
        lab.flow.paths = late
        stale = lab.tick()
        lab.flow.paths = check_paths
        lab.before_vote = lambda role: lab.controller.inhibit() if role == "app" else None
        cancelled = lab.tick()
        for result in (stale, cancelled):
            self.assertFalse(result.connected or result.check_uu)
            self.assertNotIn("网络连接正常", result.message)
        self.assertFalse(lab.actions or lab.violations)

    def test_immediate_direct_recheck_cannot_reuse_an_earlier_failed_application_probe(self):
        from guard_lab import Lab
        lab = Lab(self, intercepted=True)
        calls = []
        original = network.NetworkClient.check_connection

        def ordinary(client):
            calls.append(1)
            if len(calls) == 2:
                lab.direct = "ok"
            return original(client)

        with patch.object(network.NetworkClient, "check_connection", ordinary):
            result = lab.tick()
        self.assertEqual(len(calls), 2)
        self.assertEqual(result.app_state, "direct_only")
        self.assertFalse(result.check_uu or lab.actions or lab.state.count)
        self.assertNotIn("网络连接正常", result.message)
