"""Exercise the production adapter, resolver and portal path without a socket."""
import json
import socket
import struct
import unittest
from contextlib import ExitStack
import uuid
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import requests

from scenarios import SimulatedLAN, jsonp
from szu_guardian import direct_network as net, windows_state as win
from szu_guardian.monitor import MonitorController
from szu_guardian.network import NetworkClient, PROBES, PROBE_HOSTS
from szu_guardian.recovery import Recovery
from szu_guardian.single_instance import SingleInstance
from szu_guardian.srun import SRUN_BASE_URL


class GuardedRouteTests(unittest.TestCase):
    def setUp(self):
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.lan = SimulatedLAN()
        self.lan.trust_env = False
        self.state = Recovery(self.lan.clock)
        self.adapter = net.AdapterDnsConfig(
            self.lan.source, ("10.42.0.53",), self.lan.interface, self.lan.gateway, True
        )
        self.adapters = [self.adapter]
        self.answers = dict(zip(PROBE_HOSTS, ("8.8.8.8", "1.1.1.1", "9.9.9.9")))
        self.answers["net.szu.edu.cn"] = "10.42.1.7"
        self.calls = []
        self.dns = self.patches.enter_context(patch.object(net, "query_a_record", side_effect=self.query))
        self.gateway = self.patches.enter_context(patch.object(net, "gateway_reachable", return_value=True))
        self.patches.enter_context(patch.object(net, "windows_adapter_dns_configs", side_effect=lambda: self.adapters))
        self.patches.enter_context(patch.object(win, "best_route",
                                    return_value=(self.lan.interface, self.lan.gateway)))
        self.patches.enter_context(patch.object(requests.Session, "get", autospec=True, side_effect=self.get))
        self.patches.enter_context(patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected socket")))
        self.patches.enter_context(patch.dict("os.environ", {"HTTPS_PROXY": "http://127.0.0.1:1"}))

    def query(self, hostname, server, source, *, if_index):
        self.assertEqual(if_index, self.lan.interface)
        self.assertEqual(source, self.lan.source)
        self.assertEqual(server, self.adapter.dns_servers[0])
        return [self.answers[hostname]]

    def get(self, session, url, **kwargs):
        self.assertFalse(session.trust_env)
        self.assertIs(session.verify, True)
        self.assertNotIn("verify", kwargs)
        self.assertFalse(kwargs.get("allow_redirects", True))
        adapter = session.get_adapter(url)
        self.assertIsInstance(adapter, net.SourceAddressAdapter)
        opts = adapter.poolmanager.connection_pool_kw
        self.assertEqual(opts["source_address"], (self.lan.source, 0))
        self.assertIn((socket.IPPROTO_IP, 31, struct.pack("!I", self.lan.interface)), opts["socket_options"])
        self.calls.append(url)
        return self.lan.get(url, **kwargs)

    def run_checks(self, times=(0, 150, 300), *, client=None):
        for t in times:
            self.lan.clock.now = t
            active = client or NetworkClient(
                recovery=self.state, verify_delays=(0,), sleeper=self.lan.clock.sleep
            )
            result = active.ensure_connected(self.lan.config)
        return result

    def test_real_discovery_and_real_login_envelope_reach_only_the_fixed_portal(self):
        self.lan.on_login = lambda: setattr(self.lan, "web", [True] * 3)
        result = self.run_checks()
        self.assertEqual(self.lan.logins, [300])
        self.assertTrue(result.reconnected)
        self.assertTrue(result.check_uu)
        self.assertEqual(self.calls.count(SRUN_BASE_URL + "/cgi-bin/srun_portal"), 1)
        self.assertGreaterEqual(self.calls.count(SRUN_BASE_URL + "/cgi-bin/rad_user_info"), 6)
        self.assertGreaterEqual(self.gateway.call_count, 3)
        for probe in PROBES:
            self.assertIn(probe.url, self.calls)
        for host in PROBE_HOSTS:
            self.assertGreaterEqual(sum(c.args[0] == host for c in self.dns.call_args_list), 3)

    def test_fake_ip_dns_gateway_or_interface_is_not_an_authentication_route(self):
        for adapter in (
            replace(self.adapter, hardware=False),
            replace(self.adapter, source_ip="198.18.0.1"),
            replace(self.adapter, source_ip="198.19.22.3"),
            replace(self.adapter, gateway=""),
            replace(self.adapter, gateway="198.18.0.2"),
            replace(self.adapter, if_index=0),
            replace(self.adapter, dns_servers=("198.18.0.5",)),
            replace(self.adapter, dns_servers=()),
        ):
            with self.subTest(adapter=adapter):
                self.adapters = [adapter]
                self.assertFalse(self.run_checks().connected)
                self.assertFalse(self.lan.logins)
                self.assertEqual(self.state.count, 0)
                self.assertEqual(self.calls, [])

    def test_active_vpn_is_ignored_even_if_its_private_ip_looks_like_campus(self):
        campus_example = str(net.PREFERRED_CAMPUS_NETWORK[42])
        self.adapters.insert(0, replace(self.adapter, hardware=False, source_ip=campus_example))
        self.run_checks()
        self.assertEqual(self.lan.logins, [300])

    def test_no_trust_for_wrong_or_public_portal_or_hijacked_external_dns(self):
        for host, ip in (
            ("net.szu.edu.cn", "8.8.4.4"), ("net.szu.edu.cn", "198.18.0.2"),
            (PROBE_HOSTS[1], "198.18.0.2"), (PROBE_HOSTS[2], "127.0.0.1"),
            (PROBE_HOSTS[1], "8.8.8.8"), (PROBE_HOSTS[2], "192.168.10.11"),
        ):
            with self.subTest(host=host, ip=ip), patch.dict(self.answers, {host: ip}):
                self.run_checks()
                self.assertEqual(self.state.count, 0)
                self.assertEqual(self.lan.logins, [])
        self.gateway.return_value = False
        self.run_checks()
        self.assertEqual(self.lan.logins, [])
        self.assertFalse(any(url.endswith("get_challenge") for url in self.calls))

    def test_stale_dns_cache_never_authorises_a_login(self):
        client = NetworkClient(recovery=self.state, verify_delays=(0,), sleeper=self.lan.clock.sleep)
        self.run_checks((0, 150), client=client)
        self.dns.side_effect = TimeoutError("unreachable")
        result = self.run_checks((300,), client=client)
        self.assertIn("解析", result.message)
        self.assertFalse(self.lan.logins)
        self.assertEqual(self.state.count, 0)

    def test_expired_session_cannot_send_if_campus_identity_fails(self):
        self.lan.auth = "not_online_error"
        self.gateway.return_value = False
        self.run_checks()
        self.assertFalse(self.lan.logins)
        self.gateway.return_value = True
        self.answers["net.szu.edu.cn"] = "8.8.4.4"
        self.run_checks()
        self.assertFalse(self.lan.logins)

    def test_challenge_says_already_online_does_not_manufacture_a_submission(self):
        original = self.lan.get
        def challenge(url, **kwargs):
            if url.endswith("get_challenge"):
                return jsonp({"error": "already_online_error"})
            return original(url, **kwargs)
        self.lan.get = challenge
        result = self.run_checks()
        self.assertIn("已在线", result.message)
        self.assertFalse(result.login_attempted)
        self.assertEqual(self.lan.logins, [])
        self.run_checks((450, 600, 750, 900))
        self.assertEqual(sum(url.endswith("get_challenge") for url in self.calls), 2)

    def test_failed_challenge_never_queues_uu_or_leaks_error(self):
        self.lan.on_challenge = Mock(side_effect=requests.Timeout("dummy-private-data"))
        result = self.run_checks()
        self.assertFalse(result.login_attempted)
        self.assertNotIn("dummy-private-data", result.message)
        self.assertEqual(self.lan.logins, [])


class DNSWireTests(unittest.TestCase):
    def answer(self, answers, extra=(), question="net.szu.edu.cn"):
        wire = Mock()
        def recv(_):
            packet = wire.send.call_args.args[0]
            q = packet[12:].replace(b"net", question.split(".")[0].encode())
            def record(address):
                return b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 30, 4) + socket.inet_aton(address)
            return (packet[:2] + struct.pack("!HHHHH", 0x8180, 1, len(answers), 0, len(extra))
                    + q + b"".join(record(a) for a in (*answers, *extra)))
        wire.recv.side_effect = recv
        with patch.object(net.socket, "socket", return_value=wire):
            result = net.query_a_record("net.szu.edu.cn", "10.42.0.53", "10.42.0.11", if_index=37)
        wire.setsockopt.assert_called_once_with(socket.IPPROTO_IP, 31, struct.pack("!I", 37))
        wire.connect.assert_called_once_with(("10.42.0.53", 53))
        wire.bind.assert_called_once_with(("10.42.0.11", 0))
        return result

    def test_ignore_unrelated_glue_records(self):
        self.assertEqual(self.answer(["10.42.1.7"], ["1.1.1.1"]), ["10.42.1.7"])

    def test_fail_closed_on_wrong_question_or_tun_address(self):
        with self.assertRaises(net.DirectNetworkError):
            self.answer(["10.42.1.7"], question="bad.szu.edu.cn")
        with self.assertRaises(net.DirectNetworkError):
            self.answer(["198.18.0.5"])


class SessionLifetimeTests(unittest.TestCase):
    def test_parallel_startup_claim_only_succeeds_once(self):
        if net.sys.platform != "win32":
            self.skipTest("Windows process-lifetime mutex")
        key = "GuardianTest-" + uuid.uuid4().hex
        self.assertTrue(SingleInstance(key).claim_startup())
        self.assertFalse(SingleInstance(key).claim_startup())

    def test_auto_start_does_not_rewrite_credentials_or_registry(self):
        from szu_guardian.ui import GuardianApp
        from szu_guardian.storage import ConfigStore
        lan = SimulatedLAN()
        with TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp) / "config.json")
            store.path.write_text(json.dumps({"account_placeholder": True}), "utf-8")
            before = store.path.read_bytes()
            app = Mock(config=lan.config, preview=False, is_exiting=False, store=store)
            app.monitor.running = False
            app.launched_by_autostart = True
            app._start_saved = lambda: GuardianApp._start_saved(app)
            with patch("szu_guardian.ui.set_autostart") as autorun:
                GuardianApp._initial_start(app)
            app.monitor.start.assert_called_once_with(lan.config)
            app._save_settings.assert_not_called()
            autorun.assert_not_called()
            self.assertEqual(store.path.read_bytes(), before)
