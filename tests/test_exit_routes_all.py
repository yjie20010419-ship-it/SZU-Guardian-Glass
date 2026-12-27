"""Transient, synthetic DNS, route and dormant interface changes at five gates."""
import ctypes
import socket
import struct
from unittest import TestCase
from unittest.mock import patch

import requests
from urllib3.util import connection

from exit_lab import Desktop
from szu_guardian import paths, windows_state as win

STEPS = ["refresh", "logout", "login", "close", "manual-off", "refresh", "logout", "login"]


class AddressTests(TestCase):
    def test_all_observed_destinations_are_checked_and_a_veto_survives_rotation(self):
        for point in range(3, 8):
            for mode in ("different-gateway", "unowned-v6", "rotated", "order", "same-v6-changed", "unreadable"):
                with self.subTest(point=point, mode=mode):
                    try:
                        self.route_case(point, mode)
                    finally:
                        self.doCleanups()

    def route_case(self, point, mode):
        d = Desktop(self)
        lab = d.lab
        lab.tunnel = 0
        d.on_close = d.leave_proxy
        d.after_write = lambda: setattr(lab, "app", "timeout")
        normal, alternate, v6, other = "192.0.1.21", "192.0.1.26", "2606:ffff:1::31", "2606:ffff:2::37"
        seen, changes, prepared = [], [], []
        lab.before_ordinary = lambda: prepared.append(len(lab.actions))
        lab.before_wire = lambda action: prepared.append(len(lab.actions))

        def answers(host):
            ready = (len(lab.actions) == point and
                     (point == 3 and lab.state.journal.record.extra == "watch"
                      or point == 4 or point >= 5 and point in prepared))
            if ready and not seen:
                seen.append(point)
                if mode == "order":
                    return (v6, normal)
                if mode == "rotated":
                    return (other, alternate)
                if mode == "different-gateway":
                    return (alternate, v6)
                if mode != "same-v6-changed":
                    return (normal, other)
            return (normal, v6)

        def lookup(ip, source="", index=0):
            if source or ip not in (normal, alternate, v6, other):
                return lab.best(ip, source, index)
            if seen and not changes and ip == {
                "unowned-v6": other, "unreadable": other, "same-v6-changed": v6,
                "rotated": other, "order": v6, "different-gateway": alternate,
            }[mode]:
                changes.append(len(lab.actions))
                if mode == "different-gateway":
                    return lab.adapter.if_index, "192.0.2.2"
                if mode == "unowned-v6":
                    return 84, "fe80::33"
                if mode == "same-v6-changed":
                    return lab.adapter.if_index, "fe80::75"
                if mode == "unreadable":
                    raise PermissionError()
            if ip in (v6, other):
                return lab.adapter.if_index, "fe80::31" if ip == v6 else "fe80::37"
            return lab.adapter.if_index, lab.gateway

        with patch.object(paths, "_app_addresses", new=answers), patch.object(win, "best_route", new=lookup):
            lab.run(19)
        self.assertEqual(seen, [point], lab.summary()[-400:])
        self.assertEqual(changes, [point])
        allowed = mode in ("order", "rotated")
        self.assertEqual(lab.actions, STEPS if allowed else STEPS[:point], lab.summary()[-350:])
        if not allowed:
            lab.restart()
            lab.run(3)
            self.assertEqual(lab.actions, STEPS[:point])
        self.assertFalse(lab.violations)

    def test_system_order_is_pinned_only_for_tcp_and_does_not_replace_the_logical_host(self):
        host = paths.DOMESTIC[0]
        url = "https://" + host + "/generate_204"
        endpoints = ("2606:ffff:1::31", "192.0.1.26")
        used = []

        def connect(target, *args, **kwargs):
            self.assertIsNone(kwargs.get("source_address"))
            used.append(target)
            if len(used) == 1:
                raise socket.timeout()
            return object()

        with requests.Session() as session, (
            patch.object(connection, "create_connection", new=connect)
        ), patch.object(socket, "getaddrinfo", side_effect=AssertionError("second DNS lookup")):
            paths._observe_headers(session, url, None, endpoints)
            pool = session.get_adapter(url).poolmanager.pool_classes_by_scheme["https"]
            conn = pool.ConnectionCls(host, timeout=2)
            self.assertIsNotNone(conn._new_conn())
            self.assertEqual(conn.host, host)
        self.assertEqual(used, [(ip, 443) for ip in endpoints])


class InactiveTests(TestCase):
    def raw(self, status, changed):
        luid = 721 + int(changed == "luid")
        guid = (b"b" if changed == "guid" else b"a") * 16

        def api(_, name, *signature):
            if name == "ConvertInterfaceAliasToLuid":
                def alias(label, out):
                    self.assertEqual(label, "FlClash")
                    ctypes.cast(out, ctypes.POINTER(ctypes.c_uint64))[0] = luid
                    return 0
                return alias
            self.assertEqual(name, "GetIfEntry2")
            def entry(row):
                struct.pack_into("<QI16s", row, 0, luid, 97, guid)
                struct.pack_into("<I", row, 1156, status)
                return 0
            return entry

        with patch.object(win, "dll", return_value=object()), patch.object(win, "api", new=api):
            return win._tunnel_sample()

    def test_inactive_is_distinct_from_absent_and_replacement_cancels_even_if_it_vanishes(self):
        for status in (2, 6, 7):
            for changed in ("guid", "luid", "original"):
                with self.subTest(status=status, changed=changed):
                    try:
                        self.one_inactive(status, changed)
                    finally:
                        self.doCleanups()

    def one_inactive(self, status, changed):
        active = win.TunnelIndex(97, 721, b"a" * 16)
        down = self.raw(status, changed)
        self.assertFalse(down)
        self.assertEqual(down.binding == active.binding, changed == "original")
        reader = win.tun_index
        d = Desktop(self)
        lab = d.lab
        lab.tunnel = active
        d.on_close = d.leave_proxy
        d.after_write = lambda: setattr(lab, "app", "timeout")
        immediate, seen = lab.flow.remote.immediate, []
        armed = False

        def final():
            nonlocal armed
            ok = immediate()
            if ok and len(lab.actions) == 4:
                armed = True
            return ok

        def sample():
            if not armed:
                return lab.tunnel if lab.intercepted else 0
            if not seen:
                seen.append(len(lab.actions))
                return down
            return 0

        with patch.object(win, "_tunnel_sample", new=sample), patch.object(win, "tun_index", new=reader), (
            patch.object(lab.flow.remote, "immediate", new=final)
        ):
            lab.run(19)
        self.assertEqual(seen, [4])
        self.assertEqual(lab.actions, STEPS if changed == "original" else STEPS[:4], lab.summary()[-400:])
        if changed != "original":
            self.assertFalse(d.writes)
            lab.restart()
            lab.run(3)
            self.assertEqual(lab.actions, STEPS[:4])
