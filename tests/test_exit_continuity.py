"""One invalid observation closes an extra round, even if the next one looks good."""
from dataclasses import replace
import unittest
from unittest.mock import patch

from exit_lab import Desktop
from szu_guardian import flclash_exit as api, paths, proxy_cleanup as pc, uu_remote as uu
from szu_guardian import windows_state as win, network
from szu_guardian.models import ZONE_AUTO, ZONE_OFFICE

FIRST = ["refresh", "logout", "login", "close"]


class ExitContinuityTests(unittest.TestCase):
    def test_missing_creation_time_cannot_identify_an_official_instance(self):
        for pid in (924, 925, 930):
            with self.subTest(component=pid):
                try:
                    desk = Desktop(self)
                    lab = desk.lab
                    lab.run(4)
                    lab.uu[pid] = replace(lab.uu[pid], born=0)
                    lab.run(4)
                    self.assertEqual(lab.actions, FIRST[:3])
                    self.assertFalse(desk.terminations)
                finally:
                    self.doCleanups()

    def test_bad_table_never_means_listener_gone(self):
        sample = "TCP [::]:40001 [::]:0 LISTENING 917"
        for broken in ("LISTENIN", "LST", "ESTABLISHE", "DISCARDED", "-"):
            with self.subTest(state=broken):
                with patch.object(uu, "_run", return_value=(0, sample.replace("LISTENING", broken))):
                    with self.assertRaises(OSError):
                        pc.listeners(40001)
        for bad in ("TCP [::]:40001 [::]:0 LISTENING", "TCP [::40001 [::]:0 LISTENING 917",
                    "TCP [::]:40001 0.0.0.0:0 LISTENING 917",
                    "TCP 127.0.0.1:40001 127.0.0.1:9300 LISTENING 917",
                    "TCP 127.0.0.1:40001 0.0.0.0:0 LISTENING 0", "TCP 127.0.0.1:40001 bad CLOSED 0"):
            with self.subTest(malformed=bad):
                self.assertIsNone(uu._socket_rows(sample + "\n" + bad))
        rows = "\n".join([sample, "TCP 127.0.0.1:40001 0.0.0.0:0 LISTENING 917",
                          "TCP 127.0.0.1:40001 127.0.0.1:40003 TIME_WAIT 0",
                          "TCP [::1]:40002 [::1]:40003 CLOSED 0",
                          "UDP [fe80::1%17]:5353 *:* 500"])
        with patch.object(uu, "_run", return_value=(0, rows)):
            self.assertEqual(pc.listeners(40001), {("::", 917), ("127.0.0.1", 917)})
            self.assertFalse(pc.listeners(40002))

    def test_first_bad_snapshot_is_sticky_until_restart_and_later_clean_samples(self):
        for kind, index in (("replacement", 1), ("replacement", 2), ("proxy", 1), ("proxy", 2),
                            ("incomplete", 1), ("incomplete", 2), ("conflict", 1), ("changed", 1),
                            ("probe", 1), ("policy", 1)):
            with self.subTest(kind=kind, index=index):
                try:
                    desk = Desktop(self)
                    lab = desk.lab
                    core = lab.uu[930]
                    desk.on_close = desk.leave_proxy
                    lab.run(5)
                    self.assertEqual(lab.actions, FIRST)
                    self.assertTrue(lab.flow.extra.incident.terminated)
                    self.assertEqual(lab.state.journal.record.extra, "closing")
                    chosen = {"replacement": (api, "instances"), "proxy": (paths, "windows_proxy"),
                              "incomplete": (uu, "_run"), "conflict": (uu, "_run"),
                              "changed": (pc, "_query"), "policy": (pc, "per_user"),
                              "probe": (paths, "probe")}[kind]
                    original = getattr(*chosen)
                    seen = []
                    def inject(*args, **kwargs):
                        value = original(*args, **kwargs)
                        if chosen[0] is uu and "netstat.exe" not in str(args[0]).lower():
                            return value
                        seen.append(1)
                        if len(seen) != index:
                            return value
                        if kind == "replacement":
                            return [replace(core, born=core.born+5)]
                        if kind in ("proxy", "probe"):
                            raise PermissionError
                        if kind == "changed":
                            return replace(value, flags=11)
                        if kind == "policy":
                            return False
                        state = "LISTENIN" if kind == "incomplete" else "LISTENING"
                        return 0, value[1] + f"\nTCP [::]:8989 [::]:0 {state} 943"
                    with patch.object(*chosen, new=inject):
                        lab.tick()
                    self.assertGreaterEqual(len(seen), index)
                    self.assertFalse(desk.writes, kind)
                    self.assertEqual(lab.state.journal.record.extra, "spent")
                    lab.run(3)
                    self.assertFalse(desk.writes)
                    desk.release()
                    lab.run(15)
                    lab.restart()
                    lab.run(10)
                    self.assertEqual(lab.actions, FIRST)
                finally:
                    self.doCleanups()

    def test_replaced_tunnel_before_or_after_manual_cleanup_revokes_the_whole_round(self):
        for kind in ("new", "replace", "same index", "after clear", "app route", "read",
                     "port", "policy", "auto", "stale", "reset", "account", "portal",
                     "TUN then manual", "TUN then PAC", "TUN then route", "table4", "table6"):
            with self.subTest(kind=kind):
                try:
                    desk = Desktop(self)
                    lab = desk.lab
                    original = win.TunnelIndex(99, 4, b"a" * 16)
                    lab.tunnel = 0 if kind == "new" else original
                    only_tun = kind.startswith("TUN then")
                    if only_tun:
                        desk.prefs["ProxyEnable"] = lab.proxy_port = 0
                        desk.flags = 1
                        desk.port_live = False
                    desk.on_close = desk.leave_proxy if not only_tun else None
                    lab.run(5)
                    self.assertEqual(lab.actions, FIRST)
                    if kind == "after clear":
                        lab.tick()
                        self.assertEqual(desk.writes, [75, 39, 37])
                    if kind in ("new", "replace", "after clear"):
                        lab.intercepted, lab.tunnel = True, 84
                    elif kind == "same index":
                        lab.tunnel = win.TunnelIndex(99, 5, b"b" * 16)
                    elif kind == "TUN then manual":
                        desk.leave_proxy()
                    elif kind == "TUN then PAC":
                        desk.prefs["AutoConfigURL"] = "fixture-only"
                    elif kind == "account":
                        lab.user = "changed"
                    elif kind == "portal":
                        lab.route_ok = False
                    elif kind == "port":
                        desk.new_owner = 1001
                    elif kind == "reset":
                        desk.changed = True
                    elif kind == "policy":
                        desk.release()
                        desk.policy = False
                    elif kind in ("auto", "stale"):
                        desk.release()
                        desk.flags = 9 if kind == "auto" else 3
                    def best(ip, source="", index=0):
                        if kind in ("app route", "TUN then route") and not source:
                            return 85, lab.gateway
                        if kind == "read" and not source:
                            raise PermissionError
                        return lab.best(ip, source, index)
                    original_command = uu._run
                    def table(*args, **kw):
                        code, output = original_command(*args, **kw)
                        if kind in ("table4", "table6") and "netstat.exe" in str(args[0]).lower():
                            output = "\n".join(row for row in output.splitlines()
                                    if "[" in row or not row.strip().startswith("TCP")) if kind == "table6" else "\n".join(
                                        row for row in output.splitlines() if "[" not in row)
                        return code, output
                    with patch.object(win, "best_route", new=best), patch.object(uu, "_run", new=table):
                        lab.tick()
                    self.assertEqual(lab.state.journal.record.extra, "spent", lab.summary()[-240:])
                    desk.new_owner, desk.policy = None, True
                    lab.user, lab.route_ok = lab.config.username, True
                    desk.prefs.pop("AutoConfigURL", None)
                    desk.release()
                    lab.run(15)
                    lab.restart()
                    lab.run(6)
                    self.assertEqual(lab.actions, FIRST + (["manual-off"] if kind == "after clear" else []))
                finally:
                    self.doCleanups()

    def test_only_original_tun_may_linger_then_disappear_before_a_second_attempt(self):
        for held in (True, False):
            with self.subTest(held=held):
                try:
                    desk = Desktop(self)
                    lab = desk.lab
                    desk.on_close = lambda: desk.leave_proxy(tunnel=held)
                    desk.after_write = lambda: setattr(lab, "app", "timeout")
                    lab.run(9)
                    self.assertEqual(lab.actions, FIRST + ["manual-off"])
                    if held:
                        self.assertIn("TUN", lab.summary())
                        lab.intercepted = False
                        lab.tunnel = 0
                    lab.run(17)
                    self.assertEqual(lab.actions, FIRST + ["manual-off", "refresh", "logout", "login"])
                finally:
                    self.doCleanups()

    def test_terminal_inventory_and_deadline_veto_both_effects(self):
        for stage in ("closing", "cleanup"):
            for kind in ("terminal owner", "inventory", "late", "cancel", "policy"):
                with self.subTest(stage=stage, kind=kind):
                    try:
                        desk = Desktop(self)
                        lab = desk.lab
                        desk.on_close = desk.leave_proxy
                        old = lab.flow.remote.immediate
                        called = []
                        def check():
                            if not lab.flow.extra.incident or lab.state.journal.record.extra != stage:
                                return old()
                            called.append(True)
                            if kind == "terminal owner":
                                desk.new_owner = 996
                            elif kind == "inventory":
                                prior = lab.uu.get(930)
                                from guard_lab import fake_process
                                lab.uu[930] = replace(fake_process("flclashcore.exe", 930), born=333)
                            elif kind == "late":
                                lab.clock.now = lab.flow.extra.incident.deadline + .1
                            elif kind == "cancel":
                                lab.controller.inhibit()
                            elif kind == "policy":
                                desk.policy = False
                            try:
                                return old()
                            finally:
                                desk.new_owner = None
                                if kind == "inventory":
                                    if prior:
                                        lab.uu[930] = prior
                                    else:
                                        lab.uu.pop(930)
                        with patch.object(lab.flow.remote, "immediate", new=check):
                            lab.run(9)
                        self.assertTrue(called)
                        self.assertEqual(lab.actions, FIRST if stage == "cleanup" else FIRST[:3])
                        self.assertFalse(desk.writes)
                    finally:
                        self.doCleanups()

    def test_propagation_can_only_move_one_way_and_keep_the_same_target(self):
        for mode in ("registry", "rebound", "bypass", "flags", "lagging", "partial rebound"):
            with self.subTest(mode=mode):
                try:
                    desk = Desktop(self)
                    lab = desk.lab
                    old = desk.query_proxy()
                    off = replace(old, flags=1, effective=1)
                    desk.on_close = desk.leave_proxy
                    def wrote():
                        lab.app = "timeout"
                        if mode == "registry":
                            desk.prefs["ProxyEnable"] = 1
                            desk.prefs["ProxyServer"] = "127.0.0.1:9111"
                        if mode == "rebound":
                            desk.reported.extend([off, old, off, off])
                        if mode == "partial rebound":
                            desk.reported.extend([replace(old, effective=1), old, off, off])
                        if mode == "bypass":
                            desk.reported.append(replace(off, bypass="changed"))
                        if mode == "flags":
                            desk.reported.append(replace(off, flags=9))
                        if mode == "lagging":
                            desk.reported.extend([old, replace(old, effective=1), off, off])
                    desk.after_write = wrote
                    lab.run(17)
                    self.assertEqual(desk.writes, [75, 39, 37])
                    self.assertEqual(lab.actions, FIRST + ["manual-off"] +
                                     (["refresh", "logout", "login"] if mode == "lagging" else []))
                    self.assertIs("已回读确认仅关闭" in lab.summary(), mode == "lagging")
                finally:
                    self.doCleanups()

    def test_auto_zone_cannot_switch_to_eportal_for_the_extra_login(self):
        from urllib.parse import urlsplit
        import requests
        for zone in (ZONE_AUTO, ZONE_OFFICE):
            for redirect in (True, False):
                with self.subTest(zone=zone, redirect=redirect):
                    try:
                        desk = Desktop(self)
                        lab = desk.lab
                        lab.config = replace(lab.config, zone=zone)
                        lab.store.save(lab.config)
                        desk.on_close = lambda: setattr(lab, "online", False)
                        hits = []
                        def send(session, request, **kw):
                            url = urlsplit(request.url)
                            self.assertFalse(request.url.startswith(network.DORMITORY_LOGIN_URL))
                            if (redirect and not lab.online and desk.terminations
                                    and url.scheme == "http" and url.hostname == network.PROBE_HOSTS[0]):
                                actual = requests.Response()
                                actual.status_code = 302
                                actual.headers["Location"] = network.DORMITORY_LOGIN_URL
                                actual._content, actual._content_consumed = b"", True
                                hits.append(True)
                                return actual
                            return lab.send(session, request, **kw)
                        with patch.object(requests.Session, "send", new=send):
                            lab.run(18)
                        self.assertEqual(bool(hits), redirect)
                        self.assertEqual(lab.actions, FIRST if redirect else FIRST + ["ordinary"])
                        if redirect:
                            lab.restart()
                            lab.run(9)
                            self.assertEqual(lab.actions, FIRST)
                    finally:
                        self.doCleanups()

    def test_same_generation_can_finish_normally_then_release_once(self):
        desk = Desktop(self)
        lab = desk.lab
        core = lab.uu[930]
        desk.on_close = desk.leave_proxy
        lab.run(5)
        lab.uu[930] = core
        desk.port_live = True
        lab.run(3)
        self.assertEqual(lab.actions, FIRST)
        self.assertEqual(lab.state.journal.record.extra, "closing")
        lab.uu.pop(930)
        desk.port_live = False
        desk.after_write = lambda: setattr(lab, "app", "timeout")
        lab.run(20)
        self.assertEqual(lab.actions, FIRST + ["manual-off", "refresh", "logout", "login"])
        self.assertEqual(desk.writes, [75, 39, 37])
        self.assertEqual(lab.state.journal.record.extra, "spent")
