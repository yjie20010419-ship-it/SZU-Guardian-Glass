"""No real Windows operations. End-to-end scheduled recovery using synthetic observations."""
from dataclasses import replace
import unittest
from unittest.mock import patch

from exit_lab import Desktop
from guard_lab import HardStop, fake_process
from szu_guardian import flclash_exit, proxy_cleanup, safety

FIRST = ["refresh", "logout", "login"]
EXIT = FIRST + ["close"]
CLEAR = EXIT + ["manual-off"]


class ExtraRoundTests(unittest.TestCase):
    def matrix(self, cases):
        for name in cases:
            with self.subTest(case=name):
                try:
                    desktop = Desktop(self)
                    yield name, desktop, desktop.lab
                finally:
                    self.doCleanups()

    def test_one_handle_one_flags_write_two_full_rounds_and_no_recursion(self):
        for case, d, lab in self.matrix(("healthy", "still down", "rebound")):
            before = d.prefs.copy()
            d.on_close = d.leave_proxy
            def after_write():
                lab.app = "timeout"
                if case == "still down":
                    lab.login = "no-internet"
                elif case == "rebound":
                    d.flags = 3
            d.after_write = after_write
            stages = []
            lab.run(18, lambda n: stages.append((lab.state.journal.record.extra, lab.state.journal.record.campus_until)))
            self.assertEqual(d.calls, ["acquire", "identity", "check", "check", "terminate", "wait", "release"])
            self.assertFalse(d.opened)
            self.assertEqual(d.writes, [75, 39, 37])
            self.assertEqual({**before, "ProxyEnable": 0}, d.prefs)
            self.assertIn(925, lab.uu)  # a running helper is not the core
            self.assertEqual(lab.actions, CLEAR if case == "rebound" else CLEAR + FIRST, lab.summary()[-640:])
            self.assertEqual(lab.state.journal.record.extra, "spent")
            self.assertEqual(lab.uu_calls, 0)
            stamps = [t for t, action in lab.log if action in ("refresh", "login", "ordinary")]
            self.assertEqual(len(lab.state.journal.record.logins), len(stamps))
            if case != "rebound":
                self.assertEqual(len(stamps), 4)
                self.assertGreaterEqual(stamps[2] - d.terminations[0], 500)
                self.assertIn("armed", [name for name, _ in stages])
                self.assertTrue(all(deadline >= stages[3][1] > lab.epoch for _, deadline in stages[3:]))
            self.assertIs("已确认本机新会话，国内直连与应用均已恢复" in lab.summary(), case == "healthy")
            lab.restart()
            lab.run(5)
            self.assertEqual(lab.actions.count("close"), 1)
            self.assertLessEqual(lab.actions.count("logout"), 2)
            self.assertEqual(len(d.writes), 3)
            output = lab.summary() + lab.disk.read_text() + lab.store.path.read_text()
            for secret in (lab.user, lab.config.password, lab.source, lab.gateway, lab.wire_peer,
                           str(d.exe), before["ProxyServer"], before["ProxyOverride"], "fixture-token"):
                self.assertNotIn(secret, output)

    def test_restored_stops_and_expired_uses_only_one_ordinary_login(self):
        for case, d, lab in self.matrix(("native healthy", "cleared healthy", "expired", "partial")):
            def after():
                if case == "expired":
                    lab.online = False
                    lab.ordinary = {"error": "ok"}
                elif case == "partial":
                    lab.direct = "ok"
                else:
                    lab.direct = lab.app = "ok"
            if case == "cleared healthy":
                d.on_close, d.after_write = d.leave_proxy, after
            else:
                d.on_close = after
            lab.run(16)
            want = CLEAR if case == "cleared healthy" else EXIT + (["ordinary"] if case == "expired" else [])
            self.assertEqual(lab.actions, want)
            self.assertNotIn("已确认本机新会话，国内直连与应用均已恢复", lab.summary())
            self.assertEqual(lab.uu_calls, 0)

    def test_requires_explicit_opt_in_clear_first_result_and_three_failed_app_rounds(self):
        for case, d, lab in self.matrix(("disabled", "healthy", "proxy only", "ordinary",
                                         "unknown", "stale", "rate", "rejected", "partial", "not submitted")):
            if case == "disabled":
                lab.config.exit_flclash = False
                lab.store.save(lab.config)
            elif case == "proxy only":
                lab.direct = "ok"
            elif case == "ordinary":
                lab.online = False
            elif case == "healthy":
                lab.login = "ok"
            elif case == "unknown":
                lab.paired = {"error": "unknown"}
            elif case == "rate":
                lab.paired = {"error": "speed_limit_error"}
            elif case == "stale":
                lab.login = "stale"
                lab.after_login = lambda: setattr(lab, "direct", "timeout")
            elif case == "rejected":
                lab.login = "rejected"
            elif case == "partial":
                lab.after_login = lambda: setattr(lab, "app", "ok")
            elif case == "not submitted":
                lab.challenge_error = {"error": "ip_already_online_error"}
            lab.run(7)
            self.assertFalse(d.calls or d.writes)
            if case == "proxy only":
                self.assertFalse(lab.actions)

    def test_pre_exit_identity_remote_and_user_races(self):
        for case, d, lab in self.matrix(("main epoch", "core epoch", "other user", "replacement", "foreign listener",
                                         "version", "installer", "network", "user", "unknown", "control",
                                         "late active", "late pause", "settings written", "app recovered",
                                         "policy", "same value", "permission", "old handle", "stale")):
            def change(n):
                if n != 4:
                    return
                if case == "main epoch":
                    lab.uu[924] = replace(lab.uu[924], born=111)
                elif case == "core epoch":
                    lab.uu[930] = replace(lab.uu[930], born=1234)
                elif case == "other user":
                    d.validation_failed = True
                elif case == "replacement":
                    lab.uu[940] = fake_process("flclash.exe", 940)
                elif case == "foreign listener":
                    d.new_owner = 941
                elif case == "version":
                    d.version_text = "other"
                elif case == "installer":
                    d.key_id = "another-installer"
                elif case == "network":
                    lab.adapter = replace(lab.adapter, identity=b"other")
                elif case == "user":
                    lab.user = "someone else"
                elif case == "unknown":
                    lab.readable = False
                elif case == "control":
                    lab.encoder = True
                elif case == "late active":
                    d.before_action = lambda: setattr(lab, "rdp", True)
                elif case == "late pause":
                    d.before_action = lab.controller.inhibit
                elif case == "settings written":
                    lab.store.save(lab.config)
                elif case == "app recovered":
                    lab.direct = lab.app = "ok"
                elif case == "policy":
                    d.policy = False
                elif case == "same value":
                    d.changed = True
                elif case == "permission":
                    d.denied = True
                elif case == "old handle":
                    d.stale = True
                elif case == "stale":
                    lab.clock.sleep(1801)
            lab.run(7, change)
            self.assertEqual(lab.actions, FIRST, lab.summary()[-500:])
            self.assertFalse(d.opened or d.terminations or d.writes)
            if case == "permission":
                self.assertIn("权限不足", lab.summary())

    def test_release_required_for_core_port_routing_and_automatic_proxy(self):
        for case, d, lab in self.matrix(("core", "new core", "other main", "port", "pac", "tun",
                                         "missing route", "wide route", "target running", "api error")):
            original = lab.uu[930]
            def residue():
                if case == "core":
                    lab.uu[930] = original
                elif case == "new core":
                    lab.uu[930] = replace(original, born=original.born + 5)
                elif case == "other main":
                    lab.uu[938] = fake_process("flclash.exe", 938)
                elif case == "port":
                    d.port_live = True
                elif case == "pac":
                    d.prefs["AutoConfigURL"] = "fixture-only"
                elif case == "tun":
                    lab.intercepted, lab.tunnel = True, 99
                elif case == "missing route":
                    lab.route_ok = False
                elif case == "wide route":
                    lab.intercepted, lab.tunnel = True, 99
                    lab.direct = "ok"
            if case == "target running":
                d.close = "tray"
                d.exit_confirmed = False
            elif case == "api error":
                d.close = "error"
            else:
                d.on_close = residue
            lab.run(11)
            self.assertEqual(lab.actions, EXIT)
            self.assertFalse(d.writes)
            if case == "wide route":
                self.assertIn("国内直连通过", lab.summary())
                self.assertIn("TUN", lab.summary())
            if case == "core":
                self.assertIn("内核仍在运行", lab.summary())
                lab.uu.pop(930)
                lab.run(14)
                self.assertEqual(lab.actions, EXIT + FIRST)

    def test_setting_ownership_and_failure_veto_auto_clear_or_any_replay(self):
        for case, d, lab in self.matrix(("port", "new core", "reverse", "same value", "policy",
                                         "changed address", "bypass", "PAC", "auto detect", "rdp", "UU",
                                         "setting", "read error", "late", "fail", "lost", "unchanged",
                                         "notify-failed", "no receipt", "restarted")):
            def residual():
                d.leave_proxy()
                if case == "port":
                    d.new_owner = 945
                elif case == "new core":
                    lab.uu[936] = fake_process("flclashcore.exe", 936, session=0)
                elif case == "reverse":
                    d.flags = 1
                elif case == "same value":
                    d.changed = True
                elif case == "policy":
                    d.policy = False
                elif case == "changed address":
                    d.prefs["ProxyServer"] = "127.0.0.1:8990"
                elif case == "bypass":
                    d.prefs["ProxyOverride"] = "*.invalid"
                elif case == "PAC":
                    d.prefs["AutoConfigURL"] = "fixture-only"
                elif case == "auto detect":
                    d.flags = 11
                elif case == "rdp":
                    lab.rdp = True
                elif case == "UU":
                    lab.encoder = True
                elif case == "setting":
                    lab.config.exit_flclash = False
                    lab.store.save(lab.config)
                elif case == "read error":
                    lab.readable = False
                elif case == "late":
                    def race():
                        if lab.state.journal.record.extra == "cleanup":
                            d.changed = True
                    d.before_query = race
                elif case in ("fail", "lost", "unchanged", "notify-failed"):
                    d.write_result = case
            d.exit_confirmed = case != "no receipt"
            d.on_close = residual
            lab.run(5)
            if case == "restarted":
                lab.restart()
            lab.run(6)
            written = case in ("fail", "lost", "unchanged", "notify-failed")
            self.assertEqual(d.writes.count(75), int(written))
            self.assertEqual(lab.actions, CLEAR if written else EXIT)
            self.assertNotIn("已回读确认仅关闭", lab.summary())
            self.assertFalse(d.opened)

    def test_bounded_readback_and_tun_residual_independent(self):
        d = Desktop(self)
        lab = d.lab
        previous = d.query_proxy()
        d.on_close = lambda: d.leave_proxy(tunnel=True)
        d.after_write = lambda: d.reported.extend([previous, replace(previous, flags=1)])
        lab.run(10)
        self.assertEqual(lab.actions, CLEAR)
        self.assertIn("已回读确认仅关闭", lab.summary())
        self.assertIn("TUN", lab.summary())
        self.assertEqual(d.writes, [75, 39, 37])
        lab.intercepted = False
        lab.tunnel = 0
        lab.app = lab.direct = "ok"
        lab.run(4)
        self.assertEqual(lab.actions, CLEAR)
        self.assertIn("国内直连与应用均已复测通过", lab.summary())

    def test_secondary_refresh_never_converts_limit_or_uncertainty_into_another_logout(self):
        for case, d, lab in self.matrix(("limited", "ambiguous", "rejected", "accepted", "rate conflict",
                                         "pre-wire", "reconnect", "changed route")):
            def change():
                if case == "pre-wire":
                    lab.before_wire = lambda _: setattr(lab, "rdp", True)
                elif case == "reconnect":
                    lab.before_wire = lambda action: setattr(lab, "rdp", True) if action == "logout" else None
                elif case == "changed route":
                    lab.before_wire = lambda action: setattr(lab, "route_ok", False) if action == "logout" else None
                else:
                    lab.ordinary = {"limited": {"error": "speed_limit_error"},
                                    "ambiguous": {"error": "E2532"},
                                    "rejected": {"error": "password"},
                                    "accepted": {"error": "ok"},
                                    "rate conflict": {"error": "ip_already_online_error",
                                                      "error_msg": "间隔太短"}}[case]
            d.on_close = change
            lab.run(20)
            lab.restart()
            lab.run(4)
            self.assertEqual(lab.actions, EXIT + ([] if case == "pre-wire" else ["refresh"]))
            self.assertEqual(bool(lab.state.journal.record.refused), case == "rejected")
            self.assertFalse(d.writes)

    def test_crashes_cannot_recreate_active_authority(self):
        for case, d, lab in self.matrix(("exit intent", "proxy intent", "watch", "eligible", "armed")):
            if case == "exit intent":
                d.close = "crash"
            if case == "proxy intent":
                d.on_close, d.write_result = d.leave_proxy, "crash"
            if case.endswith("intent"):
                with self.assertRaises(HardStop):
                    lab.run(8)
            else:
                lab.run({"watch": 4, "eligible": 8, "armed": 13}[case])
            before = lab.actions.copy()
            lab.restart()
            lab.run(7)
            self.assertEqual(lab.actions, before)
            self.assertEqual(lab.state.journal.record.extra, "spent")
            self.assertLessEqual(len(d.terminations), 1)
            self.assertLessEqual(d.writes.count(75), 1)

    def test_ledger_failure_before_either_effect_never_sends_it(self):
        for stage, d, lab in self.matrix(("closing", "cleanup")):
            d.on_close = d.leave_proxy
            update = lab.state.journal.update
            def save(**changes):
                if changes.get("extra") == stage:
                    raise safety.ProtectionError("synthetic persistence failure")
                return update(**changes)
            with patch.object(lab.state.journal, "update", side_effect=save):
                lab.run(7)
            self.assertEqual(lab.actions, FIRST if stage == "closing" else EXIT)
            self.assertFalse(d.writes)

    def test_known_build_and_settings_only_no_other_control_surfaces(self):
        from pathlib import Path
        text = Path(flclash_exit.__file__).read_text("utf-8")
        proxy = Path(proxy_cleanup.__file__).read_text("utf-8")
        for item in ("WM_CLOSE", "PostMessage", "SendInput", "ShowWindow", "/restart",
                     "taskkill", "StartService", "CreateProcess", "runas", "ShellExecute",
                     "SetValueEx", "WinHttpSet", "TerminateJobObject"):
            self.assertNotIn(item, text + proxy)
        self.assertEqual(text.count('"TerminateProcess"'), 1)
        self.assertEqual(proxy.count("write(None, PER_CONNECTION"), 1)
