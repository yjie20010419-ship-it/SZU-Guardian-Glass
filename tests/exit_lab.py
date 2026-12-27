"""Inert handle and process inventory. The full monitor and wire guards stay real."""
import ctypes
from types import SimpleNamespace
from unittest.mock import patch

from guard_lab import HardStop
from test_proxy_identity import WindowsProxy
from szu_guardian import flclash_exit as exit_api, proxy_cleanup as proxy, uu_remote as uu, windows_state as win


class Desktop(WindowsProxy):
    def __init__(self, case, *, enabled=True, helper=True):
        super().__init__(case, helper=helper)
        lab = self.lab
        self.values["installer"]["DisplayVersion"] = exit_api.VERSION
        self.version_text = exit_api.VERSION
        self.key_id = exit_api.APP_ID.upper() + "_is1"
        self.calls = []
        self.denied = False
        self.stale = False
        self.opened = False
        self.before_action = None
        self.validation_failed = False
        self.close = "release"
        self.terminations = []
        self.port_live = True
        self.on_close = None
        self.flags = 3
        self.policy = True
        self.exit_confirmed = True
        self.reported = []
        self.write_result = "success"
        self.writes = []
        self.changed = self.watch_closed = False
        self.auto = False
        self.replacement = 930
        self.after_write = None
        self.new_owner = None
        self.before_clear = None
        self.before_query = None
        self.prefs = self.values["settings"]
        def changed():
            return not (self.changed or self.watch_closed)
        watch = SimpleNamespace(unchanged=changed, close=lambda: setattr(self, "watch_closed", True))
        lab.cleanup.enter_context(patch.object(proxy, "ChangeWatch", return_value=watch))
        lab.cleanup.enter_context(patch.object(proxy, "_query", side_effect=self.query_proxy))
        lab.cleanup.enter_context(patch.object(proxy, "per_user", side_effect=lambda: self.policy))
        import winreg
        lab.cleanup.enter_context(patch.object(winreg, "EnumKey", side_effect=lambda *a: self.key_id))
        lab.cleanup.enter_context(patch.object(win, "owned_image", side_effect=self.owned))
        lab.cleanup.enter_context(patch.object(win, "dll", side_effect=self.dll))
        lab.cleanup.enter_context(patch.object(win, "api", side_effect=self.api))
        lab.config.exit_flclash = enabled
        lab.store.save(lab.config)
        lab.login = "no-internet"

    def version(self, path, fields=None):
        if path != self.exe:
            return super().version(path)
        if fields is None:
            return (path.name, "com.follow", self.version_text)
        return ("com.follow", "clash", "FlClash", "FlClash.exe", "clash", self.version_text, self.version_text)

    def open(self, root, name, *args):
        if name == self.key_id:
            name = "synthetic"
        return super().open(root, name, *args)

    def owned(self, process, *, held=None):
        if process.pid != 924:
            return self.lab.image(process)
        if held is not None:
            assert self.opened and held == 0x1700
            self.calls.append("identity")
            if self.validation_failed:
                raise OSError()
        return self.exe

    def dll(self, name):
        assert name in ("kernel32", "wininet"), name
        return object()

    def api(self, lib, name, *signature):
        def acquire(access, inherit, pid):
            assert (access, inherit, pid) == (0x101001, False, 924)
            self.calls.append("acquire")
            if self.denied:
                ctypes.set_last_error(5)
                return None
            self.opened = True
            return 0x1700

        def release(handle):
            assert handle == 0x1700 and self.opened
            self.calls.append("release")
            self.opened = False
            return True

        def alive(handle, timeout):
            assert self.opened and handle == 0x1700
            if timeout == 1500:
                self.calls.append("wait")
                return 0 if self.exit_confirmed else 0x102
            assert timeout == 0
            self.calls.append("check")
            if self.before_action:
                action, self.before_action = self.before_action, None
                action()
            return 0 if self.stale else 0x102

        return {"OpenProcess": acquire, "WaitForSingleObject": alive,
                "CloseHandle": release, "TerminateProcess": self.terminate,
                "InternetSetOptionW": self.change_flags}[name]

    def query_proxy(self):
        if self.before_query:
            self.before_query()
        if self.reported:
            return self.reported.pop(0)
        return proxy.Settings(self.flags, self.flags, self.prefs["ProxyServer"],
                              self.prefs["ProxyOverride"], self.auto)

    def change_flags(self, session, option, raw, length):
        assert not session
        self.writes.append(option)
        if option in (39, 37):
            assert not raw and not length
            return self.write_result != "notify-failed"
        assert option == 75 and length == ctypes.sizeof(proxy.Options)
        data = ctypes.cast(raw, ctypes.POINTER(proxy.Options)).contents
        assert not data.connection and data.count == 1 and data.options[0].key == proxy.FLAGS
        assert data.options[0].value.number == self.flags & ~2
        assert self.lab.state.journal.load().extra == "cleanup"
        self.lab.record("manual-off")
        if self.write_result == "crash":
            raise HardStop
        if self.write_result not in ("fail", "unchanged"):
            self.flags &= ~2
            self.prefs["ProxyEnable"] = self.lab.proxy_port = 0
            self.lab.intercepted = bool(self.lab.tunnel)
        if self.after_write:
            self.after_write()
        if self.write_result == "lost":
            raise OSError
        return self.write_result != "fail"

    def terminate(self, handle, code):
        lab = self.lab
        assert self.opened and handle == 0x1700 and code == 1
        self.calls.append("terminate")
        record = lab.state.journal.load()
        assert record.extra == "closing" and record.campus == "verify"
        self.terminations.append(lab.clock())
        lab.record("close")
        if self.close == "crash":
            raise HardStop
        if self.close == "error":
            raise OSError()
        if self.close == "release":
            self.release()
        elif self.close == "fail":
            return False
        elif self.close != "tray":
            raise AssertionError(self.close)
        if self.on_close:
            self.on_close()
        return True

    def release(self):
        lab = self.lab
        lab.uu.pop(924, None)
        lab.uu.pop(930, None)
        lab.rows = [row for row in lab.rows if row[-1] not in ("924", "930")]
        self.values["settings"]["ProxyEnable"] = 0
        self.flags &= ~2
        self.port_live = False
        lab.intercepted = False
        lab.tunnel = lab.proxy_port = 0
        lab.login = "ok"

    def leave_proxy(self, *, tunnel=False):
        self.flags |= 2
        self.prefs["ProxyEnable"] = 1
        self.lab.intercepted = True
        self.lab.proxy_port = 8989
        self.lab.tunnel = 99 if tunnel else 0
        self.lab.app = "gateway"

    def command(self, argv, **kw):
        if argv == [uu._system_tool("netstat.exe"), "-ano"]:
            code, data = super().command(argv, **kw)
            data += "\nTCP [::1]:61001 [::]:0 LISTENING 2000"
            if self.port_live:
                data += f"\nTCP 127.0.0.1:8989 0.0.0.0:0 LISTENING {self.replacement}"
            if self.new_owner:
                data += f"\nTCP [::]:8989 [::]:0 LISTENING {self.new_owner}"
            return code, data
        if argv == [uu._system_tool("netstat.exe"), "-ano", "-p", "TCP"] and not self.port_live:
            return 0, "TCP 0.0.0.0:5944 0.0.0.0:0 LISTENING 911"
        return super().command(argv, **kw)
