"""A fake Windows installation. Only registry reads and socket lists are exposed."""
from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import patch
import winreg

from guard_lab import Lab, fake_process
from szu_guardian import flclash, paths, relogin, uu_remote as uu, windows_state as win

IDENTIFY = flclash.proxy_identity
MANUAL = paths.windows_proxy


class RegistryKey:
    def __init__(self, name):
        self.name = name

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class WindowsProxy:
    def __init__(self, case, *, helper=True):
        lab = self.lab = Lab(case, intercepted=True)
        self.reads = []
        self.conflict = False
        self.work = lab.root / "Mock Application"
        self.work.mkdir()
        self.exe = self.work / "FlClash.exe"
        self.packaged = self.work / "FlClashHelperService.exe"
        self.installed = lab.root / "Service" / self.packaged.name
        self.installed.parent.mkdir()
        for path in (self.exe, self.packaged, self.installed):
            path.write_bytes(b"inert fixture, never executed")
        lab.uu[924] = fake_process("flclash.exe", 924)
        if helper:
            lab.uu[925] = fake_process("flclashhelperservice.exe", 925, session=0)
        self.helper = 925
        lab.uu[930] = replace(lab.uu[930], parent=925 if helper else 924, session=0 if helper else 2)
        self.values = {
            "settings": {"ProxyEnable": 1, "ProxyServer": "127.0.0.1:8989",
                         "ProxyOverride": "<local>;localhost;*.invalid"},
            "installer": {"DisplayName": "FlClash synthetic", "Publisher": "chen08209",
                          "DisplayVersion": "0.0.1", "InstallLocation": str(self.work)},
            "service": {"ImagePath": f'"{self.installed}"'},
        }

        def mock(api, attr, **kw):
            lab.cleanup.enter_context(patch.object(api, attr, **kw))
        mock(winreg, "OpenKey", side_effect=self.open)
        mock(winreg, "QueryInfoKey", return_value=(1, 0, 0))
        mock(winreg, "EnumKey", return_value="synthetic")
        mock(winreg, "QueryValueEx", side_effect=self.query)
        mock(uu, "query_service", side_effect=self.service)
        mock(uu, "_run", side_effect=self.command)
        mock(win, "owned_image", side_effect=lambda process: self.exe if process.pid == 924 else lab.image(process))
        mock(win, "version_info", side_effect=self.version)
        mock(paths, "windows_proxy", new=MANUAL)
        mock(relogin, "windows_proxy", new=MANUAL)
        mock(flclash, "proxy_identity", new=IDENTIFY)

    def version(self, path):
        return (path.name, "com.follow" if path == self.exe else "NetEase", "0.0.1")

    def open(self, root, name, *args):
        if root == winreg.HKEY_CURRENT_USER and name.endswith(r"\Internet Settings"):
            return RegistryKey("settings")
        if root == winreg.HKEY_LOCAL_MACHINE and name.endswith(r"\Uninstall"):
            return RegistryKey("installations")
        if root == winreg.HKEY_LOCAL_MACHINE and name.endswith(r"\Services\FlClashHelperService"):
            return RegistryKey("service")
        if getattr(root, "name", None) == "installations" and name == "synthetic":
            return RegistryKey("installer")
        raise AssertionError("unexpected registry branch")

    def query(self, key, name):
        self.reads.append((key.name, name))
        if key.name == "settings" and name == "AutoConfigURL" and name not in self.values["settings"]:
            raise FileNotFoundError
        return self.values[key.name][name], 1

    def service(self, name=""):
        if name:
            assert name == "FlClashHelperService"
            return uu.ServiceState(4, self.helper)
        return uu.ServiceState(4, self.lab.service_pid)

    def command(self, argv, **kw):
        if argv == [uu._system_tool("netstat.exe"), "-ano"]:
            code, data = self.lab.table(argv, **kw)
            rows = [data, "TCP [::1]:61001 [::]:0 LISTENING 2000","TCP 127.0.0.1:8989 0.0.0.0:0 LISTENING 930",
                    "TCP 127.0.0.1:8989 127.0.0.1:62011 ESTABLISHED 930",
                    "TCP 10.42.0.11:62012 1.0.0.1:443 ESTABLISHED 930"]
            if self.conflict:
                rows.append("TCP 0.0.0.0:8989 0.0.0.0:0 LISTENING 999")
            return 0, "\n".join(rows)
        return self.lab.table(argv, **kw)


