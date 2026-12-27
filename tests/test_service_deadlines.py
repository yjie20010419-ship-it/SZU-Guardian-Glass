"""Synthetic rate replies at each authentication stage, including real wire callbacks."""
import datetime as dt
from dataclasses import replace
import json
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib3.exceptions import ProtocolError

import requests

from guard_lab import Lab
from szu_guardian.models import ZONE_AUTO, ZONE_DORMITORY
from szu_guardian.srun import login_reply


class ServiceDeadlines(TestCase):
    def teaching(self, stage, code, header, payload, seconds):
        lab = Lab(self)
        at_wire = []
        if stage == "wire":
            lab.config = replace(lab.config, zone=ZONE_AUTO)
            lab.store.save(lab.config)
            lab.before_ordinary = lambda: at_wire.append(True)
        if stage in ("ordinary", "challenge", "status", "wire"):
            lab.online = False
        lab.portal_delay = .4
        lab.ordinary = {"error": "ok"} if not lab.online else {"error": "ip_already_online_error"}
        replies = []

        def send(session, request, **kw):
            result = lab.send(session, request, **kw)
            name = urlsplit(request.url).path.rsplit("/", 1)[-1]
            actual = {"rad_user_info": "status", "get_challenge": "challenge"}.get(name)
            if name == "srun_portal":
                actual = lab.actions[-1]
            if actual == "status" and at_wire:
                actual = "wire"
            if replies or actual != stage:
                return result
            replies.append(lab.clock())
            if stage == "ordinary":
                lab.online = False
                lab.direct = lab.app = "timeout"
            result.status_code = code
            if header:
                result.headers["Retry-After"] = header
            result._content = (b"invalid" if payload is None else
                               ("_(" + json.dumps(payload) + ")").encode())
            return result

        with patch.object(requests.Session, "send", new=send):
            for _ in range(10):
                decision = lab.tick()
                if replies:
                    break
                lab.clock.sleep(lab.state.check_delay(45))
        self.assertEqual(len(replies), 1)
        self.assertFalse(decision.connected or decision.check_uu or lab.uu_calls)
        self.assertEqual(lab.actions, {
            "status": [], "wire": [], "challenge": [], "ordinary": ["ordinary"], "refresh": ["refresh"],
            "logout": ["refresh", "logout"], "login": ["refresh", "logout", "login"],
        }[stage])
        before = lab.actions.copy()
        mark = lab.state.journal.load()
        self.assertFalse(mark.refused)
        deadline = replies[0] + seconds
        self.assertGreaterEqual(max(mark.service_until, mark.next_login) - lab.epoch, deadline - .001)
        lab.restart()
        lab.tick(deadline - 70)
        self.assertEqual(lab.actions, before)
        self.assertFalse(lab.uu_calls)
        lab.tick(deadline + 1)
        if stage in ("ordinary", "challenge", "status", "wire"):
            self.assertEqual(lab.actions, before + ["ordinary"])
        else:
            # A deadline never authorises replays of a logout or paired login.
            self.assertEqual(lab.actions, before)
        self.assertFalse(lab.violations)
        return replies[0], [t for t, event in lab.log if event == "ordinary"], mark

    def test_longest_instruction_survives_all_stages_and_reopen(self):
        for phase in ("ordinary", "status", "wire", "challenge", "refresh", "logout", "login"):
            for status, header, minutes in ((429, "", 20), (429, "900", 20), (200, "1200", 12)):
                with self.subTest(phase=phase, status=status, header=header):
                    try:
                        self.teaching(phase, status, header, {"error": "fail", "msg": f"请在{minutes}分钟后重试"},
                                      1200)
                    finally:
                        self.doCleanups()

    def test_confirmed_http_limit_outweighs_body_failure_or_broken_jsonp(self):
        from test_eportal_limits import EportalLimitTests
        for zone in ("teaching", "dormitory"):
            for code, header, body, delay in (
                (429, "", {"result": 0, "msg": "认证失败，登录过于频繁，请12小时后再试"}, 43200),
                (429, "900", {"result": 0, "message": "认证失败，登录过于频繁，请12小时后再试"}, 43200),
                (429, "", {"result": 0, "msg": "登录过于频繁，请12小时后再试"}, 43200),
                (200, "900", {"result": 0, "msg": "认证失败，登录过于频繁，请12小时后再试"}, 43200),
                (429, "1200", None, 1200),
                (429, "", None, 600),
                (200, "1200", {"error": "ok", "msg": "请在12分钟后重试"}, 1200),
            ):
                with self.subTest(zone=zone, status=code, header=header, delay=delay):
                    try:
                        if zone == "teaching":
                            self.teaching("ordinary", code, header, body, delay)
                        else:
                            t = EportalLimitTests()
                            self.addCleanup(t.doCleanups)
                            t.delayed(ZONE_DORMITORY, code, header or None, body, delay, True)
                    finally:
                        self.doCleanups()
        for message in ("认证失败", "authentication failed", "密码错误，请60秒后重试"):
            self.assertTrue(login_reply({"error_msg": message}).rejected)

    def test_logout_entry_limit_precedes_transport_wrapping_and_does_not_charge_a_logout(self):
        lab = Lab(self)
        lab.arm()
        waiting, replies = [], []
        lab.before_wire = lambda step: waiting.append(step)

        def send(session, request, **kw):
            path = urlsplit(request.url).path
            try:
                reply = lab.send(session, request, **kw)
            except OSError as exc:
                if path == "/cgi-bin/srun_portal":
                    raise requests.ConnectionError(ProtocolError("wrapped", exc)) from exc
                raise
            if waiting and path in ("/", "/index_1.html"):
                replies.append(lab.clock())
                reply.status_code = 429
                reply.headers["Retry-After"] = "900"
                reply._content = ("_(" + json.dumps({"msg": "请在20分钟后重试"}) + ")").encode()
            return reply
        with patch.object(requests.Session, "send", new=send):
            lab.tick()
        self.assertEqual(waiting, ["logout"])
        self.assertEqual(len(replies), 1)
        record = lab.state.journal.load()
        self.assertEqual(lab.actions, ["refresh"])
        self.assertEqual(record.campus, "ready")
        self.assertFalse(record.refused or lab.uu_calls or record.campus_until)
        self.assertGreaterEqual(record.next_login - lab.epoch, replies[0] + 1199.99)
        lab.restart()
        lab.tick(replies[0] + 1000)
        self.assertEqual(lab.actions, ["refresh"])

    def test_healthy_unrelated_message_and_header_alone_do_not_impose_a_limit(self):
        lab = Lab(self)
        lab.online = False
        lab.ordinary = {"error": "ok", "message": "已登录 1200 秒"}
        def send(session, request, **kw):
            reply = lab.send(session, request, **kw)
            reply.headers["Retry-After"] = "43200"
            return reply
        with patch.object(requests.Session, "send", new=send):
            result = lab.tick()
        self.assertTrue(result.connected)
        self.assertEqual(lab.actions, ["ordinary"])
        self.assertFalse(lab.state.journal.load().service_until)

    def test_count_explicit_dormitory_loss_from_first_verified_failure(self):
        from test_eportal_limits import EportalLimitTests
        from test_relogin_outage_stats import ReloginOutageTests, BASE
        from szu_guardian import local_log, outage_stats
        for duration, confirmed in ((30, True), (60, True), (30, False), (60, False)):
            with self.subTest(duration=duration, confirmed=confirmed):
                try:
                    lab, received = EportalLimitTests.portal(self, ZONE_DORMITORY, 429, "600", None)
                    # The first HTTP probes agree on the known ePortal.
                    # After the 429 either both paths time out, or there
                    # are still just redirects and no confirmed outage.
                    send_portal = requests.Session.send
                    def send(session, request, **kwargs):
                        if confirmed and received:
                            return lab.send(session, request, **kwargs)
                        return send_portal(session, request, **kwargs)
                    self.enterContext(patch.object(requests.Session, "send", send))
                    app = ReloginOutageTests.preview(self, lab)
                    start, polls = [], []
                    def step(delay):
                        app._poll()
                        app.qt.processEvents()
                        if not start:
                            start.append(int(lab.clock()))
                        polls.append(delay)
                        elapsed = len(polls) * 30
                        if elapsed > duration:
                            return "stop"
                        lab.clock.now = start[0] + elapsed
                        if elapsed == duration:
                            lab.direct = lab.app = "ok"
                        return "manual"
                    lab.controller._wait_until_next_check = step
                    lab.controller._run_loop(replace(lab.config))
                    data = local_log.LocalLog(app.local_log.directory).read_entries()
                    stats = outage_stats.compute_day(BASE.date(), data)
                    if confirmed:
                        self.assertEqual((stats.count, stats.total_seconds), (1, duration))
                        self.assertEqual(stats.longest.start, BASE + dt.timedelta(seconds=start[0]))
                        self.assertFalse(stats.longest.ongoing)
                    else:
                        self.assertEqual((stats.count, stats.total_seconds), (0, 0))
                    self.assertFalse(lab.uu_calls)
                    self.assertEqual(lab.actions, ["eportal"])
                    self.assertGreaterEqual(lab.state.journal.load().next_login-lab.epoch, received[0]+599.99)
                finally:
                    self.doCleanups()
