"""A completely synthetic machine under the actual Monitor/NetworkClient.

Patch the HTTP transport, OS observations, clock and credentials only.
Do not fake the policy, portal parsing, login envelope, journal, route
selection, request guards, retry budget or monitor scheduling.
"""
import json
import os
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import requests
from urllib3.connection import HTTPConnection, HTTPSConnection

from scenarios import Clock
from szu_guardian import direct_network as net, network, paths, remote_guard, flclash, relogin, windows_state as win
from szu_guardian.models import AppConfig
from szu_guardian.monitor import MonitorController
from szu_guardian.network import NetworkClient, PROBE_HOSTS, MICROSOFT_CHECK_TEXT
from szu_guardian.safety import Journal
from szu_guardian.storage import ConfigStore


def fake_process(name, pid, parent=0, birth=None, session=2, io=1000):
    return win.Process(name, pid, birth or pid + 1, parent, session, io)


def idle_uu():
    data = [
        fake_process("guardian.exe", os.getpid()), fake_process("gameviewer.exe", 910),
        fake_process("gameviewerserver.exe", 911, 912, session=0),
        fake_process("gameviewerservice.exe", 912, session=0),
        fake_process("gameviewerhealthd.exe", 913, 912, session=0),
        fake_process("orca.exe", 920), fake_process("orca-runtime.exe", 921),
        fake_process("flclashcore.exe", 930, session=0),
    ]
    rows = """
    TCP 0.0.0.0:5944 0.0.0.0:0 LISTENING 911
    TCP 10.42.0.11:62100 1.1.1.1:443 ESTABLISHED 911
    UDP 0.0.0.0:53210 *:* 911
    TCP 0.0.0.0:49440 0.0.0.0:0 LISTENING 920
    TCP 127.0.0.1:49440 127.0.0.1:52000 ESTABLISHED 920
    TCP 127.0.0.1:52000 127.0.0.1:49440 ESTABLISHED 921
    TCP 10.42.0.11:62000 1.0.0.1:443 ESTABLISHED 930
    """
    return {p.pid: p for p in data}, remote_guard.uu._socket_rows(rows)


class HardStop(BaseException):
    """Injected loss of the entire process, outside normal error recovery."""


class ParallelClock(Clock):
    """Parallel wall time is the longest worker, not the sum of all sockets."""

    def __init__(self):
        self.local = threading.local()
        self.value = 0.0

    @property
    def now(self):
        return getattr(self.local, "instant", self.value)

    @now.setter
    def now(self, value):
        if hasattr(self.local, "instant"):
            self.local.instant = value
        else:
            self.value = value

    def executor(self, *args, **kwargs):
        clock = self

        class TimedExecutor(ThreadPoolExecutor):
            """Use the real worker pool, modelling only elapsed transport time."""

            def __enter__(self):
                self.origin = self.end = clock()
                self.slots = [self.origin] * self._max_workers
                self.guard = threading.Lock()
                return super().__enter__()

            def submit(self, fn, /, *a, **kw):
                def wrapped():
                    with self.guard:
                        earliest = min(self.slots)
                        self.slots.remove(earliest)
                    clock.local.instant = earliest
                    try:
                        return fn(*a, **kw)
                    finally:
                        with self.guard:
                            self.end = max(self.end, clock())
                            self.slots.append(clock())
                        del clock.local.instant
                return super().submit(wrapped)

            def __exit__(self, *args):
                result = super().__exit__(*args)
                clock.now = max(clock(), self.end)
                return result

        return TimedExecutor(*args, **kwargs)


