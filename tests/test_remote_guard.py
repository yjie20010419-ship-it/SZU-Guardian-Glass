"""Synthetic raw service, process, CLI and socket snapshots. No installed app."""
import os
import subprocess
import unittest
from dataclasses import replace
from unittest.mock import patch

from guard_lab import Lab, idle_uu
from szu_guardian import remote_guard as rg
from szu_guardian.remote_guard import Activity, cli_state


class ObservationTests(unittest.TestCase):
    def test_only_explicit_current_cli_data_is_admissible(self):
        for message in ("No active device connections",
                        '{"success":true,"data":{"connections":[],"total":0,"hasActiveConnections":false}}'):
            self.assertIs(cli_state(message), Activity.IDLE)
        for wrong in ("", "0", "null", "[]", "{}", "unknown", "No active device connection",
                      '{"connections":[]}', '{"hasActiveConnections":false,"total":0}',
                      '{"isControlled":true,"data":{"connections":[],"total":0,"hasActiveConnections":false}}',
                      '{"reconnecting":true,"data":{"connections":[],"total":0,"hasActiveConnections":false}}',
                      '{"data":{"success":false,"connections":[],"total":0,"hasActiveConnections":false}}',
                      '{"data":{"code":400,"connections":[],"total":0,"hasActiveConnections":false}}',
                      '{"data":{"isControlled":"false","connections":[],"total":0,"hasActiveConnections":false}}',
                      '{"hasActiveConnections":false,"total":false,"connections":[]}',
                      '{"hasActiveConnections":false,"total":0,"connections":[],"error":"timeout"}',
                      '{"hasActiveConnections":false,"total":0,"connections":[],"connectionState":"pending"}',
                      '{"total":0,"total":1,"connections":[],"hasActiveConnections":false}',
                      '{"connections":[],"total":0,"hasActiveConnections":false,"pending":1}',
                      '{"connections":[],"total":0,"hasActiveConnections":false,"reconnecting":true}',
                      '{"connections":[],"total":0,"hasActiveConnections":false,"isControlled":true}',
                      '{"connections":[{}],"total":0,"hasActiveConnections":false}',
                      '{"connections":[{}],"data":{"total":0,"hasActiveConnections":false,"connections":[]}}'):
            self.assertIsNot(cli_state(wrong), Activity.IDLE, wrong)

    def test_wildcard_and_idle_control_channel_pass_only_after_quiet_and_device_readback(self):
        lab = Lab(self)
        guard = lab.flow.remote
        self.assertIs(guard.observe(), Activity.UNKNOWN)
        self.assertIn("60 秒", guard.reason)
        lab.clock.sleep(59)
        self.assertIs(guard.confirm(), Activity.UNKNOWN)
        self.assertEqual(lab.called_cli, 0)
        lab.clock.sleep(1)
        self.assertIs(guard.confirm(), Activity.IDLE)
        self.assertTrue(guard.immediate())
        self.assertEqual(lab.called_cli, 1)
        lab.clock.sleep(5.1)
        self.assertFalse(guard.immediate())

    def test_sparse_failed_or_disappearing_reader_is_never_an_idle_vote(self):
        for issue in ("denied", "empty", "system", "disappeared", "partial", "stopped-service", "bad-owner",
                      "missing-cli", "bad-signature", "expired", "timeout", "video-error", "no-server-endpoints"):
            with self.subTest(issue=issue):
                lab = Lab(self)
                guard = lab.flow.remote
                guard.observe()
                lab.clock.sleep(70)
                if issue == "denied":
                    lab.readable = False
                elif issue == "empty":
                    lab.rows.clear()
                elif issue == "system":
                    lab.rows = OSError("fixture-private")
                elif issue == "disappeared":
                    del lab.uu[911]
                elif issue == "partial":
                    lab.rows.append(["TCP", "0.0.0.0:445", "bad"])
                elif issue == "stopped-service":
                    lab.service_pid = 1111
                elif issue == "bad-owner":
                    lab.uu[910] = replace(lab.uu[910], session=63)
                elif issue == "missing-cli":
                    lab.companion.unlink()
                elif issue == "bad-signature":
                    lab.trusted = False
                elif issue == "expired":
                    lab.cli = ""
                elif issue == "timeout":
                    lab.cli = subprocess.TimeoutExpired("fixture", 2)
                elif issue == "video-error":
                    lab.encoder = PermissionError("private")
                else:
                    lab.rows = [r for r in lab.rows if r[-1] != "911"]
                for _ in range(3):
                    self.assertIsNot(guard.confirm(), Activity.IDLE)
                    self.assertFalse(guard.immediate())
                    self.assertNotIn("private", guard.reason)
                    lab.clock.sleep(180)
                self.doCleanups()

    def test_valid_process_and_socket_inventory_without_uu_needs_no_cli(self):
        lab = Lab(self)
        lab.rows = [r for r in lab.rows if int(r[-1]) not in (910, 911, 912, 913)]
        lab.uu = {p: row for p, row in lab.uu.items() if row.name not in rg.UU}
        self.assertIs(lab.flow.remote.confirm(), Activity.IDLE)
        self.assertTrue(lab.flow.remote.immediate())
        self.assertEqual(lab.called_cli, 0)
        lab.readable = False
        self.assertFalse(lab.flow.remote.immediate())

    def test_real_handshake_forwarded_or_static_sessions_veto_idle_cli(self):
        for row in (
            "TCP 10.42.0.11:6000 1.0.0.1:443 SYN_SENT 911",
            "TCP 10.42.0.11:6000 1.0.0.1:443 CLOSE_WAIT 911",
            "TCP 10.42.0.11:5944 1.0.0.1:443 ESTABLISHED 911",
            "TCP 10.42.0.11:7021 1.0.0.1:443 ESTABLISHED 911",
            "TCP 10.42.0.11:6122 10.42.0.30:6000 ESTABLISHED 910",
            "TCP 127.0.0.1:8871 127.0.0.1:8789 ESTABLISHED 911",
            "UDP 10.42.0.11:17710 *:* 911",
            "UDP 0.0.0.0:62122 *:* 911",
            "UDP 0.0.0.0:62122 *:* 910",
            "TCP 10.42.0.11:49440 10.42.0.30:61234 ESTABLISHED 920",
            "TCP 127.0.0.1:49440 127.0.0.1:61234 ESTABLISHED 920",
        ):
            with self.subTest(row=row.split()[-1]):
                lab = Lab(self)
                guard = lab.flow.remote
                lab.rows.append(row.split())
                if row.endswith("61234 ESTABLISHED 920"):
                    lab.rows.append("TCP 127.0.0.1:61234 127.0.0.1:49440 ESTABLISHED 930".split())
                for _ in range(3):
                    lab.clock.sleep(120)
                    self.assertIsNot(guard.confirm(), Activity.IDLE)
                self.assertEqual(lab.called_cli, 0)
                self.doCleanups()

    def test_active_video_vetoes_an_empty_local_controller_report(self):
        lab = Lab(self)
        guard = lab.flow.remote
        guard.observe()
        lab.clock.sleep(120)
        lab.encoder = True
        self.assertIs(guard.confirm(), Activity.ACTIVE)
        self.assertEqual(lab.called_cli, 1)
        lab.encoder = False
        lab.clock.sleep(119.9)
        self.assertIs(guard.confirm(), Activity.UNKNOWN)
        lab.clock.sleep(0.2)
        self.assertIs(guard.confirm(), Activity.IDLE)
        self.assertTrue(guard.immediate())

    def test_process_generation_and_activity_counter_protect_latest_submit(self):
        lab = Lab(self)
        guard = lab.flow.remote
        guard.observe()
        lab.clock.sleep(120)
        self.assertIs(guard.confirm(), Activity.IDLE)
        lab.uu[911] = replace(lab.uu[911], born=9999)
        self.assertFalse(guard.immediate())
        lab.clock.sleep(119)
        self.assertIs(guard.confirm(), Activity.UNKNOWN)
        lab.clock.sleep(1)
        self.assertIs(guard.confirm(), Activity.IDLE)
        lab.uu[911] = replace(lab.uu[911], transferred=1000000)
        self.assertFalse(guard.immediate())
        lab.clock.sleep(120)
        self.assertIs(guard.confirm(), Activity.IDLE)
        lab.uu[911] = replace(lab.uu[911], transferred=200)
        self.assertFalse(guard.immediate())

    def test_cross_sample_replacement_and_recent_windows_remote_activity(self):
        lab = Lab(self)
        guard = lab.flow.remote
        first = lab.inventory()
        second = dict(first)
        second[911] = replace(first[911], born=77)
        with patch.object(rg.win, "processes", side_effect=[first, second]):
            self.assertIs(guard.observe(), Activity.UNKNOWN)
        lab.rdp = True
        lab.clock.sleep(180)
        self.assertIs(guard.observe(), Activity.ACTIVE)
        lab.rdp = False
        lab.clock.sleep(10)
        self.assertIs(guard.observe(), Activity.UNKNOWN)
        lab.clock.sleep(109)
        self.assertIs(guard.observe(), Activity.UNKNOWN)
        lab.clock.sleep(1)
        self.assertIs(guard.confirm(), Activity.IDLE)

    def test_stationary_positive_to_standby_then_late_rejoin_at_production_cadence(self):
        for late in (False, True):
            with self.subTest(late=late):
                lab = Lab(self, intercepted=True)
                # A passive screen still has an established transport.
                extra = "TCP 10.42.0.11:61555 1.0.0.1:6000 ESTABLISHED 911".split()
                lab.rows.append(extra)
                snapshot = []

                def change(n):
                    if n == 4:
                        self.assertEqual(lab.state.duplicates, 1)
                        self.assertEqual(lab.gate, 0)
                        lab.rows.remove(extra)
                    if n >= 4:
                        snapshot.append((lab.clock(), lab.actions.count("logout")))

                if late:
                    lab.before_wire = lambda _: lab.rows.append(extra)
                lab.run(30, change)
                self.assertEqual(snapshot[:2], [(94, 0), (124, 0)])
                self.assertEqual(lab.actions.count("logout"), 0 if late else 1)
                self.assertEqual(lab.actions.count("login"), 0 if late else 1)
                self.assertEqual(lab.uu_calls, 0)
                self.doCleanups()
