"""Bounded recovery and last-byte races, using the same on-disk policy as the app."""
import unittest
from dataclasses import replace

import requests

from guard_lab import Lab
from szu_guardian.storage import ConfigStore


class BoundedRestoreTests(unittest.TestCase):
    @staticmethod
    def lose_server_control(lab):
        lab.rows = [row for row in lab.rows
                    if not (row[0] == "TCP" and row[-1] == "911" and row[3] == "ESTABLISHED")]

    def test_intermittent_reader_failure_or_control_channel_drop_resumes_without_second_logout(self):
        for cause in ("closed", "reader"):
            with self.subTest(cause=cause):
                lab = Lab(self, intercepted=True)
                try:
                    def lose():
                        if cause == "closed":
                            self.lose_server_control(lab)
                        else:
                            lab.readable = False

                    def check(n):
                        if n == 4:
                            self.assertEqual(lab.state.journal.load().campus, "offline")
                            self.assertEqual(lab.actions[-1], "logout")
                            self.assertEqual(lab.state.journal.record.prepares, 0)
                            lab.readable = True

                    lab.on_logout = lose
                    lab.run(42, check)
                    self.assertEqual(lab.actions, ["refresh"] + ["logout", "login"])
                    self.assertEqual(lab.state.journal.load().campus, "ready")
                    self.assertIn("已确认本机新会话", lab.summary())
                    self.assertEqual(lab.waits[3], 30)
                    self.assertEqual(lab.state.journal.record.ticket, "")
                    self.assertEqual(lab.state.journal.record.binding, "")
                finally:
                    self.doCleanups()

    def test_real_journal_resume_only_with_the_same_settings_and_route(self):
        for scenario in ("unchanged", "changed-user", "saved-again", "network", "settings-disabled",
                         "expired", "already-restored", "late-active", "another-proxy", "ac-id"):
            with self.subTest(scenario=scenario):
                lab = Lab(self, intercepted=True)
                try:
                    lab.on_logout = lambda: setattr(lab, "readable", False)
                    lab.arm()
                    before = lab.tick()
                    self.assertIn("未提交登录", before.message)
                    self.assertEqual(lab.state.journal.load().campus, "offline")
                    serialized = lab.disk.read_text()
                    for token in (lab.user, lab.source, lab.wire_peer, lab.config.password, "test-adapter",
                                  "fixture-token", "script", "online_device", "class_name", "proxy_port"):
                        self.assertNotIn(token, serialized)
                    lab.readable = True
                    # A genuinely new settings object and new disk reader.
                    lab.store = ConfigStore(lab.store.path)
                    lab.config = lab.store.load()
                    if scenario == "changed-user":
                        lab.config.username = "another-identity"
                    if scenario == "settings-disabled":
                        lab.config.relogin = False
                    if scenario in ("changed-user", "saved-again", "settings-disabled"):
                        lab.store.save(lab.config)
                    if scenario == "network":
                        lab.adapter = replace(lab.adapter, identity=b"other")
                    if scenario == "another-proxy":
                        lab.proxy_generation = ("another-process",)
                    if scenario == "expired":
                        lab.clock.sleep(300)
                    if scenario == "already-restored":
                        lab.online = True
                        lab.direct = lab.app = "ok"
                    if scenario == "late-active":
                        lab.encoder = True
                    if scenario == "ac-id":
                        lab.access = "99"
                    lab.restart()
                    lab.run(13)
                    self.assertEqual(lab.actions.count("logout"), 1)
                    self.assertEqual(lab.actions.count("login"), int(scenario == "unchanged"))
                    self.assertEqual(lab.actions.count("ordinary"), 0)
                finally:
                    self.doCleanups()

    def test_remote_rejoins_during_slow_authority_even_without_new_sockets(self):
        for cause in ("video", "cli", "query-failed", "failed-result", "outer-controlled"):
            with self.subTest(cause=cause):
                lab = Lab(self)
                try:
                    def late():
                        lab.clock.sleep(1.5)
                        if cause == "video":
                            lab.encoder = True
                        elif cause == "cli":
                            lab.cli = '{"hasActiveConnections":true,"total":1}'
                        elif cause == "query-failed":
                            lab.cli = PermissionError()
                        else:
                            key = '"success":false' if cause == "failed-result" else '"isControlled":true'
                            lab.cli = "{" + key + ',"data":{"connections":[],"total":0,"hasActiveConnections":false}}'
                    lab.arm()
                    lab.before_wire = lambda _: setattr(lab, "after_status", late)
                    self.assertFalse(lab.tick().connected)
                    self.assertEqual(lab.gate, 1)
                    self.assertEqual(lab.actions, ["refresh"])
                finally:
                    self.doCleanups()

    def test_while_active_no_late_login_after_expiry_only_explicit_ordinary_request(self):
        lab = Lab(self)
        lab.on_logout = lambda: setattr(lab, "rdp", True)
        lab.arm()
        lab.tick()
        for _ in range(11):
            lab.clock.sleep(30)
            lab.tick()
        self.assertEqual(lab.state.journal.load().campus, "hold")
        lab.rdp = False
        lab.restart()
        lab.clock.sleep(7 * 3600)
        lab.run(5)
        self.assertEqual(lab.actions, ["refresh"] + ["logout"])
        self.assertIn("请手动登录", lab.summary())
        lab.ordinary = {"error": "ok"}
        lab.controller._manual = lab.clock() + 90
        lab.run(2)
        self.assertEqual(lab.actions, ["refresh"] + ["logout", "login"])
        self.assertEqual(lab.state.journal.load().campus, "ready")

    def test_login_wire_intent_survives_response_loss_and_never_retries(self):
        lab = Lab(self)
        lab.login = "lost-no-effect"
        lab.on_logout = lambda: self.lose_server_control(lab)
        lab.run(37)
        self.assertEqual(lab.state.journal.load().campus, "verify")
        self.assertEqual(lab.actions.count("login"), 1)
        lab.clock.sleep(36000)
        lab.restart()
        lab.run(5)
        self.assertEqual(lab.actions, ["refresh"] + ["logout", "login"])

    def test_resume_cannot_refresh_a_new_deadline_or_obtain_extra_challenges(self):
        lab = Lab(self)
        lab.on_logout = lambda: self.lose_server_control(lab)
        lab.arm()
        lab.tick()
        deadline = lab.state.journal.load().restore_until
        lab.restart()
        lab.clock.sleep(20)
        lab.tick()
        self.assertEqual(lab.state.journal.load().restore_until, deadline)
        lab.challenge_error = requests.Timeout()
        lab.clock.sleep(100)
        lab.tick()
        self.assertEqual(lab.after_logout_preparations, 2)
        lab.restart()
        lab.run(6)
        self.assertEqual(lab.after_logout_preparations, 2)
        self.assertEqual(lab.state.journal.load().campus, "hold")
        self.assertEqual(lab.actions.count("login"), 0)