class RegisteredProxyTests(unittest.TestCase):
    def test_verified_running_proxy_with_tun_and_idle_uu_permits_real_campus_repair(self):
        for helper in (True, False):
            with self.subTest(helper=helper):
                try:
                    machine = WindowsProxy(self, helper=helper)
                    lab = machine.lab
                    lab.app = "gateway"
                    lab.run(6)
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"], lab.summary())
                    self.assertEqual(lab.gate, 2)
                    self.assertGreaterEqual(lab.called_cli, 4)
                    self.assertIn(("settings", "ProxyServer"), machine.reads)
                    self.assertEqual(("service", "ImagePath") in machine.reads, helper)
                    self.assertIn(("installer", "InstallLocation"), machine.reads)
                    self.assertNotIn(str(machine.work), lab.summary())
                    self.assertNotIn("8989", lab.summary())
                    self.assertEqual(lab.uu_calls, 0)
                finally:
                    self.doCleanups()

    def test_only_proxy_bad_reads_without_control_and_cancels_the_alert(self):
        machine = WindowsProxy(self)
        lab = machine.lab
        lab.direct, lab.app = "ok", "gateway"
        lab.run(5)
        self.assertIn("请手动暂停 FlClash", lab.summary())
        lab.app = "ok"
        lab.run(3)
        self.assertIn("连续复测通过", lab.summary())
        self.assertEqual(lab.actions, [])
        self.assertEqual(lab.called_cli, 0)
        self.assertEqual(lab.state.journal.load().logins, [])

    def test_mismatch_declines_proxy_attribution_and_all_writes(self):
        for scenario in ("pac", "installer", "extra", "service", "changed-helper",
                         "parent-newer", "listener-conflict", "session", "launcher", "bypassed", "owner"):
            with self.subTest(scenario=scenario):
                try:
                    fixture = WindowsProxy(self)
                    lab = fixture.lab
                    if scenario == "pac":
                        fixture.values["settings"]["AutoConfigURL"] = "https://pac.invalid"
                    if scenario == "installer":
                        fixture.values["installer"]["Publisher"] = "unrelated"
                    if scenario == "extra":
                        lab.uu[931] = fake_process("flclash.exe", 931)
                    if scenario == "service":
                        fixture.helper = 932
                    if scenario == "changed-helper":
                        fixture.installed.write_bytes(b"another inert fixture")
                    if scenario == "parent-newer":
                        lab.uu[925] = replace(lab.uu[925], born=999)
                    if scenario == "listener-conflict":
                        fixture.conflict = True
                    if scenario == "session":
                        lab.uu[925] = replace(lab.uu[925], session=7)
                    if scenario == "launcher":
                        lab.uu[930] = replace(lab.uu[930], parent=0)
                    if scenario == "bypassed":
                        fixture.values["settings"]["ProxyOverride"] = paths.DOMESTIC[0]
                    if scenario == "owner":
                        win.owned_image.side_effect = PermissionError()
                    lab.run(5)
                    self.assertEqual(lab.actions, [])
                    self.assertEqual(lab.state.journal.load().logins, [])
                    self.assertNotIn("请手动暂停 FlClash", lab.summary())
                finally:
                    self.doCleanups()

    def test_listener_owner_changes_at_tls_gate_or_the_user_stops_the_proxy(self):
        for issue in ("conflict", "user-stop"):
            with self.subTest(issue=issue):
                try:
                    fixture = WindowsProxy(self)
                    lab = fixture.lab
                    lab.arm()
                    def change(_):
                        if issue == "conflict":
                            fixture.conflict = True
                        else:
                            fixture.values["settings"]["ProxyEnable"] = 0
                            lab.intercepted = False
                    lab.before_wire = change
                    lab.tick()
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertEqual(lab.state.journal.load().campus_until, 0)
                finally:
                    self.doCleanups()


if __name__ == "__main__":
    unittest.main()
