"""Drive the real wait slicing and monitor, with synthetic clocks and sockets."""
from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from exit_lab import Desktop
from szu_guardian import monitor


class ObservationsInterrupted(TestCase):
    def test_a_detected_gap_burns_the_live_opportunity_but_normal_slices_do_not(self):
        for stage in ("watch", "closing", "cleanup", "retry", "armed", "normal"):
            with self.subTest(stage=stage):
                try:
                    self.exercise(stage)
                finally:
                    self.doCleanups()

    def exercise(self, stage):
        d = Desktop(self)
        lab = d.lab
        d.on_close = d.leave_proxy
        d.after_write = lambda: setattr(lab, "app", "timeout")
        ctl = lab.controller
        real_wait = ctl._wait_until_next_check
        signals, prefix = [], []
        fired, iteration = False, 0

        def wait(delay):
            nonlocal fired, iteration
            iteration += 1
            if iteration >= 21:
                return "stop"
            current = lab.state.journal.record.extra
            gap = 0
            if not fired and current == ("closing" if stage == "normal" else stage):
                fired = True
                prefix.extend(lab.actions)
                # Identical total wall gap. Only the interrupted Event.wait
                # triggers the monitor's existing resume classification.
                delay = ctl.RESUME_GAP_SECONDS + 1
                gap = 0 if stage == "normal" else delay

            def advance(timeout):
                lab.clock.sleep(gap or timeout)
                return False

            with patch.object(monitor, "time", new=SimpleNamespace(time=lab.clock)), (
                patch.object(ctl._wake_event, "wait", new=advance)
            ):
                reason = real_wait(delay)
            if reason == "resume":
                signals.append(current)
            return reason

        with patch.object(ctl, "_wait_until_next_check", new=wait):
            ctl._run_loop(replace(lab.config))
        self.assertTrue(fired)
        if stage == "normal":
            self.assertFalse(signals)
            self.assertEqual(lab.actions, ["refresh", "logout", "login", "close", "manual-off",
                                           "refresh", "logout", "login"])
        else:
            self.assertEqual(signals, [stage])
            self.assertEqual(lab.actions, prefix, lab.summary()[-320:])
            self.assertIn("等待中断", lab.summary())
            self.assertEqual(lab.state.journal.load().extra, "spent")
            lab.restart()
            lab.run(4)
            self.assertEqual(lab.actions, prefix)
        self.assertFalse(lab.violations)
