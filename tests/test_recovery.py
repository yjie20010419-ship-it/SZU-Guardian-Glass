from __future__ import annotations

import threading
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

import requests

from scenarios import FakeRoute, SimulatedLAN
from szu_guardian import uu_remote
from szu_guardian.monitor import MonitorController
from szu_guardian.network import PROBE_HOSTS
from szu_guardian.recovery import Recovery
from szu_guardian.srun import SRUN_BASE_URL, login_reply


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.lan = SimulatedLAN()
        self.state = Recovery(self.lan.clock)
        self.trace = []

    def at(self, sec, *, config=None, client=None):
        self.lan.clock.now = sec
        client = client or self.lan.factory(recovery=self.state)
        result = client.ensure_connected(config or self.lan.config, self.trace.append)
        self.trace.extend((*result.notes, result.message))
        return result

    def advance(self, *times):
        for sec in times:
            result = self.at(sec)
        return result

    def test_gate_counts_and_measures_time_across_new_clients(self):
        self.advance(0, 30, 90, 210)
        self.assertEqual(self.state.check_delay(120), 90)
        self.at(299)
        self.assertEqual(self.lan.logins, [])
        self.assertEqual(self.state.check_delay(120), 1)
        result = self.at(300)
        self.assertEqual(self.lan.logins, [300])
        self.assertIn("已在线", result.message)
        self.assertFalse(result.connected)
        self.assertTrue(all(hosts == PROBE_HOSTS for hosts in self.lan.validations))
        self.assertEqual(len(self.lan.clients), 6)
        self.assertEqual(sum(u.endswith("srun_portal") for u in self.lan.requests), 1)

    def test_stale_observation_does_not_count_as_continuous(self):
        self.advance(0, 300, 301)
        self.assertEqual(self.state.count, 1)
        self.assertEqual(self.lan.logins, [])
        self.advance(450, 600)
        self.assertEqual(self.lan.logins, [600])

    def test_short_loss_and_immediate_recheck_recovery(self):
        self.lan.web_script = [False] * 5 + [True, True]
        self.assertTrue(self.at(0).connected)
        self.assertEqual(self.state.count, 0)
        self.lan.web = [False] * 3
        self.at(30)
        self.lan.web = [True] * 3
        self.assertTrue(self.at(61).connected)
        self.assertEqual(self.state.count, 0)
        self.assertFalse(self.lan.logins)

    def test_no_login_with_only_one_valid_provider_even_if_it_is_the_third(self):
        self.lan.web = [False, False, True]
        self.lan.https = [False, True]  # the same company is not two providers
        result = self.advance(0, 30, 90, 210, 300, 400)
        self.assertFalse(result.connected)
        self.assertFalse(self.lan.logins)
        self.assertEqual(self.state.count, 0)
        self.assertIn("1/3", result.message)

    def test_only_http_blocked_is_not_an_outage(self):
        self.lan.https = [True, True]
        result = self.advance(0, 150, 300)
        self.assertTrue(result.connected)
        self.assertIn("HTTPS", result.message)
        self.assertFalse(self.lan.logins)

    def test_only_one_secure_probe_alive_vetoes_refresh(self):
        self.lan.https = [False, True]
        self.advance(0, 150, 300)
        self.assertFalse(self.lan.logins)
        self.assertEqual(self.state.count, 0)

    def test_unknown_answers_and_portal_injected_text_cannot_trigger_login(self):
        for outcome in ("bad", "dns", "other"):
            with self.subTest(outcome=outcome):
                self.lan.web = [outcome] * 3
                self.assertFalse(self.advance(0, 150, 300).connected)
                self.assertFalse(self.lan.logins)
                self.assertEqual(self.state.count, 0)

    def test_full_pinned_captive_redirect_is_still_an_outage(self):
        self.lan.web = ["portal"] * 3
        self.advance(0, 150, 300)
        self.assertEqual(self.lan.logins, [300])

    def test_endless_already_online_backoff_cap_and_automatic_rearm(self):
        for t in range(0, 6 * 3600 + 301, 30):
            self.at(t)
            self.at(t)  # manual and scheduled checks at the same time
        self.assertEqual(self.lan.logins, [300, 900, 2700, 21900])
        self.assertIn("已达 6 小时 3 次上限", " ".join(self.trace))
        self.assertIn("已在线", " ".join(self.trace))

    def test_accepted_login_is_not_success_until_actual_web_reprobe(self):
        self.lan.reply = {"error": "ok", "suc_msg": "dummy-private-data"}
        self.advance(0, 150)
        client = self.lan.factory(recovery=self.state, verify_delays=(2, 4, 8))
        result = self.at(300, client=client)
        self.assertEqual(self.lan.clock(), 314)
        self.assertFalse(result.connected)
        self.assertFalse(result.reconnected)
        self.assertTrue(result.login_attempted)
        self.assertIn("外网仍不可用", result.message)
        self.assertNotIn("dummy-private-data", " ".join(self.trace))
        self.lan.web = [True] * 3
        self.assertTrue(self.at(360).connected)
        self.assertEqual(self.state.count, 0)

    def test_recovered_network_starts_a_new_streak_but_keeps_rate_limit(self):
        self.lan.on_login = lambda: setattr(self.lan, "web", [True] * 3)
        self.assertTrue(self.advance(0, 150, 300).reconnected)
        self.assertEqual(self.state.count, 0)
        self.lan.web = [False] * 3
        self.advance(301, 451, 601, 750, 899)
        self.assertEqual(self.lan.logins, [300])
        self.assertTrue(self.at(900).connected)
        self.assertEqual(self.lan.logins, [300, 900])

    def test_changed_login_time_or_physical_identity_resets_streak(self):
        self.advance(0, 150)
        self.lan.login_time += 10
        self.at(300)
        self.assertEqual(self.state.count, 1)
        self.at(450)
        self.lan.interface += 1
        self.at(600)
        self.assertEqual(self.state.count, 1)
        self.at(750)
        self.lan.gateway = "10.42.0.2"
        self.at(900)
        self.assertEqual(self.state.count, 1)
        self.assertFalse(self.lan.logins)

    def test_unsafe_environment_never_requests_a_challenge(self):
        for key, value in [
            ("hardware", False), ("gateway_up", False), ("dns", False),
            ("campus", False), ("account", "someone-else"), ("account", ""),
            ("portal_ip", "198.18.0.1"), ("device_ips", []),
            ("device_ips", [self.lan.source, "10.42.0.12"]),
            ("device_ips", ["10.42.0.12"]), ("login_time", 0),
            ("auth", "unknown"), ("auth", "ssl"), ("auth", "timeout"),
            ("portal_redirect", "https://elsewhere.invalid/"),
        ]:
            with self.subTest(key=key, value=value):
                self.setUp()
                self.advance(0, 150)
                setattr(self.lan, key, value)
                self.advance(300, 450, 600)
                self.assertEqual(self.state.count, 0)
                self.assertFalse(self.lan.logins)
                self.assertFalse(any("get_challenge" in url for url in self.lan.requests))
                self.assertNotIn("dummy-private-data", " ".join(self.trace))

    def test_disabled_direct_mode_cannot_refresh_an_online_session(self):
        self.lan.config.direct_mode = False
        self.advance(0, 150, 300)
        self.assertFalse(self.lan.logins)

    def test_immediately_before_login_network_or_auth_can_change(self):
        self.advance(0, 150)
        self.lan.status_script = ["ok", "not_online_error"]
        self.at(300)
        self.assertEqual(self.state.count, 0)
        self.assertFalse(self.lan.logins)
        self.advance(400, 550)
        self.lan.web_script = [False] * 5 + [True, True]
        self.assertTrue(self.at(700).connected)
        self.assertFalse(self.lan.logins)

    def test_changed_challenge_ip_or_interface_cancels_before_submit(self):
        for change in ("ip", "interface"):
            with self.subTest(change=change):
                self.setUp()
                if change == "ip":
                    self.lan.challenge_ip = "198.18.0.9"
                else:
                    self.lan.on_challenge = lambda: setattr(self.lan, "interface", 20)
                self.advance(0, 150, 300)
                self.assertFalse(self.lan.logins)
                self.assertEqual(self.state.count, 0)
                self.assertEqual(sum("get_challenge" in url for url in self.lan.requests), 1)

    def test_true_expiry_is_immediate_even_if_probes_work(self):
        self.lan.auth = "not_online_error"
        self.lan.web = [True] * 3
        self.assertTrue(self.at(0).reconnected)
        self.assertEqual(self.lan.logins, [0])
        self.advance(1, 2, 3)
        self.assertEqual(self.lan.logins, [0])

    def test_expired_and_online_alternation_cannot_bypass_cooldown(self):
        self.advance(0, 150, 300)
        self.lan.auth = "not_online_error"
        self.advance(300, 400, 500, 600, 700, 899)
        self.assertEqual(self.lan.logins, [300])
        self.at(900)
        self.assertEqual(self.lan.logins, [300, 900])

    def test_locked_credentials_wait_for_actual_change_across_client_rebuilds(self):
        self.lan.reply = {"error": "login_error", "error_msg": "密码错误 dummy-private-data"}
        result = self.advance(0, 150, 300)
        self.assertIn("暂停自动登录", result.message)
        self.assertFalse(result.check_uu)
        self.lan.auth = "not_online_error"
        self.lan.config.interval_minutes = 4
        self.advance(900, 4500, 20_000, 100_000)
        self.assertEqual(self.lan.logins, [300])
        self.assertNotIn("dummy-private-data", " ".join(self.trace))
        self.at(100_001, config=replace(self.lan.config, password="updated-dummy-value"))
        self.assertEqual(self.lan.logins, [300, 100_001])

    def test_auto_does_not_submit_to_second_endpoint_on_duplicate_or_rejection(self):
        self.lan.config.zone = "auto"
        self.advance(0, 150, 300)
        self.assertEqual(self.lan.logins, [300])
        self.assertFalse(any("eportal" in url for url in self.lan.requests))

    def test_raw_request_and_private_data_are_not_logged(self):
        self.lan.reply = requests.Timeout("https://example.invalid/?password=dummy-private-data")
        self.advance(0, 150, 300)
        log = "\n".join(self.trace)
        for secret in ("dummy-user", "dummy-password", "dummy-private-data", "https://", self.lan.source):
            self.assertNotIn(secret, log)
        self.assertIn("Timeout", log)

    def test_simultaneous_requests_share_one_login(self):
        self.advance(0, 150)
        self.lan.clock.now = 300
        started = threading.Event()
        finish = threading.Event()
        results = []
        def stall():
            started.set()
            finish.wait(5)
        self.lan.on_login = stall
        def run():
            results.append(self.lan.factory(recovery=self.state).ensure_connected(self.lan.config))
        first = threading.Thread(target=run)
        first.start()
        try:
            self.assertTrue(started.wait(5))
            others = [threading.Thread(target=run) for _ in range(12)]
            for thread in others:
                thread.start()
            for thread in others:
                thread.join(2)
        finally:
            finish.set()
            first.join(5)
        self.assertEqual(len(results), 13)
        self.assertEqual(self.lan.logins, [300])
        self.assertEqual(sum(item.login_attempted for item in results), 1)

    def test_explicit_refusal_wins_over_success_or_duplicate(self):
        for message in ("E2901", "密码错误", "用户已锁定", "Invalid password", "认证失败"):
            with self.subTest(message=message):
                result = login_reply({"error": "ok", "error_msg": message + " 已在线"})
                self.assertFalse(result.success)
                self.assertTrue(result.rejected)
        self.assertFalse(login_reply({"error_msg": "The server is not responding."}).rejected)
        self.assertTrue(login_reply({"error": "ok", "suc_msg": "已在线"}).already_online)


