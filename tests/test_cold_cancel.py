"""Replay a cancellation before the very first journal read after a restart."""
from dataclasses import replace
import unittest
from unittest.mock import patch

from guard_lab import Lab
from szu_guardian import safety
from test_preflight_budget import delay_vote


class ColdCancelTests(unittest.TestCase):
    def pending(self):
        lab = Lab(self)
        lab.arm()
        delay_vote(lab, "login", 3.01)
        lab.tick()
        self.assertEqual(lab.actions, ["refresh", "logout"])
        old = lab.state.journal.load()
        self.assertEqual((old.campus, old.prepares), ("offline", 1))
        lab.before_wire = None
        lab.restart()
        self.assertIsNone(lab.state.journal.record)
        return lab, old

    def interrupt(self, lab, event, fault, persistent=False):
        book = lab.state.journal
        calls = []
        owner, fn = (book, "_read") if fault == "read" else (safety, "atomic_save")
        original = getattr(owner, fn)

        def failure(*args, **kwargs):
            calls.append(True)
            if persistent or len(calls) == 1:
                if fault == "readback":
                    original(*args, **kwargs)
                raise OSError("private error should never be shown")
            return original(*args, **kwargs)

        with patch.object(owner, fn, new=failure):
            if event == "stop":
                lab.controller.stop()
            else:
                lab.controller.network_changed()
            lab.run(1)
            self.assertEqual(lab.actions, ["refresh", "logout"])
            if persistent:
                self.assertIn("取消补登未保存", lab.summary())
                self.assertGreaterEqual(len(calls), 3)
                self.assertLessEqual(len(calls), 5)
            else:
                self.assertNotIn("取消补登未保存", lab.summary())
        self.assertNotIn("private error", lab.summary())
        self.assertGreaterEqual(len(calls), 1)

    def check_cancelled(self, lab, old):
        current = safety.Journal(lab.disk, lab.wall).load()
        self.assertEqual(current, replace(old, campus="hold", serial=old.serial + 1, stamp=current.stamp))
        self.assertEqual(lab.actions, ["refresh", "logout"])
        self.assertEqual(lab.uu_calls, 0)

    def test_cold_pause_and_rebind_survive_a_single_read_write_or_readback_error(self):
        for event in ("stop", "rebind"):
            for failure in ("read", "write", "readback"):
                with self.subTest(event=event, failure=failure):
                    try:
                        lab, old = self.pending()
                        self.interrupt(lab, event, failure)
                        self.check_cancelled(lab, old)
                        lab.restart()
                        lab.run(8)
                        self.check_cancelled(lab, old)
                    finally:
                        self.doCleanups()

    def test_persistent_storage_failure_finishes_cancelling_before_same_process_can_resume(self):
        for event in ("stop", "rebind"):
            for fault in ("read", "write"):
                with self.subTest(event=event, fault=fault):
                    try:
                        lab, old = self.pending()
                        self.interrupt(lab, event, fault, persistent=True)
                        self.assertEqual(safety.Journal(lab.disk, lab.wall).load(), old)
                        with self.assertRaises(safety.ProtectionError):
                            lab.state.journal.update(campus="login")
                        # Resume the same controller with the disk working.
                        lab.controller._stop_event.clear()
                        lab.run(8)
                        self.check_cancelled(lab, old)
                    finally:
                        self.doCleanups()

    def test_uncertain_cancellation_accepts_only_its_exact_readback(self):
        lab, old = self.pending()
        book = lab.state.journal
        with patch.object(safety, "atomic_save", side_effect=OSError("write")):
            with self.assertRaises(safety.ProtectionError):
                lab.flow.abandon()
        other = safety.Journal(lab.disk, lab.wall)
        other.load()
        other.update(campus="hold", prepares=2)
        with self.assertRaises(safety.ProtectionError):
            book.load()
        lab.run(3)
        self.assertEqual(lab.actions, ["refresh", "logout"])
        self.assertEqual(other.load().ticket, old.ticket)

    def test_no_cancel_preserves_pair_and_a_new_network_without_a_ticket_still_recovers(self):
        for has_ticket in (True, False):
            with self.subTest(has_ticket=has_ticket):
                try:
                    if has_ticket:
                        lab, _ = self.pending()
                    else:
                        lab = Lab(self)
                        lab.controller.network_changed()
                    lab.run(10)
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"])
                    self.assertEqual(lab.state.journal.load().campus, "ready")
                finally:
                    self.doCleanups()

    def test_neither_pause_nor_rebind_converts_unknown_requests_into_login_permission(self):
        for stage in ("logout", "login", "verify"):
            with self.subTest(stage=stage):
                try:
                    lab, old = self.pending()
                    book = lab.state.journal
                    book.load()
                    expected = book.update(campus=stage)
                    lab.restart()
                    self.interrupt(lab, "stop", "read")
                    self.assertEqual(safety.Journal(lab.disk, lab.wall).load(), expected)
                    lab.restart()
                    lab.controller.network_changed()
                    lab.run(5)
                    self.assertEqual(lab.actions, ["refresh", "logout"])
                    self.assertEqual(lab.state.journal.load().campus_until, old.campus_until)
                finally:
                    self.doCleanups()


if __name__ == "__main__":
    unittest.main()
