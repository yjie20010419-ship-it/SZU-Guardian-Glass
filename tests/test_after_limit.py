"""Read-only checks after an authentication limit. No OS/network mutations."""
import datetime as dt
from http.client import HTTPConnection as StdlibHTTP
import json
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
from urllib3.connection import HTTPSConnection

from exit_lab import Desktop
from guard_lab import Lab
from szu_guardian import local_log, outage_stats
from szu_guardian.models import ZONE_AUTO, ZONE_DORMITORY

REQUEST_SEND = requests.Session.send


class AfterLimitTests(TestCase):
    def recovery(self, zone, partial, confirmed=True):
        from test_eportal_limits import EportalLimitTests
        from test_relogin_outage_stats import ReloginOutageTests, BASE
        lab, received = EportalLimitTests.portal(self, zone, 429, "600", None)
        portal = requests.Session.send

        def send(session, request, **kw):
            if received and (confirmed or lab.direct == "ok" or lab.app == "ok"):
                return lab.send(session, request, **kw)
            return portal(session, request, **kw)

        self.enterContext(patch.object(requests.Session, "send", send))
        app = ReloginOutageTests.preview(self, lab)
        reads = []
        # Use the actual monitor, log filter, Qt queue and a new log reader.
        # Leave the teaching portal offline after ePortal rate limiting.
        def poll(when):
            lab.online = False
            lab.clock.now = when
            before = len(lab.probe_sessions)
            # The test driver ends each single poll. Its artificial stop
            # would itself end an outage; only deliver actual poll events.
            lab.controller.event_callback = lambda ev: ev.state != "stopped" and app.events.put(ev)
            lab.run(1)
            app._poll()
            app.qt.processEvents()
            app._refresh_stats()
            records = local_log.LocalLog(app.local_log.directory).read_entries()
            daily = outage_stats.compute_day(BASE.date(), records)
            reads.append((daily.count, bool(daily.longest and daily.longest.ongoing),
                          len(lab.probe_sessions) - before))
            return daily

        first = poll(7.079)
        self.assertEqual(lab.actions, ["eportal"])
        initial = int(lab.clock())
        self.assertEqual(first.count, int(confirmed or zone == ZONE_AUTO))
        lab.restart()
        if partial in ("direct", "app"):
            setattr(lab, partial, "ok")
        poll(initial + 30.872)
        lab.direct = lab.app = "ok"
        last = poll(initial + 60.851)
        poll(initial + 90.851)
        self.assertTrue(all(n > 0 for _, _, n in reads), reads)
        self.assertEqual(lab.actions, ["eportal"])
        self.assertFalse(lab.uu_calls or lab.challenge_calls or lab.violations)
        self.assertGreaterEqual(lab.state.journal.load().next_login-lab.epoch, received[0]+599.99)
        lab.clock.sleep(600)
        cold = outage_stats.compute_day(BASE.date(), local_log.LocalLog(app.local_log.directory).read_entries())
        self.assertEqual((cold.count, cold.total_seconds), (last.count, last.total_seconds))
        if confirmed:
            self.assertEqual([r[1] for r in reads], [True, True, False, False])
            self.assertEqual(last.count, 1)
            self.assertEqual(last.longest.end, BASE + dt.timedelta(seconds=initial + 60))
            self.assertEqual(last.total_seconds, initial + 60 - (first.longest.start - BASE).total_seconds())
        else:
            self.assertEqual(cold.count, 0)
        return reads, cold.total_seconds, initial

    def test_half_recovery_does_not_end_the_first_confirmed_dormitory_outage(self):
        for zone, partial, confirmed in (
            (ZONE_DORMITORY, "direct", True), (ZONE_DORMITORY, "app", True),
            (ZONE_AUTO, "direct", True), (ZONE_AUTO, "app", True),
            (ZONE_DORMITORY, "redirect", False),
        ):
            with self.subTest(zone=zone, partial=partial):
                try:
                    self.recovery(zone, partial, confirmed)
                finally:
                    self.doCleanups()

    def test_app_only_at_expiry_vetoes_eportal_until_a_real_new_failure(self):
        from test_eportal_limits import EportalLimitTests
        lab, received = EportalLimitTests.portal(self, ZONE_DORMITORY, 429, "600", None)
        portal = requests.Session.send
        def send(session, request, **kw):
            if received and lab.app == "ok":
                return lab.send(session, request, **kw)
            return portal(session, request, **kw)
        with patch.object(requests.Session, "send", send):
            lab.tick()
            lab.restart()
            lab.app = "ok"
            partial = lab.tick(received[0] + 601)
            self.assertEqual(lab.actions, ["eportal"])
            self.assertFalse(partial.check_uu or partial.reconnected)
            self.assertIn("应用路径通过", partial.message)
            lab.app = "timeout"
            self.assertTrue(lab.tick(received[0] + 660).connected)
            self.assertEqual(lab.actions, ["eportal", "eportal"])
            self.assertFalse(lab.violations or lab.challenge_calls)

    def wire(self, extra, position, status=429):
        # Requests and urllib3 execute the actual HTTPS write path, including
        # their conversion of a nested OSError to a transport exception.
        if extra:
            desk = Desktop(self)
            lab = desk.lab
            desk.on_close = desk.leave_proxy
            desk.after_write = lambda: setattr(lab, "app", "timeout")
        else:
            lab = Lab(self)
        lab.portal_delay = .1
        wire, reads, challenges, blocked = [], [], [], []
        class MemorySocket:
            def getsockname(self):
                return lab.source, 9876

            def getpeername(self):
                return lab.wire_peer, 443

            def settimeout(self, timeout):
                pass

            def close(self):
                pass

            def sendall(self, data):
                raise AssertionError("a protected request reached the memory wire")

        def connect(conn):
            conn.sock = MemorySocket()
            conn.is_verified = True

        def send(session, request, **kw):
            path = urlsplit(request.url).path
            if path == "/cgi-bin/get_challenge":
                challenges.append(lab.clock())
            if (path == "/cgi-bin/srun_portal" and not lab.online
                    and lab.actions.count("logout") == int(extra)+1 and not blocked):
                wire.append(True)
                with (patch.object(HTTPSConnection, "connect", new=connect),
                      patch.object(HTTPSConnection, "send", new=StdlibHTTP.send)):
                    return REQUEST_SEND(session, request, **kw)
            reply = lab.send(session, request, **kw)
            if wire and not blocked and path == "/cgi-bin/rad_user_info":
                reads.append(True)
                if len(reads) == position:
                    blocked.append(lab.clock())
                    reply.status_code = status
                    reply.headers["Retry-After"] = "900"
                    payload = {"msg": "认证失败，登录过于频繁，请12小时后再试"}
                    reply._content = ("_(" + json.dumps(payload) + ")").encode()
            return reply

        with patch.object(requests.Session, "send", new=send):
            lab.run(17 if extra else 6)
            self.assertEqual(len(wire), 1, lab.summary()[-320:])
            self.assertEqual(len(blocked), 1)
            record = lab.state.journal.load()
            self.assertEqual(record.campus, "hold")
            self.assertFalse(record.refused)
            self.assertGreaterEqual(record.service_until-lab.epoch, blocked[0]+43199.99)
            previous = lab.actions.copy()
            self.assertEqual(previous.count("logout"), 1 + int(extra))
            self.assertEqual(previous.count("login"), int(extra))
            lab.restart()
            lab.tick(blocked[0] + 600)
            lab.tick(blocked[0] + 43190)
            self.assertEqual(lab.actions, previous)
            self.assertFalse(lab.uu_calls or lab.violations)
            self.assertFalse([when for when in challenges if when >= blocked[0]], challenges)
            return blocked[0], challenges, previous, record.service_until-lab.epoch

    def test_limit_inside_both_paired_wire_guards_stops_challenge_preparation(self):
        for extra, position, status in ((False, 1, 429), (False, 2, 429), (False, 2, 200),
                                        (True, 1, 429), (True, 2, 429)):
            with self.subTest(extra=extra, position=position, status=status):
                try:
                    self.wire(extra, position, status)
                finally:
                    self.doCleanups()

    def test_only_transient_presend_failure_may_retry_challenge(self):
        for mode in ("retry", "lost-no-effect"):
            with self.subTest(mode=mode):
                try:
                    lab = Lab(self)
                    if mode != "retry":
                        lab.login = mode
                    def send(session, request, **kw):
                        reply = lab.send(session, request, **kw)
                        if (mode == "retry" and not lab.online and lab.after_logout_preparations == 1
                                and urlsplit(request.url).path == "/cgi-bin/get_challenge"):
                            raise requests.Timeout("synthetic challenge timeout")
                        return reply
                    with patch.object(requests.Session, "send", new=send):
                        lab.run(6)
                        lab.restart()
                        lab.run(2)
                    self.assertEqual(lab.after_logout_preparations, 2 if mode == "retry" else 1)
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"])
                    self.assertFalse(lab.uu_calls or lab.violations)
                finally:
                    self.doCleanups()
