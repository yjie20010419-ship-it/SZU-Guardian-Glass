"""Inject changes between the authenticated TLS handshake and the first byte."""
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import requests

from guard_lab import Lab
from szu_guardian import paths
from szu_guardian.direct_network import DirectNetworkError, WireGate
from szu_guardian.models import ZONE_DORMITORY
from szu_guardian.network import PROBE_HOSTS


def change(lab, kind):
    if kind == "account":
        lab.user = "someone-else"
    elif kind == "device":
        lab.devices.append("10.42.0.99")
    elif kind == "mac":
        lab.extra_status["user_mac"] = "02:12:23:34:45:56"
    elif kind == "login-time":
        lab.login_time += 1
    elif kind == "session":
        lab.extra_status["session_id"] = "other-session"
    elif kind == "campus":
        lab.access = "8"
    elif kind == "settings":
        lab.store.save(replace(lab.config, relogin=False))
    elif kind == "user-edit":
        lab.controller.inhibit()
    elif kind == "address":
        lab.adapter = replace(lab.adapter, source_ip="10.42.0.83")
    elif kind == "nic":
        lab.adapter = replace(lab.adapter, identity=b"new-card")
    elif kind == "other-card":
        lab.extra_interfaces.append(replace(lab.adapter, if_index=61))
    elif kind == "gateway":
        lab.gateway = "10.42.0.92"
    elif kind == "route":
        lab.route_ok = False
    elif kind == "wire-address":
        lab.wire_source = "10.42.0.98"
    elif kind == "wire-peer":
        lab.wire_peer = "10.42.1.26"
    elif kind == "physical-recovery":
        lab.direct = "ok"
    elif kind == "app-recovery":
        lab.app = "ok"
    elif kind == "one-site-recovers":
        lab.overrides["direct", PROBE_HOSTS[0], "http"] = "ok"
    elif kind == "single-domestic":
        lab.overrides["direct", paths.DOMESTIC[0], "https"] = "ok"
    elif kind == "proxy-user-stop":
        lab.intercepted = False
    elif kind == "proxy-takeover":
        lab.proxy_generation = ("another process",)
    elif kind == "auth-certificate":
        lab.auth_error = requests.exceptions.SSLError("private?password=secret")
    elif kind == "absent":
        lab.hardware = False
    elif kind == "notify":
        lab.controller.invalidate_writes()
    elif kind == "zone":
        lab.controller.update_config(replace(lab.config, zone=ZONE_DORMITORY))
    elif kind == "remote":
        lab.rdp = True
    elif kind == "remote-unreadable":
        lab.readable = False
    elif kind == "new-controller":
        lab.cli = '{"connections":[{}],"total":1,"hasActiveConnections":true}'
    elif kind == "data-error":
        lab.store.path.write_bytes(b"{")
    elif kind == "sleep":
        lab.clock.sleep(600)
    elif kind == "operator-restored":
        lab.online = True
        lab.login_time += 1
    elif kind == "missing":
        lab.extra_status["online_device_detail"] = "{}"
    elif kind == "foreign-offline":
        lab.extra_status["client_ip"] = "10.42.0.19"
    elif kind == "server-unknown":
        lab.auth_error = {"error": "unknown", "error_msg": "fixture-private"}
    else:
        raise AssertionError(kind)


