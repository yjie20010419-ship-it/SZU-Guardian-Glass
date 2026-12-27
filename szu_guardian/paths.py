"""Fresh domestic checks on two paths. Never send portal credentials on the app path."""
from __future__ import annotations

import fnmatch
import ipaddress
from math import ceil
import re
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
from urllib.parse import urlsplit

import requests

from .direct_network import DirectNetworkError, DirectRoute, FAKE_IP_NETWORK, _resolving_connection
from .windows_state import exit_watch

MS_HOST = "www.msftconnecttest.com"
DOMESTIC = ("connectivitycheck.platform.hicloud.com", "wifi.vivo.com.cn")
PORTAL = "net.szu.edu.cn"
DORMITORY_LOGIN_URL = "http://172.30.255.42:801/eportal/portal/login/"
# The optional last-chance veto has to fit two consecutive application
# connects and one header read, even when the physical probes run in parallel.
VETO_CONNECT = 0.40
VETO_READ = 0.50
VETO_BUDGET = 2 * VETO_CONNECT + VETO_READ + 0.12


class Quality(Enum):
    UP = "通过"
    DOWN = "全断"
    PARTIAL = "部分可达"
    UNKNOWN = "未确认"
    PROXY_ERROR = "代理异常"
    TEACHING = "教学区入口"
    DORM = "宿舍区入口"


def portal_hint(location):
    """Identify only a known destination. Never use Location as a login URL."""
    if location._replace(query="", fragment="").geturl() == DORMITORY_LOGIN_URL:
        return Quality.DORM
    if (location.scheme in ("http", "https") and location.hostname == PORTAL
            and location.username is location.password is None
            and location.port in (None, 443 if location.scheme == "https" else 80)):
        return Quality.TEACHING
    return Quality.UNKNOWN


@dataclass(frozen=True)
class Routing:
    """Effective Windows routing. Fields are in memory only."""
    physical: int
    portal: str = field(repr=False)
    proxy_port: int = 0
    tunnel: int = 0
    app_interfaces: tuple[int, ...] = ()
    # Captures changes to the original user preferences, not labels in logs.
    bypass: tuple[str, ...] = field(default=(), repr=False)
    owner: tuple = field(default=(), repr=False)
    # Captured separately because int subclasses compare/print by index.
    # astuple() includes this in the per-transaction opaque binding.
    tunnel_binding: tuple = field(init=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, "tunnel_binding", getattr(self.tunnel, "binding", ()) if self.tunnel else ())

    @property
    def verified(self):
        return self.native or bool(self.intercepted and self.owner and self.app_interfaces)

    @property
    def intercepted(self):
        return bool(self.proxy_port or self.tunnel)

    @property
    def proxy_by_name(self):
        # A verified manual HTTP proxy can resolve the target on its
        # own. This permits a diagnostic, never a campus action by itself.
        return bool(self.proxy_port and self.owner and all(self.proxy_for(h) for h in DOMESTIC))

    @property
    def native(self):
        return not self.intercepted and self.app_interfaces == (self.physical,)

    def proxy_for(self, host: str) -> int:
        if self.proxy_port and not any(fnmatch.fnmatchcase(host, rule) for rule in self.bypass):
            return self.proxy_port
        return 0


