"""Only synthetic process generations, counters, CLI replies and network rows."""
from dataclasses import replace
import unittest
from unittest.mock import patch

from guard_lab import Lab
from szu_guardian import remote_guard as rg, uu_remote as uu


class LastSampleTests(unittest.TestCase):
    def test_all_stable_listeners_are_normal_but_added_listener_invalidates_previous_proof(self):
        for pid in (910, 911, 912, 913):
            with self.subTest(pid=pid):
                lab = Lab(self)
                try:
                    guard = lab.flow.remote
                    guard.observe()
                    lab.clock.sleep(60)
                    self.assertIs(guard.confirm(), rg.Activity.IDLE)
                    lab.rows.append(f"TCP 127.0.0.1:51115 0.0.0.0:0 LISTENING {pid}".split())
                    self.assertFalse(guard.immediate())
                    lab.clock.sleep(120)
                    self.assertIs(guard.confirm(), rg.Activity.IDLE)
                    self.assertTrue(guard.immediate())
                    self.assertFalse(guard.immediate())  # proof is single-use
                finally:
                    self.doCleanups()

    def test_unattributed_only_active_matching_listener_is_a_veto(self):
        lab = Lab(self)
        for bind, local, peer, state, owner, veto in (
            ("0.0.0.0", "10.42.0.11:61001", "1.1.1.1:443", "ESTABLISHED", 0, True),
            ("0.0.0.0", "10.42.0.11:61001", "1.1.1.1:443", "ESTABLISHED", 9998, True),
            ("0.0.0.0", "10.42.0.11:61001", "1.1.1.1:443", "SYN_RECEIVED", 9998, True),
            ("127.0.0.1", "127.0.0.1:61001", "127.0.0.1:443", "ESTABLISHED", 0, True),
            ("[::]", "[2001:db8::10]:61001", "[2001:db8::11]:443", "ESTABLISHED", 0, True),
            ("[::]", "10.42.0.11:61001", "1.1.1.1:443", "ESTABLISHED", 0, False),
            ("0.0.0.0", "[2001:db8::10]:61001", "[2001:db8::11]:443", "ESTABLISHED", 0, False),
            ("10.42.0.12", "10.42.0.11:61001", "1.1.1.1:443", "ESTABLISHED", 0, False),
            ("0.0.0.0", "10.42.0.11:61002", "1.1.1.1:443", "ESTABLISHED", 0, False),
            ("0.0.0.0", "10.42.0.11:61001", "1.1.1.1:443", "ESTABLISHED", 930, False),
            ("0.0.0.0", "10.42.0.11:61001", "0.0.0.0:0", "LISTENING", 0, False),
            ("0.0.0.0", "10.42.0.11:61001", "1.1.1.1:443", "TIME_WAIT", 0, False),
            ("0.0.0.0", "10.42.0.11:61001", "1.1.1.1:443", "CLOSED", 0, False),
        ):
            with self.subTest(bind=bind, local=local, state=state, owner=owner):
                wildcard = "[::]:0" if bind == "[::]" else "0.0.0.0:0"
                # Exercise the classifier separately from table integrity.
                # The Windows parser rejects a listener with no owner.
                rows = [["TCP", bind + ":61001", wildcard, "LISTENING", "913"],
                        ["TCP", local, peer, state, str(owner)]]
                sample = rg.classify(lab.uu, lab.rows + rows, False)
                self.assertEqual(sample.state is rg.Activity.IDLE, not veto)

    def test_final_endpoint_known_and_unknown_orphan_owners_veto_actual_logout(self):
        for pid in (0, 9865, 911):
            with self.subTest(owner=pid):
                lab = Lab(self)
                try:
                    lab.arm()
                    samples = []
                    def table(*args, **kw):
                        if lab.gate:
                            samples.append(lab.clock())
                            if len(samples) == 3:
                                lab.rows.append(f"TCP 10.42.0.11:5944 1.1.1.1:443 ESTABLISHED {pid}".split())
                        return lab.table(*args, **kw)
                    with patch.object(uu, "_run", side_effect=table):
                        lab.tick()
                    self.assertEqual(len(samples), 3)
                    self.assertEqual(lab.actions, ["refresh"])
                finally:
                    self.doCleanups()

    def test_video_begins_during_slow_controller_query_or_oldest_sample_expires(self):
        for issue in ("encoder", "age", "cancel"):
            with self.subTest(issue=issue):
                lab = Lab(self)
                try:
                    lab.arm()
                    events = []
                    def query(*a, **kw):
                        if lab.gate:
                            events.append("controller")
                            lab.uu[911] = replace(lab.uu[911], transferred=2024)
                            lab.clock.sleep(3.01 if issue == "age" else 1.5)
                            lab.encoder = issue == "encoder"
                            if issue == "cancel":
                                lab.controller.inhibit()
                        return lab.device(*a, **kw)
                    def video(*a):
                        if lab.gate:
                            events.append("encoder")
                        return lab.video(*a)
                    lab.flow.remote.video = video
                    with patch.object(rg.subprocess, "run", side_effect=query):
                        lab.tick()
                    self.assertEqual(events[:2], ["controller", "encoder"])
                    self.assertEqual(lab.actions, ["refresh"])
                finally:
                    self.doCleanups()

    def test_gap_240_allows_stable_proof_241_requires_reassessment(self):
        lab = Lab(self)
        guard = lab.flow.remote
        guard.observe()
        lab.clock.sleep(240)
        self.assertIs(guard.confirm(), rg.Activity.IDLE)
        lab.clock.sleep(241)
        self.assertIs(guard.confirm(), rg.Activity.UNKNOWN)
        lab.clock.sleep(120)
        self.assertIs(guard.confirm(), rg.Activity.IDLE)


if __name__ == "__main__":
    unittest.main()
