"""The last complete Windows snapshot has to veto *either* kind of conflict."""
import unittest
from unittest.mock import patch

from exit_lab import Desktop
from szu_guardian import uu_remote as uu

FULL = ["refresh", "logout", "login", "close", "manual-off", "refresh", "logout", "login"]


class JointTests(unittest.TestCase):
    def drive(self, index, kind):
        d = Desktop(self)
        l = d.lab
        d.on_close = d.leave_proxy
        d.after_write = lambda: setattr(l, "app", "timeout")
        seen, trace, later = [], [], []
        immediate, shell = l.flow.remote.immediate, uu._run
        sampling = done = False

        def last():
            nonlocal sampling, done
            # The preflight may also observe remote status. Target only
            # the actual callback after its durable first-byte marker.
            if (len(l.actions) != index
                    or index in (6, 7) and l.state.journal.record.campus != FULL[index]):
                return immediate()
            sampling, done = True, False
            try:
                return immediate()
            finally:
                sampling, done = False, True

        def query(argv, **kwargs):
            result = shell(argv, **kwargs)
            if (len(l.actions) != index or not (sampling or done)
                    or "netstat.exe" not in str(argv[0]).lower()):
                return result
            trace.append((sampling, argv[1:]))
            if done:
                later.append(argv[1:])
            if kind == "stable" or kind == "later" and not done:
                return result
            if seen:
                return result
            seen.append(True)
            code, data = result
            if kind == "owner":
                # Disappears immediately after this ONE table.
                return code, data + "\nTCP [::]:8989 [::]:0 LISTENING 990"
            if kind == "unknown":
                return code, data + "\nTCP [::]:8989 [::]:0 LISTENIN 990"
            if kind == "late":
                l.clock.sleep(.8)
                return result
            for seq in range(6):
                data += f"\nTCP 10.42.0.11:{58000 + seq} 1.1.1.1:443 ESTABLISHED 911"
            return code, data + "\nUDP 0.0.0.0:59317 *:* 911"

        with patch.object(l.flow.remote, "immediate", new=last), patch.object(uu, "_run", new=query):
            # Stop at the first decision, before any later independent
            # observation can re-authorise a not-yet-sent paired login.
            for _ in range(30):
                done = False
                l.tick()
                if trace:
                    break
                l.clock.sleep(l.state.check_delay(l.controller.next_delay(l.config, 1)))
        self.assertTrue(trace, l.summary()[-350:])
        if kind in ("stable", "later"):
            self.assertFalse(later, "a second, unclassified endpoint table was read before the action")
            self.assertEqual(trace, [(True, ["-ano"])])
            self.assertEqual(l.actions[:index + 1], FULL[:index + 1])
        else:
            self.assertTrue(seen)
            self.assertEqual(l.actions, FULL[:index], l.summary()[-450:])
        return l

    def test_no_new_unclassified_table_between_final_vote_and_action(self):
        for index in range(3, 8):
            with self.subTest(action=FULL[index]):
                try:
                    self.drive(index, "later")
                finally:
                    self.doCleanups()

    def test_both_vetoes_share_a_snapshot_at_all_five_boundaries(self):
        for kind in ("remote", "owner", "unknown", "late", "stable"):
            for index in range(3, 8):
                with self.subTest(action=FULL[index], conflict=kind):
                    try:
                        self.drive(index, kind)
                    finally:
                        self.doCleanups()
