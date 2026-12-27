"""Exercise the monitor, real offscreen Qt, log filter and on-disk stats together."""
import datetime as dt
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from guard_lab import Lab
from szu_guardian import local_log, outage_stats, ui

PAIRED = "已确认本机新会话，国内直连与应用均已恢复"
BASE = dt.datetime(2020, 1, 2, 12)


class ReloginOutageTests(unittest.TestCase):
    def preview(self, lab):
        class Day(dt.date):
            @classmethod
            def today(cls):
                return BASE.date()

        class Now(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return BASE + dt.timedelta(seconds=lab.clock())

        dates = SimpleNamespace(date=Day, datetime=Now, time=dt.time, timedelta=dt.timedelta)
        for module in (local_log, outage_stats, ui):
            lab.cleanup.enter_context(patch.object(module, "dt", dates))
        app = ui.GuardianApp(lab.store, preview=True)
        for timer in (app.timer, app.clock_timer, app.uu_timer):
            timer.stop()

        def close():
            app.is_exiting = True
            app.window.close()
            app.qt.processEvents()
        self.addCleanup(close)
        lab.controller.event_callback = app.events.put
        return app

    def test_one_verified_pair_closes_one_outage_through_three_quiet_polls_and_reload(self):
        lab = Lab(self, intercepted=True)
        app = self.preview(lab)
        snapshots = []

        def observe(_):
            app._poll()
            app.qt.processEvents()
            app._refresh_stats()
            snapshots.append((lab.clock(), app.status_title.text(), app.stats_today.text()))

        lab.run(7, observe)
        self.assertEqual(lab.actions, ["refresh", "logout", "login"])
        self.assertEqual(lab.uu_calls, 0)
        self.assertTrue(all("仍未恢复" in row[2] for row in snapshots[:3]))
        self.assertTrue(all(row[1] == "已连接" for row in snapshots[3:]))
        self.assertNotIn("仍未恢复", snapshots[3][2])
        self.assertTrue(all(row[2] == snapshots[3][2] for row in snapshots[4:]))
        rows = app.local_log.read_entries()
        self.assertEqual([m for _, level, m in rows if level == "SUCCESS"], [PAIRED])
        # Do not let a subsequent stop event close the outage for the test.
        self.assertFalse(any("监控已停止" in m for _, _, m in rows))
        lab.clock.sleep(600)
        app.local_log = local_log.LocalLog(app.local_log.directory)
        app._refresh_stats()
        self.assertEqual(app.stats_today.text(), snapshots[3][2])
        stats = outage_stats.compute_day(BASE.date(), app.local_log.read_entries())
        self.assertEqual(stats.count, 1)
        self.assertFalse(stats.longest.ongoing)
        self.assertEqual(stats.total_seconds, snapshots[3][0] - snapshots[0][0])

    def test_ordinary_wire_reply_or_lost_reply_then_verified_access_closes_outage(self):
        import requests
        for lost in (False, True):
            with self.subTest(lost=lost):
                try:
                    lab = Lab(self, intercepted=True)
                    app = self.preview(lab)
                    def back():
                        lab.app = lab.direct = "ok"
                        if lost:
                            raise requests.ReadTimeout("fixture only")
                    lab.after_ordinary = back
                    snapshots = []
                    def receive(n):
                        app._poll()
                        app._refresh_stats()
                        snapshots.append((lab.clock(), app.stats_today.text()))
                    lab.run(7, receive)
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertIn("仍未恢复", snapshots[1][1])
                    self.assertNotIn("仍未恢复", snapshots[2][1])
                    self.assertTrue(all(row[1] == snapshots[2][1] for row in snapshots[3:]))
                    lab.clock.sleep(600)
                    app.local_log = local_log.LocalLog(app.local_log.directory)
                    rows = app.local_log.read_entries()
                    self.assertEqual([msg for _, level, msg in rows if level == "SUCCESS"],
                                     ["国内访问已恢复，未确认本次登录建立了新会话"])
                    stats = outage_stats.compute_day(BASE.date(), rows)
                    self.assertEqual(stats.count, 1)
                    self.assertEqual(stats.total_seconds, snapshots[2][0] - snapshots[0][0])
                    self.assertFalse(stats.longest.ongoing)
                finally:
                    self.doCleanups()

    def test_residual_offline_portal_does_not_restart_outage_after_release(self):
        from exit_lab import Desktop
        for transition in ("during release", "later", "after restart"):
            with self.subTest(transition=transition):
                try:
                    desk = Desktop(self)
                    lab = desk.lab
                    app = self.preview(lab)
                    desk.on_close = desk.leave_proxy
                    def cleared():
                        lab.direct = lab.app = "ok"
                        lab.online = transition == "later"
                    desk.after_write = cleared
                    def receive(_):
                        app._poll()
                        app._refresh_stats()
                    lab.run(8, receive)
                    lab.online = False
                    if transition == "after restart":
                        lab.restart()
                        lab.controller.event_callback = app.events.put
                    lab.run(11, receive)
                    self.assertEqual(lab.actions, ["refresh", "logout", "login", "close", "manual-off"])
                    self.assertEqual(lab.uu_calls, 0)
                    self.assertEqual(app.status_title.text(), "已连接")
                    self.assertNotIn("仍未恢复", app.stats_today.text())
                    lab.clock.sleep(600)
                    app.local_log = local_log.LocalLog(app.local_log.directory)
                    day = outage_stats.compute_day(BASE.date(), app.local_log.read_entries())
                    self.assertEqual(day.count, 1)
                    self.assertFalse(day.longest.ongoing)
                finally:
                    self.doCleanups()

    def test_first_full_success_after_partial_or_unknown_is_never_coalesced(self):
        from exit_lab import Desktop
        for transient in ("direct", "application", "unknown"):
            with self.subTest(transient=transient):
                try:
                    desk = Desktop(self)
                    lab = desk.lab
                    app = self.preview(lab)
                    desk.on_close = desk.leave_proxy

                    def cleared():
                        lab.direct = lab.app = "ok"
                    desk.after_write = cleared
                    samples = {}

                    def receive(n):
                        app._poll()
                        app._refresh_stats()
                        rows = app.local_log.read_entries()
                        samples[n] = (int(lab.clock()), outage_stats.compute_day(BASE.date(), rows))
                        if n == 8:
                            lab.online = False
                        if n == 10:
                            lab.direct = lab.app = "timeout"
                        if n == 12:
                            if transient == "direct":
                                lab.direct = "ok"
                            elif transient == "application":
                                lab.app = "ok"
                            else:
                                lab.direct = lab.app = "intercept"
                        if n == 15:
                            lab.direct = lab.app = "ok"

                    lab.run(20, receive)
                    self.assertEqual(lab.actions, ["refresh", "logout", "login", "close", "manual-off"])
                    self.assertEqual(lab.uu_calls, 0)
                    for n in range(11, 16):
                        self.assertEqual(samples[n][1].count, 2)
                        self.assertTrue(samples[n][1].outages[-1].ongoing)
                    t0, t1 = samples[11][0], samples[16][0]
                    for n in range(16, 21):
                        day = samples[n][1]
                        self.assertEqual(day.count, 2)
                        self.assertFalse(day.outages[-1].ongoing)
                        self.assertEqual(day.outages[-1].seconds, t1 - t0)
                    lab.clock.sleep(600)
                    app.local_log = local_log.LocalLog(app.local_log.directory)
                    app._refresh_stats()
                    self.assertNotIn("仍未恢复", app.stats_today.text())
                    entries = app.local_log.read_entries()
                    self.assertEqual(outage_stats.compute_day(BASE.date(), entries), samples[16][1])
                    self.assertEqual(sum(t >= BASE + dt.timedelta(seconds=t1) and level == "SUCCESS"
                                         and m.startswith("网络连接正常") for t, level, m in entries), 1)
                finally:
                    self.doCleanups()

    def test_login_acceptance_partial_access_or_failure_never_ends_the_outage(self):
        for condition in ("direct", "app", "no-internet", "still", "rejected"):
            with self.subTest(condition=condition):
                try:
                    lab = Lab(self, intercepted=True)
                    app = self.preview(lab)
                    if condition in ("direct", "app"):
                        lab.after_login = lambda: setattr(lab, condition, "timeout")
                    else:
                        lab.login = condition
                    lab.run(4, lambda _: app._poll())
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"])
                    app._refresh_stats()
                    self.assertIn("仍未恢复", app.stats_today.text())
                    entries = app.local_log.read_entries()
                    self.assertFalse(any(message == PAIRED for _, _, message in entries))
                    stats = outage_stats.compute_day(BASE.date(), entries)
                    self.assertTrue(stats.longest.ongoing)
                finally:
                    self.doCleanups()

    def test_exact_success_and_legacy_markers_only(self):
        start = (BASE, "WARNING", "直连外网不可用")
        end = BASE + dt.timedelta(seconds=45)
        for level, message in [("INFO", PAIRED), ("ERROR", PAIRED),
                               ("SUCCESS", "已提交一次配对登录，将独立核对会话及国内访问"),
                               ("SUCCESS", "普通应用国内访问通过，物理直连尚未恢复，保留校园会话"),
                               ("SUCCESS", "直连有响应，国内直连通过，应用路径未确认"),
                               ("SUCCESS", "尚未证实" + PAIRED)]:
            with self.subTest(level=level, message=message):
                stats = outage_stats.compute_day(BASE.date(), [start, (end, level, message)], end)
                self.assertTrue(stats.longest.ongoing)
        for message in ("网络连接正常（校园网直连）", "已自动重连，网络恢复正常", PAIRED,
                        "已重新测通国内直连与应用，保留原操作限额"):
            entries = [start, (end, "SUCCESS", message), (end, "SUCCESS", PAIRED)]
            stats = outage_stats.compute_day(BASE.date(), entries, end + dt.timedelta(minutes=10))
            self.assertEqual((stats.count, stats.total_seconds, stats.longest.ongoing), (1, 45, False))


if __name__ == "__main__":
    unittest.main()
