"""Test the real monitor and button queue after passive recovery has expired."""
from dataclasses import replace
import unittest

from guard_lab import Lab


class ManualRestoreTests(unittest.TestCase):
    def held(self):
        lab = Lab(self, intercepted=True)
        lab.on_logout = lambda: setattr(lab, "rdp", True)
        lab.arm()
        lab.tick()
        for _ in range(11):
            lab.clock.sleep(30)
            lab.tick()
        self.assertEqual(lab.state.journal.load().campus, "hold")
        self.assertTrue(lab.state.journal.record.ticket)
        self.assertEqual(lab.actions, ["refresh"] + ["logout"])
        lab.rdp = False
        lab.restart()
        return lab

    def press(self, lab, delay, when_pressed=lambda: None):
        ctl = lab.controller
        waits, messages = [], []
        # A user may wait hours for a convenient time, while the daemon
        # keeps re-evaluating the remote state on its own normal schedule.
        end = lab.clock() + 4200 + delay
        def next_check(seconds):
            if messages or len(waits) > 100:
                return "stop"
            waits.append(seconds)
            lab.clock.sleep(min(seconds, end - lab.clock()))
            if lab.clock() < end:
                return "interval"
            when_pressed()
            messages.extend(ctl.request_relogin() for _ in range(8))
            return "manual"
        ctl._wait_until_next_check = next_check
        ctl.start(lab.config)
        ctl._thread.join(15)
        self.assertFalse(ctl.running)
        self.assertEqual(waits[:3], [30, 60, 120])
        self.assertGreaterEqual(len(waits), 35)
        self.assertEqual(sum("已请求复核普通登录" in x for x in messages), 1)
        self.assertIn("手动请求已进入本轮安全复核", lab.summary())

    def test_long_passive_wait_preserves_one_use_manual_action_even_above_max_gap(self):
        for spacing in (240, 241, 300, 600):
            with self.subTest(spacing=spacing):
                lab = self.held()
                try:
                    self.press(lab, spacing)
                    self.assertEqual(lab.actions, ["refresh"] + ["logout", "login"])
                    self.assertEqual(lab.state.journal.load().campus, "ready")
                    self.assertIn("已确认本机新会话", lab.summary())
                    self.assertIn("补登已取消或过期", lab.summary())
                finally:
                    self.doCleanups()

    def test_intervening_activity_or_uncertainty_cannot_use_the_manual_permission_later(self):
        for issue in ("rejoin", "unknown", "switch", "returned", "late-encoder", "wire-lost"):
            with self.subTest(issue=issue):
                lab = self.held()
                try:
                    def change():
                        if issue == "rejoin":
                            lab.rdp = True
                        elif issue == "unknown":
                            lab.readable = False
                        elif issue == "switch":
                            lab.adapter = replace(lab.adapter, identity=b"replacement")
                        elif issue == "returned":
                            lab.online = True
                            lab.login_time += 1
                            lab.direct = lab.app = "ok"
                        elif issue == "late-encoder":
                            lab.before_wire = lambda _: setattr(lab, "encoder", True)
                        elif issue == "wire-lost":
                            lab.login = "lost-no-effect"
                    self.press(lab, 241, change)
                    lab.rdp, lab.readable, lab.encoder = False, True, False
                    lab.before_wire = None
                    lab.clock.sleep(8 * 3600)
                    lab.restart()
                    lab.run(5)
                    self.assertEqual(lab.actions.count("logout"), 1)
                    self.assertEqual(lab.actions.count("login"), int(issue == "wire-lost"))
                    self.assertEqual(lab.actions.count("ordinary"), 0)
                finally:
                    self.doCleanups()


if __name__ == "__main__":
    unittest.main()