@dataclass(frozen=True)
class Diagnosis:
    direct: Quality
    app: Quality
    routing: Routing | None = None

    @property
    def good(self):
        return self.direct is self.app is Quality.UP

    @property
    def verified_up(self):
        return bool(self.good and self.routing and self.routing.verified)

    @property
    def partial_state(self):
        if self.direct is Quality.UP and self.app is not Quality.UP:
            return "direct_only"
        if self.app is Quality.UP and self.direct is not Quality.UP:
            return "app_only"
        return ""

    @property
    def down(self):
        # A verified local proxy may return an explicit gateway error for
        # every target instead of a timeout. Only the separate, physical
        # path can supply evidence of a campus outage.
        return bool(self.routing and self.routing.verified and self.direct is Quality.DOWN
                    and (self.app is Quality.DOWN or self.app is Quality.PROXY_ERROR
                         and self.routing.intercepted))

    def ordinary_outage(self, dormitory):
        """Keep each portal separate from a silent target and a live path."""
        if not self.routing or not self.routing.verified:
            return False
        if dormitory:
            # A precise ePortal redirect was already required on the bound
            # entry check. In region mode DOWN means only timeouts. A silent
            # path does not contradict an exact redirect on the other one.
            allowed = (Quality.DORM, Quality.DOWN)
            return self.direct in allowed and self.app in allowed
        return (self.direct in (Quality.DOWN, Quality.TEACHING)
                and (self.app in (Quality.DOWN, Quality.TEACHING)
                     or self.app is Quality.PROXY_ERROR and self.routing.intercepted))

    @property
    def proxy_fault(self):
        return (self.routing is not None and self.routing.intercepted
                and self.direct is Quality.UP
                and self.app in (Quality.DOWN, Quality.PROXY_ERROR))

    def label(self):
        return f"国内直连{self.direct.value}，应用路径{self.app.value}"


def windows_proxy() -> tuple[int, tuple[str, ...]]:
    """Read the current manual WinINET setting. Never use PAC, proxy auth or .netrc."""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                        r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
        def read(name, default):
            try:
                return winreg.QueryValueEx(key, name)[0]
            except FileNotFoundError:
                return default
        if read("AutoConfigURL", ""):
            raise DirectNetworkError("自动代理脚本无法独立核验")
        enabled = read("ProxyEnable", 0)
        if enabled == 0:
            return 0, ()
        server = str(read("ProxyServer", "")).strip()
        match = re.fullmatch(r"(?:http://)?(?:127\.0\.0\.1|localhost):([1-9]\d{0,4})", server, re.I)
        if enabled != 1 or not match or int(match[1]) > 65535:
            raise DirectNetworkError("系统代理入口不明确")
        bypass = tuple(x.strip().lower() for x in str(read("ProxyOverride", "")).split(";") if x.strip())
        if any("@" in item or "://" in item or "/" in item for item in bypass):
            raise DirectNetworkError("无法核对应用代理例外")
        return int(match[1]), bypass


def _app_addresses(host) -> tuple[str, ...]:
    rows = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not rows:
        raise DirectNetworkError("应用 DNS 未返回地址")
    return tuple(dict.fromkeys(row[4][0] for row in rows))


