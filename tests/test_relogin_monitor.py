"""Reachability through the real monitor and button. No network or credentials."""
import threading
import unittest

import requests

from guard_lab import Lab, HardStop
from szu_guardian import paths

REFRESH = ["refresh"]
REPAIR = REFRESH + ["logout", "login"]


class MonitorRecoveryTests(unittest.TestCase):
    def test_pair_is_eligible_even_at_existing_three_refresh_cap(self):
        lab = Lab(self)
        lab.config.relogin = False
        lab.store.save(lab.config)
        lab.run(10)
        self.assertEqual(lab.actions, REFRESH * 2)
        lab.clock.sleep(1850)
        lab.config.relogin = True
        lab.store.save(lab.config)
        lab.run(3)
        self.assertEqual(lab.actions, REFRESH * 3)
        self.assertIn("6 小时 3 次", lab.state.blocked(True))
        lab.clock.sleep(20)
        lab.run(2)
        self.assertEqual(lab.actions, REFRESH * 3 + ["logout", "login"])
        self.assertEqual(len(lab.state.journal.load().logins), 4)

    def test_one_submitted_duplicate_three_failed_reads_then_one_pair(self):
        lab = Lab(self, intercepted=True)
        self.assertIs(lab.config.relogin, True)
        seen = []

        def observe(_):
            if lab.state.duplicates == 1:
                seen.append((lab.state.blocked(True), lab.state.armed, lab.state.journal.load()))

        lab.run(29, observe)
        self.assertEqual(lab.actions, REPAIR)
        self.assertEqual([t for t, action in lab.log if action in REPAIR], [60, 94, 95])
        self.assertEqual(len(seen), 1)
        self.assertIn("冷却中", seen[0][0])
        self.assertFalse(seen[0][1])  # needs a later check
        self.assertEqual(len(seen[0][2].all_refreshes), 1)
        self.assertEqual(lab.gate, 2)
        self.assertEqual(lab.called_cli, 4)
        self.assertEqual(lab.uu_calls, 0)
        result = lab.summary()
        self.assertIn("已确认本机新会话，国内直连与应用均已恢复", result)
        self.assertIn("卫士未改代理", result)
        record = lab.state.journal.load()
        self.assertEqual(record.campus, "ready")
        self.assertEqual(len(record.logins), 2)
        self.assertEqual(len(record.all_refreshes), 1)
        self.assertGreater(record.campus_until, lab.wall())
        events = [action for _, action in lab.log]
        after = events[events.index("logout") + 1:]
        self.assertTrue(all(v == "read-offline" for v in after[:after.index("login")]))
        self.assertGreaterEqual(after.index("login"), 2)
        for provider in paths.DOMESTIC:
            for route in ("direct", "app"):
                self.assertTrue(any((role, scheme, host) == (route, "https", provider) and now > 95
                                    for role, scheme, host, now in lab.probes))
        text = result + repr(lab.config) + lab.disk.read_text() + lab.store.path.read_text()
        for private in (lab.user, lab.config.password, lab.source, lab.wire_peer, lab.gateway, "fixture-token",
                        "SECRET_LABEL", "fixture-private", "password=", "chksum=", "ac_id="):
            self.assertNotIn(private, text)

    def test_timeout_costs_and_monitor_interval_do_not_starve_the_pair(self):
        for interval in (1, 3, 5):
            with self.subTest(interval=interval):
                lab = Lab(self, intercepted=True)
                lab.config.interval_minutes = interval
                lab.store.save(lab.config)
                lab.delay = 3
                lab.run(36)
                self.assertEqual(lab.actions, REPAIR)
                times = [t for t, action in lab.log if action in REPAIR]
                self.assertGreaterEqual(times[0], 60)
                self.assertGreaterEqual(times[1] - times[0], 20 + 2 + 4 + 8)
                self.assertGreaterEqual(times[2] - times[1], 1)
                self.assertLess(times[2] + 60, 300)
                self.doCleanups()

    def test_explicit_off_preserves_normal_login_and_never_logs_out(self):
        lab = Lab(self)
        lab.config.relogin = False
        lab.store.save(lab.config)
        lab.run(35)
        self.assertEqual(lab.actions, REFRESH * 3)
        self.assertEqual(lab.called_cli, 0)
        lab.clock.sleep(4000)
        lab.online = False
        lab.ordinary = {"error": "ok"}
        self.assertTrue(lab.tick().connected)
        self.assertEqual(lab.actions, REFRESH * 3 + ["ordinary"])

    def test_expired_fast_path_preserved_with_proxy_and_uu(self):
        lab = Lab(self, intercepted=True)
        lab.online = False
        lab.ordinary = {"error": "ok"}
        result = lab.tick()
        self.assertTrue(result.connected)
        self.assertTrue(result.reconnected)
        self.assertEqual(lab.actions, ["ordinary"])
        self.assertEqual(lab.gate, 0)
        self.assertEqual(lab.state.duplicates, 0)

    def test_response_lost_at_each_step_does_not_resend(self):
        lab = Lab(self, intercepted=True)
        lab.logout, lab.login = "lost", "lost"
        lab.run(31)
        self.assertEqual(lab.actions, REPAIR)
        self.assertIn("注销结果不明", lab.summary())
        self.assertIn("登录结果不明", lab.summary())
        self.assertIn("已确认本机新会话", lab.summary())
        self.assertEqual(lab.state.journal.load().campus, "ready")

    def test_no_logout_when_only_preflight_reports_already_online(self):
        lab = Lab(self)
        lab.challenge_error = {"error": "ip_already_online_error"}
        lab.run(30)
        self.assertEqual(lab.challenge_calls, 3)
        self.assertEqual(lab.actions, [])
        self.assertEqual(lab.state.duplicates, 0)
        self.assertEqual(len(lab.state.journal.load().refreshes), 3)

    def test_only_exact_duplicate_response_can_count(self):
        lab = Lab(self)
        lab.ordinary = {"error": "ok", "suc_msg": "并非已在线，请检查"}
        lab.run(32)
        self.assertEqual(lab.actions, REFRESH * 3)
        self.assertEqual(lab.state.duplicates, 0)

    def test_manual_clicks_share_the_monitor_worker_and_cannot_bypass(self):
        lab = Lab(self)
        ctl = lab.controller
        requests_made = []
        checks = 0

        def advance(delay):
            nonlocal checks
            checks += 1
            if checks == 1:
                requests_made.append(ctl.request_relogin())
            if lab.state.duplicates == 1:
                requests_made.append(ctl.request_relogin())  # still within final delay
                lab.clock.sleep(60)
                requests_made.extend(ctl.request_relogin() for _ in range(8))
                return "manual"
            if "login" in lab.actions or checks >= 35:
                return "stop"
            lab.clock.sleep(delay)
            return "interval"

        ctl._wait_until_next_check = advance
        ctl.start(lab.config)
        ctl._thread.join(25)
        self.assertFalse(ctl.running)
        self.assertEqual(lab.actions, REPAIR)
        self.assertEqual(sum("已请求受保护重登" in msg for msg in requests_made), 1)
        self.assertEqual(sum("需先确认持续断网" in msg for msg in requests_made), 2)
        self.assertEqual(lab.summary().count("手动请求已进入本轮安全复核"), 1)

    def test_competing_checks_do_not_submit_and_pause_cancels_at_wire(self):
        lab = Lab(self)
        lab.arm()
        parked, release = threading.Event(), threading.Event()

        def park(_):
            parked.set()
            if not release.wait(6):
                raise AssertionError("simulated TLS gate stalled")

        lab.before_wire = park
        t = threading.Thread(target=lab.tick)
        t.start()
        try:
            self.assertTrue(parked.wait(6))
            for _ in range(3):
                self.assertIn("检测已在进行", lab.tick().message)
            lab.controller.stop()
        finally:
            release.set()
            t.join(6)
        self.assertFalse(t.is_alive())
        self.assertEqual(lab.actions, REFRESH)
        self.assertEqual(lab.state.journal.load().campus, "ready")
        self.assertEqual(lab.state.journal.record.campus_until, 0)  # no logout on wire

    def test_offline_not_confirmed_or_limited_never_submits_login(self):
        for mode in ("still", "unknown", "limited"):
            with self.subTest(mode=mode):
                lab = Lab(self)
                lab.logout = mode
                lab.arm()
                result = lab.tick()
                self.assertFalse(result.connected)
                self.assertEqual(lab.actions, REFRESH + ["logout"])
                self.assertNotEqual(lab.state.journal.load().campus, "ready")
                lab.restart()
                lab.clock.sleep(7 * 3600)
                lab.run(5)
                self.assertEqual(lab.actions, REFRESH + ["logout"])
                self.doCleanups()

    def test_failed_or_unconfirmed_login_latches_even_across_restart_and_expiry(self):
        for reason in ("stale", "still", "limited", "no-internet", "lost-no-effect", "rejected"):
            with self.subTest(reason=reason):
                lab = Lab(self)
                lab.login = reason
                lab.arm()
                result = lab.tick()
                self.assertFalse(result.connected)
                self.assertFalse(result.check_uu)
                self.assertNotEqual(lab.state.journal.load().campus, "ready")
                if reason == "rejected":
                    self.assertIn("拒绝", result.message)
                    self.assertEqual(lab.state.journal.record.refused, lab.config.credential_revision)
                lab.restart()
                lab.clock.sleep(7 * 3600)
                if reason == "stale":
                    # Plain read-only connectivity may return after uncertainty.
                    lab.direct = lab.app = "timeout"
                lab.run(10)
                self.assertEqual(lab.actions, REPAIR)
                self.assertNotIn("fixture-private", lab.summary())
                self.doCleanups()

    def test_lost_process_has_a_durable_intent_before_either_request(self):
        for stage in ("logout", "login"):
            with self.subTest(stage=stage):
                lab = Lab(self)
                setattr(lab, stage, "crash")
                lab.arm()
                with self.assertRaises(HardStop):
                    lab.tick()
                actions = list(lab.actions)
                lab.restart()
                lab.clock.sleep(8 * 3600)
                lab.run(8)
                self.assertEqual(lab.actions, actions)
                self.assertEqual(lab.state.journal.load().campus, stage)
                self.assertIn("核对", lab.summary())
                self.doCleanups()

    def test_two_bounded_preparations_when_an_offline_challenge_is_lost(self):
        lab = Lab(self)
        lab.on_logout = lambda: setattr(lab, "challenge_error", requests.Timeout("secret"))
        lab.arm()
        result = lab.tick()
        self.assertIn("两次登录准备均失败", result.message)
        self.assertEqual(lab.after_logout_preparations, 2)
        self.assertEqual(lab.actions, REFRESH + ["logout"])
        lab.clock.sleep(25000)
        lab.run(10)
        self.assertEqual(lab.after_logout_preparations, 2)

    def test_changed_password_resumes_ordinary_recovery_after_rejection_only(self):
        lab = Lab(self)
        lab.login = "rejected"
        lab.arm()
        lab.tick()
        old = lab.config.credential_revision
        lab.config.relogin = False
        lab.store.save(lab.config)
        self.assertEqual(old, lab.config.credential_revision)
        lab.restart()
        lab.clock.sleep(25000)
        self.assertIn("拒绝", lab.tick().message)
        self.assertEqual(lab.actions, REPAIR)
        lab.config.password = "changed-fixture"
        lab.store.save(lab.config)
        self.assertNotEqual(old, lab.config.credential_revision)
        lab.ordinary = {"error": "ok"}
        lab.restart()
        self.assertTrue(lab.tick().connected)
        self.assertEqual(lab.actions, REPAIR + ["ordinary"])

    def test_challenge_rate_limit_and_credentials_are_not_logout_permission(self):
        for denial in ({"error": "too_many_requests"}, {"error": "invalid password"},
                       {"error": "ok", "challenge": "fixture", "client_ip": "10.42.0.15"}):
            with self.subTest(denial=denial["error"]):
                lab = Lab(self)
                lab.arm()
                lab.challenge_error = denial
                self.assertFalse(lab.tick().connected)
                self.assertEqual(lab.actions, REFRESH)
                self.assertEqual(lab.state.journal.load().campus_until, 0)  # refused before logout
                self.doCleanups()
