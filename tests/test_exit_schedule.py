"""Replay slow portals, late controls and contradictions without live networking."""
import unittest
from unittest.mock import patch

from guard_lab import Lab, PROBE_HOSTS
from exit_lab import Desktop

PAIR = ["refresh", "logout", "login"]
EXIT = PAIR + ["close"]


class ExitScheduleTests(unittest.TestCase):
    def test_slow_portal_after_complete_failure_still_rechecks_current_application(self):
        for mode in ("gateway", "timeout", "read", "split", "recovered"):
            with self.subTest(mode=mode):
                try:
                    desk = Desktop(self)
                    lab = desk.lab
                    lab.run(4)
                    self.assertEqual(lab.actions, PAIR)
                    lab.status_delay = lab.portal_delay = 1.2
                    lab.delay = None
                    lab.app = "gateway" if mode == "gateway" else "timeout"
                    if mode == "timeout":
                        lab.direct = "ok"
                    lab.read_timeout = mode == "read"
                    if mode == "split":
                        for idx, host in enumerate(PROBE_HOSTS):
                            lab.alternates[host] = [f"1.2.3.{64+idx}"]
                        lab.split_headers = True
                        lab.split_setup = 1.5
                    lab.snapshot_delay, lab.cli_delay, lab.gpu_delay = .09, .13, .15
                    base = lab.last_status
                    def late_recovery():
                        if mode == "recovered" and lab.last_status == base + 3:
                            lab.app = "ok"
                    lab.after_status = late_recovery
                    lab.clock.sleep(20)
                    lab.tick()
                    self.assertEqual(lab.actions, PAIR if mode == "recovered" else EXIT, lab.summary()[-320:])
                    self.assertTrue(lab.veto_probes)
                    if mode == "split":
                        self.assertTrue(lab.app_attempts)
                    if mode == "recovered":
                        lab.run(12)
                        self.assertEqual(lab.actions, PAIR)
                finally:
                    self.doCleanups()

    def test_stale_offline_after_release_checks_new_paths_then_independent_outage(self):
        for mode in ("off after clear", "on release", "later", "restart", "manual"):
            with self.subTest(mode=mode):
                try:
                    desk = Desktop(self)
                    lab = desk.lab
                    def recovered():
                        lab.direct = lab.app = "ok"
                        lab.online = mode == "later"
                    if mode == "on release":
                        desk.on_close = recovered
                    else:
                        desk.on_close, desk.after_write = desk.leave_proxy, recovered
                    lab.run(8)
                    expected = EXIT + ([] if mode == "on release" else ["manual-off"])
                    self.assertEqual(lab.state.journal.load().extra, "spent")
                    self.assertEqual(lab.state.journal.record.campus, "ready")
                    self.assertEqual(lab.actions, expected)
                    lab.online = False
                    if mode == "restart":
                        lab.restart()
                    first = len(lab.probes)
                    lab.run(17)
                    self.assertEqual(lab.actions, expected)
                    self.assertEqual(lab.uu_calls, 0)
                    self.assertEqual({row[0] for row in lab.probes[first:]}, {"app", "direct"})
                    if mode == "manual":
                        lab.flow.manual = True
                        lab.flow.manual_until = lab.clock() + 90
                    result = lab.tick()
                    self.assertTrue(result.connected)
                    self.assertFalse(result.check_uu)
                    # No old quota bypass. Only a newly observed outage after
                    # cooldown can use the normal login, no refresh or logout.
                    lab.direct = lab.app = "timeout"
                    lab.clock.sleep(900)
                    lab.ordinary = {"error": "ok"}
                    lab.tick()
                    self.assertEqual(lab.actions, expected + ["ordinary"])
                    self.assertEqual(lab.state.journal.load().extra, "spent")
                finally:
                    self.doCleanups()

    def test_visible_remote_connection_during_save_vetoes_first_wire_byte(self):
        for stage in ("logout", "login"):
            with self.subTest(stage=stage):
                try:
                    lab = Lab(self)
                    journal = lab.state.journal
                    real = journal.update
                    changed = []
                    def persisted(**updates):
                        result = real(**updates)
                        if updates.get("campus") == stage and not changed:
                            changed.append(True)
                            lab.clock.sleep(.021)
                            lab.rows.extend(["TCP", f"10.42.0.11:{53000 + i}", "1.1.1.1:443",
                                             "ESTABLISHED", "911"] for i in range(6))
                            lab.rows.append(["UDP", "0.0.0.0:55999", "*:*", "911"])
                        return result
                    with patch.object(journal, "update", new=persisted):
                        lab.run(6)
                    self.assertTrue(changed)
                    self.assertEqual(lab.actions, PAIR[:1 if stage == "logout" else 2])
                    if stage == "logout":
                        self.assertEqual(journal.load().campus_until, 0)
                    else:
                        self.assertEqual(journal.load().campus, "offline")
                finally:
                    self.doCleanups()