def inspect_routing(route: DirectRoute) -> Routing:
    """Require a physical, unambiguous gateway to the fixed authentication host."""
    from .windows_state import best_route, tun_index, single_adapter
    adapter = route.adapter
    if (sys.platform != "win32" or not adapter or not adapter.usable or not adapter.identity
            or len(adapter.mac) != 6 or not any(adapter.mac) or not single_adapter(adapter)):
        raise DirectNetworkError("无法确认唯一物理网卡")
    portal = route.resolve(PORTAL)[0]
    if best_route(portal, route.source_ip, adapter.if_index) != (adapter.if_index, adapter.gateway):
        raise DirectNetworkError("认证路由或网关已改变")
    for host in DOMESTIC:
        route.public_answers(host)
    port, bypass = windows_proxy()
    tunnel = tun_index()
    interfaces = set()
    missing_dns = False
    incident = exit_watch.get()
    for host in DOMESTIC:
        if incident:
            # Consume this answer and this GetBestRoute2 result, including
            # IPv6 next hops. A later resolve cannot erase a conflicting read.
            try:
                interfaces.update(incident.routes.observe(route, tunnel, host, before=not incident.terminated))
            except (OSError, TypeError, ValueError, AttributeError):
                incident.revoked = incident.revoked or "新目标、网关或应用出口无法核实，停止追加恢复"
                raise DirectNetworkError(incident.revoked) from None
            continue
        try:
            answers = _app_addresses(host)
        except OSError:
            if not port:
                raise
            missing_dns = True
            continue
        for answer in answers:
            ip = ipaddress.ip_address(answer)
            if ip.version == 6:
                # Requests also tries IPv6 on the application path. A working
                # AAAA will veto an outage. Private answers cannot prove it.
                if not ip.is_global:
                    raise DirectNetworkError("应用 IPv6 解析异常")
                continue
            if (not ip.is_global and not (tunnel and ip in FAKE_IP_NETWORK)) or ip.is_multicast:
                raise DirectNetworkError("应用 DNS 解析异常")
            interface = best_route(answer)[0]
            if not interface or ip in FAKE_IP_NETWORK and interface != tunnel:
                raise DirectNetworkError("应用虚拟地址未走已确认的虚拟网卡")
            interfaces.add(interface)
    if (not interfaces and not missing_dns) or not interfaces <= {adapter.if_index, tunnel}:
        raise DirectNetworkError("应用出口不明确")
    if missing_dns:
        # Missing local resolution must veto the campus action, including
        # when every new request through a verified proxy also fails.
        interfaces.clear()
    from .flclash import proxy_identity
    routing = Routing(adapter.if_index, portal, port, tunnel, tuple(sorted(interfaces)), bypass,
                      proxy_identity(port, tunnel))
    if routing.intercepted and not routing.owner:
        raise DirectNetworkError("无法核对代理或虚拟网卡归属")
    if port and any(not routing.proxy_for(host) for host in DOMESTIC):
        raise DirectNetworkError("国内目标绕开了系统代理，无法判断接管状态")
    if not port and tunnel and tunnel not in interfaces:
        raise DirectNetworkError("虚拟网卡存在，但应用出口不一致")
    return routing


def _observe_headers(session, url, proxy, app_address=None, deadline=None):
    """Remember a parsed status if the remaining headers time out.

    Requests normally exposes an identical ReadTimeout with or without
    an HTTP status line. Install the observer on this fresh pool only.
    Preserve the adapter's source binding, DNS, proxy and TLS classes.
    """
    adapter = session.get_adapter(url)
    manager = adapter.proxy_manager_for(proxy) if proxy else adapter.poolmanager
    scheme = urlsplit(url).scheme
    pool = manager.pool_classes_by_scheme[scheme]
    connection = pool.ConnectionCls
    if app_address is not None:
        # Only select the TCP address. Use the standard unbound adapter,
        # route, Host, SNI, certificate verification and response parser.
        if proxy:
            raise DirectNetworkError("不能绕过应用代理")
        connection = _resolving_connection(connection, lambda _: app_address)
    partial = []

    class ProbeResponse(connection.response_class):
        def begin(self):
            try:
                return super().begin()
            except TimeoutError:
                if isinstance(self.status, int):
                    partial.append(self.status)
                raise

    class ProbeConnection(connection):
        response_class = ProbeResponse

        def getresponse(self):
            # urllib3 resets the read timeout after connection setup. For
            # the optional exit veto, share one slot between both phases.
            if deadline is not None:
                self.timeout = min(self.timeout, max(.001, deadline - time.monotonic()))
            return super().getresponse()

    local = type("ProbePool", (pool,), {"ConnectionCls": ProbeConnection})
    manager.pool_classes_by_scheme = {**manager.pool_classes_by_scheme, scheme: local}
    return partial


