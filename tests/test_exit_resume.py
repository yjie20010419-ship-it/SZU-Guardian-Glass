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

    def test_check_now_wakeup_cannot_hide_an_interrupted_wait(self):
        for stage in ("watch", "closing", "cleanup", "retry", "armed", "normal"):
            with self.subTest(stage=stage):
                try:
                    self.exercise(stage, signal=True)
                finally:
                    self.doCleanups()

    def test_one_wait_slice_classifies_stop_then_gap_then_signal(self):
        for elapsed, signaled, stopped, expected in (
            (15, True, False, "manual"), (29.95, True, False, "manual"),
            (30, True, False, "resume"), (30, False, False, "resume"),
            (31, True, True, "stop"), (31, False, True, "stop"),
        ):
            with self.subTest(elapsed=elapsed, signaled=signaled, stopped=stopped):
                wall = [0.]
                ctl = monitor.MonitorController(lambda event: None, clock=lambda: wall[0])
                def one(timeout):
                    self.assertEqual(timeout, 15)
                    wall[0] += elapsed
                    if stopped:
                        ctl._stop_event.set()
                    return signaled
                with patch.object(monitor, "time", SimpleNamespace(time=lambda: wall[0])), (
                    patch.object(ctl._wake_event, "wait", one)
                ):
                    self.assertEqual(ctl._wait_until_next_check(31), expected)

    def exercise(self, stage, signal=False):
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
            selected = not fired and current == ("closing" if stage == "normal" else stage)
            if selected:
                fired = True
                prefix.extend(lab.actions)
                # Identical total wall gap. Only the interrupted Event.wait
                # triggers the monitor's existing resume classification.
                delay = ctl.RESUME_GAP_SECONDS + 1
                gap = 0 if stage == "normal" else delay

            def advance(timeout):
                lab.clock.sleep(gap or timeout)
                if selected and signal:
                    with patch.object(ctl, "_thread", SimpleNamespace(is_alive=lambda: True)):
                        ctl.check_now()
                    self.assertTrue(ctl._wake_event.is_set())
                    return True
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
            if signal and stage == "closing":
                # After a confirmed recovery and cooldown a genuinely new
                # expiry still uses only the independent ordinary login.
                # The fixture owner has independently removed the stale proxy.
                d.release()
                lab.direct = lab.app = "ok"
                self.assertTrue(lab.tick().connected)
                self.assertEqual(lab.state.journal.load().campus, "ready")
                lab.clock.sleep(900)
                lab.online = False
                lab.direct = lab.app = "timeout"
                lab.ordinary = {"error": "ok"}
                lab.tick()
                self.assertEqual(lab.actions, prefix + ["ordinary"])
        self.assertFalse(lab.violations)
