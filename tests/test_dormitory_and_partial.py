"""Explicit dormitory ePortal and partial-path regression on the real monitor."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from types import SimpleNamespace

import requests

from guard_lab import Lab
from szu_guardian.models import ZONE_DORMITORY
from szu_guardian.network import DORMITORY_LOGIN_URL


def advice(lab):
    return [event.app_state for event in lab.events if getattr(event, "state", "") == "protection"]


class DormitoryAndPartialTests(unittest.TestCase):
    def test_dormitory_expiry_keeps_eportal_only_and_obeys_pause_and_rate_limit(self):
        for situation in ("ok", "direct_only", "rejected", "ambiguous", "already", "cancelled"):
            with self.subTest(situation=situation):
                try:
                    lab = Lab(self)
                    lab.config = replace(lab.config, zone=ZONE_DORMITORY, restart_uu_remote=False)
                    lab.store.save(lab.config)
                    def send(session, request, **kwargs):
                        url = urlsplit(request.url)
                        if not request.url.startswith(DORMITORY_LOGIN_URL):
                            return lab.send(session, request, **kwargs)
                        self.assertFalse(kwargs.get("allow_redirects", True))
                        self.assertFalse(session.trust_env)
                        self.assertEqual(parse_qs(url.query), {"user_account": [lab.user],
                                                              "user_password": [lab.config.password]})
                        adapter = session.get_adapter(request.url)
                        cls = adapter.poolmanager.pool_classes_by_scheme["http"].ConnectionCls
                        conn = cls(url.hostname, port=url.port)
                        conn.sock = SimpleNamespace(getsockname=lambda: (lab.source, 60000),
                                                    getpeername=lambda: (url.hostname, url.port))
                        lab.clock.sleep(1.65)
                        conn.send(("GET " + request.path_url + " HTTP/1.1\r\n\r\n").encode("ascii"))
                        self.assertAlmostEqual(lab.state.journal.load().logins[-1], lab.wall())
                        lab.record("eportal")
                        reply = requests.Response()
                        reply.status_code = 403 if situation == "rejected" else 200
                        payload = {"result": 0, "msg": "already online"}
                        if situation in ("ok", "direct_only"):
                            lab.direct = "ok"
                            if situation == "ok":
                                lab.app = "ok"
                            payload = {"result": 1, "msg": "认证成功"}
                        reply._content = ("callback(" + json.dumps(payload) + ")").encode()
                        reply._content_consumed = True
                        return reply
                    if situation == "ambiguous":
                        lab.direct = "intercept"
                    if situation == "cancelled":
                        lab.before_vote = lambda _: lab.controller.inhibit()
                    with patch.object(requests.Session, "send", new=send):
                        lab.run(3)
                    self.assertFalse(lab.state.fast)
                    expected = 0 if situation in ("cancelled", "ambiguous") else 2 if situation == "already" else 1
                    self.assertEqual(lab.actions, ["eportal"] * expected)
                    if expected == 2:
                        attempts = [when for when, action in lab.log if action == "eportal"]
                        self.assertGreaterEqual(attempts[1] - attempts[0], lab.state.OFFLINE_DELAYS[0])
                    self.assertEqual(lab.called_cli, 0)
                    self.assertEqual(lab.gate, 0)
                    self.assertEqual(lab.challenge_calls, 0)
                    self.assertEqual(lab.state.journal.load().campus_until, 0)
                    self.assertFalse(any(name.startswith("read-") for _, name in lab.log))
                    self.assertNotIn(lab.config.password, lab.summary())
                    self.assertNotIn(lab.config.username, lab.summary())
                    self.assertEqual("已自动重连" in lab.summary(), situation == "ok")
                    if situation == "direct_only":
                        self.assertIn("尚未确认两路均恢复", lab.summary())
                finally:
                    self.doCleanups()

    def test_incomplete_post_login_paths_stay_latched_but_show_actual_access_and_clear(self):
        for missing in ("app", "direct"):
            with self.subTest(missing=missing):
                try:
                    lab = Lab(self, intercepted=True)
                    lab.after_login = lambda: setattr(lab, missing, "timeout")
                    lab.arm()
                    first = lab.tick()
                    self.assertFalse(first.reconnected)
                    self.assertEqual(lab.state.journal.load().campus, "verify")
                    lab.run(6)
                    self.assertEqual(lab.state.journal.load().campus, "verify")
                    self.assertIn("alert" if missing == "app" else "app_only", advice(lab))
                    self.assertIn("仅只读复查", lab.summary())
                    self.assertNotIn("已确认本机新会话", lab.summary())
                    lab.direct = lab.app = "ok"
                    lab.run(3)
                    self.assertEqual(lab.state.journal.load().campus, "ready")
                    self.assertGreater(lab.state.journal.record.campus_until, lab.wall())
                    self.assertEqual(lab.actions, ["refresh", "logout", "login"])
                    self.assertEqual(lab.uu_calls, 0)
                    if missing == "app":
                        self.assertIn("resolved", advice(lab))
                finally:
                    self.doCleanups()


if __name__ == "__main__":
    unittest.main()