def _one(route: DirectRoute, routing: Routing, host: str, *, direct: bool, tls: bool,
         veto_timeout: float | None = None, exit_veto=False, app_address=None, slot=None, regions=False):
    # New socket, DNS and headers on each check. A long-lived connection
    # can survive a FlClash pause. It cannot certify the new path.
    deadline = time.monotonic() + slot if slot is not None else None
    suffix = "/connecttest.txt" if host == MS_HOST else "/generate_204"
    url = ("https://" if tls else "http://") + host + suffix
    port = 0 if direct else routing.proxy_for(host)
    timeout = ((2.5, 3.5) if veto_timeout is None else
               (veto_timeout, 0.85 if exit_veto else min(VETO_READ, 2 * veto_timeout)))

    def visit(session):
        session.trust_env = False
        if port:
            session.proxies = {scheme: f"http://127.0.0.1:{port}" for scheme in ("http", "https")}
        partial = _observe_headers(session, url, session.proxies.get("http"), app_address, deadline)
        try:
            with session.get(url, allow_redirects=False, stream=True, timeout=timeout,
                             headers={"Connection": "close", "Cache-Control": "no-store, no-cache"}) as reply:
                if (reply.headers.get("Age", "0").strip() != "0"
                        or "hit" in reply.headers.get("X-Cache", "").casefold()):
                    return Quality.UNKNOWN
                if host == MS_HOST and reply.status_code == 200:
                    # Even an unexpected page is a veto; don't read an
                    # untrusted or potentially endless response body here.
                    return Quality.UNKNOWN
                if host != MS_HOST and reply.status_code == 204 and reply.headers.get("Content-Length", "0") == "0":
                    return Quality.UP
                if not tls and 300 <= reply.status_code < 400:
                    link = urlsplit(reply.headers.get("Location", ""))
                    if regions:
                        return portal_hint(link)
                    if link.hostname == PORTAL and link.scheme in ("http", "https"):
                        return Quality.DOWN
                if port and reply.status_code in (502, 503, 504):
                    return Quality.PROXY_ERROR
                return Quality.UNKNOWN
        except (requests.RequestException, OSError, ValueError) as exc:
            if partial:
                # A 204 status on its own cannot verify usable access,
                # but it can suspend a pending action for a fresh check.
                return Quality.PARTIAL if host != MS_HOST and 204 in partial else Quality.UNKNOWN
            if isinstance(exc, requests.Timeout):
                # A short check can only veto. A timeout adds no outage evidence.
                return Quality.DOWN if veto_timeout is None else None
            if port and isinstance(exc, requests.exceptions.ProxyError):
                return Quality.PROXY_ERROR
            return Quality.UNKNOWN

    if not direct:
        with requests.Session() as session:
            return visit(session)
    outcomes = route.each_public(host, visit)
    if Quality.UP in outcomes:
        return Quality.UP
    if Quality.PARTIAL in outcomes:
        return Quality.PARTIAL
    if Quality.UNKNOWN in outcomes:
        return Quality.UNKNOWN
    if None in outcomes:
        return None
    if regions:
        return _region_outcome(outcomes)
    return Quality.DOWN if all(answer is Quality.DOWN for answer in outcomes) else Quality.UNKNOWN


def _targets(routing, host, direct):
    # Capture on the caller thread, before dispatch to an isolated worker.
    # A manual proxy still resolves the remote host; never bypass it.
    incident = exit_watch.get()
    if not incident or direct or routing.proxy_for(host):
        return None
    addresses = incident.routes.application.get(host)
    if not addresses:
        incident.revoked = "缺少已核实的应用目标，停止追加恢复"
        raise DirectNetworkError(incident.revoked)
    return addresses


def _provider(route, routing, host, direct, addresses=None):
    secure = _one(route, routing, host, direct=direct, tls=True, app_address=addresses)
    if secure is Quality.UP:
        return [secure]
    return [secure, _one(route, routing, host, direct=direct, tls=False, app_address=addresses)]


def _quality(responses):
    if all(x is Quality.UP for x in responses) and len(responses) == len(DOMESTIC):
        return Quality.UP
    if Quality.UP in responses:
        return Quality.PARTIAL
    if all(x is Quality.DOWN for x in responses):
        return Quality.DOWN
    if Quality.PROXY_ERROR in responses and Quality.UNKNOWN not in responses:
        return Quality.PROXY_ERROR
    return Quality.UNKNOWN


