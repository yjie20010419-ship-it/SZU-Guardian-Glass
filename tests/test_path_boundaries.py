"""Late results, per-provider errors and alternate A answers in the real scheduler."""
import socket
import unittest
from unittest.mock import patch

from guard_lab import Lab
from szu_guardian import direct_network as net, paths, windows_state as win
from szu_guardian.network import PROBE_HOSTS


def states(lab):
    return [e.app_state for e in lab.events if getattr(e, "state", "") == "protection"]


def add_alternates(lab, *, passed=True, reverse=False):
    for i, name in enumerate(PROBE_HOSTS):
        alternate = f"1.1.10.{25+i}"
        lab.alternates[name] = [alternate]
        if passed:
            lab.ip_outcomes[name, alternate] = "ok"
        if reverse:
            lab.addresses[name], lab.alternates[name][0] = alternate, lab.addresses[name]


class PathBoundaryTests(unittest.TestCase):
    def test_alternate_reachable_in_either_order_or_native_vetoes_all_writes(self):
        for intercepted, reverse in ((True, False), (True, True), (False, False)):
            with self.subTest(proxy=intercepted, reverse=reverse):
                lab = Lab(self, intercepted=intercepted)
                try:
                    lab.app = "gateway" if intercepted else "ok"
                    add_alternates(lab, reverse=reverse)
                    lab.run(8)
                    lab.clock.sleep(7 * 3600)
                    lab.run(3)
                    self.assertEqual(lab.actions, [])
                    self.assertEqual(lab.state.journal.load().refreshes, [])
                    self.assertEqual("alert" in states(lab), intercepted)
                    for host in paths.DOMESTIC:
                        self.assertIn((host, lab.addresses[host]), lab.physical_attempts)
                        self.assertIn((host, lab.alternates[host][0]), lab.physical_attempts)
                finally:
                    self.doCleanups()

    def test_two_timeouts_per_name_are_still_a_definite_outage(self):
        lab = Lab(self, intercepted=True)
        lab.app = "gateway"
        add_alternates(lab, passed=False)
        lab.run(27)
        self.assertEqual(lab.actions, ["refresh"] + ["logout", "login"])

    def test_backup_restored_at_manual_or_automatic_wire_check_vetoes_logout(self):
        for mode in ("manual", "timer"):
            with self.subTest(mode=mode):
                lab = Lab(self, intercepted=True)
                try:
                    lab.app = "gateway"
                    lab.arm()
                    lab.before_wire = lambda _: add_alternates(lab)
                    if mode == "manual":
                        lab.controller._manual = lab.clock() + 90
                    lab.run(3)
                    self.assertEqual(lab.gate, 1)
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertFalse(lab.state.armed)
                    self.assertTrue(any(pair in lab.ip_outcomes for pair in lab.physical_attempts))
                finally:
                    self.doCleanups()

    def test_unverified_or_unchecked_backup_is_never_total_failure(self):
        for kind in ("more-than-eight", "second-egress", "unknown-tls", "shared-backup", "fake", "late"):
            with self.subTest(kind=kind):
                lab = Lab(self, intercepted=True)
                try:
                    name = paths.DOMESTIC[0]
                    address = "1.2.3.9"
                    lab.alternates[name] = [address]
                    if kind == "more-than-eight":
                        lab.alternates[name] = [f"1.2.3.{i}" for i in range(10, 18)]
                    elif kind == "second-egress":
                        win.best_route.side_effect = lambda ip, *a: (812, "") if ip == address else lab.best(ip, *a)
                    elif kind == "unknown-tls":
                        lab.ip_outcomes[name, address] = "tls"
                    elif kind == "shared-backup":
                        lab.alternates[paths.DOMESTIC[1]] = [address]
                    elif kind == "fake":
                        lab.alternates[name] = ["198.18.5.11"]
                    elif kind == "late":
                        lab.before_vote = lambda _: lab.clock.sleep(11)
                        lab.cleanup.enter_context(patch.object(net, "time", type("Clock", (), {"monotonic": lab.clock})))
                    lab.run(7)
                    self.assertEqual(lab.actions, [])
                    self.assertEqual(lab.state.journal.load().all_refreshes, [])
                finally:
                    self.doCleanups()

    def test_one_dns_failure_does_not_hide_other_providers_or_app_diagnosis(self):
        for bad_host, bad_response, app in ((PROBE_HOSTS[0], "timeout", "ok"), (PROBE_HOSTS[0], "timeout", "gateway"),
                                            (PROBE_HOSTS[0], "large", "ok"), (paths.DOMESTIC[0], "timeout", "ok")):
            with self.subTest(bad=bad_host, app=app, kind=bad_response):
                lab = Lab(self, intercepted=True)
                try:
                    lab.direct, lab.app = "ok", app
                    def resolve(host, *a, **kw):
                        if host == bad_host:
                            if bad_response == "large":
                                return [f"1.2.3.{i}" for i in range(10, 19)]
                            raise TimeoutError()
                        return lab.dns_query(host, *a, **kw)
                    net.query_a_record.side_effect = resolve
                    lab.run(7)
                    self.assertFalse(lab.actions)
                    self.assertNotIn("offline", [e.state for e in lab.events])
                    self.assertTrue(any(role == "direct" and h != bad_host for role, _, h, _ in lab.probes))
                    if bad_host == PROBE_HOSTS[0]:
                        self.assertGreater(len(lab.probe_sessions), 0)
                        self.assertEqual("alert" in states(lab), app == "gateway")
                finally:
                    self.doCleanups()

    def test_real_proxy_by_hostname_even_when_local_dns_unavailable_never_grants_auth(self):
        for direct, app in (("ok", "ok"), ("ok", "gateway"), ("timeout", "gateway"), ("timeout", "ok")):
            with self.subTest(direct=direct, app=app):
                lab = Lab(self, intercepted=True)
                try:
                    lab.direct, lab.app = direct, app
                    paths._app_addresses.side_effect = socket.gaierror()
                    lab.run(8)
                    self.assertGreaterEqual(len(lab.probe_sessions), 16)
                    self.assertFalse(lab.actions)
                    self.assertIn("应用 DNS 未确认", lab.summary())
                    self.assertEqual("alert" in states(lab), direct == "ok" and app == "gateway")
                    self.assertEqual(lab.state.journal.load().logins, [])
                finally:
                    self.doCleanups()

    def test_alert_clears_when_application_alone_has_recovered(self):
        lab = Lab(self, intercepted=True)
        lab.direct, lab.app = "ok", "gateway"
        def change(n):
            if n == 4:
                lab.direct, lab.app = "timeout", "ok"
        lab.run(13, change)
        self.assertEqual(states(lab)[2:6], ["checking", "alert", "recovering", "resolved"])
        self.assertNotIn("offline", [e.state for e in lab.events])
        self.assertEqual(lab.actions, [])
        self.assertEqual(lab.uu_calls, 0)
        self.assertIn("物理直连尚未恢复", lab.summary())

    def test_late_status_or_application_response_cannot_spend_refresh_budget(self):
        for when in ("late-status", "late-app", "late-direct", "fast-status", "fast-direct"):
            with self.subTest(when=when):
                lab = Lab(self, intercepted=True)
                try:
                    seen = []
                    def change(*args):
                        if (seen or lab.clock() < 60 or lab.state.count < 3
                                or (args and args[0] != "app")):
                            return
                        seen.append(lab.clock())
                        if when.endswith("-direct"):
                            lab.direct = "ok"
                        else:
                            lab.app = "ok"
                        if when.startswith("late-"):
                            lab.clock.sleep(90)
                    if when == "late-app":
                        lab.before_vote = change
                    else:
                        lab.after_status = change
                    lab.run(12)
                    self.assertTrue(seen)
                    self.assertEqual(lab.actions, [])
                    self.assertEqual(lab.state.journal.load().all_refreshes, [])
                    self.assertEqual(lab.state.duplicates, 0)
                    self.assertEqual(lab.challenge_calls, 0)
                finally:
                    self.doCleanups()

    def test_no_logout_after_page_or_status_latency_hides_recovery(self):
        for when in ("two-pages", "quick-page", "slow-status", "late-app"):
            with self.subTest(when=when):
                lab = Lab(self, intercepted=True)
                try:
                    lab.app = "gateway"
                    lab.arm()
                    def page(path):
                        lab.direct = "ok"
                        if when == "two-pages":
                            lab.clock.sleep(4)
                            if path == "/":
                                return ""
                        return "ac_id=" + lab.access
                    def status():
                        lab.clock.sleep(1.5)
                        if when == "late-app":
                            lab.app = "ok"
                        else:
                            lab.direct = "ok"
                    def at_wire(_):
                        if when in ("two-pages", "quick-page"):
                            lab.portal_page = page
                        else:
                            lab.after_status = status
                    lab.before_wire = at_wire
                    lab.run(4)
                    self.assertEqual(lab.gate, 1)
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertFalse(lab.state.armed)
                finally:
                    self.doCleanups()


if __name__ == "__main__":
    unittest.main()
