"""Synthetic SRun replies, durable quota timing and one-use manual consent."""
from unittest import TestCase

from guard_lab import Lab
from szu_guardian.srun import login_reply


class ReplyTests(TestCase):
    def test_only_explicit_duplicate_proof_and_no_conflicting_markers(self):
        clean = dict(error="ok", res="ok", suc_msg="ip_already_online_error")
        self.assertTrue(login_reply(clean).duplicate_code)
        for marker in ({"ecode": "E2532"}, {"ecode": "E2534"}, {"error_msg": "间隔太短"},
                       {"error_msg": "speed_limit_error"}, {"error_msg": "too many requests"},
                       {"error_msg": {"text": "ok"}}, {"errcode": "unknown"}, {"CODE": 429},
                       {"ecode": "E2620"}, {"ecode": "E2533"}, {"error_msg": "server unavailable"}):
            with self.subTest(marker=marker):
                reply = login_reply({**clean, **marker})
                self.assertFalse(reply.success or reply.duplicate_code or reply.rejected)
        for error in ("E2901", "invalid password", "账号错误", "用户冻结"):
            self.assertTrue(login_reply(dict(clean, error_msg=error)).rejected)
        for message in ("账号设备数超出上限", "账户余额超出上限", "密码错误"):
            self.assertTrue(login_reply({"error_msg": message, "error": "speed_limit_error"}).rejected)
        self.assertTrue(login_reply({"error_msg": "登录请求频率超出上限，请稍后再试"}).limited)
        self.assertTrue(login_reply({"error": "speed_limit_error"}).limited)
        self.assertFalse(login_reply({"error": "E2532"}).rejected)

    def test_durable_temporary_limit_vs_refusal_and_duplicate_conflict(self):
        for payload, sticky in (
            ({"error": "E2532"}, False), ({"error": "speed_limit_error"}, False),
            ({"error": "ip_already_online_error", "ecode": "E2532"}, False),
            ({"error": "ok", "suc_msg": "ip_already_online_error", "error_msg": "间隔太短"}, False),
            ({"error": "ip_already_online_error", "error_msg": "too many requests"}, False),
            ({"error": "ip_already_online_error", "error_msg": "登录请求频率超出上限，请稍后再试"}, False),
            ({"error": "speed_limit_error", "suc_msg": "ip_already_online_error",
              "error_msg": "登录请求频率超出上限，请稍后再试"}, False),
            ({"error": "speed_limit_error", "error_msg": "密码错误，请稍后再试"}, True),
            ({"error": "invalid password"}, True),
        ):
            with self.subTest(payload=payload):
                lab = Lab(self, intercepted=True)
                try:
                    lab.ordinary = payload
                    lab.run(5)
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertFalse(lab.state.duplicates)
                    self.assertIs(bool(lab.state.journal.record.refused), sticky)
                    lab.restart()
                    lab.run(2)
                    self.assertEqual(lab.actions, ["refresh"])
                    lab.clock.sleep(86400)
                    lab.restart()
                    lab.ordinary = {"error": "ip_already_online_error"}
                    lab.run(5)
                    self.assertEqual(lab.actions, ["refresh"] if sticky else
                                     ["refresh", "refresh", "logout", "login"])
                finally:
                    self.doCleanups()

    def test_conflicting_chinese_throttle_hints_are_not_online_or_password_evidence(self):
        for text in ("登录请求次数超限，请60秒后再试", "登录请求过快，请稍候重试", "请在60秒后重试",
                     "请降低请求速度", "访问次数已超过上限", "认证请求过于频繁", "请等待 12 分钟后重新登录"):
            for key in ("message", "msg", "error_msg", "suc_msg", "error", "res"):
                with self.subTest(text=text, field=key):
                    reply = login_reply({"error": "ok", "res": "ip_already_online_error", key: text})
                    self.assertTrue(reply.limited)
                    self.assertFalse(reply.success or reply.duplicate_code or reply.rejected)
        for text in ("本月登录次数 429 次", "本次登录成功", "登录请求已受理", "欢迎使用，计时60秒"):
            with self.subTest(text=text):
                self.assertTrue(login_reply({"error": "ok", "message": text}).success)
        for text in ("账号设备数达到上限", "账号余额不足", "密码错误，请60秒后重试"):
            self.assertTrue(login_reply({"error": "ok", "msg": text}).rejected)

    def test_limit_during_late_status_or_offline_confirmation_survives_restart(self):
        for payload in ({"message": "登录请求次数超限，请60秒后再试"},
                        {"msg": "登录请求过快，请稍候重试"}, {"suc_msg": "请降低请求速度"}):
            for late in ("logout", "offline", "login", "refresh"):
                with self.subTest(payload=payload, late=late):
                    try:
                        lab = Lab(self)
                        if late == "refresh":
                            lab.ordinary = {"error": "ip_already_online_error", **payload}
                        elif late == "offline":
                            lab.on_logout = lambda: lab.extra_status.update(payload)
                        else:
                            def before(action):
                                if action == late:
                                    lab.extra_status.update(payload)
                            lab.before_wire = before
                        lab.run(5)
                        expected = ["refresh"] + (["logout"] if late in ("offline", "login") else [])
                        self.assertEqual(lab.actions, expected)
                        self.assertFalse(lab.state.journal.load().refused)
                        self.assertGreater(lab.state.journal.record.next_login, lab.wall())
                        lab.extra_status.clear()
                        lab.before_wire = None
                        lab.restart()
                        lab.run(2)
                        self.assertEqual(lab.actions, expected)
                        if late in ("logout", "refresh"):
                            lab.clock.sleep(86400)
                            lab.restart()
                            lab.ordinary = {"error": "ip_already_online_error"}
                            lab.run(5)
                            self.assertEqual(lab.actions, expected + ["refresh", "logout", "login"])
                    finally:
                        self.doCleanups()

    def test_rate_limit_and_inconsistent_identity_in_last_status_prevent_logout(self):
        for change in ({"error_msg": "too many requests"}, {"error_msg": "speed_limit_error"},
                       {"message": "请求频率超限"}, {"suc_msg": "请求频率超限"},
                       {"ecode": "E2532"}, {"ONLINE_DEVICE_COUNT": 2}, {"DEVICE_COUNT": 2},
                       {"ONLINE_DEVICE_NUM": 2}, {"USER_MAC": "other"}):
            with self.subTest(fields=change):
                lab = Lab(self)
                try:
                    lab.arm()
                    lab.before_wire = lambda _: lab.extra_status.update(change)
                    lab.tick()
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertEqual(lab.state.journal.load().campus_until, 0)
                finally:
                    self.doCleanups()

    def test_conflict_in_challenge_or_offline_status(self):
        lab = Lab(self)
        lab.challenge_error = {"error": "ok", "error_msg": "间隔太短",
                               "challenge": "fixture", "client_ip": lab.source}
        lab.run(5)
        self.assertFalse(lab.actions)
        self.assertFalse(lab.state.journal.record.refused)
        self.doCleanups()
        lab = Lab(self)
        lab.on_logout = lambda: lab.extra_status.update(ac_id="12345")
        lab.run(8)
        self.assertEqual(lab.actions, ["refresh", "logout"])

    def test_offline_read_limit_is_not_proof_or_a_password_failure(self):
        for field in ("message", "suc_msg", "error_msg"):
            with self.subTest(field=field):
                try:
                    lab = Lab(self)
                    lab.on_logout = lambda: lab.extra_status.update({field: "请求频率超限"})
                    lab.run(5)
                    self.assertEqual(lab.actions, ["refresh", "logout"])
                    self.assertFalse(lab.state.journal.record.refused)
                    lab.restart()
                    lab.run(3)
                    self.assertFalse(lab.state.journal.record.refused)
                    self.assertEqual(lab.actions, ["refresh", "logout"])
                finally:
                    self.doCleanups()

    def test_watch_and_second_logout_limits_burn_the_remaining_incident(self):
        from exit_lab import Desktop
        for stage in ("watch", "second logout"):
            with self.subTest(stage=stage):
                try:
                    desk = Desktop(self)
                    lab = desk.lab
                    desk.on_close = desk.leave_proxy
                    desk.after_write = lambda: setattr(lab, "app", "timeout")
                    injected = []
                    def limited():
                        if not injected:
                            injected.append(list(lab.actions))
                        lab.extra_status["message"] = "登录请求次数超限，请60秒后再试"
                    def status():
                        if stage == "watch" and lab.state.journal.record.extra == "watch":
                            limited()
                    def wire(action):
                        if stage == "second logout" and action == "logout" and len(lab.actions) == 6:
                            limited()
                    lab.pre_status, lab.before_wire = status, wire
                    lab.run(18)
                    expected = ["refresh", "logout", "login"]
                    if stage == "second logout":
                        expected += ["close", "manual-off", "refresh"]
                    self.assertEqual(injected, [expected])
                    self.assertEqual(lab.actions, expected)
                    self.assertEqual(lab.state.journal.load().extra, "spent")
                    self.assertFalse(lab.state.journal.record.refused)
                    lab.extra_status.clear()
                    lab.restart()
                    lab.run(5)
                    self.assertEqual(lab.actions, expected)
                finally:
                    self.doCleanups()

    def test_longer_service_delays_survive_controller_restart(self):
        from types import SimpleNamespace
        from szu_guardian.srun import _check_http_limit, RateLimited
        with self.assertRaises(RateLimited) as rejected:
            _check_http_limit(SimpleNamespace(status_code=429, headers={"Retry-After": "930"}))
        self.assertEqual(rejected.exception.seconds, 930)
        for text, seconds in (("请等待 12 分钟后重新登录", 720), ("请在8小时后重试", 28800)):
            with self.subTest(text=text):
                try:
                    lab = Lab(self)
                    lab.online = False
                    lab.extra_status.update(message=text)
                    lab.tick()
                    self.assertFalse(lab.actions)
                    self.assertFalse(lab.state.journal.load().refused)
                    lab.extra_status.clear()
                    lab.clock.sleep(seconds - 10)
                    lab.restart()
                    lab.tick()
                    self.assertFalse(lab.actions)
                    lab.clock.sleep(11)
                    lab.restart()
                    lab.tick()
                    self.assertEqual(lab.actions, ["ordinary"])
                finally:
                    self.doCleanups()

    def test_limit_during_a_waiting_pair_disarms_unattended_resumption(self):
        lab = Lab(self)
        postpone(lab)
        self.assertEqual(lab.state.journal.record.campus, "offline")
        lab.extra_status.update(msg="登录请求过快，请稍候重试")
        lab.tick()
        self.assertEqual(lab.state.journal.load().campus, "hold")
        lab.extra_status.clear()
        lab.restart()
        lab.run(6)
        self.assertEqual(lab.actions, ["refresh", "logout"])
        self.assertFalse(lab.state.journal.record.refused)

    def test_expired_session_limit_has_backoff_without_permanent_lock(self):
        lab = Lab(self)
        lab.online = False
        lab.ordinary = {"error": "speed_limit_error"}
        lab.tick()
        lab.online = False
        lab.clock.sleep(301)
        lab.restart()
        lab.tick()
        self.assertFalse(lab.state.journal.record.refused)
        self.assertEqual(lab.actions, ["ordinary"])
        lab.clock.sleep(302)
        lab.tick()
        self.assertEqual(lab.actions, ["ordinary", "ordinary"])


