"""Run the production automatic restart decisions with inert OS transports."""
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from guard_lab import Lab, fake_process
from szu_guardian import remote_guard as rg, uu_remote as uu


class RestartRig:
    def __init__(self, case, authority="authorized", issue="ok"):
        lab = self.lab = Lab(case)
        self.issue = issue
        self.cancel = False
        self.calls = []
        self.image = lab.uu[910]
        lab.rows = [row for row in lab.rows if row[-1] != "911" or row[3] == "LISTENING"]
        # Extra stable listeners across all four components are not sessions.
        for pid in (910, 911, 912, 913):
            lab.rows.append(f"TCP 127.0.0.1:{50000 + pid} 0.0.0.0:0 LISTENING {pid}".split())

        def use(name, **kw):
            lab.cleanup.enter_context(patch.object(uu, name, **kw))
        use("time", new=SimpleNamespace(monotonic=lab.clock))
        use("_uu_processes", side_effect=self.inventory)
        use("_uu_generations", side_effect=lambda current: tuple(sorted(
            lab.uu[pid].identity for pids in current.values() for pid in pids)))
        use("_run", side_effect=self.command)
        use("is_elevated", return_value=authority == "admin")
        use("elevated_task_exists", side_effect=lambda: self.task_lookup(authority))
        use("find_launch_command", return_value=["synthetic-frontend"])
        use("_launch", side_effect=self.launch)
        use("_image_running", side_effect=lambda _: 910 in lab.uu)
        use("_service_restart_script", return_value="inert")

    def task_lookup(self, level):
        if self.issue == "during-task-lookup":
            self.lab.encoder = True
        return level == "authorized"

    def inventory(self):
        names = (uu.CLIENT_IMAGE, *uu.SERVICE_IMAGES)
        return {name: {p.pid for p in self.lab.uu.values() if p.name == name.lower()} for name in names}

    def launch(self, command):
        assert command == ["synthetic-frontend"] and 910 not in self.lab.uu
        self.calls.append("restore")
        self.lab.uu[910] = replace(self.image, born=9017)

    def change(self):
        lab, issue = self.lab, self.issue
        if issue in ("success-active", "failure-active", "timeout-active"):
            lab.encoder = True
            lab.uu[911] = replace(lab.uu[911], transferred=2024)
            for i in range(7):
                lab.rows.append(f"TCP 10.42.0.11:{51030+i} 1.1.1.1:443 ESTABLISHED 911".split())
            for port in (53040, 53041):
                lab.rows.append(f"UDP 0.0.0.0:{port} *:* 911".split())
        elif issue == "cancel":
            self.cancel = True
        elif issue == "encoder":
            lab.encoder = True
        elif issue == "wts":
            lab.rdp = True
        elif issue == "provider":
            lab.encoder = PermissionError()
        elif issue == "udp":
            lab.rows.append("UDP 127.0.0.1:50299 *:* 911".split())
        elif issue == "new-listener":
            lab.rows.append("TCP 127.0.0.1:50299 0.0.0.0:0 LISTENING 912".split())
        elif issue == "new-transport":
            lab.rows.append("TCP 10.42.0.11:52000 1.1.1.1:443 ESTABLISHED 911".split())
        elif issue in ("orphan-zero", "orphan-unknown", "owned-port"):
            owner = {"orphan-zero": 0, "orphan-unknown": 9876, "owned-port": 911}[issue]
            lab.rows.append(f"TCP 10.42.0.11:5944 1.1.1.1:443 ESTABLISHED {owner}".split())
        elif issue == "replacement":
            lab.uu[914] = fake_process(rg.CLIENT, 914)
        elif issue == "generation":
            lab.uu[911] = replace(lab.uu[911], born=33)
        elif issue == "service":
            lab.service_pid = 913
        elif issue == "transfer":
            lab.uu[911] = replace(lab.uu[911], transferred=90000)
        elif issue == "unreadable":
            lab.readable = False

    def command(self, argv, **options):
        tool = Path(argv[0]).name
        lab, issue = self.lab, self.issue
        if tool == "netstat.exe":
            return lab.table(argv, **options)
        if tool == "taskkill.exe":
            assert argv[-1] == uu.CLIENT_IMAGE and lab.clock() >= 20
            self.calls.append("stop")
            lab.clock.sleep(90 if issue.startswith("timeout") else 1.2)
            if issue not in ("failed", "failure-active", "timeout-active"):
                del lab.uu[910]
                lab.rows = [row for row in lab.rows if row[-1] != "910"]
            self.change()
            if issue.startswith("timeout"):
                raise subprocess.TimeoutExpired("synthetic", 90)
            return (1 if issue.startswith("fail") else 0), ""
        if tool in ("cmd.exe", "schtasks.exe"):
            self.calls.append("service")
            lab.service_pid = 999
            return 0, ""
        raise AssertionError("unexpected command")

    def run(self):
        return uu.recover_if_offline(lambda _: None, cancelled=lambda: self.cancel,
                                     sleeper=self.lab.clock.sleep, waiter=lambda _: 1)