class FullMonitorTests(unittest.TestCase):
    def setUp(self):
        self.lan = SimulatedLAN()
        self.events = []
        self.controller = MonitorController(
            self.events.append, self.lan.factory, self.lan.uu, clock=self.lan.clock
        )

    def run_loop(self, steps, action=None):
        waits = []
        def wait(delay):
            waits.append(delay)
            if len(waits) == steps:
                return "stop"
            self.lan.clock.sleep(delay)
            return (action(len(waits)) if action else None) or "interval"
        self.controller._wait_until_next_check = wait
        self.controller._run_loop(self.lan.config)
        return waits

    def test_real_monitor_cadence_including_delayed_uu_check(self):
        def action(step):
            if step == 5:
                self.lan.web = [True] * 3
        self.assertEqual(self.run_loop(7, action), [30, 60, 120, 90, 120, 180, 180])
        self.assertEqual(self.lan.logins, [300])
        self.assertEqual(self.lan.uu_checks, [420])
        self.assertEqual(self.controller.recovery.count, 0)
        self.assertGreaterEqual(len(self.lan.clients), 6)

    def test_one_minute_interval_and_very_long_normal_interval(self):
        for interval in (1, 1440):
            with self.subTest(interval=interval):
                self.setUp()
                self.lan.config.interval_minutes = interval
                waits = self.run_loop(8)
                self.assertEqual(self.lan.logins, [300])
                self.assertLessEqual(max(waits), min(120, 60 * interval))
                self.assertEqual(self.lan.uu_checks, [])

    def test_manual_and_virtual_address_changes_keep_timing(self):
        def action(step):
            if step in (2, 4):
                self.controller.network_changed()
            return "manual"
        self.run_loop(7, action)
        self.assertEqual(self.lan.logins, [300])
        self.assertEqual(self.lan.uu_checks, [])

    def test_resume_invalidates_pre_sleep_evidence(self):
        self.run_loop(6, lambda step: "resume" if step == 4 else None)
        self.assertFalse(self.lan.logins)

    def test_context_change_does_not_run_deferred_uu_action_on_a_new_network(self):
        def action(step):
            if step == 5:
                self.lan.interface = 14
                self.lan.web = [True] * 3
        self.run_loop(7, action)
        self.assertEqual(self.lan.logins, [300])
        self.assertFalse(self.lan.uu_checks)

    def test_stop_during_challenge_never_submits(self):
        self.lan.on_challenge = self.controller.stop
        self.run_loop(8)
        self.assertFalse(self.lan.logins)
        self.assertFalse(self.lan.uu_checks)

    def test_credential_update_during_challenge_cancels_stale_login(self):
        self.lan.on_challenge = lambda: self.controller.update_config(
            replace(self.lan.config, password="updated")
        )
        self.run_loop(6)
        self.assertFalse(self.lan.logins)

    def test_rejection_does_not_trigger_uu_on_later_manual_recovery(self):
        self.lan.reply = {"error": "password_error"}
        def action(step):
            if step == 5:
                self.lan.web = [True] * 3
        self.run_loop(7, action)
        self.assertEqual(self.lan.logins, [300])
        self.assertEqual(self.lan.uu_checks, [])

    def test_handover_is_read_only_even_if_auth_is_expired(self):
        self.lan.auth = "not_online_error"
        self.controller = MonitorController(
            self.events.append, self.lan.factory, self.lan.uu,
            clock=self.lan.clock, observe_only_seconds=120,
        )
        self.run_loop(3)
        self.assertFalse(self.lan.logins)
        self.assertFalse(self.lan.uu_checks)
        self.assertEqual(set(self.lan.requests), {SRUN_BASE_URL + "/cgi-bin/rad_user_info"})


