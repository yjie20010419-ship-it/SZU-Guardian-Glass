"""No test in this module starts a subprocess or restarts a real service."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

from scenarios import SimulatedLAN
from szu_guardian import uu_remote as uu
from szu_guardian.monitor import MonitorController


class UUInterlockTests(unittest.TestCase):
    SERVER = "TCP 0.0.0.0:50000 0.0.0.0:0 LISTENING 111\n"
    LAN = "TCP 10.42.0.11:50001 10.42.0.12:50002 ESTABLISHED 222\n"
    IMAGES = {uu.ONLINE_IMAGE: 111, uu.CLIENT_IMAGE: 222, uu.SERVICE_IMAGES[0]: 333, uu.SERVICE_IMAGES[2]: 444}

    def setUp(self):
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        # These original tests isolate tasklist, netstat and generation
        # races. The added controller/video veto is tested separately.
        protected = SimpleNamespace(remember=lambda: True, final=lambda: True,
                                    listeners=lambda: (tuple(self.SERVER.split()),),
                                    frontend_absent=lambda: True, fresh_signals=lambda: True)
        self.patches.enter_context(patch.object(uu, "_restart_guard", return_value=protected))
        self.inventory = {
            name: (0, f'"{name}","{pid}","Console","1","1,200 K"\r\n')
            for name, pid in self.IMAGES.items()
        }
        self.sockets = (0, self.SERVER)
        self.restarts = Mock(return_value=uu.RestartResult(True, "simulated"))
        self.cancelled = False
        self.network_ready = True
        self.scans = 0
        self.seconds = 0.0
        self.generation = 17
        self.actions = []
        self.when_scanning = lambda: None
        self.when_listing = lambda: None
        self.patches.enter_context(patch.object(uu, "time", SimpleNamespace(monotonic=lambda: self.seconds)))
        self.identities = self.patches.enter_context(patch.object(uu, "_uu_generations", side_effect=self.fingerprint))
        self.patches.enter_context(patch.object(uu, "_run", side_effect=self.machine))
        self.launch = self.patches.enter_context(patch.object(uu, "find_launch_command", return_value=["dummy.exe"]))
        self.kill = self.patches.enter_context(patch.object(uu, "_kill_image", side_effect=AssertionError("no kill")))
        self.start = self.patches.enter_context(patch.object(uu, "_launch", side_effect=AssertionError("no start")))
        self.patches.enter_context(patch.object(uu, "query_service", return_value=uu.ServiceState(4, 333)))
        self.service = self.patches.enter_context(patch.object(uu, "_restart_service", return_value=("restarted", "")))
        self.patches.enter_context(patch.object(uu, "_image_running", return_value=True))

    def fingerprint(self, processes):
        if self.generation is None:
            return None
        return frozenset((name, pid, self.generation) for name, pids in processes.items() for pid in pids)

    def machine(self, command, **_kwargs):
        if command[0].endswith("tasklist.exe"):
            self.actions.append("list")
            self.when_listing()
            value = self.inventory[command[2].split(" ")[-1]]
        else:
            self.assertTrue(command[0].endswith("netstat.exe"))
            self.actions.append("sockets")
            self.scans += 1
            self.when_scanning()
            value = self.sockets
        if isinstance(value, Exception):
            raise value
        return value

    def try_repair(self, *, real_guard=False):
        return uu.recover_if_offline(
            lambda _: None, sleeper=lambda _: None, cancelled=lambda: self.cancelled,
            network_ready=lambda: self.network_ready,
            restarter=None if real_guard else self.restarts, waiter=lambda _: 1,
        )

    def assert_protected(self):
        self.assertIsNone(uu.automatic_restart_probe())
        self.assertFalse(self.try_repair().success)
        self.restarts.assert_not_called()
        self.kill.assert_not_called()

    def test_active_lan_connection_in_any_uu_process_is_protected(self):
        for image, pid in self.IMAGES.items():
            with self.subTest(image=image):
                self.sockets = (0, self.SERVER + self.LAN.replace("222", str(pid)))
                self.assertEqual(uu.automatic_restart_probe(), 1)
                self.try_repair()
                self.restarts.assert_not_called()

    def test_each_tasklist_failure_or_bad_pid_is_unknown_even_with_other_rows(self):
        self.sockets = (0, self.SERVER + self.LAN)
        for image in self.IMAGES:
            valid = self.inventory[image][1]
            for bad in (
                (1, ""), (-1, "TimeoutExpired"), (0, ""), (0, "garbage"),
                (0, f'"{image}","oops","Console","1","1 K"\n'),
                (0, f'"{image}","1234"\n'),
                (0, f'"{image}","1234","Console","1","incomplete'),
                (0, valid + "incomplete\n"), (0, valid + valid),
                (0, "INFO: unspecified error"), subprocess.TimeoutExpired("tasklist", 1),
            ):
                with self.subTest(image=image, bad=repr(bad)), patch.dict(self.inventory, {image: bad}):
                    self.assert_protected()

    def test_no_uu_server_is_unknown(self):
        self.inventory[uu.ONLINE_IMAGE] = (0, "INFO: No tasks are running which match the specified criteria.")
        self.assert_protected()

    def test_explicit_absence_is_distinct_from_failed_process_lookup(self):
        for absent in (
            "INFO: No tasks are running which match the specified criteria.",
            "信息: 没有运行的任务匹配指定标准。",
        ):
            with self.subTest(absent=absent):
                self.inventory[uu.CLIENT_IMAGE] = (0, absent)
                self.assertEqual(uu._image_pids(uu.CLIENT_IMAGE), set())
                self.assertEqual(uu.automatic_restart_probe(), 0)

    def test_netstat_timeout_bad_pid_partial_row_or_omitted_server_is_unknown(self):
        for faulty in (
            (1, self.SERVER), (0, ""), (0, "Active Connections\n"),
            (0, self.SERVER + self.LAN.rsplit(" ", 1)[0]),
            (0, self.SERVER + self.LAN.replace("222", "bad")),
            (0, self.SERVER + self.LAN.replace("10.42.0.12", "invalid")),
            (0, self.SERVER + "TCP local"), (0, self.SERVER.replace("111", "444")),
            subprocess.TimeoutExpired("netstat", 1),
        ):
            with self.subTest(faulty=repr(faulty)):
                self.sockets = faulty
                self.assert_protected()

    def test_changed_pid_between_two_snapshots_invalidates_a_zero_count(self):
        def during():
            self.inventory[uu.CLIENT_IMAGE] = (
                0, f'"{uu.CLIENT_IMAGE}","{1000 + self.scans}","Console","1","1 K"'
            )
        self.when_scanning = during
        self.assert_protected()

    def test_incomplete_final_inventory_does_not_restart(self):
        def during():
            if self.scans == 4:
                self.inventory[uu.CLIENT_IMAGE] = (1, "timeout")
        self.when_scanning = during
        self.assertFalse(self.try_repair().success)
        self.restarts.assert_not_called()

    def test_connection_arrives_during_launch_path_lookup(self):
        def lookup():
            self.sockets = (0, self.SERVER + self.LAN)
            return ["dummy.exe"]
        self.launch.side_effect = lookup
        self.assertFalse(self.try_repair().success)
        self.assertEqual(self.scans, 4)
        self.restarts.assert_not_called()

    def test_cancel_during_launch_lookup(self):
        def lookup():
            self.cancelled = True
            return ["dummy.exe"]
        self.launch.side_effect = lookup
        self.assertFalse(self.try_repair().success)
        self.restarts.assert_not_called()

    def test_cancellation_while_final_socket_query_is_running(self):
        def during():
            self.cancelled = self.scans == 4
        self.when_scanning = during
        self.assertFalse(self.try_repair().success)
        self.assertEqual(self.scans, 4)
        self.restarts.assert_not_called()

    def test_cancellation_just_before_first_destructive_operation(self):
        def during():
            self.cancelled = self.scans == 5
        self.when_scanning = during
        self.assertFalse(self.try_repair(real_guard=True).success)
        self.assertEqual(self.scans, 5)
        self.kill.assert_not_called()

    def test_connection_appears_during_service_lookup(self):
        def query():
            self.sockets = (0, self.SERVER + self.LAN)
            return uu.ServiceState(4, 333)
        with patch.object(uu, "query_service", side_effect=query):
            self.assertFalse(self.try_repair(real_guard=True).success)
        self.kill.assert_not_called()

    def test_failed_internet_recheck_blocks_interruption(self):
        self.network_ready = False
        self.assertFalse(self.try_repair().success)
        self.restarts.assert_not_called()

    def test_known_idle_still_restarts_only_once(self):
        self.assertTrue(self.try_repair().success)
        self.restarts.assert_called_once()
        self.assertEqual(self.scans, 4)

    def assert_no_interruption(self):
        self.assertFalse(self.try_repair(real_guard=True).success)
        self.kill.assert_not_called()
        self.service.assert_not_called()
        self.start.assert_not_called()

    def test_new_connection_on_same_pid_during_last_four_lookups(self):
        def connect():
            if self.scans == 5:
                self.sockets = (0, self.SERVER + self.LAN)
        self.when_listing = connect
        self.assert_no_interruption()
        self.assertEqual(self.scans, 6)
        self.assertEqual(self.actions[-6:], ["sockets"] + 4 * ["list"] + ["sockets"])

    def test_slow_inventory_after_fifth_table_is_stale_even_if_no_new_connection(self):
        def wait_one_second():
            if self.scans == 5:
                self.seconds += 1
        self.when_listing = wait_one_second
        self.assert_no_interruption()
        self.assertEqual(self.seconds, 4)

    def test_same_pid_reborn_while_reading_last_table_is_not_the_same_process(self):
        def replace_process():
            if self.scans == 6:
                self.generation += 1
        self.when_scanning = replace_process
        self.assert_no_interruption()
        self.assertEqual(self.scans, 6)

    def test_unavailable_process_sequence_is_unknown(self):
        self.generation = None
        self.assert_no_interruption()
        self.assertEqual(self.scans, 1)

    def test_generation_changes_between_idle_samples(self):
        def replace_process():
            if self.scans == 2:
                self.generation += 1
        self.when_scanning = replace_process
        self.assert_no_interruption()
        self.assertEqual(self.scans, 2)

    def test_timeout_failure_truncation_or_new_connection_in_last_table(self):
        for failure in (
            (1, self.SERVER), (0, self.SERVER + "UDP broken"), (0, ""),
            (0, self.SERVER + self.LAN), subprocess.TimeoutExpired("netstat", 0.5),
        ):
            with self.subTest(failure=repr(failure)):
                self.scans = 0
                self.sockets = (0, self.SERVER)
                def final():
                    if self.scans == 6:
                        self.sockets = failure
                self.when_scanning = final
                self.assert_no_interruption()
                self.assertEqual(self.scans, 6)

    def test_slow_last_socket_call_cannot_authorize_restart(self):
        def slow():
            if self.scans == 6:
                self.seconds += uu._FINAL_SOCKET_BUDGET + 0.001
        self.when_scanning = slow
        self.assert_no_interruption()
        self.assertEqual(self.scans, 6)

    def test_cancel_during_last_fast_call(self):
        def cancel():
            if self.scans == 6:
                self.cancelled = True
        self.when_scanning = cancel
        self.assert_no_interruption()
        self.assertEqual(self.scans, 6)

    def test_network_lost_during_last_inventory(self):
        def lost():
            if self.scans == 5:
                self.network_ready = False
        self.when_listing = lost
        self.assert_no_interruption()
        self.assertEqual(self.scans, 5)

    def test_confirmed_idle_one_restart_no_slow_queries_after_final_table(self):
        self.kill.side_effect = lambda image: self.actions.append("stop") or True
        self.start.side_effect = lambda command: self.actions.append("launch")
        self.assertTrue(self.try_repair(real_guard=True).success)
        self.kill.assert_called_once_with(uu.CLIENT_IMAGE)
        self.service.assert_called_once()
        self.start.assert_called_once()
        self.assertEqual(self.scans, 6)
        self.assertEqual(self.actions[-3:], ["sockets", "stop", "launch"])

    def test_physical_change_expiry_stop_or_new_settings_cancel_uu(self):
        lan = SimulatedLAN()
        monitor = MonitorController(lambda _: None, lan.factory, lan.uu, clock=lan.clock)
        self.assertTrue(monitor.uu_cancelled())
        monitor._uu_client = lan.factory()
        monitor._uu_deadline = 90
        self.assertFalse(monitor.uu_cancelled())
        lan.interface += 1
        self.assertTrue(monitor.uu_cancelled())
        lan.interface -= 1
        self.assertFalse(monitor.uu_network_ready())
        lan.web = [True] * 3
        self.assertTrue(monitor.uu_network_ready())
        self.assertFalse(lan.logins)
        lan.clock.now = 90
        self.assertTrue(monitor.uu_cancelled())
        lan.clock.now = 1
        monitor.update_config(lan.config)
        self.assertTrue(monitor.uu_cancelled())
        monitor._take_pending_config()
        monitor.stop()
        self.assertTrue(monitor.uu_cancelled())
