import datetime as dt
import tempfile
import unittest
from pathlib import Path

from szu_guardian import run_marker
from szu_guardian.outage_stats import compute_day


# Fixed synthetic dates exercise the same-day and previous-day formats.
NOW = dt.datetime(2000, 1, 2, 12)
LAST = NOW - dt.timedelta(hours=7, minutes=8)


class RunMarkerTests(unittest.TestCase):

    def test_clean_exit_is_not_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            self.assertFalse(run_marker.begin(folder))
            run_marker.end(folder)
            self.assertFalse((folder / run_marker.MARKER).exists())
            self.assertFalse(run_marker.begin(folder))

    def test_killed_run_is_reported_next_start(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            run_marker.begin(folder)  # process killed: end() never ran
            self.assertTrue(run_marker.begin(folder))

    def test_message_states_the_unguarded_gap(self):
        text = run_marker.unclean_message(LAST, NOW)
        self.assertIn('没有正常退出', text)
        self.assertIn('04:52', text)
        self.assertIn('7 小时 8 分钟', text)
        self.assertIn('01-01 12:00', run_marker.unclean_message(NOW - dt.timedelta(days=1), NOW))
        self.assertNotIn('记录在', run_marker.unclean_message(None, NOW))

    def test_notice_is_not_counted_as_a_network_outage(self):
        line = run_marker.unclean_message(LAST, NOW)
        stats = compute_day(NOW.date(), [(NOW, 'WARNING', line)])
        self.assertEqual(stats.count, 0)

    def test_unwritable_folder_does_not_raise(self):
        with tempfile.TemporaryDirectory() as temp:
            blocker = Path(temp) / 'file'
            blocker.write_text('x')
            self.assertFalse(run_marker.begin(blocker))  # parent is a file
            run_marker.end(blocker)


if __name__ == '__main__':
    unittest.main()