class UURecoveryTests(unittest.TestCase):
    def test_no_automatic_restart_with_existing_unknown_or_recovering_connections(self):
        for counts in ([7], [None], [0, 1], [0, 0, 1], [0, None]):
            with self.subTest(counts=counts):
                restarter = Mock()
                uu_remote.recover_if_offline(
                    lambda _: None, sleeper=lambda _: None,
                    probe=Mock(side_effect=counts), restarter=restarter,
                )
                restarter.assert_not_called()

    def test_one_restart_after_three_idle_samples_no_repeat_on_failure(self):
        restarter = Mock(return_value=uu_remote.RestartResult(True, "restarted"))
        delays = []
        with patch.object(uu_remote, "find_launch_command", return_value=["dummy.exe"]):
            result = uu_remote.recover_if_offline(
                lambda _: None, sleeper=delays.append, probe=lambda: 0,
                restarter=restarter, waiter=lambda _: 0,
            )
        self.assertEqual(delays, [10, 10])
        self.assertFalse(result.success)
        self.assertEqual(restarter.call_count, 1)

    def test_lan_udp_and_unknown_data_are_protected(self):
        for line, expected in [
            ("TCP 127.0.0.1:9 192.168.1.2:1024 ESTABLISHED 222", 1),
            ("TCP [::]:9 [2001:db8::7]:55 ESTABLISHED 222", 1),
            ("UDP 0.0.0.0:1234 *:* 222", None),
            ("UDP 127.0.0.1:1234 *:* 222", None),  # a local forwarder cannot be excluded
            ("TCP 0.0.0.0:8080 0.0.0.0:0 LISTENING 222", 0),
            ("TCP invalid-format 222", None),
            ("", None),
        ]:
            with (self.subTest(line=line),
                  patch.object(uu_remote, "_image_pids", side_effect=lambda name: {222} if name == uu_remote.ONLINE_IMAGE else set()),
                  patch.object(uu_remote, "_run", return_value=(0, line))):
                self.assertEqual(uu_remote.automatic_restart_probe(), expected)
