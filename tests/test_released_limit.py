"""A late read-only portal limit must survive the surrounding GET transport."""
import json
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
from urllib3.exceptions import ProtocolError

from exit_lab import Desktop


class OrdinaryLimitTests(TestCase):
    def test_service_deadline_survives_transport_wrapping_and_restart(self):
        for kind in ("http", "message"):
            for seconds in (600, 43200):
                for restart in (False, True):
                    with self.subTest(kind=kind, seconds=seconds, restart=restart):
                        try:
                            self.check_limit(kind, seconds, restart)
                        finally:
                            self.doCleanups()

    def check_limit(self, kind, seconds, restart):
        desk = Desktop(self)
        lab = desk.lab

        def restored():
            lab.online = False
            lab.direct = lab.app = "ok"

        desk.on_close, desk.after_write = desk.leave_proxy, restored
        lab.run(8)
        self.assertEqual(lab.state.journal.load().extra, "spent")
        baseline = list(lab.actions)
        lab.direct = lab.app = "timeout"
        lab.ordinary = {"error": "ok"}
        lab.clock.sleep(900)
        pending, observed = [], []
        lab.before_ordinary = lambda: pending.append(True)

        def send(session, request, **kw):
            path = urlsplit(request.url).path
            try:
                reply = lab.send(session, request, **kw)
            except OSError as exc:
                if path == "/cgi-bin/srun_portal":
                    raise requests.ConnectionError(ProtocolError("wire", exc)) from exc
                raise
            if pending and path == "/cgi-bin/rad_user_info":
                pending.clear()
                observed.append(lab.clock())
                if kind == "http":
                    reply.status_code = 429
                    reply.headers["Retry-After"] = str(seconds)
                else:
                    delay = "12小时" if seconds == 43200 else "600秒"
                    data = dict(lab.status(), message=f"登录请求次数超限，请{delay}后再试")
                    reply._content = ("_(" + json.dumps(data) + ")").encode()
            return reply

        with patch.object(requests.Session, "send", new=send):
            decision = lab.tick()
        self.assertEqual(len(observed), 1)
        self.assertIn("限流", decision.message)
        self.assertFalse(decision.check_uu or decision.login_attempted)
        self.assertEqual(lab.actions, baseline)
        record = lab.state.journal.load()
        until = observed[0] + seconds
        self.assertGreaterEqual(max(record.service_until, record.next_login) - lab.epoch, until - .001)
        self.assertFalse(record.refused)
        if restart:
            lab.restart()
        for at in (observed[0] + seconds / 2, until - 60):
            lab.tick(at)
            self.assertEqual(lab.actions, baseline)
        self.assertFalse(lab.uu_calls)
        lab.tick(until + 1)
        self.assertEqual(lab.actions, baseline + ["ordinary"])
        self.assertFalse(lab.violations)
