"""One scoped WinINet change. Never import a profile or store proxy strings.

A current-user LAN baseline, a change event (including same-value writes)
and listener ownership must all agree. A late change can veto the operation,
never instruct it to modify another connection or restore an old snapshot.
"""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass, replace

from . import flclash, paths, windows_state as win

PER_CONNECTION = 75
FLAGS, SERVER, BYPASS, URL, FLAGS_UI = 1, 2, 3, 4, 10
DIRECT, MANUAL, PAC, DETECT = 1, 2, 4, 8
SETTINGS_CHANGED, REFRESH = 39, 37


class Value(c.Union):
    _fields_ = [("number", w.DWORD), ("text", c.c_void_p), ("filetime", w.FILETIME)]


class Option(c.Structure):
    _fields_ = [("key", w.DWORD), ("value", Value)]


class Options(c.Structure):
    _fields_ = [("size", w.DWORD), ("connection", w.LPWSTR), ("count", w.DWORD),
                ("error", w.DWORD), ("options", c.POINTER(Option))]


@dataclass(frozen=True, repr=False)
class Settings:
    flags: int
    effective: int
    server: str
    bypass: str
    pac: bool

    def belongs(self, routing):
        rules = tuple(x.strip().lower() for x in self.bypass.split(";") if x.strip())
        return bool(self.flags == self.effective and self.flags == DIRECT | MANUAL
                    and not self.pac and self.server == f"127.0.0.1:{routing.proxy_port}"
                    and rules == routing.bypass)


def per_user():
    """Only default per-user policy. Never override a managed setting."""
    import winreg
    path = r"SOFTWARE\Policies\Microsoft\Windows\CurrentVersion\Internet Settings"
    panel = r"SOFTWARE\Policies\Microsoft\Internet Explorer\Control Panel"
    def values(root, subkey, names):
        try:
            key = winreg.OpenKey(root, subkey, 0, winreg.KEY_READ)
        except FileNotFoundError:
            return
        with key:
            for name in names:
                try:
                    value, kind = winreg.QueryValueEx(key, name)
                except FileNotFoundError:
                    continue
                yield name, kind, value
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for name, kind, value in values(root, path, ("ProxySettingsPerUser", "ProxyEnable",
                                                     "ProxyServer", "AutoConfigURL")):
            if name != "ProxySettingsPerUser" or kind != winreg.REG_DWORD or value != 1:
                return False
        for name, kind, value in values(root, panel, ("Proxy", "AutoConfig", "ConnectionsTab")):
            if kind != winreg.REG_DWORD or value != 0:
                return False
    return True


def _query():
    items = (Option * 5)(*(Option(key) for key in (FLAGS_UI, FLAGS, SERVER, BYPASS, URL)))
    # A null name is the current user's LAN connection. Never enumerate
    # dial-up profiles. WinINet allocates the returned strings.
    options = Options(c.sizeof(Options), None, len(items), 0, items)
    length = w.DWORD(c.sizeof(options))
    free = win.api(win.dll("kernel32"), "GlobalFree", w.HANDLE, w.HANDLE)
    query = win.api(win.dll("wininet"), "InternetQueryOptionW", w.BOOL,
                    w.HANDLE, w.DWORD, c.c_void_p, c.POINTER(w.DWORD))
    try:
        if (not query(None, PER_CONNECTION, c.byref(options), c.byref(length))
                or options.error or options.size != c.sizeof(Options) or length.value != c.sizeof(Options)
                or options.count != len(items) or c.cast(options.options, c.c_void_p).value != c.addressof(items)
                or tuple(item.key for item in items) != (FLAGS_UI, FLAGS, SERVER, BYPASS, URL)):
            raise OSError("无法核实系统代理")
        def value(i):
            address = items[i].value.text
            return c.wstring_at(address) if address else ""
        return Settings(items[0].value.number, items[1].value.number, value(2), value(3),
                        bool(items[4].value.text and c.wstring_at(items[4].value.text, 1) != "\x00"))
    finally:
        for item in items[2:]:
            if item.value.text:
                free(item.value.text)