class Lab:
    def __init__(self, case, *, intercepted=False):
        self.case = case
        self.clock = ParallelClock()
        self.epoch = 1900000000
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cleanup = ExitStack()
        case.addCleanup(self.temp.cleanup)
        case.addCleanup(self.cleanup.close)
        self.config = AppConfig(username="fixture-owner", password="fixture-not-a-password",
                                interval_minutes=3)
        self.store = ConfigStore(self.root / "config.json")
        self.store.save(self.config)
        self.config = self.store.load()
        self.disk = self.root / "ledger.json"
        self.adapter = net.AdapterDnsConfig("10.42.0.11", ("10.42.0.53",), 37, "10.42.0.1", True,
                                            b"test-adapter", bytes.fromhex("02000000000a"))
        self.addresses = dict(zip(PROBE_HOSTS, ("8.8.8.8", "1.1.1.1", "9.9.9.9")))
        self.addresses[paths.PORTAL] = "10.42.1.7"
        self.alternates = {}
        self.ip_outcomes = {}
        self.physical_attempts = []
        self.source, self.gateway = self.adapter.source_ip, self.adapter.gateway
        self.access = "7"
        self.login_time = 1700000000
        self.user = self.config.username
        self.online = self.hardware = self.dns = self.clear_gateway = True
        self.devices = [self.source]
        self.extra_status = {}
        self.events, self.actions, self.log, self.waits, self.probes = [], [], [], [], []
        self.direct = self.app = "timeout"
        self.overrides = {}
        self.ordinary = {"error": "ip_already_online_error"}
        self.paired = {"error": "ok"}
        self.logout = self.login = "ok"
        self.auth_error = self.challenge_error = self.ac_error = None
        self.pre_status = self.before_wire = self.on_logout = self.after_login = self.before_vote = None
        self.gate = 0
        self.before_ordinary = None
        self.after_ordinary = None
        self.challenge_calls = 0
        self.after_logout_preparations = 0
        self.uu, self.rows = idle_uu()
        self.rdp = False
        self.cli = '{"connections":[],"total":0,"hasActiveConnections":false}'
        self.encoder = False
        self.service_pid = 912
        self.readable = self.trusted = True
        self.main_image = self.root / "GameViewer.exe"
        self.companion = self.root / "uuyc-cli.exe"
        for fixture in (self.main_image, self.companion):
            fixture.write_bytes(b"inert fixture for version and signature mocks")
        self.called_cli = 0
        self.intercepted = intercepted
        self.proxy_generation = ("app", "core")
        self.route_ok = True
        self.uu_calls = 0
        self.delay = 0
        self.read_timeout = False
        self.header_connect = (0, 0)
        self.veto_probes = []
        self.restored_path = None
        self.restored_headers = []
        self.split_headers = False
        self.split_setup = 1.0
        self.offline_delay = self.status_delay = None
        self.dns_delay = 0
        self.app_address_count = 1
        self.app_attempts = []
        self.portal_delay = self.ok_delay = self.snapshot_delay = self.cli_delay = self.gpu_delay = 0
        self.portal_page = None
        self.proxy_port = 8989
        self.tunnel = 99
        self.wire_source = self.source
        self.wire_peer = self.addresses[paths.PORTAL]
        self.after_status = None
        self.last_status = 0
        self.probe_sessions = []
        self.dns_calls = []
        self.extra_interfaces = []
        self.violations = []
        self.mocks()
        self.restart()
        case.addCleanup(case.assertEqual, self.violations, [])

    def wall(self):
        return self.clock() + self.epoch

    def record(self, name):
        self.actions.append(name)
        self.log.append((self.clock(), name))

    def mocks(self):
        def use(*a, **kw):
            return self.cleanup.enter_context(patch.object(*a, **kw))
        def forbidden(*args, **kwargs):
            self.violations.append("forbidden external action")
            raise AssertionError("real transport or process forbidden")
        import winreg
        for module in (net, network, paths):
            use(module, "ThreadPoolExecutor", new=self.clock.executor)
        for module in (net, paths):
            use(module, "time", new=SimpleNamespace(monotonic=self.clock))
        for api in ("SetValue", "SetValueEx", "DeleteValue", "CreateKey", "DeleteKey"):
            use(winreg, api, side_effect=forbidden)
        for api in ("Popen", "call", "check_output"):
            use(remote_guard.subprocess, api, side_effect=forbidden)
        for api in ("startfile", "system"):
            use(os, api, side_effect=forbidden)
        use(socket.socket, "connect", side_effect=forbidden)
        use(socket.socket, "connect_ex", side_effect=forbidden)
        use(socket.socket, "sendto", side_effect=forbidden)
        use(socket.socket, "send", side_effect=forbidden)
        use(socket.socket, "sendall", side_effect=forbidden)
        use(socket, "getaddrinfo", side_effect=forbidden)
        use(remote_guard.subprocess, "run", side_effect=self.device)
        use(win, "processes", side_effect=self.inventory)
        use(win, "tcp_family_empty", return_value=False)
        use(win, "remote_desktop", side_effect=lambda: self.rdp)
        use(win, "owned_image", side_effect=self.image)
        use(win, "signed", side_effect=lambda path: self.trusted)
        use(win, "version_info", side_effect=lambda path: (path.name, "NetEase", "0.0.1"))
        use(win, "video_activity", side_effect=self.video)
        use(remote_guard.uu, "_run", side_effect=self.table)
        use(remote_guard.uu, "query_service",
            side_effect=lambda: remote_guard.uu.ServiceState(4, self.service_pid))
        use(net, "windows_adapter_dns_configs", side_effect=lambda: [self.adapter, *self.extra_interfaces] if self.hardware else [])
        use(net, "gateway_reachable", side_effect=lambda _: self.clear_gateway)
        use(net, "query_a_record", side_effect=self.dns_query)
        use(win, "best_route", side_effect=self.best)
        use(win, "tun_index", side_effect=lambda: self.tunnel if self.intercepted else 0)
        use(paths, "_app_addresses", side_effect=lambda host: ("198.18.1.7",) if self.intercepted and self.tunnel else (self.addresses[host],))
        def proxy():
            return (self.proxy_port, ()) if self.intercepted else (0, ())
        use(paths, "windows_proxy", side_effect=proxy)
        use(relogin, "windows_proxy", side_effect=proxy)
        use(flclash, "proxy_identity", side_effect=lambda port, tun: self.proxy_generation if port or tun else ())
        use(requests.Session, "send", autospec=True, side_effect=self.send)
        use(HTTPSConnection, "send", return_value=None)
        use(HTTPConnection, "send", return_value=None)

    def inventory(self):
        if not self.readable:
            raise PermissionError
        return dict(self.uu)

    def table(self, argv, **options):
        if argv != [remote_guard.uu._system_tool("netstat.exe"), "-ano"]:
            self.violations.append("unrecognised external tool")
            raise AssertionError
        assert options["timeout"] in (1, 10, 0.5)
        self.clock.sleep(self.snapshot_delay)
        if isinstance(self.rows, BaseException):
            raise self.rows
        return 0, "\n".join(" ".join(row) for row in self.rows)

    def image(self, client):
        assert client.name == "gameviewer.exe"
        return self.main_image


    def video(self, server_pid, client_pid):
        assert (server_pid, client_pid) == (911, 910)
        self.clock.sleep(self.gpu_delay)
        if isinstance(self.encoder, BaseException):
            raise self.encoder
        return self.encoder

    def device(self, argv, **options):
        if argv != [str(self.companion), "device", "status", "--json"]:
            self.violations.append("non-diagnostic command")
            raise AssertionError
        assert options["timeout"] == 2 and options["creationflags"] == 0x08000000
        self.called_cli += 1
        self.clock.sleep(self.cli_delay)
        if isinstance(self.cli, BaseException):
            raise self.cli
        return SimpleNamespace(returncode=0, stdout=self.cli.encode("utf-8"))

    def dns_query(self, host, server, source, *, if_index):
        self.dns_calls.append(host)
        self.clock.sleep(self.dns_delay)
        if not self.dns:
            raise TimeoutError()
        assert if_index == self.adapter.if_index and source == self.adapter.source_ip
        assert server in self.adapter.dns_servers
        return [self.addresses[host], *self.alternates.get(host, [])]

    def best(self, ip, source="", index=0):
        if source:
            assert index == self.adapter.if_index and source == self.adapter.source_ip
            return (index if self.route_ok else 88, self.gateway)
        return (self.tunnel if self.intercepted and self.tunnel else self.adapter.if_index, self.gateway)

    def restart(self):
        self.controller = MonitorController(
            self.events.append, client_factory=lambda: NetworkClient(sleeper=self.clock.sleep),
            uu_restarter=self.uu_restart, clock=self.clock,
            journal=Journal(self.disk, self.wall), saved=self.store.unchanged)
        self.state = self.controller.recovery
        self.flow = self.controller.flow

    def uu_restart(self, *_):
        self.uu_calls += 1
        return remote_guard.uu.RestartResult(True, "fixture")

    def tick(self, when=None):
        if when is not None:
            self.clock.now = when
        result = self.controller._client().ensure_connected(self.config)
        self.events += [SimpleNamespace(message=m) for m in (*result.notes, result.message)]
        return result

    def run(self, count, callback=None):
        started = len(self.waits)
        def advance(delay):
            self.waits.append(delay)
            if callback:
                callback(len(self.waits) - started)
            if len(self.waits) - started >= count:
                return "stop"
            self.clock.sleep(delay)
            return "interval"
        self.controller._wait_until_next_check = advance
        self.controller._run_loop(replace(self.config))

    def arm(self):
        for cycle in range(1, 36):
            self.tick()
            delay = self.state.check_delay(self.controller.next_delay(self.config, cycle))
            self.clock.sleep(delay)
            if self.state.armed:
                return
        raise AssertionError("ordinary refreshes failed to arm")

    def summary(self):
        return "\n".join(e.message for e in self.events)

    def status(self):
        if self.pre_status:
            self.pre_status()
        if self.auth_error:
            return self.auth_error
        if not self.online:
            return {"error": "not_online_error", **self.extra_status}
        return dict({"error": "ok", "res": "ok", "user_name": self.user, "online_ip": self.source,
                     "add_time": self.login_time, "ac_id": self.access,
                     "online_device_detail": json.dumps({str(i + 1): {"ip": ip, "class_name": "SECRET_LABEL"}
                                                          for i, ip in enumerate(self.devices)})},
                    **self.extra_status)

    def web(self, request, direct, address=None, timeout=(3, 5)):
        url = urlsplit(request.url)
        role = "direct" if direct else "app"
        self.probes.append((role, url.scheme, url.hostname, self.clock()))
        if self.before_vote:
            self.before_vote(role)
        outcome = self.overrides.get((role, url.hostname, url.scheme), self.direct if direct else self.app)
        if address:
            outcome = self.ip_outcomes.get((url.hostname, address), outcome)
            self.physical_attempts.append((url.hostname, address))
        if timeout[0] < 1:
            # These new connections only look for evidence of recovery.
            self.veto_probes.append((role, url.hostname, address, timeout, self.clock()))
        if outcome == "ok":
            if self.restored_path:
                connect, read, second = self.restored_path
                if second and not direct:
                    self.clock.sleep(timeout[0])
                for elapsed, limit in zip((connect, read), timeout):
                    self.clock.sleep(min(elapsed, limit))
                    if elapsed >= limit:
                        raise requests.Timeout("synthetic recovery response")
                self.restored_headers.append((role, timeout, self.clock()))
            self.clock.sleep(self.ok_delay)
            if url.hostname == PROBE_HOSTS[0]:
                return (MICROSOFT_CHECK_TEXT, 200)
            return ("", 204)
        if outcome == "dns":
            raise requests.ConnectionError("foreign-diagnostic?secret=redacted")
        if outcome == "tls":
            raise requests.exceptions.SSLError("fixture-private")
        if outcome == "gateway":
            return ("", 502)
        if outcome == "intercept":
            return ("unexpected", 200)
        if self.split_headers:
            # Physical attempts are separate sockets. On a native/TUN
            # application route the first connect consumes its timeout
            # before urllib3 advances to the second address.
            if direct and address == self.addresses[url.hostname]:
                self.clock.sleep(timeout[0])
                raise requests.ConnectTimeout("synthetic first address")
            if not direct:
                self.app_attempts.append((url.hostname, 0, self.clock()))
                self.clock.sleep(timeout[0])
                self.app_attempts.append((url.hostname, 1, self.clock()))
            if self.split_setup > timeout[0]:
                self.clock.sleep(timeout[0])
                raise requests.ConnectTimeout("synthetic second connect")
            self.clock.sleep(self.split_setup)
            self.clock.sleep(timeout[1])
            raise requests.ReadTimeout("synthetic second address")
        if self.read_timeout:
            overhead = self.header_connect[0 if timeout == (3, 5) else 1]
            if overhead > timeout[0]:
                self.clock.sleep(timeout[0])
                raise requests.ConnectTimeout("synthetic header connect")
            self.clock.sleep(overhead)
            self.clock.sleep(timeout[1])
            raise requests.ReadTimeout("fixture-private")
        if not direct and self.app_address_count > 1:
            for index in range(self.app_address_count):
                self.app_attempts.append((url.hostname, index, self.clock()))
                self.clock.sleep(timeout[0])
        else:
            wait = timeout[0] if self.delay is None else self.delay
            self.clock.sleep(min(wait, timeout[0]) if timeout[0] < 1 else wait)
        raise requests.ConnectTimeout("fixture-private")

    def send(self, session, request, **kwargs):
        url = urlsplit(request.url)
        if url.hostname not in (*PROBE_HOSTS, paths.PORTAL) or request.method != "GET":
            self.violations.append("unrecognised outbound request")
            raise AssertionError
        assert session.verify is True and not session.trust_env and not kwargs.get("allow_redirects", True)
        adapter = session.get_adapter(request.url)
        direct = isinstance(adapter, net.SourceAddressAdapter)
        if direct:
            assert adapter.if_index == self.adapter.if_index
            assert adapter.source_ip == self.adapter.source_ip
            assert not session.proxies
            address = adapter.resolver(url.hostname)
            assert address in [self.addresses[url.hostname], *self.alternates.get(url.hostname, [])]
        def response(payload, code=200):
            result = requests.Response()
            result.url, result.status_code, result.request = request.url, code, request
            result._content = (payload if isinstance(payload, str) else "_(" + json.dumps(payload) + ")").encode()
            result._content_consumed = True
            return result
        if url.hostname in PROBE_HOSTS:
            assert not url.query and "Authorization" not in request.headers
            if not direct:
                assert bool(session.proxies) == bool(self.intercepted and self.proxy_port)
                assert request.headers["Connection"] == "close"
                assert session not in self.probe_sessions
                self.probe_sessions.append(session)
            return response(*self.web(request, direct, address if direct else None, kwargs["timeout"]))
        assert direct and url.scheme == "https" and url.hostname == paths.PORTAL
        q = dict(parse_qsl(url.query))
        if url.path != "/cgi-bin/srun_portal":
            offline_read = url.path == "/cgi-bin/rad_user_info" and not self.online
            delay = self.portal_delay
            if url.path == "/cgi-bin/rad_user_info" and self.status_delay is not None:
                delay = self.status_delay
            if offline_read and self.offline_delay is not None:
                delay = self.offline_delay
            self.clock.sleep(delay)
        if url.path == "/cgi-bin/rad_user_info":
            self.log.append((self.clock(), "read-online" if self.online else "read-offline"))
            payload = self.status()
            self.last_status += 1
            if self.after_status:
                self.after_status()
            if isinstance(payload, BaseException):
                raise payload
            return response(payload)
        if url.path in ("/", "/index_1.html"):
            if self.portal_page:
                return response(self.portal_page(url.path))
            return response(self.ac_error or "ac_id=" + self.access)
        if url.path == "/cgi-bin/get_challenge":
            self.challenge_calls += 1
            if not self.online:
                self.after_logout_preparations += 1
            if isinstance(self.challenge_error, BaseException):
                raise self.challenge_error
            if self.challenge_error:
                return response(self.challenge_error)
            return response({"error": "ok", "challenge": "fixture-token", "client_ip": self.source})
        assert url.path == "/cgi-bin/srun_portal" and q["username"] == self.user and q["ip"] == self.source
        assert not {"unbind", "force", "kick"} & q.keys()
        guarded = net._pending_write.get()
        ordinary = q["action"] == "login" and self.state.journal.record.campus == "ready"
        if guarded:
            if ordinary:
                if self.before_ordinary:
                    self.before_ordinary()
            else:
                self.gate += 1
                if self.before_wire:
                    self.before_wire(q["action"])
            assert request.headers["Connection"] == "close"
            cls = adapter.poolmanager.pool_classes_by_scheme["https"].ConnectionCls
            conn = cls(paths.PORTAL, port=443)
            conn.sock = SimpleNamespace(getsockname=lambda: (self.wire_source, 9876),
                                        getpeername=lambda: (self.wire_peer, 443))
            conn.send(("GET " + request.path_url + " HTTP/1.1\r\n\r\n").encode("ascii"))
        if q["action"] == "logout":
            assert guarded and set(q) == {"action", "ip", "username", "ac_id", "callback"}
            assert self.state.journal.load().campus == "logout"
            self.record("logout")
            self.clock.sleep(self.portal_delay)
            if self.logout not in ("still", "unknown", "crash", "limited"):
                self.online = False
            if self.on_logout:
                self.on_logout()
            if self.logout == "crash":
                raise HardStop
            if self.logout == "limited":
                return response("", 429)
            if self.logout in ("unknown", "lost"):
                raise requests.ReadTimeout("fixture-private")
            return response({"error": "ok"})
        assert q["action"] == "login" and q["password"].startswith("{MD5}")
        assert guarded and guarded.used
        if ordinary or self.state.journal.record.extra == "sent":
            if not ordinary:
                assert self.state.journal.load().extra == "sent"
            self.record("refresh" if self.online else "ordinary")
            self.clock.sleep(self.portal_delay)
            if not self.online:
                self.online = True
                self.direct = self.app = "ok"
                self.login_time += 1
            if self.after_ordinary:
                self.after_ordinary()
            return response(self.ordinary)
        assert self.state.journal.load().campus == "login" and not self.online
        self.record("login")
        self.clock.sleep(self.portal_delay)
        if self.login == "crash":
            raise HardStop
        if self.login == "limited":
            return response("", 429)
        if self.login not in ("rejected", "still", "lost-no-effect"):
            self.online = True
            if self.login != "stale":
                self.login_time += 10
            if self.login != "no-internet":
                self.direct = self.app = "ok"
        if self.after_login:
            self.after_login()
        if self.login.startswith("lost"):
            raise requests.Timeout("fixture-private")
        if self.login == "rejected":
            return response({"error": "login_error", "error_msg": "invalid password fixture-private"})
        return response(self.paired)
