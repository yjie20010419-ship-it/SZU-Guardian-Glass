"""Ensure the last offline read may trigger extra work even if logout did not."""
import unittest
from unittest.mock import patch

from guard_lab import Lab
from szu_guardian import direct_network, safety


def setup_limit(case, *, entry=5.75, second=1.01):
    lab = Lab(case, intercepted=True)
    lab.snapshot_delay, lab.cli_delay, lab.gpu_delay = .089, 1.7, .15
    lab.portal_delay, lab.dns_delay = .99, .02
    lab.read_timeout, lab.header_connect = True, (2.8, 2.3)
    lab.entry_seconds = entry
    lab.offline_second = second
    lab.offline_votes = []
    lab.first_round = []
    save, read, unchanged = safety.atomic_save, lab.state.journal.load, lab.flow.saved

    def charge(fn, seconds):
        def timed(*a, **kw):
            lab.clock.sleep(seconds)
            return fn(*a, **kw)
        return timed

    lab.cleanup.enter_context(patch.object(safety, "atomic_save", new=charge(save, .02)))
    lab.state.journal.load = charge(read, .001)
    lab.flow.saved = charge(unchanged, .001)
    direct_network.gateway_reachable.side_effect = charge(lambda _: lab.clear_gateway, .01)

    def at_gate(action):
        def page(_):
            lab.portal_page = None
            lab.clock.sleep(lab.entry_seconds - lab.portal_delay)
            return "ac_id=" + lab.access
        lab.portal_page = page
        if action == "login":
            votes = []

            def delay_second():
                votes.append(lab.clock())
                if len(votes) == 2:
                    lab.pre_status = None
                    lab.clock.sleep(lab.offline_second - lab.portal_delay)
                    lab.offline_votes.append(lab.offline_second)
            lab.pre_status = delay_second

    lab.before_wire = at_gate

    def advance(n):
        if n == 1:
            lab.first_round.append(lab.clock())
            lab.direct = lab.app = "timeout"

    lab.direct = lab.app = "ok"
    lab.run(5, advance)
    return lab


class PairProjectionTests(unittest.TestCase):
    def test_no_logout_or_debit_if_only_the_shorter_projection_fits(self):
        for last in (.99, .998, .999, 1.01):
            with self.subTest(second=last):
                try:
                    lab = setup_limit(self, second=last)
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertEqual(lab.gate, 1)
                    self.assertFalse(lab.veto_probes)
                    self.assertIn("无法保证完成补登", lab.summary())
                    self.assertEqual(lab.state.journal.load().campus_until, 0)
                    self.assertEqual(lab.waits[-1], 30)
                    lab.clock.sleep(30)
                    lab.run(5)
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertEqual(lab.gate, 2)
                    self.assertEqual(lab.state.journal.load().campus_until, 0)
                finally:
                    self.doCleanups()

    def test_improved_entry_on_only_the_allowed_recheck_is_eligible(self):
        for entry in (5.75, 5.8):
            with self.subTest(entry=entry):
                try:
                    lab = setup_limit(self, entry=entry)
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertEqual(lab.state.journal.load().campus_until, 0)
                    lab.clock.sleep(30)
                    lab.entry_seconds, lab.cli_delay = 1.2, .10
                    lab.run(3)
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"])
                    self.assertEqual(lab.offline_votes, [1.01])
                    self.assertGreater(len(lab.veto_probes), 0)
                    self.assertEqual(lab.state.journal.load().campus, "ready")
                finally:
                    self.doCleanups()

    def test_reserve_the_second_read_and_its_checks_once_without_double_counting(self):
        for second in (.998, .999, 1.01):
            with self.subTest(second=second):
                try:
                    lab = setup_limit(self, entry=5.0, second=second)
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"])
                    self.assertEqual(lab.offline_votes, [second])
                    self.assertEqual(lab.after_logout_preparations, 1)
                    self.assertEqual(lab.state.journal.load().campus, "ready")
                    self.assertLess(next(t for t, op in lab.log if op == "login") - lab.first_round[0], 300)
                    self.assertEqual(lab.uu_calls, 0)
                finally:
                    self.doCleanups()


if __name__ == "__main__":
    unittest.main()
