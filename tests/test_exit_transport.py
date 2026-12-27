"""Whole-port and tunnel-identity checks, including a legitimate empty TCP family."""
import ctypes as c
from ctypes import wintypes as wt
from dataclasses import replace
import socket
import unittest
from unittest.mock import patch

from exit_lab import Desktop
from szu_guardian import windows_state as win, proxy_cleanup, flclash, uu_remote as uu, relogin
from szu_guardian.paths import Routing


class ExitTransportTests(unittest.TestCase):
    def test_a_successful_explicit_empty_reply_is_required(self):
        for version in (4, 6):
            for code, size, rows in ((0, 4, 0), (0, 0, 0), (0, 5, 1), (122, 800, 0), (5, 4, 0),
                                     (0, 4, None), (0, 260, 0)):
                with self.subTest(version=version, code=code, size=size, rows=rows):
                    def count(data, length, order, family, table, reserved):
                        self.assertEqual(family, socket.AF_INET if version == 4 else socket.AF_INET6)
                        self.assertEqual((order, table, reserved), (False, 5, 0))
                        if rows is not None:
                            wt.DWORD.from_buffer(data).value = rows
                        c.cast(length, c.POINTER(wt.DWORD))[0] = size
                        return code
                    with patch.object(win, "dll", return_value=object()), patch.object(win, "api", return_value=count):
                        self.assertEqual(win.tcp_family_empty(version), code == 0 and size == 4 and rows == 0)

    def test_original_port_requires_one_owner_in_the_complete_inventory(self):
        from types import SimpleNamespace
        for host in ("0.0.0.0", "127.0.0.1", "[::]", "[::1]", "10.42.0.88"):
            for same in (True, False):
                with self.subTest(host=host, same=same):
                    family = "[::]" if "[" in host else "0.0.0.0"
                    lines = ["TCP 127.0.0.1:41000 0.0.0.0:0 LISTENING 917",
                             "TCP [::1]:41999 [::]:0 LISTENING 801",
                             f"TCP {host}:41000 {family}:0 LISTENING {917 if same else 999}"]
                    with patch.object(uu, "_run", return_value=(0, "\n".join(lines))) as shell:
                        self.assertEqual(flclash._owns_listener(SimpleNamespace(pid=917), 41000), same)
                        self.assertEqual(shell.call_args.args[0][1:], ["-ano"])

    def test_tun_only_missing_one_family_at_the_last_snapshot_is_never_idle_proof(self):
        for action in ("close", "refresh"):
            for kind in ("4", "6", "complete", "native empty"):
                with self.subTest(action=action, kind=kind):
                    try:
                        d = Desktop(self)
                        l = d.lab
                        d.prefs["ProxyEnable"] = l.proxy_port = 0
                        d.flags, d.port_live = 1, False
                        complete = d.command
                        last = l.flow.remote.immediate
                        terminal, hits = False, []
                        def inspect():
                            nonlocal terminal
                            terminal = len(l.actions) == (3 if action == "close" else 4)
                            try:
                                return last()
                            finally:
                                terminal = False
                        def table(argv, **kw):
                            code, raw = complete(argv, **kw)
                            if "-ano" in argv:
                                raw += "\nUDP [::]:41222 *:* 990"
                                if terminal:
                                    hits.append(True)
                                if kind == "native empty" or terminal and kind in ("4", "6"):
                                    raw = "\n".join(row for row in raw.splitlines() if not
                                                    (row.startswith("TCP ") and ("[" in row) == (kind != "4")))
                            return code, raw
                        with patch.object(l.flow.remote, "immediate", new=inspect), patch.object(uu, "_run", new=table):
                            if kind == "native empty":
                                win.tcp_family_empty.side_effect = lambda family: family == 6
                            l.run(18)
                        self.assertTrue(hits)
                        self.assertFalse(d.writes)
                        if kind in ("4", "6"):
                            self.assertEqual(l.actions, ["refresh", "logout", "login"] +
                                             (["close"] if action == "refresh" else []))
                        else:
                            self.assertEqual(l.actions, ["refresh", "logout", "login", "close",
                                                        "refresh", "logout", "login"])
                    finally:
                        self.doCleanups()

    def test_identical_interface_index_cannot_reuse_binding_even_after_restart(self):
        from types import SimpleNamespace
        from guard_lab import Lab
        lab = Lab(self)
        route = SimpleNamespace(adapter=lab.adapter)
        first = Routing(17, "fixture", 0, win.TunnelIndex(99, 201, b"a"*16))
        first_hash = relogin._binding("test", lab.config, route, first, "fixture")
        for second in (win.TunnelIndex(99, 202, b"a"*16), win.TunnelIndex(99, 201, b"b"*16), 99):
            other = replace(first, tunnel=second)
            self.assertNotEqual(first, other)
            self.assertFalse(win.same_tunnel(first.tunnel, second))
            self.assertNotEqual(first_hash, relogin._binding("test", lab.config, route, other, "fixture"))

    def test_every_post_vote_tunnel_sample_includes_guid_and_luid(self):
        for index in (1, 2, 3):
            for change in ("luid", "guid", "none"):
                with self.subTest(index=index, change=change):
                    try:
                        d = Desktop(self)
                        l = d.lab
                        l.tunnel = win.TunnelIndex(99, 201, b"a"*16)
                        current = win.tun_index
                        last = l.flow.remote.immediate
                        votes = []
                        armed = False
                        def inspect():
                            nonlocal armed
                            ok = last()
                            if ok and len(l.actions) == 3:
                                armed = True
                            return ok
                        def read():
                            result = current()
                            if armed and not d.terminations:
                                votes.append(True)
                                if len(votes) == index:
                                    return win.TunnelIndex(99, 202 if change == "luid" else 201,
                                                           (b"b" if change == "guid" else b"a") * 16)
                            return result
                        with patch.object(l.flow.remote, "immediate", new=inspect), patch.object(win, "tun_index", new=read):
                            l.run(6)
                        self.assertGreaterEqual(len(votes), index)
                        self.assertEqual(l.actions.count("close"), int(change == "none"))
                        self.assertFalse(d.writes)
                        if change != "none":
                            d.release()
                            l.run(10)
                            l.restart()
                            l.run(4)
                            self.assertEqual(l.actions, ["refresh", "logout", "login"])
                            self.assertFalse(d.terminations or d.writes)
                    finally:
                        self.doCleanups()
