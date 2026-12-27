"""Only synthetic HTTP replies. Exercise the ordinary ePortal wire gate and journal."""
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

from guard_lab import Lab
from szu_guardian.models import ZONE_AUTO, ZONE_DORMITORY
from szu_guardian.network import DORMITORY_LOGIN_URL, PROBE_HOSTS


class EportalLimitTests(TestCase):
    def portal(self, zone, status, retry_after, payload, *, restored=False):
        lab = Lab(self)
        lab.config = replace(lab.config, zone=zone, restart_uu_remote=True)
        lab.store.save(lab.config)
        lab.online = False
        lab.direct = lab.app = "timeout"
        received = []

        def send(session, request, **kw):
            url = urlsplit(request.url)
            self.assertFalse(kw["allow_redirects"])
            if lab.direct != "ok" and url.hostname in PROBE_HOSTS and url.scheme == "http":
                reply = requests.Response()
                reply.status_code = 302
                reply.headers["Location"] = DORMITORY_LOGIN_URL
                reply._content, reply._content_consumed = b"", True
                return reply
            if url._replace(query="").geturl() != DORMITORY_LOGIN_URL:
                return lab.send(session, request, **kw)
            adapter = session.get_adapter(request.url)
            cls = adapter.poolmanager.pool_classes_by_scheme["http"].ConnectionCls
            conn = cls(url.hostname, port=url.port)
            conn.sock = SimpleNamespace(getsockname=lambda: (lab.source, 60000),
                                        getpeername=lambda: (url.hostname, url.port))
            conn.send(("GET " + request.path_url + " HTTP/1.1\r\n\r\n").encode("ascii"))
            lab.record("eportal")
            first = not received
            lab.clock.sleep(1.7)
            received.append(lab.clock())
            reply = requests.Response()
            reply.status_code = status if first else 200
            if first and retry_after is not None:
                reply.headers["Retry-After"] = retry_after
            if restored or not first or payload == {"result": 1} and status == 200:
                lab.online = True
                lab.direct = lab.app = "ok"
            body = payload if first else {"result": 1}
            reply._content = b"" if body is None else ("callback(" + json.dumps(body) + ")").encode()
            reply._content_consumed = True
            return reply

        self.enterContext(patch.object(requests.Session, "send", new=send))
        return lab, received

    def delayed(self, zone, status, header, body, seconds, cold):
        lab, received = self.portal(zone, status, header, body)
        outcome = lab.tick()
        self.assertEqual(lab.actions, ["eportal"])
        deadline = received[0] + seconds
        record = lab.state.journal.load()
        self.assertGreaterEqual(max(record.next_login, record.service_until) - lab.epoch, deadline - .001)
        self.assertEqual(len(record.logins), 1)
        self.assertFalse(record.refused or outcome.check_uu or outcome.connected)
        self.assertIn("限流", outcome.message)
        self.assertIn(str(seconds), outcome.message)
        self.assertNotIn("已接受", outcome.message)
        if cold:
            lab.restart()
        lab.tick(received[0] + 72)
        lab.clock.now = deadline - 30
        # Immediate check and protected manual entry use the normal monitor.
        ctl = lab.controller
        with patch.object(ctl, "_thread", SimpleNamespace(is_alive=lambda: True)):
            self.assertNotIn("已请求", ctl.request_relogin())
            ctl.check_now()
            self.assertTrue(ctl._wake_event.is_set())
            lab.run(1)
        self.assertEqual(lab.actions, ["eportal"])
        self.assertFalse(lab.uu_calls or lab.state.journal.load().refused)
        self.assertTrue(lab.tick(deadline + 1).connected)
        self.assertEqual(lab.actions, ["eportal", "eportal"])
        self.assertFalse(lab.violations or lab.challenge_calls or lab.state.journal.load().campus_until)

    def test_http_and_body_limits_precede_success_and_survive_restart(self):
        for zone in (ZONE_AUTO, ZONE_DORMITORY):
            for cold in (True, False):
                for status, header, body, delay in (
                    (429, "43200", None, 43200),
                    (429, "600", {"result": 1, "msg": "success"}, 600),
                    (200, None, {"result": 0, "msg": "登录请求次数超限，请600秒后再试"}, 600),
                    (200, None, {"result": 1, "msg": "登录请求过快，请12小时后再试"}, 43200),
                ):
                    with self.subTest(zone=zone, cold=cold, http=status, seconds=delay):
                        try:
                            self.delayed(zone, status, header, body, delay, cold)
                        finally:
                            self.doCleanups()

    def test_invalid_or_absent_header_keeps_minimum_and_longer_instruction_wins(self):
        for header, body, delay in (
            (None, None, 600), ("-1", None, 600), ("invalid", None, 600),
            ("30", None, 600), ("600", {"message": "请求频率超限，请12小时后再试"}, 43200),
        ):
            with self.subTest(header=header):
                try:
                    self.delayed(ZONE_AUTO, 429, header, body, delay, True)
                finally:
                    self.doCleanups()

    def test_simultaneous_recovery_never_promotes_a_limited_reply_to_login_or_uu(self):
        for zone in (ZONE_AUTO, ZONE_DORMITORY):
            for status in (429, 200):
                with self.subTest(zone=zone, status=status):
                    try:
                        body = {"result": 1, "msg": "success"}
                        if status == 200:
                            body["message"] = "登录请求次数超限，请12小时后再试"
                        lab, received = self.portal(zone, status, "43200" if status == 429 else None,
                                                    body, restored=True)
                        lab.run(2)
                        self.assertEqual(lab.actions, ["eportal"])
                        self.assertFalse(lab.uu_calls)
                        self.assertIn("网络连接正常", lab.summary())
                        self.assertIn("认证服务限流，未确认登录", lab.summary())
                        self.assertNotIn("已自动重连", lab.summary())
                        self.assertNotIn("已接受登录", lab.summary())
                        deadline = received[0] + 43200
                        self.assertGreaterEqual(lab.state.journal.load().service_until - lab.epoch,
                                                deadline - .001)
                        lab.online = False
                        lab.direct = lab.app = "timeout"
                        lab.tick(received[0] + 600)
                        lab.restart()
                        lab.tick(deadline - 90)
                        self.assertEqual(lab.actions, ["eportal"])
                        self.assertTrue(lab.tick(deadline + 1).connected)
                        self.assertEqual(lab.actions, ["eportal", "eportal"])
                    finally:
                        self.doCleanups()

    def test_unexpired_deadline_is_never_shortened_by_a_shorter_followup(self):
        lab, received = self.portal(ZONE_AUTO, 429, "43200", None)
        lab.tick()
        lab.clock.sleep(10)
        lab.state.defer_auth(600)
        deadline = received[0] + 43200
        self.assertGreaterEqual(lab.state.journal.load().service_until - lab.epoch, deadline - .001)
        lab.restart()
        lab.tick(deadline - 100)
        self.assertEqual(lab.actions, ["eportal"])

    def test_retry_after_date_and_numeric_forms(self):
        from szu_guardian.srun import retry_after_seconds
        headers = {"Date": "Tue, 07 Jan 2025 13:00:00 GMT"}
        for value, seconds in (("Tue, 07 Jan 2025 13:15:00 GMT", 900), ("1", 1),
                               ("invalid", 0), ("-1", 0), ("", 0)):
            self.assertEqual(retry_after_seconds(SimpleNamespace(headers={**headers, "Retry-After": value})),
                             seconds)

    def test_auto_offline_report_with_both_paths_up_does_not_reopen_a_qt_outage(self):
        from test_relogin_outage_stats import ReloginOutageTests, BASE
        from szu_guardian import local_log, outage_stats

        for case in ("header", "supplement", "accepted", "no_outage"):
            with self.subTest(reply=case):
                try:
                    limited = case in ("header", "supplement")
                    payload = {"result": 1, "msg": "success"}
                    if case == "supplement":
                        payload.update(message="登录请求次数超限，请600秒后再试")
                    lab, received = self.portal(ZONE_AUTO, 429 if case == "header" else 200,
                                                "600" if case == "header" else None, payload, restored=True)
                    if case == "no_outage":
                        lab.direct = lab.app = "ok"
                    app = ReloginOutageTests.preview(self, lab)
                    snapshots = []

                    def observe(_):
                        # Keep the offline identity reply even after domestic
                        # connectivity returns, with no prior proxy incident.
                        lab.online = False
                        app._poll()
                        app.qt.processEvents()
                        app._refresh_stats()
                        log = local_log.LocalLog(app.local_log.directory)
                        stats = outage_stats.compute_day(BASE.date(), log.read_entries())
                        snapshots.append((stats.count, bool(stats.longest and stats.longest.ongoing)))

                    lab.run(4, observe)
                    expected = int(case != "no_outage")
                    self.assertEqual(snapshots, [(expected, False)] * 4)
                    self.assertEqual(lab.actions, ["eportal"] * expected)
                    self.assertEqual(lab.uu_calls, int(case == "accepted"))
                    if case == "no_outage":
                        self.assertFalse(any("认证已失效" in msg for *_, msg in app.local_log.read_entries()))
                        lab.restart()
                        lab.direct = lab.app = "timeout"
                        # Drain each synthetic event at its own clock time.
                        # The start and the recovery must not collapse to a
                        # zero-duration interval at the end of this poll.
                        def receive(event):
                            app.events.put(event)
                            app._poll()
                        lab.controller.event_callback = receive
                        start = int(lab.clock())
                        lab.run(4, observe)
                        self.assertEqual(snapshots[4:], [(1, False)] * 4)
                        self.assertEqual(lab.actions, ["eportal"])
                        self.assertEqual(lab.uu_calls, 1)
                        lab.clock.sleep(600)
                        records = local_log.LocalLog(app.local_log.directory).read_entries()
                        stats = outage_stats.compute_day(BASE.date(), records)
                        self.assertEqual(stats.count, 1)
                        self.assertGreater(stats.total_seconds, 0)
                        self.assertEqual((stats.longest.start - BASE).total_seconds(), start)
                        confirmed = [at for at, level, msg in records
                                     if level == "SUCCESS" and "已自动重连" in msg]
                        self.assertEqual(confirmed, [stats.longest.end])
                    if limited:
                        lab.restart()
                        lab.controller.event_callback = app.events.put
                        lab.clock.now = received[0] + 150
                        lab.direct = lab.app = "timeout"
                        lab.run(2, observe)
                        self.assertEqual(snapshots[-2:], [(2, True)] * 2)
                        self.assertEqual(lab.actions, ["eportal"])
                        self.assertFalse(lab.uu_calls)
                        self.assertTrue(lab.tick(received[0] + 601).connected)
                        self.assertEqual(lab.actions, ["eportal", "eportal"])
                finally:
                    self.doCleanups()

    def test_success_and_transient_non_limit_do_not_inherit_a_service_limit(self):
        for zone in (ZONE_AUTO, ZONE_DORMITORY):
            for status in (200, 502):
                with self.subTest(zone=zone, status=status):
                    try:
                        lab, received = self.portal(zone, status, None, {"result": 1} if status == 200 else None)
                        result = lab.tick()
                        self.assertEqual(lab.actions, ["eportal"])
                        self.assertEqual(result.connected, status == 200)
                        book = lab.state.journal.load()
                        self.assertFalse(book.service_until or book.refused)
                        self.assertLess(book.next_login - lab.epoch - received[0], 600)
                        self.assertNotIn("限流", result.message)
                    finally:
                        self.doCleanups()
