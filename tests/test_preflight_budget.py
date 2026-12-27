"""Only synthetic transport delays. The real state machine owns every write."""
import threading
import unittest
from unittest.mock import patch

import requests

from guard_lab import HardStop, Lab
from szu_guardian import direct_network as net
from test_path_boundaries import add_alternates


def delay_vote(lab, action, delay, *, repeat=False, recovered=False):
    votes = []

    def before(name):
        if name != action or votes and not repeat:
            return

        def late():
            lab.after_status = None
            votes.append(lab.clock())
            lab.clock.sleep(delay)
            if recovered:
                lab.direct = "ok"
        lab.after_status = late

    lab.before_wire = before
    return votes


class PreflightTests(unittest.TestCase):
    def test_offline_status_is_bracketed_and_reconnection_or_rebinding_vetoes_the_sole_login(self):
        for issue in ("other-session", "address", "adapter", "user-edit", "remote", "app"):
            with self.subTest(issue=issue):
                lab = Lab(self, intercepted=True)
                try:
                    lab.arm()
                    lab.offline_delay = 1.2
                    at_gate = []
                    def change(_):
                        if at_gate:
                            return
                        at_gate.append(sum(act == "read-offline" for _, act in lab.log))
                        if issue == "other-session":
                            lab.online = True
                            lab.login_time += 1
                        if issue == "address":
                            lab.extra_status["client_ip"] = "10.42.0.99"
                        if issue == "adapter":
                            lab.route_ok = False
                        if issue == "user-edit":
                            lab.config.relogin = False
                        if issue == "remote":
                            lab.encoder = True
                        if issue == "app":
                            lab.app = "ok"
                    def start(action):
                        if action == "login":
                            lab.before_vote = change
                    lab.before_wire = start
                    lab.tick()
                    self.assertEqual(lab.actions, ["refresh", "logout"])
                    self.assertEqual(at_gate, [3])  # confirmed, pre-challenge, pre-path
                    self.assertEqual(lab.gate, 2)
                finally:
                    self.doCleanups()

    def test_slow_logout_reads_still_veto_recovery_identity_changes_and_last_moment_remote_use(self):
        from test_relogin_interlocks import change
        checks = (("first", "physical-recovery"), ("first", "app-recovery"), ("first", "route"),
                  ("first", "single-domestic"), ("first", "missing"), ("first", "account"),
                  ("last", "login-time"), ("last", "device"), ("last", "server-unknown"),
                  ("last", "nic"), ("last", "proxy-takeover"), ("last", "remote"),
                  ("last", "new-controller"), ("last", "remote-unreadable"), ("last", "user-edit"))
        for position, issue in checks:
            with self.subTest(position=position, issue=issue):
                lab = Lab(self, intercepted=True)
                try:
                    add_alternates(lab, passed=False)
                    lab.split_headers = True
                    lab.split_setup = 1.5
                    lab.portal_delay, lab.status_delay = 0.1, 1.2
                    lab.arm()
                    votes = []
                    def after_read():
                        votes.append(len(lab.probes))
                        if position == "first" and len(votes) == 1:
                            change(lab, issue)
                    def before_read():
                        if position == "last" and len(votes) == 1:
                            self.assertGreater(len(lab.probes), votes[0])
                            change(lab, issue)
                    def at_wire(action):
                        self.assertEqual(action, "logout")
                        lab.after_status = after_read
                        lab.pre_status = before_read
                    lab.before_wire = at_wire
                    lab.tick()
                    self.assertTrue(votes)
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertEqual(lab.gate, 1)
                    self.assertEqual(lab.state.journal.load().campus_until, 0)
                    self.assertEqual(lab.uu_calls, 0)
                finally:
                    self.doCleanups()

    def test_status_transport_timeout_before_the_first_byte_is_a_bounded_hold(self):
        for action in ("logout", "login"):
            with self.subTest(action=action):
                lab = Lab(self)
                try:
                    lab.arm()
                    def fail_once():
                        lab.pre_status = None
                        lab.before_wire = None
                        raise requests.ReadTimeout("synthetic private")
                    def at_wire(act):
                        if act == action:
                            lab.pre_status = fail_once
                    lab.before_wire = at_wire
                    lab.tick()
                    self.assertNotIn(action, lab.actions)
                    self.assertNotIn("synthetic private", lab.summary())
                    lab.clock.sleep(30)
                    lab.run(4)
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"])
                finally:
                    self.doCleanups()

    def test_preflight_declines_an_unrealistic_offline_budget_before_reserving_or_sending(self):
        lab = Lab(self)
        add_alternates(lab, passed=False)
        lab.split_headers = True
        lab.split_setup = 2.4
        lab.arm()
        def visit(page):
            lab.clock.sleep(5.7)
            return "ac_id=" + lab.access
        def slow_preflight(_):
            lab.portal_page = visit
            lab.pre_status = lambda: lab.clock.sleep(0.95)
        lab.before_wire = slow_preflight
        result = lab.tick()
        self.assertIn("无法保证完成补登", result.message)
        self.assertEqual(lab.actions, ["refresh"])
        self.assertEqual(lab.state.journal.load().campus_until, 0)

    def test_ten_live_direct_slots_cover_five_targets_with_two_answers(self):
        # The test drains neither future nor semaphore artificially. A 10-way
        # barrier fails if one pair still has to queue behind a slow reader.
        lab = Lab(self)
        add_alternates(lab, passed=False)
        lab.run(1)
        barrier = threading.Barrier(10, timeout=3)
        visited = []
        web = lab.web

        def wait_for_all(request, direct, address=None, timeout=(3, 5)):
            if timeout == (3, 5) and direct:
                visited.append((request.url, address))
                barrier.wait()
            return web(request, direct, address, timeout)
        lab.web = wait_for_all
        lab.read_timeout = True
        lab.header_connect = (0.01, 0.01)
        lab.clock.sleep(30)
        result = lab.tick()
        self.assertEqual(len(set(visited)), 10)
        self.assertFalse(barrier.broken)
        self.assertTrue(result.all_unreachable)
        self.assertEqual(lab.actions, [])
        held = []
        try:
            while net._WEB_SLOTS.acquire(blocking=False):
                held.append(1)
            self.assertEqual(len(held), 10)
        finally:
            for _ in held:
                net._WEB_SLOTS.release()

    def test_final_authority_delays_bracketing_one_second_do_not_strand_the_pair(self):
        for action in ("logout", "login"):
            for delay in (0.99, 1.01, 2.0):
                with self.subTest(action=action, delay=delay):
                    lab = Lab(self, intercepted=True)
                    try:
                        lab.delay = 2.5
                        lab.arm()
                        votes = delay_vote(lab, action, delay)
                        self.assertTrue(lab.tick().reconnected)
                        self.assertEqual(len(votes), 1)
                        self.assertEqual(lab.actions, ["refresh", "logout", "login"])
                        self.assertEqual(lab.gate, 2)
                        self.assertGreater(lab.state.journal.load().campus_until, lab.wall())
                    finally:
                        self.doCleanups()

    def test_timeout_before_logout_allows_one_new_preflight_without_six_hour_debit(self):
        for mode in ("transient", "repeated", "recovered", "restart", "expired"):
            with self.subTest(mode=mode):
                lab = Lab(self)
                try:
                    lab.arm()
                    votes = delay_vote(lab, "logout", 3.01, repeat=mode == "repeated")
                    result = lab.tick()
                    self.assertIn("30 秒", result.message)
                    record = lab.state.journal.load()
                    self.assertEqual((record.campus, record.campus_until, len(record.logins)), ("ready", 0, 1))
                    self.assertEqual(lab.actions, ["refresh"])
                    self.assertEqual(lab.state.check_delay(120), 30)
                    if mode == "restart":
                        lab.restart()
                    if mode == "recovered":
                        lab.app = "ok"
                    lab.clock.sleep(121 if mode == "expired" else 30)
                    lab.run(3)
                    self.assertEqual(len(votes), 2 if mode == "repeated" else 1)
                    if mode == "transient":
                        self.assertEqual(lab.actions, ["refresh", "logout", "login"])
                    else:
                        self.assertEqual(lab.actions, ["refresh"])
                        self.assertEqual(lab.state.journal.load().campus_until, 0)
                finally:
                    self.doCleanups()

    def test_timeout_after_logout_only_allows_one_more_login_preparation(self):
        for mode in ("transient", "repeated", "restart", "recovered", "active"):
            with self.subTest(mode=mode):
                lab = Lab(self)
                try:
                    lab.arm()
                    votes = delay_vote(lab, "login", 3.01, repeat=mode == "repeated")
                    self.assertIn("未提交登录", lab.tick().message)
                    record = lab.state.journal.load()
                    self.assertEqual((record.campus, record.prepares), ("offline", 1))
                    if mode == "restart":
                        lab.restart()
                    if mode == "recovered":
                        lab.direct = "ok"
                    if mode == "active":
                        lab.encoder = True
                    lab.clock.sleep(30)
                    lab.run(12)
                    self.assertEqual(lab.actions.count("logout"), 1)
                    self.assertEqual(lab.actions.count("login"), int(mode in ("transient", "restart")))
                    self.assertEqual(len(votes), 2 if mode == "repeated" else 1)
                    self.assertLessEqual(lab.after_logout_preparations, 2)
                    self.assertGreater(lab.state.journal.load().campus_until, lab.wall())
                finally:
                    self.doCleanups()

    def test_reservation_is_never_reused_after_a_crash_and_only_local_slow_writes_can_cancel(self):
        for stage in ("logout", "login"):
            for interrupted in (False, True):
                with self.subTest(stage=stage, crash=interrupted):
                    lab = Lab(self)
                    try:
                        lab.arm()
                        book = lab.state.journal
                        save = book.update
                        delays = []

                        def update(**kw):
                            record = save(**kw)
                            if record.campus == stage and not delays:
                                delays.append(record.serial)
                                if interrupted:
                                    raise HardStop
                                lab.clock.sleep(0.26)
                            return record
                        with patch.object(book, "update", side_effect=update):
                            if interrupted:
                                with self.assertRaises(HardStop):
                                    lab.tick()
                            else:
                                self.assertFalse(lab.tick().connected)
                        self.assertEqual(len(delays), 1)
                        self.assertNotIn(stage, lab.actions)
                        record = book.load()
                        if interrupted:
                            self.assertGreater(record.campus_until, lab.wall())
                            self.assertEqual(record.campus, stage)
                            before = list(lab.actions)
                            lab.restart()
                            lab.clock.sleep(7 * 3600)
                            lab.run(5)
                            self.assertEqual(lab.actions, before)
                        else:
                            if stage == "logout":
                                self.assertEqual(record.campus_until, 0)
                                self.assertEqual(len(record.logins), 1)
                            else:
                                self.assertEqual((record.campus, record.prepares), ("offline", 1))
                            lab.clock.sleep(30)
                            lab.run(3)
                            self.assertEqual(lab.actions, ["refresh", "logout", "login"])
                    finally:
                        self.doCleanups()

    def test_if_already_logged_out_the_five_minute_goal_is_not_an_abort_deadline(self):
        lab = Lab(self)
        lab.arm()
        lab.on_logout = lambda: lab.clock.sleep(230)
        result = lab.tick()
        self.assertTrue(result.reconnected)
        self.assertEqual(lab.actions, ["refresh", "logout", "login"])
        self.assertGreater(next(t for t, act in lab.log if act == "login"), 300)

    def test_path_recovery_during_a_slow_read_blocks_both_writes(self):
        for action in ("logout", "login"):
            with self.subTest(action=action):
                lab = Lab(self)
                try:
                    lab.delay = 2.5
                    lab.arm()
                    delay_vote(lab, action, 1.01, recovered=True)
                    lab.run(6)
                    self.assertEqual(lab.actions, ["refresh"] + (["logout"] if action == "login" else []))
                    self.assertNotIn(action, lab.actions)
                finally:
                    self.doCleanups()


if __name__ == "__main__":
    unittest.main()
