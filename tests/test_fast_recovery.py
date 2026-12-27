"""End-to-end virtual time. No IDLE fixture and no pre-approved write callbacks."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from guard_lab import Lab
from szu_guardian import paths, remote_guard, uu_remote
from szu_guardian.models import AppConfig, ZONE_AUTO
from szu_guardian.network import PROBE_HOSTS
from szu_guardian.storage import ConfigStore, protect_secret


def simulate(case, mode="response", *, interval=5, upgrade=False, phase=0,
             risk="none", portal_delay=0.25, at_probe=0, offline_delay=None, split_setup=1,
             fast_rounds=(), slow_votes=0, native=False, status_delay=None, slow_pre=0):
    lab = Lab(case, intercepted=True)
    if upgrade:
        legacy = dict(schema_version=3, username=lab.user, password_dpapi=protect_secret(lab.config.password),
                      interval_minutes=interval, zone=ZONE_AUTO, autostart=True, direct_mode=True,
                      restart_uu_remote=True, start_on_launch=True)
        lab.store.path.write_text(json.dumps(legacy), "utf-8")
        lab.store = ConfigStore(lab.store.path)
        lab.config = lab.store.load()
        case.assertTrue(lab.config.autostart)
        case.assertEqual(lab.config.zone, ZONE_AUTO)
        lab.restart()
    else:
        lab.config = AppConfig(username=lab.user, password=lab.config.password, interval_minutes=interval)
        lab.store.save(lab.config)
    case.assertTrue(lab.config.relogin)
    lab.direct = lab.app = "ok"
    lab.snapshot_delay, lab.cli_delay, lab.gpu_delay = 0.09, 0.13, 0.15
    lab.portal_delay, lab.ok_delay = portal_delay, 0.20
    lab.split_headers = mode == "split"
    lab.split_setup, lab.offline_delay = split_setup, offline_delay
    lab.status_delay = status_delay
    lab.read_timeout = mode in ("read", "queued", "mixed", "limits", "steady")
    lab.dns_delay = 0.02
    if mode == "steady":
        import szu_guardian.safety as safety
        persisted = safety.atomic_save
        def costly_save(*args, **kwargs):
            lab.clock.sleep(0.02)
            return persisted(*args, **kwargs)
        lab.cleanup.enter_context(patch.object(safety, "atomic_save", new=costly_save))
    if mode in ("mixed", "limits", "queued", "steady"):
        lab.header_connect = {"mixed": (2, 1.5), "limits": (2.98, 2.49), "steady": (2.8, 2.3),
                              "queued": (0.01, 0.01)}[mode]
    if mode in ("connect", "two", "two-proxy") or fast_rounds:
        lab.delay = None
    if mode in ("two", "two-proxy", "mixed", "limits", "queued", "split", "steady"):
        for idx, host in enumerate(PROBE_HOSTS):
            lab.alternates[host] = [f"1.2.3.{16+idx}"]
        if mode in ("two", "split"):
            lab.proxy_port = 0  # app path follows Windows/TUN, both addresses are tried
            lab.app_address_count = 2
            paths._app_addresses.side_effect = lambda _: ("198.18.1.7", "198.18.1.8")
    if native:
        lab.intercepted = False
        lab.proxy_port = 0
        paths._app_addresses.side_effect = lambda name: (lab.addresses[name], *lab.alternates.get(name, ()))
    delayed, pre_delays = [], []
    if slow_votes or slow_pre:
        def inject(name):
            lab.pre_status = None
            if name == "login" and len(delayed) < slow_votes:
                def delay_first_read():
                    lab.pre_status = None
                    delayed.append(lab.clock())
                    lab.clock.sleep(1.2 - portal_delay)
                lab.pre_status = delay_first_read
            if name == "logout" and len(pre_delays) < slow_pre:
                def delay_preflight():
                    pre_delays.append(lab.clock())
                    lab.clock.sleep(1.2 - portal_delay)
                    if len(pre_delays) >= slow_pre:
                        lab.pre_status = None
                lab.pre_status = delay_preflight
        lab.before_wire = inject
    extra = "TCP 10.42.0.11:59077 1.1.1.1:443 ESTABLISHED 911".split()
    if risk != "none":
        lab.rows.append(extra)
    rounds, samples = [], []
    original = lab.flow.remote.reader
    def observe():
        result = original()
        samples.append((lab.clock(), result.state.name))
        return result
    lab.flow.remote.reader = observe
    fault = None
    if at_probe:
        from urllib.parse import urlsplit
        lab.direct = lab.app = "timeout"
        web = lab.web
        def partial(request, direct, address=None, timeout=(3, 5)):
            nonlocal fault
            host = urlsplit(request.url).hostname
            if (not rounds and direct and timeout == (3, 5) and host in PROBE_HOSTS[:at_probe]
                    and address == lab.addresses[host] and urlsplit(request.url).scheme == "http"):
                # Parallel providers can finish together before the
                # remaining sockets notice the outage.
                key = (host, address)
                lab.ip_outcomes[key] = "ok"
                try:
                    reply = web(request, direct, address, timeout)
                    fault = lab.clock() if fault is None else min(lab.clock(), fault)
                    return reply
                finally:
                    lab.ip_outcomes.pop(key)
            return web(request, direct, address, timeout)
        lab.web = partial
    def record(n):
        nonlocal fault
        if n == 1 and not at_probe:
            case.assertEqual(lab.waits[0], 45 - int(lab.clock()))
            case.assertTrue(0 <= phase < lab.waits[0])
            # There are no observations during this normal scheduled wait.
            fault = lab.clock() + phase
            lab.direct = lab.app = "timeout"
        if fast_rounds:
            # Change transport only between full monitor cycles. The first
            # successful check is cycle 1, and outage checks begin at 2.
            lab.read_timeout = mode != "split" and n + 1 not in fast_rounds
            lab.split_headers = mode == "split" and n + 1 not in fast_rounds
        if (risk == "previous" and n == 1) or (risk == "late" and n == 3):
            lab.rows.remove(extra)
        rounds.append((lab.clock(), lab.state.count, lab.state.duplicates, lab.waits[-1]))
    lab.run(8, record)
    case.assertIs(type(lab.flow.remote), remote_guard.RemoteGuard)
    case.assertTrue(samples)
    case.assertEqual(lab.config.interval_minutes, interval)
    def elapsed(t):
        return round(t - fault, 3)
    stamps = {act: elapsed(t) for t, act in lab.log if act in lab.actions}
    steps = {"next_check": elapsed(rounds[0][0] + rounds[0][3]),
             "first_failure_complete": elapsed(rounds[1][0]), **stamps}
    if "login" in stamps:
        first_offline = next(t for t, act in lab.log if act == "read-offline")
        verified = next(t for t, count, _, _ in rounds if t > first_offline and not count)
        # Lab records this event after receiving the response. Do not
        # charge the portal delay again when reporting this milestone.
        steps.update(confirmed_offline=elapsed(first_offline), verified=elapsed(verified))
    return lab, dict(mode=mode, phase=phase, at_probe=at_probe, interval=interval, upgrade=upgrade, risk=risk,
                     offline_delay=offline_delay, split_setup=split_setup, fast_rounds=fast_rounds, steps=steps,
                     native=native, slow_votes=slow_votes, delayed_reads=len(delayed),
                     status_delay=status_delay, slow_pre=slow_pre, pre_delays=len(pre_delays),
                     additional_veto_connections=len(lab.veto_probes),
                     states=[(elapsed(t), count, confirmations, round(delay, 3))
                             for t, count, confirmations, delay in rounds],
                     remote=[(elapsed(t), sample) for t, sample in samples])


class FastRecoveryTests(unittest.TestCase):
    def test_five_sequential_application_timeouts_exceed_the_pair_estimate_before_logout(self):
        lab = Lab(self, intercepted=True)
        lab.proxy_port = 0
        lab.app_address_count = 5
        paths._app_addresses.side_effect = lambda _: tuple(f"198.18.1.{i+1}" for i in range(5))
        lab.portal_delay, lab.delay = .1, None
        lab.direct = lab.app = "ok"
        samples = []
        def observe(step):
            if step == 1:
                lab.direct = lab.app = "timeout"
            samples.append(lab.clock())
        lab.run(38, observe)
        self.assertGreater(samples[-1] - samples[0], 3600)
        self.assertIn("复核耗时过长，暂时无法保证完成补登", lab.summary())
        self.assertIn("30 秒后重新核对一次", lab.summary())
        self.assertEqual({n for _, n, _ in lab.app_attempts}, set(range(5)))
        self.assertEqual(set(lab.actions), {"refresh"})
        self.assertEqual(lab.state.journal.load().campus_until, 0)
        self.assertFalse(lab.violations or lab.uu_calls)

    def test_true_outage_after_healthy_round_across_phases_settings_and_socket_costs(self):
        for mode, minutes, old, phase, risk in (
            ("response", 5, False, 0, "none"),
            ("connect", 3, True, 0, "none"),
            ("read", 5, True, 0, "previous"),
            ("two", 5, False, 0, "none"),
            ("mixed", 3, True, 0, "none"),
            ("limits", 5, True, 0, "previous"),
            ("queued", 5, False, 0, "none"),
            ("two-proxy", 1440, True, 0, "previous"),
            ("read", 1, False, 30, "none"),
            ("connect", 5, False, 44.99, "none"),
            ("connect", 5, False, 0, "late"),
        ):
            with self.subTest(mode=mode, minutes=minutes, old=old, phase=phase, risk=risk):
                try:
                    lab, record = simulate(self, mode, interval=minutes, upgrade=old, phase=phase, risk=risk)
                    steps = record["steps"]
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"], record)
                    self.assertEqual(steps["next_check"], round(45 - phase, 3))
                    self.assertGreaterEqual(steps["refresh"] - steps["next_check"], 60)
                    self.assertGreaterEqual(steps["logout"] - steps["refresh"], 2 + 4 + 8 + 20)
                    self.assertTrue(steps["logout"] < steps["confirmed_offline"] < steps["login"])
                    self.assertTrue(steps["login"] < steps["verified"] < 300, record)
                    self.assertEqual(record["states"][1][1], 1)
                    self.assertEqual(record["states"][2][1], 2)
                    self.assertEqual(record["states"][3][1:3], (3, 1))
                    self.assertGreaterEqual(lab.called_cli, 4)
                    self.assertEqual(lab.uu_calls, 0)
                    self.assertIn("已确认本机新会话", lab.summary())
                    if risk != "none":
                        active = [t for t, value in record["remote"] if value == "ACTIVE"]
                        self.assertTrue(active)
                        self.assertGreaterEqual(steps["logout"] - active[-1], 120)
                    if mode in ("two", "two-proxy", "mixed", "limits", "queued"):
                        for host in PROBE_HOSTS:
                            self.assertIn((host, lab.alternates[host][0]), lab.physical_attempts)
                    if mode == "two":
                        self.assertTrue(lab.app_attempts)
                        for first, second in zip(lab.app_attempts[::2], lab.app_attempts[1::2]):
                            self.assertEqual(first[0], second[0])
                            self.assertEqual((first[1], second[1]), (0, 1))
                            self.assertAlmostEqual(second[2] - first[2], 2.5)
                finally:
                    self.doCleanups()

    def test_mixed_addresses_and_outage_during_a_slow_healthy_check(self):
        for mode, phase, early in (("split", 0, 0), ("split", 22.5, 0), ("split", 44, 0),
                                   ("split", 0, 1), ("mixed", 0, 2), ("limits", 0, 2)):
            with self.subTest(mode=mode, phase=phase, early=early):
                try:
                    lab, record = simulate(self, mode, phase=phase, at_probe=early, portal_delay=0.1)
                    steps = record["steps"]
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"], record)
                    self.assertLess(steps["verified"], 300, record)
                    self.assertLess(steps["logout"], steps["confirmed_offline"])
                    self.assertLess(steps["confirmed_offline"], steps["login"])
                    self.assertLess(steps["login"], steps["verified"])
                    if early:
                        self.assertGreater(record["states"][0][0], 5)
                        self.assertLess(record["states"][0][3], 60)
                        self.assertLess(steps["next_check"], 46)
                    if mode == "split":
                        for host in PROBE_HOSTS:
                            self.assertIn((host, lab.alternates[host][0]), lab.physical_attempts)
                            self.assertIn((host, lab.addresses[host]), lab.physical_attempts)
                        self.assertTrue(lab.app_attempts)
                        for name in paths.DOMESTIC:
                            times = [(idx, when) for h, idx, when in lab.app_attempts if h == name]
                            self.assertEqual(sum(i == 0 for i, _ in times), sum(i == 1 for i, _ in times))
                            self.assertAlmostEqual(min(t for i, t in times if i) - min(t for i, t in times if not i), 2.5)
                finally:
                    self.doCleanups()

    def test_sustained_mixed_headers_and_portal_delays_with_disk_and_real_guard(self):
        for early in (0, 2):
            with self.subTest(at_probe=early):
                try:
                    lab, record = simulate(self, "steady", interval=3, upgrade=True,
                                           at_probe=early, portal_delay=1.01)
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"], record)
                    steps = record["steps"]
                    self.assertGreaterEqual(steps["refresh"] - steps["next_check"], 60)
                    self.assertGreaterEqual(steps["logout"] - steps["refresh"], 34)
                    self.assertLess(steps["logout"], steps["confirmed_offline"])
                    self.assertLess(steps["confirmed_offline"], steps["login"])
                    self.assertLess(steps["login"], steps["verified"])
                    self.assertLess(steps["verified"], 290, record)
                    self.assertGreaterEqual(lab.called_cli, 4)
                    self.assertEqual([row[1] for row in record["states"][1:4]], [1, 2, 3])
                finally:
                    self.doCleanups()

    def test_repeated_offline_status_delay_never_requires_reproving_the_original_outage(self):
        for setup, portal, offline in ((1, 0.1, 1.2), (1.5, 0.1, 1.2), (2.4, 0.95, 0.95),
                                        (1.5, 0.1, 2), (1, 0.1, 2.5)):
            with self.subTest(setup=setup, portal=portal, offline=offline):
                try:
                    lab, record = simulate(self, "split", split_setup=setup, portal_delay=portal,
                                           offline_delay=offline)
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"], record)
                    self.assertEqual(lab.after_logout_preparations, 1)
                    self.assertEqual(lab.gate, 2)
                    self.assertEqual(lab.state.journal.load().campus, "ready")
                    steps = record["steps"]
                    self.assertLess(steps["confirmed_offline"], steps["login"])
                    self.assertLess(steps["verified"], 300)
                finally:
                    self.doCleanups()

    def test_adjacent_variable_speed_rounds_never_inherit_timing_or_require_a_fifth_fault_round(self):
        for fast in ((3, 5), (2, 4), (2,), (3,), (4,), (5,), (2, 3, 4, 5)):
            with self.subTest(fast=fast):
                try:
                    lab, record = simulate(self, "steady", interval=3, upgrade=True, fast_rounds=fast,
                                           portal_delay=1.01, offline_delay=1.2)
                    steps = record["steps"]
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"], record)
                    self.assertEqual([(n, d) for _, n, d, _ in record["states"][1:5]],
                                     [(1, 0), (2, 0), (3, 1), (0, 0)])
                    self.assertGreaterEqual(steps["refresh"] - steps["next_check"], 60)
                    self.assertGreaterEqual(steps["logout"] - steps["refresh"], 34)
                    self.assertLess(steps["verified"], 300)
                finally:
                    self.doCleanups()

    def test_native_dual_address_slow_identity_before_logout_is_bracketed_even_if_every_read_is_slow(self):
        for pre, status, portal, setup, early in ((1, None, .1, 1.5, 0), (2, None, .1, 1.5, 0),
                                                  (0, 1.2, .1, 1, 0), (0, 1.2, .1, .6, 0),
                                                  (0, 1.2, 1.2, 1, 0), (0, 1.2, 1.2, 2.4, 1)):
            with self.subTest(pre=pre, status=status, portal=portal, setup=setup, early=early):
                try:
                    lab, record = simulate(self, "split", native=True, portal_delay=portal,
                                           status_delay=status, split_setup=setup, slow_pre=pre, at_probe=early)
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"], record)
                    self.assertEqual(record["pre_delays"], pre)
                    self.assertEqual(bool(lab.veto_probes), bool(status or pre == 2))
                    self.assertTrue(all(0 < timeouts[0] <= .40 for _, _, _, timeouts, _ in lab.veto_probes))
                    self.assertEqual(lab.gate, 2)
                    self.assertEqual(lab.after_logout_preparations, 1)
                    self.assertEqual(lab.state.journal.load().campus, "ready")
                    steps = record["steps"]
                    self.assertLess(steps["logout"], steps["confirmed_offline"])
                    self.assertLess(steps["confirmed_offline"], steps["login"])
                    self.assertLess(steps["login"], steps["verified"])
                    self.assertLess(steps["verified"], 300, record)
                    self.assertGreaterEqual(lab.called_cli, 4)
                    self.assertEqual(lab.uu_calls, 0)
                finally:
                    self.doCleanups()

    def test_native_two_address_pair_delayed_first_vote_on_every_preparation(self):
        for planned, setup, offline in ((1, 1.5, None), (2, 1.5, None), (0, 1, 1.2)):
            with self.subTest(planned=planned, offline=offline):
                try:
                    lab, record = simulate(self, "split", native=True, portal_delay=0.1, split_setup=setup,
                                           slow_votes=planned, offline_delay=offline)
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"], record)
                    self.assertEqual(lab.after_logout_preparations, 1)
                    # Armed for two preparations, but the first now suffices.
                    self.assertEqual(record["delayed_reads"], int(bool(planned)))
                    self.assertEqual(lab.state.journal.load().campus, "ready")
                    steps = record["steps"]
                    self.assertLess(steps["confirmed_offline"], steps["login"])
                    self.assertLess(steps["verified"], 300)
                    self.assertLess(steps["login"] - steps["confirmed_offline"], 16)
                finally:
                    self.doCleanups()

    def test_five_minutes_cannot_override_real_vetoes(self):
        lab, record = simulate(self, "read", risk="continuous")
        self.assertTrue(any(t > 300 for t, _ in record["remote"]))
        self.assertEqual(lab.actions, ["refresh"])
        self.assertEqual(lab.called_cli, 0)
        self.assertEqual(lab.gate, 0)
        self.assertTrue(all(state == "ACTIVE" for _, state in record["remote"]))

    def test_short_jitter_or_recovery_during_any_phase_never_escalates_later(self):
        for recovery in ("initial", "second", "after-refresh", "final-app"):
            with self.subTest(recovery=recovery):
                lab = Lab(self, intercepted=True)
                try:
                    def transition(n):
                        if recovery == "initial" and n == 1 or recovery == "second" and n == 2:
                            lab.direct = lab.app = "ok"
                        if n == 3 and recovery == "after-refresh":
                            lab.direct = "ok"
                        if n == 3 and recovery == "final-app":
                            lab.app = "ok"
                    lab.run(10, transition)
                    self.assertEqual(lab.actions, ["refresh"] if recovery in ("after-refresh", "final-app") else [])
                    self.assertEqual(lab.state.duplicates, 0)
                    self.assertEqual(lab.gate, 0)
                    self.assertEqual(lab.state.journal.load().refreshes, [])
                finally:
                    self.doCleanups()

    def test_duplicate_evidence_never_survives_restart_and_no_cooldown_bypass(self):
        lab = Lab(self)
        lab.run(3)
        self.assertEqual(lab.actions, ["refresh"])
        lab.restart()
        lab.run(5)
        self.assertFalse(lab.state.armed)
        self.assertEqual(lab.actions, ["refresh"])
        self.assertEqual(lab.gate, 0)
        self.assertIn("冷却", lab.summary())
        lab.run(10)
        self.assertEqual(lab.actions, ["refresh", "refresh", "logout", "login"])
        times = [t for t, act in lab.log if act == "refresh"]
        self.assertGreaterEqual(times[1] - times[0], 600)

    def test_oldest_video_sample_expires_before_the_last_two_tables_complete(self):
        for change in ("encoder", "controller"):
            with self.subTest(change=change):
                lab = Lab(self)
                try:
                    lab.arm()
                    slow = []
                    def raw(*a, **kw):
                        if lab.gate:
                            slow.append(lab.clock())
                            if len(slow) == 2:
                                if change == "encoder":
                                    lab.encoder = True
                                else:
                                    lab.cli = '{"isControlled":true}'
                                lab.uu[911] = replace(lab.uu[911], transferred=2024)
                                lab.clock.sleep(0.95)
                            elif len(slow) == 3:
                                lab.clock.sleep(0.49)
                        return lab.table(*a, **kw)
                    with patch.object(uu_remote, "_run", side_effect=raw):
                        lab.tick()
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertTrue(slow)
                finally:
                    self.doCleanups()


if __name__ == "__main__":
    unittest.main()
