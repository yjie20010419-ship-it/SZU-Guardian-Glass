"""Synthetic fixtures for offline network recovery tests.

All HTTP responses, adapter identities, timers, services and credentials
in this file are synthetic. The fake Session rejects unrecognised requests.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import requests

from szu_guardian.direct_network import DirectNetworkError
from szu_guardian.models import AppConfig
from szu_guardian.network import NetworkClient, PROBES
from szu_guardian.srun import SRUN_BASE_URL
from szu_guardian.uu_remote import RestartResult


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeRoute:
    def __init__(self, lan):
        self.lan = lan
        self.source_ip = lan.source
        self.adapter = (lan.interface, lan.source, lan.gateway)

    def current(self):
        return self.lan.hardware and self.adapter == (
            self.lan.interface, self.lan.source, self.lan.gateway
        )

    def validate_campus(self, probe_hosts=()):
        self.lan.validations.append(tuple(probe_hosts))
        if not self.current():
            raise DirectNetworkError("物理网卡已变化")
        if not self.lan.gateway_up:
            raise DirectNetworkError("网关不可达")
        if not self.lan.dns:
            raise DirectNetworkError("DNS 异常")
        if not self.lan.campus:
            raise DirectNetworkError("未确认校园身份")


def reply(body, code=200, location=None):
    return SimpleNamespace(
        text=body, status_code=code, raise_for_status=lambda: None,
        headers={"Location": location} if location else {},
    )


def jsonp(data):
    return reply("_(" + json.dumps(data) + ")")


class SimulatedLAN:
    """In-memory requests.Session which also owns the coarse network state."""
    def __init__(self):
        self.clock = Clock()
        self.config = AppConfig(username="dummy-user", password="dummy-password", interval_minutes=3)
        self.source = "10.42.0.11"
        self.gateway = "10.42.0.1"
        self.interface = 37
        self.hardware = self.gateway_up = self.dns = self.campus = True
        self.auth = "ok"
        self.account = self.config.username
        self.portal_ip = self.source
        self.login_time = 1_700_000_000
        self.device_ips = [self.source]
        self.challenge_ip = self.source
        self.reply = {"error": "ip_already_online_error"}
        self.web = [False] * 3
        self.https = [False] * 2
        self.web_script = []
        self.requests = []
        self.logins = []
        self.uu_checks = []
        self.validations = []
        self.clients = []
        self.headers = {}
        self.verify = True
        self.trust_env = True
        self.on_login = self.on_challenge = self.on_status = None
        self.portal_redirect = None
        self.status_script = []

    def factory(self, **kwargs):
        kwargs.setdefault("sleeper", self.clock.sleep)
        kwargs.setdefault("verify_delays", (0,))
        client = NetworkClient(session=self, portal_session=self, **kwargs)
        client.direct_route = FakeRoute(self)
        self.clients.append(client)
        return client

    def uu(self, _progress):
        self.uu_checks.append(self.clock())
        return RestartResult(True, "模拟 UU 已连接")

    def get(self, url, **kwargs):
        if self.trust_env or not self.verify or kwargs.get("allow_redirects") is not False:
            raise AssertionError("unverified, redirected or proxy-dependent request")
        self.requests.append(url)
        for i, probe in enumerate(PROBES):
            if url == probe.url or (i > 0 and url == probe.url.replace("http:", "https:")):
                outcome = self.https[i - 1] if url.startswith("https:") else self.web[i]
                if self.web_script:
                    outcome = self.web_script.pop(0)
                if outcome is True:
                    return reply(probe.text or "", probe.status)
                if outcome == "portal":
                    return reply("", 302, SRUN_BASE_URL + "/")
                if outcome == "other":
                    return reply("", 302, "http://foreign.invalid/")
                if outcome == "bad":
                    return reply("<html>Microsoft Connect Test</html>", 200)
                if outcome == "dns":
                    raise requests.ConnectionError("DNS failure")
                if outcome == "read":
                    raise requests.ReadTimeout()
                raise requests.ConnectTimeout()
        if not url.startswith(SRUN_BASE_URL + "/"):
            raise AssertionError("unexpected authentication host")
        path = urlsplit(url).path
        params = kwargs.get("params") or {}
        if path == "/cgi-bin/rad_user_info":
            assert params == {"callback": "_"}
            if self.on_status:
                self.on_status()
            auth = self.status_script.pop(0) if self.status_script else self.auth
            if auth == "ssl":
                raise requests.exceptions.SSLError("dummy-private-data")
            if auth == "timeout":
                raise requests.Timeout("dummy-private-data")
            if self.portal_redirect:
                return reply("", 302, self.portal_redirect)
            if auth != "ok":
                return jsonp({"error": auth})
            return jsonp({
                "error": "ok", "user_name": self.account, "online_ip": self.portal_ip,
                "add_time": self.login_time, "online_device_detail": {
                    str(i): {"ip": ip, "class_name": "dummy-private-data"}
                    for i, ip in enumerate(self.device_ips)
                },
            })
        if path in ("/", "/index_1.html"):
            return reply("ac_id=7")
        if path == "/cgi-bin/get_challenge":
            if self.on_challenge:
                self.on_challenge()
            return jsonp({"error": "ok", "challenge": "fake", "client_ip": self.challenge_ip})
        if path != "/cgi-bin/srun_portal" or params.get("action") != "login":
            raise AssertionError("unexpected authentication action")
        assert not any(k in params for k in ("force", "kick", "logout"))
        assert params.get("ip") == self.source
        self.logins.append(self.clock())
        if self.on_login:
            self.on_login()
        if isinstance(self.reply, Exception):
            raise self.reply
        return jsonp(self.reply)