class WireTests(unittest.TestCase):
    def test_any_late_change_preserves_existing_campus_session(self):
        for issue in ("account", "device", "mac", "login-time", "session", "campus", "settings",
                      "address", "nic", "other-card", "gateway", "route", "wire-address", "wire-peer",
                      "physical-recovery", "app-recovery", "one-site-recovers", "single-domestic",
                      "proxy-user-stop", "proxy-takeover", "auth-certificate", "absent", "notify", "zone",
                      "remote", "remote-unreadable", "new-controller", "data-error", "sleep", "missing",
                      "server-unknown", "user-edit"):
            with self.subTest(issue=issue):
                lab = Lab(self, intercepted=True)
                try:
                    lab.arm()
                    lab.before_wire = lambda _: change(lab, issue)
                    result = lab.tick()
                    self.assertFalse(result.connected)
                    self.assertEqual(lab.gate, 1)
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertNotIn("fixture-private", lab.summary())
                    self.assertNotIn("password=", lab.summary())
                    self.assertFalse(lab.state.armed)
                    self.assertEqual(lab.state.journal.load().campus, "ready")
                    self.assertEqual(lab.state.journal.record.campus_until, 0)  # veto before first byte
                finally:
                    self.doCleanups()

    def test_after_logout_no_login_on_mismatch_stop_or_external_recovery(self):
        for issue in ("settings", "address", "nic", "gateway", "route", "notify", "remote", "app-recovery",
                      "new-controller", "proxy-user-stop", "campus", "auth-certificate", "operator-restored",
                      "server-unknown", "foreign-offline", "user-edit", "physical-recovery", "zone"):
            with self.subTest(issue=issue):
                lab = Lab(self, intercepted=True)
                try:
                    lab.arm()
                    lab.on_logout = lambda: change(lab, issue)
                    self.assertFalse(lab.tick().connected)
                    self.assertEqual(lab.actions, ["refresh"] + ["logout"])
                    self.assertNotEqual(lab.state.journal.load().campus, "ready")
                    lab.restart()
                    lab.run(2)
                    self.assertEqual(lab.actions, ["refresh"] + ["logout"])
                    self.assertEqual(lab.uu_calls, 0)
                finally:
                    self.doCleanups()

    def test_after_last_login_challenge_late_offline_reversal_prevents_submission(self):
        lab = Lab(self, intercepted=True)
        lab.before_wire = lambda action: change(lab, "operator-restored") if action == "login" else None
        lab.arm()
        self.assertFalse(lab.tick().connected)
        self.assertEqual(lab.gate, 2)
        self.assertEqual(lab.actions[-1], "logout")
        self.assertNotIn("login", lab.actions)

    def test_remote_arrives_while_reading_final_state(self):
        lab = Lab(self)
        lab.arm()
        # The late session is visible only to the very last endpoint scan.
        def after_handshake(action):
            self.assertEqual(action, "logout")
            lab.after_status = lambda: setattr(lab, "rdp", True)

        lab.before_wire = after_handshake
        self.assertFalse(lab.tick().connected)
        self.assertEqual(lab.actions, ["refresh"])
        self.assertGreaterEqual(lab.called_cli, 1)

    def test_no_unscoped_logout_even_if_current_user_is_only_one_of_the_devices(self):
        lab = Lab(self)
        lab.devices.append("10.42.0.13")
        lab.run(31)
        self.assertEqual(lab.actions, [])
        self.assertEqual(lab.gate, 0)
        self.assertIn("其他设备", lab.summary())

    def test_incomplete_inconsistent_ambiguous_or_duplicated_status_is_not_ownership(self):
        for invalid in ({"code": 0}, {"res": "fail"}, {"user_name": None}, {"online_ip": 8},
                        {"user_ip": "10.42.0.19"}, {"device_count": 2}, {"add_time": True},
                        {"online_device_detail": '{"1":{},"1":{}}'},
                        {"online_device_detail": '{"1":{},"2":[]}'},
                        {"online_device_detail": {"1": {"ip": "10.42.0.11", "user_name": "other"}}},
                        {"online_device_detail": {"1": {"ip": "10.42.0.11", "IP": "10.42.0.11"}}},
                        {"error": "not_online_error", "user_name": "other"}):
            with self.subTest(fields=list(invalid)):
                lab = Lab(self)
                try:
                    lab.extra_status = invalid
                    lab.run(6)
                    self.assertFalse(lab.state.count)
                    self.assertEqual(lab.actions, [])
                finally:
                    self.doCleanups()

    def test_portal_entry_must_be_live_and_unambiguous(self):
        for failure in ("no routing hint", "ac_id=7 ac_id=8", "ac_id=0", "ac_id=18"):
            with self.subTest(entry=failure):
                lab = Lab(self)
                try:
                    lab.arm()
                    lab.ac_error = failure
                    self.assertFalse(lab.tick().connected)
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertEqual(lab.gate, 0)
                finally:
                    self.doCleanups()

    def test_new_login_must_remain_local_after_independent_web_verification(self):
        for issue in ("device", "account", "route", "address", "gateway", "app-recovery", "session"):
            with self.subTest(issue=issue):
                lab = Lab(self)
                try:
                    lab.arm()
                    def after():
                        if issue == "app-recovery":
                            lab.direct = "timeout"
                        elif issue == "session":
                            lab.pre_status = lambda: setattr(lab, "login_time", lab.login_time + 1)
                        else:
                            change(lab, issue)
                    lab.after_login = after
                    result = lab.tick()
                    self.assertFalse(result.connected)
                    self.assertFalse(result.reconnected)
                    self.assertEqual(lab.actions.count("login"), 1)
                    self.assertNotEqual(lab.state.journal.load().campus, "ready")
                finally:
                    self.doCleanups()

    def test_guard_is_one_use_and_does_not_trust_an_unexpected_request(self):
        from types import SimpleNamespace
        calls = []
        sock = SimpleNamespace(getsockname=lambda: ("10.42.0.11", 11000),
                               getpeername=lambda: ("10.42.1.7", 443))
        gate = WireGate("10.42.0.11", "10.42.1.7", lambda: calls.append(1))
        data = b"GET /cgi-bin/srun_portal?action=logout HTTP/1.1"
        with self.assertRaises(DirectNetworkError):
            gate.check(paths.PORTAL, sock, b"POST / HTTP/1.1")
        with self.assertRaises(DirectNetworkError):
            gate.check("example.invalid", sock, data)
        gate.check(paths.PORTAL, sock, data)
        with self.assertRaises(DirectNetworkError):
            gate.check(paths.PORTAL, sock, data)
        self.assertEqual(calls, [1])