def postpone(lab):
    """Only the second status read at the first login wire is slow."""
    def wire(action):
        if action != "login":
            return
        count = lab.last_status
        def later():
            if lab.last_status == count + 2:
                lab.clock.sleep(3.1)
        lab.after_status = later

    lab.before_wire = wire
    lab.run(4)
    lab.before_wire = lab.after_status = None
    assert lab.state.journal.record.campus == "offline", lab.summary()[-300:]
    assert lab.actions == ["refresh", "logout"]


class BoundaryTests(TestCase):
    def test_post_restart_timestamp_must_advance_and_match_original_ticket(self):
        for delta in (-11, 0, 11):
            with self.subTest(delta=delta):
                lab = Lab(self, intercepted=True)
                try:
                    previous = lab.login_time
                    postpone(lab)
                    self.assertNotIn(str(previous), lab.disk.read_text())
                    lab.restart()
                    lab.after_login = lambda: setattr(lab, "login_time", previous + delta)
                    for _ in range(4):
                        lab.clock.sleep(32)
                        result = lab.tick()
                        if "login" in lab.actions:
                            break
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"])
                    self.assertIs(result.reconnected, delta > 0)
                    self.assertIs("已确认本机新会话" in lab.summary(), delta > 0)
                finally:
                    self.doCleanups()

    def test_hourly_limit_starts_after_connection_setup_in_all_ordinary_logins(self):
        for restart in (True, False):
            for initial in ("expired", "refresh"):
                with self.subTest(restart=restart, initial=initial):
                    lab = Lab(self)
                    try:
                        lab.before_ordinary = lambda: lab.clock.sleep(1.65 if not lab.actions else .008)
                        if initial == "expired":
                            lab.online = False
                            lab.tick()
                        else:
                            lab.run(3)
                        self.assertEqual(lab.actions, ["ordinary" if initial == "expired" else "refresh"])
                        first = next(t for t, name in lab.log if name in ("ordinary", "refresh"))
                        self.assertAlmostEqual(lab.state.journal.load().logins[-1], lab.epoch + first)
                        for seconds in (650, 1100, 1950, 3599.206, 3599.999, 3600.50):
                            if restart:
                                lab.restart()
                            lab.clock.now = first + seconds
                            lab.online = False
                            lab.tick()
                            count = sum(n in ("ordinary", "refresh") for _, n in lab.log)
                            if seconds >= 1950:
                                self.assertEqual(count, 4 if seconds < 3600 else 5, lab.log[-10:])
                        wires = [t for t, name in lab.log if name in ("ordinary", "refresh")]
                        self.assertGreaterEqual(wires[4] - wires[0], 3600)
                    finally:
                        self.doCleanups()

    def test_hourly_limit_tracks_actual_delayed_pair_through_restart(self):
        for restart in (True, False):
            with self.subTest(restart=restart):
                lab = Lab(self)
                try:
                    postpone(lab)
                    zero = next(t for t, name in lab.log if name == "logout")
                    lab.clock.sleep(46)
                    lab.tick()
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"])
                    stamps = lab.state.journal.record.logins
                    self.assertEqual(len(stamps), 2)
                    pair = next(t for t, name in lab.log if name == "login")
                    self.assertAlmostEqual(stamps[-1], lab.epoch + pair)
                    # This synthetic monitor takes 34 s from refresh to logout.
                    # At +3570 that refresh has expired but the pair has not.
                    for seconds in (650, 740, 3570, 3640):
                        lab.clock.now = zero + seconds
                        if restart:
                            lab.restart()
                        lab.online = False
                        lab.tick()
                    actual = [t for t, name in lab.log if name in ("login", "refresh", "ordinary")]
                    self.assertEqual(len(actual), 5)
                    self.assertEqual(sum(t > zero + 41 for t in actual), 4)
                    self.assertEqual(len(lab.state.journal.record.logins), 4)
                    self.assertIn("4 次上限", lab.state.blocked(False))
                finally:
                    self.doCleanups()

    def test_manual_permission_cannot_be_extended_by_a_slow_poll(self):
        for delay in (0, 89.5, 90.5):
            with self.subTest(delay=delay):
                lab = Lab(self)
                try:
                    postpone(lab)
                    lab.clock.sleep(640)
                    lab.tick()
                    self.assertEqual(lab.state.journal.record.campus, "hold")
                    lab.run(6)
                    lab.controller._manual = lab.clock() + 90
                    lab.clock.sleep(delay)
                    lab.portal_delay = 0.2
                    lab.run(3)
                    self.assertEqual(lab.actions, ["refresh", "logout"] + (["login"] if not delay else []))
                finally:
                    self.doCleanups()
