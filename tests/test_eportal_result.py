"""Synthetic ePortal responses, real controller and log. Never authorize UU on a send alone."""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

import requests

from szu_guardian import local_log, network, outage_stats
from szu_guardian.models import ZONE_AUTO, ZONE_DORMITORY


# Only an explicit, consistent acceptance can be credited to the login.
REPLIES = (
    ("unknown", 200, {"result": 0, "msg": "unconfirmed"}),
    ("unavailable", 503, None),
    ("empty", 200, None),
    ("lost", 200, None),
    ("refused", 403, None),
    ("limited", 429, {"result": 1, "msg": "success"}),
    ("duplicate", 200, {"result": 0, "msg": "already online"}),
    ("negative-with-success", 200, {"result": 0, "msg": "success"}),
    ("positive-with-error", 200, {"result": 1, "error": "unknown"}),
    ("unknown-message", 200, {"result": 1, "msg": "unconfirmed"}),
    ("accepted", 200, {"result": 1, "msg": "success"}),
)


class EportalOutcomeTests(TestCase):
    def replay(self, zone, variant, http, body, *, deferred=False, transition=""):
        from test_eportal_limits import EportalLimitTests
        lab, received = EportalLimitTests.portal(
            self, zone, http, "600" if http == 429 else None, body, restored=not deferred)
        portal = requests.Session.send
        ensure = network.NetworkClient.ensure_connected
        results, callback_counts = [], []

        def send(session, request, **kw):
            response = portal(session, request, **kw)
            if variant == "lost" and request.url.startswith(network.DORMITORY_LOGIN_URL):
                raise requests.ReadTimeout("synthetic lost response")
            return response

        def check(client, *args, **kw):
            result = ensure(client, *args, **kw)
            results.append(result)
            return result

        def after_poll(n):
            callback_counts.append(lab.uu_calls)
            if deferred and n == 1:
                lab.online = variant == "accepted"
                lab.direct = lab.app = "ok"
                if transition == "change":
                    lab.adapter = replace(lab.adapter, identity=b"another-adapter")
                elif transition == "unknown":
                    lab.hardware = False
                elif transition == "disabled":
                    lab.config = replace(lab.config, restart_uu_remote=False)
                    lab.store.save(lab.config)
                    lab.controller.update_config(lab.config)
                elif transition == "rebind":
                    lab.controller.network_changed()
                elif transition == "single":
                    lab.app = "timeout"
                elif transition == "account":
                    lab.user = "someone-else"
            elif n == 2:
                lab.hardware = True
                lab.app = "ok"
                lab.user = lab.config.username

        with patch.object(requests.Session, "send", send), patch.object(network.NetworkClient, "ensure_connected", check):
            if transition == "restart":
                lab.run(1, after_poll)
                lab.restart()
                lab.run(2, lambda n: after_poll(n + 1))
            else:
                lab.run(3, after_poll)
        self.assertEqual(len(received), 1)
        self.assertEqual(lab.actions, ["eportal"])
        self.assertEqual(len(results), 3)
        self.assertFalse(lab.challenge_calls or lab.violations)
        first = results[0]
        book = lab.state.journal.load()
        self.assertEqual(len(book.logins), 1)
        return dict(zone=zone, variant=variant, deferred=deferred, confirmed=first.reconnected,
                    connected=first.connected, attempted=first.login_attempted, check_uu=first.check_uu,
                    calls=lab.uu_calls, submitted=len(received), refused=bool(book.refused),
                    limit=round(book.next_login - lab.epoch - received[0], 3),
                    normal_after=results[-1].connected, credited="已自动重连" in lab.summary(),
                    message=first.message, callback_counts=callback_counts,
                    reports=[r.reconnected for r in results])

    def test_acceptance_and_verified_access_are_both_required_in_either_zone(self):
        for zone in (ZONE_DORMITORY, ZONE_AUTO):
            for name, http, body in REPLIES:
                with self.subTest(zone=zone, name=name):
                    try:
                        row = self.replay(zone, name, http, body)
                        ok = name == "accepted"
                        self.assertTrue(row["connected"] and row["attempted"] and row["normal_after"])
                        self.assertEqual(row["confirmed"], ok)
                        self.assertEqual(row["credited"], ok)
                        self.assertEqual(row["check_uu"], ok)
                        self.assertEqual(row["calls"], int(ok))
                        self.assertEqual(row["refused"], name == "refused")
                        if name == "limited":
                            self.assertGreaterEqual(row["limit"], 600)
                        if not ok:
                            self.assertTrue(outage_stats.is_recovery("SUCCESS", row["message"]))
                    finally:
                        self.doCleanups()

    def test_unconfirmed_response_cannot_leave_a_callback_for_the_next_healthy_check(self):
        for zone in (ZONE_AUTO, ZONE_DORMITORY):
            for name, http, body in REPLIES[:4]:
                with self.subTest(zone=zone, name=name):
                    try:
                        row = self.replay(zone, name, http, body, deferred=True)
                        self.assertFalse(row["connected"] or row["check_uu"] or row["confirmed"])
                        self.assertTrue(row["normal_after"])
                        self.assertFalse(row["calls"] or row["credited"])
                    finally:
                        self.doCleanups()

    def test_only_a_confirmed_login_can_queue_one_same_network_check(self):
        for zone in (ZONE_DORMITORY, ZONE_AUTO):
            changes = ("", "change", "unknown", "disabled", "rebind", "restart", "single")
            if zone == ZONE_AUTO:
                changes += ("account",)
            for change in changes:
                with self.subTest(zone=zone, change=change):
                    try:
                        row = self.replay(zone, *REPLIES[-1], deferred=True, transition=change)
                        self.assertFalse(row["connected"] or row["credited"] or any(row["reports"]))
                        self.assertTrue(row["attempted"])
                        self.assertEqual(row["callback_counts"], [0, 0, 0] if change else [0, 1, 1])
                    finally:
                        self.doCleanups()

    def test_quiet_recovery_is_logged_once_without_attributing_it_to_eportal(self):
        from test_eportal_limits import EportalLimitTests
        from test_relogin_outage_stats import ReloginOutageTests, BASE
        for zone in (ZONE_DORMITORY, ZONE_AUTO):
            with self.subTest(zone=zone):
                try:
                    lab, _ = EportalLimitTests.portal(self, zone, 200, None, {"result": 0, "msg": "unconfirmed"},
                                                      restored=True)
                    app = ReloginOutageTests.preview(self, lab)
                    lab.controller.event_callback = lambda e: e.state != "stopped" and app.events.put(e)
                    lab.run(3)
                    app._poll()
                    app.qt.processEvents()
                    entries = local_log.LocalLog(app.local_log.directory).read_entries()
                    self.assertFalse(any("已自动重连" in msg for _, _, msg in entries))
                    successes = [msg for _, level, msg in entries if outage_stats.is_recovery(level, msg)]
                    self.assertEqual(successes, ["国内访问已恢复，未确认本次登录建立了新会话"])
                    daily = outage_stats.compute_day(BASE.date(), entries)
                    self.assertEqual(daily.count, int(zone == ZONE_AUTO))
                    self.assertFalse(lab.uu_calls or daily.longest and daily.longest.ongoing)
                    self.assertEqual(lab.actions, ["eportal"])
                finally:
                    self.doCleanups()