def probe(route: DirectRoute, routing: Routing, *, direct: bool) -> Quality:
    return _quality([result for host in DOMESTIC
                     for result in _provider(route, routing, host, direct, _targets(routing, host, direct))])


def _region_outcome(responses):
    # A silent DNS alternative is neutral. Never collapse competing
    # redirects, an unfamiliar answer or a reachable site to a failure.
    if not responses:
        return Quality.UNKNOWN
    heard = set(responses) - {Quality.DOWN}
    if Quality.PARTIAL in heard:
        return Quality.PARTIAL
    if heard & {Quality.TEACHING, Quality.DORM}:
        if Quality.UP in heard:
            return Quality.PARTIAL
        return heard.pop() if len(heard) == 1 else Quality.UNKNOWN
    return _quality(responses)


def _both_paths(route, routing, *, outage=False, regions=False):
    # A separate bounded task per path/provider. Each owns its connections.
    # A slow proxy must not serialize or suppress physical evidence.
    if outage:
        # Only after all direct checks failed. The same eight probes as
        # sequential fallback, with a dedicated socket per attempt. In
        # healthy rounds HTTPS success still avoids the extra requests.
        with ThreadPoolExecutor(max_workers=4 * len(DOMESTIC), thread_name_prefix="guardian-web") as pool:
            work = {(direct, host, tls): pool.submit(_one, route, routing, host, direct=direct, tls=tls,
                                                     regions=regions, app_address=_targets(routing, host, direct))
                    for host in DOMESTIC for direct in (True, False) for tls in (True, False)}
            def outcomes(direct):
                for host in DOMESTIC:
                    secure = work[direct, host, True].result()
                    plain = work[direct, host, False].result()
                    yield secure
                    if secure is not Quality.UP:
                        yield plain
            reduce_path = _region_outcome if regions else _quality
            return tuple(reduce_path(list(outcomes(direct))) for direct in (True, False))
    with ThreadPoolExecutor(max_workers=2 * len(DOMESTIC), thread_name_prefix="guardian-web") as pool:
        work = {direct: [pool.submit(_provider, route, routing, host, direct,
                                     _targets(routing, host, direct)) for host in DOMESTIC]
                for direct in (True, False)}
        return tuple(_quality([quality for future in work[direct] for quality in future.result()])
                     for direct in (True, False))


def _wire_samples(route, expected, offline, veto_timeout=None):
    start = time.monotonic()
    if veto_timeout is None:
        route.validate_campus((MS_HOST, *DOMESTIC))
    elif not route.current() or not route.fresh_answers(DOMESTIC):
        raise DirectNetworkError("末次复核出口已变化或解析过期")
    routing = inspect_routing(route)
    if routing != expected.routing or not routing.verified:
        raise DirectNetworkError("末次复核出口已变化")
    variants = [(host, direct, tls) for host in DOMESTIC for direct in (True, False) for tls in (True, False)]
    if not offline:
        variants.append((MS_HOST, True, False))
    # All names were freshly resolved above. DirectRoute.session uses the
    # existing pinned answers. Each worker owns its own sockets and headers.
    with ThreadPoolExecutor(max_workers=len(variants), thread_name_prefix="guardian-path") as pool:
        work = [(direct, pool.submit(_one, route, routing, host, direct=direct, tls=tls,
                                     veto_timeout=veto_timeout, app_address=_targets(routing, host, direct)))
                for host, direct, tls in variants]
        answers = [(direct, future.result()) for direct, future in work]
    if not route.current() or inspect_routing(route) != routing or not 0 <= time.monotonic() - start <= 20:
        raise DirectNetworkError("末次复核网络变化或超时")
    return answers


