"""Only domestic application-path diagnosis and warnings. No proxy controller."""
import unittest
from dataclasses import replace
from unittest.mock import patch

from guard_lab import Lab
from szu_guardian import direct_network as net, flclash, paths, windows_state as win
from szu_guardian.network import PROBE_HOSTS


def advice(lab):
    return [e.app_state for e in lab.events if getattr(e, "state", "") == "protection"]


class ApplicationPathTests(unittest.TestCase):
    def test_only_app_down_reminder_does_not_count_as_campus_outage_then_clears(self):
        lab = Lab(self, intercepted=True)
        lab.direct = "ok"

        def adjust(n):
            if n == 5:
                lab.app = "ok"

        lab.run(12, adjust)
        self.assertEqual(lab.actions, [])
        self.assertEqual(lab.called_cli, 0)
        self.assertEqual(advice(lab)[:8], ["checking", "checking", "checking", "alert", "alert",
                                         "recovering", "resolved", ""])
        self.assertEqual(lab.waits[:3], [45, 45, 45])
        self.assertNotIn("offline", [e.state for e in lab.events])
        self.assertIn("请手动暂停 FlClash 复测", lab.summary())
        self.assertEqual(lab.state.journal.load().logins, [])
        self.assertEqual(lab.state.duplicates, 0)
        self.assertEqual(lab.uu_calls, 0)
        self.assertGreater(len(lab.probe_sessions), 12)
        self.assertEqual(len(set(lab.probe_sessions)), len(lab.probe_sessions))
        for host in paths.DOMESTIC:
            self.assertGreaterEqual(lab.dns_calls.count(host), 12)

    def test_app_alert_does_not_consume_future_campus_budget(self):
        lab = Lab(self, intercepted=True)
        lab.direct = "ok"
        lab.app = "gateway"
        lab.run(7)
        self.assertIn("alert", advice(lab))
        self.assertEqual(lab.state.journal.load().refreshes, [])
        self.assertEqual(lab.actions, [])
        lab.app = "ok"
        lab.run(3)
        self.assertIn("resolved", advice(lab))
        lab.direct = lab.app = "timeout"
        start = lab.clock()
        lab.run(27)
        self.assertEqual(lab.actions, ["refresh"] + ["logout", "login"])
        self.assertEqual(next(t for t, action in lab.log if action == "logout") - start, 94)

    def test_proxy_or_tunnel_alone_is_not_an_outage(self):
        for mode in ("port", "tun", "both", "neither"):
            with self.subTest(mode=mode):
                lab = Lab(self, intercepted=mode != "neither")
                if mode == "tun":
                    lab.proxy_port = 0
                if mode == "port":
                    lab.tunnel = 0
                lab.direct = lab.app = "ok"
                lab.run(7)
                self.assertEqual(lab.actions, [])
                self.assertNotIn("alert", advice(lab))
                self.assertTrue(all(p[2] in PROBE_HOSTS for p in lab.probes))
                self.doCleanups()

    def test_exclusive_application_access_vetoes_even_delayed_campus_actions(self):
        lab = Lab(self, intercepted=True)
        lab.app = "ok"
        lab.run(35)
        lab.clock.sleep(7 * 3600)
        lab.run(6)
        self.assertEqual(lab.actions, [])
        self.assertNotIn("alert", advice(lab))
        self.assertFalse(lab.state.count)
        self.assertEqual(lab.state.journal.load().logins, [])

    def test_late_response_after_manual_pause_is_discarded(self):
        lab = Lab(self, intercepted=True)
        lab.direct = "ok"
        passed = 0

        def vote(role):
            nonlocal passed
            if role != "app":
                return
            passed += 1
            if passed == 16:  # last response of the fourth check
                lab.intercepted = False

        def after(n):
            if n == 4:
                lab.app = "ok"

        lab.before_vote = vote
        lab.run(12, after)
        self.assertGreaterEqual(passed, 16)
        self.assertNotIn("alert", advice(lab))
        self.assertEqual(lab.actions, [])
        self.assertEqual(lab.state.journal.load().all_refreshes, [])

    def test_new_instance_contact_and_unknown_ownership_never_inherit_failed_samples(self):
        lab = Lab(self, intercepted=True)
        lab.direct = "ok"

        def after(n):
            lab.proxy_generation = ("new fixture", n) if n < 7 else ()

        lab.run(12, after)
        self.assertNotIn("alert", advice(lab))
        self.assertEqual(lab.actions, [])
        self.assertEqual(lab.uu_calls, 0)

    def test_single_site_foreign_only_tls_and_short_blips_never_authorize_logout(self):
        lab = Lab(self, intercepted=True)
        lab.direct = lab.app = "ok"
        # The non-domestic provider is down. Both domestic targets work.
        lab.overrides[("direct", PROBE_HOSTS[0], "http")] = "timeout"
        lab.run(4)
        lab.app = "timeout"
        lab.run(2)
        lab.app = "ok"
        lab.run(3)
        for mode in ("timeout", "tls", "intercept", "gateway", "dns"):
            for scheme in ("https", "http"):
                lab.overrides["app", paths.DOMESTIC[1], scheme] = mode
            lab.run(4)
        self.assertNotIn("alert", advice(lab))
        self.assertEqual(lab.actions, [])
        self.assertFalse(lab.state.count)
        self.assertNotIn("secret=", lab.summary())
        self.assertNotIn("fixture-private", lab.summary())

    def test_actual_egress_unproven_or_dns_only_failure_cannot_ever_spend_login_quota(self):
        for cause in ("unknown-physical", "foreign-owner", "identity", "second-nic", "dns", "fake-domain",
                      "pac", "unexpected-tun", "duplicate-dns", "ssl", "app-dns", "app-route"):
            with self.subTest(cause=cause):
                lab = Lab(self, intercepted=True)
                if cause == "unknown-physical":
                    lab.route_ok = False
                elif cause == "foreign-owner":
                    lab.proxy_generation = ()
                elif cause == "identity":
                    lab.adapter = replace(lab.adapter, identity=b"")
                elif cause == "second-nic":
                    lab.extra_interfaces = [replace(lab.adapter, if_index=99)]
                elif cause == "dns":
                    lab.dns = False
                elif cause == "fake-domain":
                    lab.addresses[paths.DOMESTIC[0]] = "198.18.0.5"
                elif cause == "pac":
                    paths.windows_proxy.side_effect = net.DirectNetworkError("PAC")
                elif cause == "unexpected-tun":
                    lab.tunnel = 0
                    paths._app_addresses.side_effect = lambda host: ("198.18.7.8",)
                elif cause == "duplicate-dns":
                    lab.addresses[paths.DOMESTIC[0]] = lab.addresses[paths.DOMESTIC[1]]
                elif cause == "ssl":
                    lab.direct = "tls"
                elif cause == "app-dns":
                    paths._app_addresses.side_effect = OSError("fixture-private")
                else:
                    real = lab.best
                    win.best_route.side_effect = lambda ip, *args: real(ip, *args) if args else (88, "")
                lab.run(11)
                lab.clock.sleep(25000)
                lab.run(6)
                self.assertEqual(lab.actions, [])
                self.assertEqual(lab.state.journal.load().all_refreshes, [])
                self.assertNotIn("alert", advice(lab))
                self.assertNotIn("fixture-private", lab.summary())
                self.doCleanups()

    def test_user_app_recovery_cancels_previously_armed_flow_and_delayed_retries(self):
        lab = Lab(self, intercepted=True)
        lab.run(3)
        self.assertEqual(lab.state.duplicates, 1)
        lab.direct = "ok"
        lab.run(20)
        self.assertTrue("alert" in advice(lab))
        self.assertEqual(lab.state.duplicates, 0)
        lab.intercepted = False
        lab.app = "ok"
        lab.clock.sleep(7 * 3600)
        lab.run(4)
        self.assertEqual(lab.actions, ["refresh"])
        self.assertEqual(lab.gate, 0)
        self.assertEqual(lab.uu_calls, 0)
        self.assertEqual(lab.state.journal.load().refreshes, [])
        self.assertNotIn("alert", advice(lab)[-4:])

    def test_real_power_control_and_rest_fallbacks_are_absent(self):
        from pathlib import Path
        root = Path(flclash.__file__).parent
        sources = "\n".join((root / f"{name}.py").read_text("utf-8")
                            for name in ("flclash", "advisory", "paths", "relogin", "monitor", "windows_state"))
        for forbidden in ("SetValueEx(", "SendInput(", "SendMessage", "PostMessage", "WM_COMMAND",
                          "SetForegroundWindow", "TrackPopupMenu", "keybd_event", "mouse_event",
                          "ShowWindow(", "set_running(", "TerminateProcess", "taskkill", "/restart",
                          "/configs", "/connections", "ShellExecute", "access_token", "external-controller"):
            self.assertNotIn(forbidden, sources)
        self.assertFalse(hasattr(flclash, "FlClash"))

    def test_active_proxy_plus_confirmed_physical_outage_and_gateway_error_is_reachable(self):
        lab = Lab(self, intercepted=True)
        lab.app = "gateway"
        lab.run(28)
        self.assertEqual(lab.actions, ["refresh"] + ["logout", "login"])
        self.assertNotIn("alert", advice(lab))
        self.assertIn("卫士未改代理", lab.summary())
        self.assertNotIn("已暂停代理", lab.summary())