class ChangeWatch:
    """One-shot registry change event, never a source of settings to write."""
    def __init__(self):
        import winreg
        kernel = win.dll("kernel32")
        self._release = win.api(kernel, "CloseHandle", w.BOOL, w.HANDLE)
        self._wait = win.api(kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
        self.key = None
        self.event = win.api(kernel, "CreateEventW", w.HANDLE, c.c_void_p, w.BOOL, w.BOOL,
                             w.LPCWSTR)(None, True, False, None)
        if not self.event:
            raise OSError("代理变化监测不可用")
        try:
            self.key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings", 0, winreg.KEY_NOTIFY)
            notify = win.api(win.dll("advapi32"), "RegNotifyChangeKeyValue", w.LONG,
                             w.HANDLE, w.BOOL, w.DWORD, w.HANDLE, w.BOOL)
            # Include Connections\DefaultConnectionSettings and replacement
            # of a child key. No raw connection blobs or credentials are read.
            if notify(int(self.key), True, 1 | 4, self.event, True):
                raise OSError("代理变化监测不可用")
        except BaseException:
            self.close()
            raise

    def unchanged(self):
        return bool(self.event and self._wait(self.event, 0) == 0x102)

    def close(self):
        if self.key is not None:
            self.key.Close()
            self.key = None
        if self.event:
            self._release(self.event)
            self.event = None


def listeners(port):
    """Require a complete table, including other sessions and address families."""
    system = flclash.system
    code, raw = system._run([system._system_tool("netstat.exe"), "-ano"], timeout=1)
    rows = system._socket_rows(raw) if code == 0 else None
    return listener_rows(rows, port)


def listener_rows(rows, port, *, seen=None):
    """Check both TCP tables even when there was only a virtual adapter."""
    if not rows:
        raise OSError("未能读取完整端点表")
    system = flclash.system
    families = {system._endpoint(r[1]).version for r in rows if r[0] == "TCP"}
    for family in {4, 6} - families:
        if (seen and family in seen) or not win.tcp_family_empty(family):
            raise OSError("未完整核实 IPv4 和 IPv6 监听表")
    if seen is not None:
        seen.update(families)
    return {(str(system._endpoint(r[1])), int(r[-1])) for r in rows
            if r[0] == "TCP" and r[3] == "LISTENING" and int(r[1].rsplit(":", 1)[-1]) == port}


def sole_owner(live, pid):
    return (any(host in ("0.0.0.0", "127.0.0.1") for host, _ in live)
            and {owner for _, owner in live} == {pid})


class Baseline:
    def __init__(self, routing, target):
        self.routing = routing
        self.core = target.core
        self.watch = ChangeWatch()
        try:
            self.settings = _query()
            if not self.matches() or not self.owned():
                raise OSError("未确认本用户手动代理的唯一归属")
        except BaseException:
            self.close()
            raise

    def owned(self):
        return sole_owner(listeners(self.routing.proxy_port), self.core[1])

    def matches(self):
        return (self.watch.unchanged() and per_user() and self.settings.belongs(self.routing)
                and paths.windows_proxy() == (self.routing.proxy_port, self.routing.bypass)
                and _query() == self.settings and self.watch.unchanged())

    def close(self):
        self.watch.close()

    def disable(self, ready, verify, wait, valid_now):
        """Only the default connection FLAGS option, only the existing manual bit."""
        old = self.settings
        after = replace(old, flags=old.flags & ~MANUAL, effective=old.effective & ~MANUAL)
        flags = Option(FLAGS)
        flags.value.number = after.flags
        options = Options(c.sizeof(Options), None, 1, 0, c.pointer(flags))
        write = win.api(win.dll("wininet"), "InternetSetOptionW", w.BOOL,
                        w.HANDLE, w.DWORD, c.c_void_p, w.DWORD)
        if not self.matches() or not ready() or not self.matches() or not valid_now():
            return False
        # No compare-and-swap is available. Never retry, not even on an
        # ambiguous return. Notifications contain no replacement settings.
        acknowledged = write(None, PER_CONNECTION, c.byref(options), c.sizeof(options))
        changed = write(None, SETTINGS_CHANGED, None, 0)
        refreshed = write(None, REFRESH, None, 0)
        stable = 0
        seen_off = [False, False, False]
        for step in range(5):
            if step:
                wait(0.25)
            current = _query()
            # Allow propagation delay of the flags only. Changes to any
            # other field or a rebound after seeing the new state veto it.
            if (not verify() or current.pac or current.server != old.server or current.bypass != old.bypass
                    or current.flags not in (old.flags, after.flags)
                    or current.effective not in (old.effective, after.effective)):
                return False
            registry = paths.windows_proxy()
            if registry not in ((0, ()), (self.routing.proxy_port, self.routing.bypass)):
                return False
            off = [current.flags == after.flags, current.effective == after.effective, not registry[0]]
            if any(was_off and not now_off for was_off, now_off in zip(seen_off, off)):
                return False
            seen_off = off
            if all(off):
                stable += 1
                if stable == 2:
                    return bool(acknowledged and not options.error and changed and refreshed)
            elif stable:
                return False
        return False
