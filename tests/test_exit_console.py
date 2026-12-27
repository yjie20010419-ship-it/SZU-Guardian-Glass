"""Synthetic WTS rows only. No usernames, station names, addresses or native WTS calls."""
import ctypes as c
from ctypes import wintypes as w
from unittest import TestCase
from unittest.mock import patch

from exit_lab import Desktop
from szu_guardian import windows_state as win


class Rows:
    class Entry(c.Structure):
        _fields_ = [("sid", w.DWORD), ("unused", c.c_void_p), ("state", w.DWORD)]

    def __init__(self, entries):
        self.entries = entries
        self.memory = {}

    @staticmethod
    def GetSystemMetrics(index):
        assert index in (0x1000, 0x2001)
        return 0

    def put(self, dst, obj):
        self.memory[c.addressof(obj)] = obj
        c.cast(dst, c.POINTER(c.c_void_p))[0] = c.addressof(obj)

    def enumerate(self, server, reserved, version, data, length):
        assert (server, reserved, version) == (None, 0, 1)
        rows = self.entries()
        self.put(data, (self.Entry * len(rows))(*(self.Entry(s, None, v) for s, v in rows)))
        c.cast(length, c.POINTER(w.DWORD))[0] = len(rows)
        return 1

    def protocol(self, server, session, field, dst, size):
        assert server is None and field == 16
        self.put(dst, c.c_ushort(0))  # a local desktop, not RDP
        c.cast(size, c.POINTER(w.DWORD))[0] = 2
        return 1

    def free(self, pointer):
        self.memory.pop(c.cast(pointer, c.c_void_p).value)

    def api(self, lib, name, *_):
        return {"WTSEnumerateSessionsW": self.enumerate, "WTSQuerySessionInformationW": self.protocol,
                "WTSFreeMemory": self.free}[name]


class ConsoleTests(TestCase):
    def test_local_handoff_revokes_this_incident_even_if_the_user_returns(self):
        for point in (3, 4, 5, 6, 7, "same", "locked", "other-disconnected", "inactive", "idle", "missing"):
            for late in (False, True) if isinstance(point, int) else (False,):
                with self.subTest(point=point, last_vote=late):
                    try:
                        self.simulate(point, late)
                    finally:
                        self.doCleanups()

    def simulate(self, at, late):
        read = win.remote_desktop
        desk = Desktop(self)
        lab = desk.lab
        sid = lab.uu[924].session
        desk.on_close = desk.leave_proxy
        desk.after_write = lambda: setattr(lab, "app", "timeout")
        fired = []
        immediate, checking = lab.flow.remote.immediate, False

        def last_vote():
            nonlocal checking
            checking = True
            try:
                return immediate()
            finally:
                checking = False

        def evidence():
            stage = lab.state.journal.record
            current = len(lab.actions)
            if not fired and current == at and (not late or checking) and (
                    current == 3 and stage.extra == ("closing" if late else "watch")
                    or current == 4
                    or current == 5 and stage.extra == "sent"
                    or current in (6, 7) and stage.campus == ("logout" if current == 6 else "login")):
                fired.append(current)
                switched = [(sid, 4), (sid + 1, 0)]
                return switched[::-1] if late else switched
            if at == "missing" and current == 4:
                return [(sid + 1, 0)]
            if at == "idle":
                return [(sid, 5)]
            if at == "inactive":
                return [(sid, 4)]  # no observed takeover
            if at == "other-disconnected":
                return [(sid, 0), (sid + 1, 4)]
            # A locked local desktop can still have state WTSActive.
            return [(sid, 0)]

        fake = Rows(evidence)
        original_api, original_dll = win.api, win.dll
        def api(lib, *args):
            return fake.api(lib, *args) if lib is fake else original_api(lib, *args)

        def dll(name):
            return fake if name in ("user32", "wtsapi32") else original_dll(name)

        with patch.object(win, "api", new=api), patch.object(win, "dll", new=dll), (
            patch.object(win, "remote_desktop", new=read)
        ), patch.object(lab.flow.remote, "immediate", new=last_vote):
            lab.run(20)
        all_steps = ["refresh", "logout", "login", "close", "manual-off", "refresh", "logout", "login"]
        switched = isinstance(at, int)
        self.assertEqual(fired, [at] if switched else [])
        self.assertFalse(fake.memory or lab.violations)
        expected = all_steps[:at] if switched else all_steps[:4] if at == "missing" else all_steps
        self.assertEqual(lab.actions, expected, lab.summary()[-330:])
        if switched or at == "missing":
            self.assertIn("会话切换" if switched else "无法核实原交互会话", lab.summary())
            lab.restart()
            lab.run(3)
            self.assertEqual(lab.actions, expected)
