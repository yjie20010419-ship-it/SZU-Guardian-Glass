"""A path comes back during a slow identity read. No real sockets or actions."""
import unittest
from urllib.parse import urlsplit

from guard_lab import Lab
from szu_guardian import paths
from test_path_boundaries import add_alternates


class LateRecoveryTests(unittest.TestCase):
    def scenario(self, action, read, side, *, status=2.6, restored=None):
        lab = Lab(self)
        add_alternates(lab, passed=False)
        lab.split_headers = True
        lab.split_setup = 1.0
        lab.portal_delay = 0.1
        lab.arm()
        seen = []

        def before(op):
            if op != action or seen:
                return
            votes = []

            def arriving():
                votes.append(lab.clock())
                if len(votes) != read:
                    return
                lab.pre_status = None
                seen.append((lab.clock(), len(lab.probes)))
                if side == "alternate":
                    name = paths.DOMESTIC[-1]
                    lab.ip_outcomes[name, lab.alternates[name][0]] = "ok"
                else:
                    setattr(lab, side, "ok")
                lab.restored_path = restored
                lab.clock.sleep(status - lab.portal_delay)
            lab.pre_status = arriving

        lab.before_wire = before
        result = lab.tick()
        self.assertEqual(len(seen), 1)
        self.assertFalse(result.reconnected)
        self.assertGreater(len(lab.probes), seen[0][1])
        self.assertEqual(bool(lab.veto_probes), read == 2)
        if read == 2:
            roles = {(role, host) for role, host, *_ in lab.veto_probes}
            for name in paths.DOMESTIC:
                self.assertTrue({("app", name), ("direct", name)} <= roles)
            self.assertTrue(all(when >= seen[0][0] + (status - lab.portal_delay) for *_, when in lab.veto_probes))
            self.assertTrue(all(0 < t[0] <= .40 and t[0] <= t[1] <= .50 for *_, t, _ in lab.veto_probes))
        return lab

    def test_header_latency_and_the_second_application_address_fit_the_short_check(self):
        cases = [(delay, side, .04, .12, False) for delay in (2.6, 1.2) for side in ("direct", "app")]
        cases += [(1.2, "app", .30, read, True) for read in (.30, .37)]
        cases += [(1.2, "direct", .37, .01, False)]
        for action in ("logout", "login"):
            for status, side, connect, read, second in cases:
                with self.subTest(step=action, status=status, side=side, connect=connect, read=read):
                    try:
                        lab = self.scenario(action, 2, side, status=status, restored=(connect, read, second))
                        received = [(role, t) for role, t, _ in lab.restored_headers if t[0] < 1]
                        self.assertTrue(received)
                        self.assertEqual({role for role, t in received}, {side})
                        expected = ["refresh"] + (["logout"] if action == "login" else [])
                        self.assertEqual(lab.actions, expected)
                        if action == "logout":
                            self.assertFalse(lab.state.armed)
                            self.assertEqual(lab.state.journal.load().campus_until, 0)
                        else:
                            self.assertEqual(lab.state.journal.load().campus, "offline")
                        lab.clock.sleep(30)
                        lab.run(7)
                        self.assertEqual(lab.actions, expected)
                        self.assertEqual(lab.uu_calls, 0)
                    finally:
                        self.doCleanups()

    def test_insufficient_room_prevents_logout_without_a_new_debit_even_when_nothing_replies(self):
        lab = Lab(self)
        lab.arm()
        lab.status_delay = 2.6
        result = lab.tick()
        self.assertIn("复测余量不足", result.message)
        self.assertTrue(lab.veto_probes)
        self.assertEqual(lab.actions, ["refresh"])
        self.assertEqual(lab.state.journal.load().campus_until, 0)
        lab.status_delay = 1.2
        lab.clock.sleep(30)
        lab.run(3)
        self.assertEqual(lab.actions, ["refresh", "logout", "login"])

    def test_either_path_restored_during_either_online_read_vetoes_logout_now_and_later(self):
        for read in (1, 2):
            for side in ("direct", "app", "alternate"):
                with self.subTest(read=read, side=side):
                    try:
                        lab = self.scenario("logout", read, side)
                        self.assertEqual(lab.actions, ["refresh"])
                        self.assertEqual(lab.state.journal.load().campus_until, 0)
                        self.assertFalse(lab.state.armed)
                        self.assertEqual(lab.state.count, 0)
                        lab.clock.sleep(30)
                        lab.run(7)
                        self.assertEqual(lab.actions, ["refresh"])
                        self.assertEqual(lab.gate, 1)
                        self.assertEqual(lab.uu_calls, 0)
                    finally:
                        self.doCleanups()

    def test_offline_success_suspends_only_this_ticket_and_is_rechecked_before_resume(self):
        for read in (1, 2):
            for side in ("direct", "app"):
                for brief in (False, True):
                    with self.subTest(read=read, side=side, brief=brief):
                        try:
                            lab = self.scenario("login", read, side)
                            self.assertEqual(lab.actions, ["refresh", "logout"])
                            ticket = lab.state.journal.load()
                            self.assertEqual((ticket.campus, ticket.prepares), ("offline", 1))
                            lab.clock.sleep(30)
                            lab.tick()
                            unchanged = lab.state.journal.load()
                            self.assertEqual(ticket.ticket, unchanged.ticket)
                            self.assertEqual(ticket.restore_until, unchanged.restore_until)
                            self.assertEqual(unchanged.prepares, 1)
                            self.assertEqual(lab.actions, ["refresh", "logout"])
                            if brief:
                                setattr(lab, side, "timeout")
                            lab.clock.sleep(30)
                            lab.run(12)
                            self.assertEqual(lab.actions, ["refresh", "logout"] + ["login"] * int(brief))
                            self.assertEqual(lab.after_logout_preparations, 1 + int(brief))
                            self.assertEqual(lab.state.journal.load().campus, "ready" if brief else "hold")
                            self.assertEqual(lab.uu_calls, 0)
                        finally:
                            self.doCleanups()

    def test_power_loss_and_new_risk_still_bind_the_same_unwritten_login(self):
        for event in ("reboot", "changed-route", "other-session", "remote", "expired", "paused", "rebind"):
            with self.subTest(event=event):
                try:
                    lab = self.scenario("login", 2, "app")
                    lab.before_wire = None
                    lab.app = "timeout"
                    lab.restart()
                    if event == "changed-route":
                        lab.gateway = "10.42.0.29"
                    if event == "other-session":
                        lab.online = True
                        lab.login_time += 1
                    if event == "remote":
                        lab.encoder = True
                    if event == "paused":
                        # Stop arrives before the restarted worker has made
                        # its first read of the persisted offline ticket.
                        self.assertIsNone(lab.state.journal.record)
                        lab.controller.stop()
                        lab.run(1)
                        self.assertEqual(lab.state.journal.load().campus, "hold")
                        lab.restart()
                    if event == "rebind":
                        lab.controller.network_changed()
                    lab.clock.sleep(301 if event == "expired" else 30)
                    lab.run(12)
                    self.assertEqual(lab.actions, ["refresh", "logout"] + ["login"] * int(event == "reboot"))
                    self.assertEqual(lab.uu_calls, 0)
                finally:
                    self.doCleanups()

    def test_guard_signals_are_collected_after_the_veto_and_a_stale_veto_cannot_authorise_logout(self):
        for change in ("video", "desktop", "interface", "timeout", "unknown"):
            with self.subTest(change=change):
                lab = Lab(self, intercepted=True)
                try:
                    lab.arm()
                    original = lab.web

                    def web(request, direct, address=None, timeout=(3, 5)):
                        if timeout[0] < 1:
                            if change == "video":
                                lab.encoder = True
                            if change == "desktop":
                                lab.rdp = True
                            if change == "interface":
                                lab.proxy_generation = ("replaced",)
                            if change == "timeout":
                                lab.clock.sleep(2.0)
                            if change == "unknown":
                                host = urlsplit(request.url).hostname
                                lab.overrides["direct", host, "https"] = "tls"
                        return original(request, direct, address, timeout)
                    lab.web = web
                    lab.status_delay = 1.2
                    lab.tick()
                    self.assertTrue(lab.veto_probes)
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertEqual(lab.state.journal.load().campus_until, 0)
                finally:
                    self.doCleanups()


if __name__ == "__main__":
    unittest.main()