class RestartBoundaryTests(unittest.TestCase):
    def test_video_is_checked_after_slow_desktop_query_and_bounded_through_service(self):
        for scenario in ("active", "old", "idle"):
            with self.subTest(scenario=scenario):
                rig = RestartRig(self)
                try:
                    lab = rig.lab
                    def desktop():
                        if "stop" in rig.calls:
                            lab.clock.sleep(0.35 if scenario != "old" else 0)
                            lab.encoder = scenario == "active"
                            lab.snapshot_delay = 0.49
                            lab.gpu_delay = 0.28 if scenario == "old" else 0
                        return False
                    with patch.object(rg.win, "remote_desktop", side_effect=desktop):
                        rig.run()
                    expected = ["stop", "service", "restore"] if scenario == "idle" else ["stop", "restore"]
                    self.assertEqual(rig.calls, expected)
                finally:
                    self.doCleanups()

    def test_verified_idle_frontend_exit_preserves_existing_authorization_only(self):
        for level in ("ordinary", "authorized", "admin"):
            with self.subTest(level=level):
                rig = RestartRig(self, level)
                try:
                    self.assertTrue(rig.run().success)
                    expected = ["stop", "restore"] if level == "ordinary" else ["stop", "service", "restore"]
                    self.assertEqual(rig.calls, expected)
                    self.assertEqual(rig.lab.called_cli, 1)
                finally:
                    self.doCleanups()

    def test_no_service_if_exit_failed_cancelled_or_late_remote_or_identity_changed(self):
        for level in ("authorized", "admin"):
            for issue in ("failure-active", "timeout-active", "success-active", "cancel", "failed",
                          "timeout-absent", "encoder", "wts", "provider", "generation", "service",
                          "replacement", "unreadable", "udp", "new-listener", "new-transport", "transfer",
                          "orphan-zero", "orphan-unknown", "owned-port"):
                with self.subTest(level=level, issue=issue):
                    rig = RestartRig(self, level, issue)
                    try:
                        self.assertFalse(rig.run().success)
                        expected = ["stop"]
                        if issue not in ("failed", "failure-active", "timeout-active", "replacement", "unreadable"):
                            expected.append("restore")
                        self.assertEqual(rig.calls, expected)
                    finally:
                        self.doCleanups()

    def test_unknown_owner_during_last_socket_snapshot_prevents_frontend_stop(self):
        rig = RestartRig(self)
        original = rig.command
        def external(argv, **kw):
            if kw.get("timeout") == 0.5:
                rig.lab.rows.append("TCP 10.42.0.11:5944 1.1.1.1:443 ESTABLISHED 9876".split())
            return original(argv, **kw)
        with patch.object(uu, "_run", side_effect=external):
            self.assertFalse(rig.run().success)
        self.assertEqual(rig.calls, [])

    def test_late_video_and_stale_socket_batches_prevent_either_automatic_stop(self):
        for phase in ("before-client", "before-service", "extra-final-table"):
            with self.subTest(phase=phase):
                rig = RestartRig(self)
                try:
                    lab = rig.lab
                    seen = []
                    original = rig.command
                    def command(argv, **kw):
                        if Path(argv[0]).name == "netstat.exe" and lab.called_cli:
                            if not rig.calls:
                                seen.append(lab.clock())
                                waits = (0.95, 0.49, 0.49) if phase == "before-client" else (0.3, 0.3, 0.49)
                                if phase != "before-service":
                                    lab.clock.sleep(waits[len(seen) - 1])
                                    lab.encoder = True
                            elif phase == "before-service":
                                lab.clock.sleep(0.51)
                                lab.encoder = True
                        return original(argv, **kw)
                    with patch.object(uu, "_run", side_effect=command):
                        self.assertFalse(rig.run().success)
                    self.assertEqual(rig.calls, ["stop", "restore"] if phase == "before-service" else [])
                finally:
                    self.doCleanups()

    def test_authorization_lookup_cannot_use_a_previous_quiet_sample(self):
        rig = RestartRig(self, "authorized", "during-task-lookup")
        self.assertFalse(rig.run().success)
        self.assertEqual(rig.calls, ["stop", "restore"])

    def test_local_proxy_udp_and_unverifiable_tcp_are_not_idle(self):
        for cause in ("udp", "tcp", "controller", "cli-failed", "encoder", "provider"):
            with self.subTest(cause=cause):
                rig = RestartRig(self)
                try:
                    lab = rig.lab
                    if cause == "udp":
                        lab.rows.append("UDP 127.0.0.1:50299 *:* 911".split())
                    elif cause == "tcp":
                        lab.rows.append("TCP 127.0.0.1:50299 127.0.0.1:8181 ESTABLISHED 911".split())
                        lab.rows.append("TCP 127.0.0.1:8181 127.0.0.1:50299 ESTABLISHED 930".split())
                    elif cause == "controller":
                        lab.cli = '{"isControlled":true}'
                    elif cause == "cli-failed":
                        lab.cli = subprocess.TimeoutExpired("synthetic", 2)
                    else:
                        lab.encoder = True if cause == "encoder" else PermissionError()
                    self.assertFalse(rig.run().success)
                    self.assertEqual(rig.calls, [])
                finally:
                    self.doCleanups()

    def test_manual_retry_after_user_confirmed_first_stop_needs_fresh_guard(self):
        rig = RestartRig(self)
        rig.lab.encoder = True
        real = uu.restart_uu_remote
        def restart(*args, **kwargs):
            if "before_stop" in kwargs:
                return real(*args, **kwargs)
            return uu.RestartResult(True, "ok")
        with patch.object(uu, "restart_uu_remote", side_effect=restart) as stop:
            result = uu.restart_and_verify(sleeper=rig.lab.clock.sleep, waiter=lambda _: 0)
        self.assertFalse(result.success)
        self.assertEqual(stop.call_count, 2)
        self.assertIn("before_stop", stop.call_args.kwargs)
        self.assertEqual(rig.calls, [])


if __name__ == "__main__":
    unittest.main()
