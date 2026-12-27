"""A saved, disabled proxy or changed route still belongs to a different decision."""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from exit_lab import Desktop
from szu_guardian import paths, proxy_cleanup as pc, windows_state as win
from szu_guardian.network import PROBE_HOSTS


class OffSettingsTests(TestCase):
    def test_one_observed_change_vetoes_every_remaining_send_even_if_original_returns(self):
        for point in ("self", "post", "refresh", "logout", "login", "self normal", "normal"):
            for field in ("server", "bypass") if "normal" not in point else ("server",):
                with self.subTest(point=point, field=field):
                    try:
                        d = Desktop(self)
                        lab, q = d.lab, d.query_proxy
                        self_cleared = point.startswith("self")
                        first = ["refresh", "logout", "login", "close"]
                        if not self_cleared:
                            d.on_close = d.leave_proxy
                            d.after_write = lambda: setattr(lab, "app", "timeout")
                            first += ["manual-off"]
                        hit = []
                        reads = 0
                        def query():
                            nonlocal reads
                            value = q()
                            if not d.terminations or value.flags != 1:
                                return value
                            reads += 1
                            r = lab.state.journal.record
                            at = {"self": reads == 1, "post": reads == 3, "refresh": r.extra == "sent",
                                  "logout": r.campus == "logout", "login": r.campus == "login"}
                            if at.get(point, False) and not hit:
                                hit.append(len(lab.actions))
                                return replace(value, **{field: "changed"})
                            return value
                        with patch.object(pc, "_query", new=query):
                            lab.run(19)
                        expected = first + ["refresh", "logout", "login"][:{
                            "logout":1, "login":2, "normal":3, "self normal":3}.get(point, 0)]
                        self.assertEqual(hit, [] if "normal" in point else [len(expected)])
                        self.assertEqual(lab.actions, expected, lab.summary()[-330:])
                        self.assertEqual(d.writes, [] if self_cleared else [75, 39, 37])
                        if point == "login":
                            self.assertEqual(lab.state.journal.load().campus, "hold")
                            self.assertIn("手动登录", lab.summary())
                        lab.restart()
                        lab.run(4)
                        self.assertEqual(lab.actions, expected)
                    finally:
                        self.doCleanups()

    def test_ipv6_next_hop_per_destination_before_and_after_release(self):
        for point in ("before", "after", "pin", "unchanged"):
            with self.subTest(point=point):
                try:
                    d = Desktop(self)
                    lab = d.lab
                    lab.tunnel = 0
                    lab.intercepted = True
                    d.on_close = d.leave_proxy
                    d.after_write = lambda: setattr(lab, "app", "timeout")
                    targets = {host: "2606:ffff:1::" + str(30+n) for n, host in enumerate(PROBE_HOSTS)}
                    paths._app_addresses.side_effect = lambda host: (lab.addresses[host], targets[host])
                    changes, native = [], set()
                    def route(ip, source="", index=0):
                        if ":" not in ip:
                            return lab.best(ip, source, index)
                        native.add(ip)
                        last = int(ip.rsplit(":",1)[-1])
                        flag = lab.state.journal.record.extra
                        if (not changes and last == 31 and d.terminations and
                                (point == "before" or point == "after" and d.writes or point == "pin" and flag == "sent")):
                            changes.append(True)
                            return lab.adapter.if_index, "fe80::57"
                        return lab.adapter.if_index, f"fe80::{last}"
                    with patch.object(win, "best_route", new=route):
                        lab.run(20)
                    self.assertGreaterEqual(len(native), 2)
                    self.assertEqual(len(changes), int(point != "unchanged"))
                    self.assertEqual(d.writes, [] if point=="before" else [75, 39, 37])
                    self.assertEqual(lab.actions.count("refresh"), 2 if point=="unchanged" else 1)
                    self.assertEqual(lab.actions.count("logout"), 2 if point=="unchanged" else 1)
                finally:
                    self.doCleanups()

    def test_close_veto_can_see_a_600ms_header_after_slow_identity(self):
        d = Desktop(self)
        lab = d.lab
        lab.run(4)
        start = lab.last_status
        lab.portal_delay = lab.status_delay = 1.2
        lab.app = "timeout"
        lab.delay = None
        def back():
            if lab.last_status == start + 3:
                lab.restored_path = (.08, .60, False)
                lab.app = "ok"
        lab.after_status = back
        lab.clock.sleep(20)
        lab.tick()
        self.assertTrue(lab.restored_headers)
        self.assertFalse(d.terminations or d.writes)
        self.assertEqual(lab.actions, ["refresh", "logout", "login"])