def _expected_failure(direct, outcome, expected):
    return (outcome is Quality.DOWN or not direct and expected.routing.intercepted
            and outcome is expected.app is Quality.PROXY_ERROR)


def final_paths(route: DirectRoute, expected: Diagnosis, *, offline: bool) -> bool:
    """Require a complete, new observation on the original physical route.

    Once confirmed offline, a captive site's TLS failure is no reason to
    strand the user. A new usable domestic path still suspends the pair.
    """
    answers = _wire_samples(route, expected, offline)
    if offline:
        return not any(outcome in (Quality.UP, Quality.PARTIAL) for _, outcome in answers)
    return all(_expected_failure(direct, outcome, expected) for direct, outcome in answers)


@dataclass(frozen=True)
class AppWindow:
    old: Routing
    application: dict = field(repr=False)
    deadline: float


def application_returned(route: DirectRoute, routes: AppWindow) -> bool | None:
    """A bounded app-only recovery veto after the full two-path measurement."""
    if not route.current() or not route.fresh_answers(DOMESTIC):
        return True
    # urllib3 otherwise applies the connect timeout once per A/AAAA
    # answer in series. Do not cut the tail off the application's DNS list.
    # Respect a manual proxy's own resolution. A timeout here is never a
    # replacement for the preceding complete multi-site outage evidence.
    # The caller has just validated these system DNS answers, their
    # interfaces and next hops. Recheck those routes at the action boundary.
    expected = routes.old
    jobs = []
    for host in DOMESTIC:
        targets = (None,) if expected.proxy_for(host) else routes.application.get(host)
        if not targets or len(targets) > 16:
            return True
        jobs.extend((host, tls, address) for address in targets for tls in (True, False))
    # Budget *all* waves after the portal read, including TCP setup and
    # header wait. Reserve headroom for the joins. Never truncate a DNS
    # answer or treat an unfinished batch as evidence of a failed path.
    available = routes.deadline - time.monotonic() - .15
    waves = int(available / .74)
    if waves < 1:
        return None
    workers = min(len(jobs), max(12, ceil(len(jobs) / waves)))
    if workers > 32:
        return None
    slot = available / ceil(len(jobs) / workers)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="guardian-app") as pool:
        work = [pool.submit(_one, route, expected, host, direct=False, tls=tls, app_address=address,
                            veto_timeout=VETO_CONNECT, exit_veto=True, slot=slot) for host, tls, address in jobs]
        observations = [job.result() for job in work]
    if not route.current() or any(result not in (None, Quality.DOWN, Quality.PROXY_ERROR)
                                  for result in observations):
        return True
    return False if time.monotonic() <= routes.deadline else None


def recovery_seen(route: DirectRoute, expected: Diagnosis, *, offline: bool, timeout: float) -> bool:
    """An extra veto after a slow last identity read, never outage evidence.

    Reuse only the just-verified addresses. All sessions and sockets are
    new. Join all workers before the following checks. None means there
    was no answer within the shorter timeout, not that a path is down.
    """
    if not 0 < timeout <= VETO_CONNECT:
        raise DirectNetworkError("复核时间不足")
    for direct, outcome in _wire_samples(route, expected, offline, timeout):
        if outcome in (Quality.UP, Quality.PARTIAL):
            return True
        if outcome is not None and not offline and not _expected_failure(direct, outcome, expected):
            return True
    return False


def diagnose(route: DirectRoute, *, outage=False, regions=False) -> Diagnosis:
    begin = time.monotonic()
    try:
        route.validate_campus(DOMESTIC)
        before = inspect_routing(route)
        direct, app = _both_paths(route, before, outage=outage, regions=regions)
        if route.current() and inspect_routing(route) == before and 0 <= time.monotonic() - begin <= 45:
            return Diagnosis(direct, app, before)
    except (OSError, ValueError, AttributeError, requests.RequestException):
        pass
    return Diagnosis(Quality.UNKNOWN, Quality.UNKNOWN)
