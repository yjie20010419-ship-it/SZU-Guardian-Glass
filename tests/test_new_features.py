import datetime as dt
import threading
import time
import unittest

from szu_guardian import uu_remote
from szu_guardian.net_watch import AddressChangeWatcher
from szu_guardian.outage_stats import compute_day, describe, format_duration
from szu_guardian.uu_remote import RestartResult


DAY = dt.date(2000, 1, 1)


def at(hour, minute=0, second=0):
    return dt.datetime.combine(DAY, dt.time(hour, minute, second))


# Synthetic day: a brief interruption, then one longer outage with
# repeated warnings. Only a success should close the second outage.
EPISODE = [
    (at(7), "SUCCESS", "网络连接正常"),
    (at(7, 5), "WARNING", "认证已失效"),
    (at(7, 5, 12), "SUCCESS", "已自动重连"),
    (at(8, 10, 5), "WARNING", "认证已失效"),
    (at(8, 11), "WARNING", "模拟请求已接受，外网仍不可用"),
    (at(8, 15), "WARNING", "认证已失效"),
    (at(8, 35, 35), "SUCCESS", "已自动重连"),
    (at(8, 36), "INFO", "完成模拟检测"),
]


class OutageStatsTests(unittest.TestCase):
    def test_episode_counts_two_outages_and_longest(self):
        stats = compute_day(DAY, EPISODE, now=at(9))
        self.assertEqual(stats.count, 2)
        self.assertEqual(stats.outages[0].seconds, 12)
        self.assertEqual(stats.longest.start, at(8, 10, 5))
        self.assertEqual(stats.longest.end, at(8, 35, 35))
        self.assertEqual(stats.longest.seconds, 25 * 60 + 30)
        text = describe(stats, "今天")
        self.assertIn("掉线 2 次", text)
        self.assertIn("08:10–08:35", text)

    def test_ongoing_outage_and_program_exit(self):
        entries = [
            (at(12), "WARNING", "直连外网不可用"),
            (at(12, 5), "INFO", "程序退出"),
            (at(13), "WARNING", "直连外网不可用"),
        ]
        stats = compute_day(DAY, entries, now=at(13, 30))
        self.assertEqual(stats.count, 2)
        self.assertEqual(stats.outages[0].seconds, 300)
        self.assertTrue(stats.outages[1].ongoing)
        self.assertIn("仍未恢复", describe(stats, "今天"))

    def test_quiet_day(self):
        self.assertIn("没有掉线", describe(compute_day(DAY, []), "今天"))
        self.assertEqual(format_duration(8), "8 秒")
        self.assertEqual(format_duration(1890), "31 分钟")
        self.assertEqual(format_duration(4000), "1 小时 6 分钟")


class NetWatchTests(unittest.TestCase):
    def test_burst_of_changes_fires_once_after_settling(self):
        changes = threading.Semaphore(0)
        fired = []

        def wait_for_change():
            changes.acquire()
            return True

        watcher = AddressChangeWatcher(lambda: fired.append(time.monotonic()), settle_seconds=0.3, wait_for_change=wait_for_change)
        watcher.start()
        for _ in range(4):
            changes.release()
            time.sleep(0.05)
        time.sleep(1.2)
        watcher.stop()
        changes.release()
        self.assertEqual(len(fired), 1)


# Synthetic socket table. Include public, fake-IP, loopback and LAN peers,
# an inactive connection and an unrelated process. No sockets are opened.
NETSTAT = """
  Proto  Local Address          Foreign Address        State           PID
  TCP    10.42.0.11:50001       8.8.8.8:443            ESTABLISHED     111
  TCP    10.42.0.11:50002       198.18.0.2:443         ESTABLISHED     111
  TCP    127.0.0.1:50003        127.0.0.1:50000        ESTABLISHED     111
  TCP    10.42.0.11:50004       10.42.0.1:80           ESTABLISHED     111
  TCP    10.42.0.11:50005       1.1.1.1:443            TIME_WAIT       111
  TCP    10.42.0.11:50006       1.1.1.1:443            ESTABLISHED     222
"""


class UuOnlineTests(unittest.TestCase):
    def test_counts_only_external_established_connections_of_uu(self):
        self.assertEqual(uu_remote.parse_established(NETSTAT, {111}), 2)
        self.assertEqual(uu_remote.parse_established(NETSTAT, {1}), 0)

    def test_wait_reports_online_offline_or_unknown(self):
        sleeps = []
        probes = iter([0, 0, 5])
        self.assertEqual(uu_remote.wait_until_online(sleeps.append, timeout=60, probe=lambda: next(probes)), 5)
        self.assertEqual(uu_remote.wait_until_online(lambda _: None, timeout=0, probe=lambda: 0), 0)
        self.assertIsNone(uu_remote.wait_until_online(lambda _: None, timeout=0, probe=lambda: None))

    def run_verify(self, waits):
        restarts = []
        waits = iter(waits)

        def restarter(progress, sleeper):
            restarts.append(1)
            return RestartResult(True, "UU 远程已重启（主程序 + 后台服务）")

        result = uu_remote.restart_and_verify(
            None, lambda _: None, restarter=restarter, waiter=lambda sleeper: next(waits)
        )
        return result, len(restarts)

    def test_verified_on_first_try(self):
        result, restarts = self.run_verify([6])
        self.assertTrue(result.success)
        self.assertIn("已确认上线", result.message)
        self.assertEqual(restarts, 1)

    def test_retries_once_when_not_online(self):
        result, restarts = self.run_verify([0, 4])
        self.assertTrue(result.success)
        self.assertIn("第二次重启后已确认上线", result.message)
        self.assertEqual(restarts, 2)

    def test_gives_up_after_two_restarts(self):
        result, restarts = self.run_verify([0, 0])
        self.assertFalse(result.success)
        self.assertIn("重启两次后仍未连上服务器", result.message)
        self.assertEqual(restarts, 2)

    def test_failed_restart_is_returned_as_is(self):
        result = uu_remote.restart_and_verify(
            None, lambda _: None,
            restarter=lambda p, s: RestartResult(False, "未检测到 UU 远程，已跳过重启", "warning"),
            waiter=lambda sleeper: self.fail("should not wait"),
        )
        self.assertFalse(result.success)


if __name__ == "__main__":
    unittest.main()
