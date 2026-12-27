from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Callable
from urllib.parse import urlsplit

import requests
from urllib3.exceptions import HTTPError as TransportError

from .direct_network import DirectNetworkError, DirectRoute
from .models import (
    AppConfig,
    ZONE_AUTO,
    ZONE_DORMITORY,
    ZONE_OFFICE,
)
from .paths import DORMITORY_LOGIN_URL, Quality, portal_hint
from .recovery import Recovery
from .srun import LoginRefused, RateLimited, SrunClient, SrunStatus, UnsafeLogin, _check_http_limit, login_reply
from .safety import ProtectionError


MICROSOFT_CHECK_URL = "http://www.msftconnecttest.com/connecttest.txt"
MICROSOFT_CHECK_TEXT = "Microsoft Connect Test"


@dataclass(frozen=True, slots=True)
class Probe:
    """A connectivity-check endpoint and the exact answer it must give.

    A captive portal answers these with a redirect or its own page, so only
    the exact status (and text, where given) proves the internet is reachable.
    """

    name: str
    url: str
    status: int
    text: str | None = None


# Three independent providers; the internet counts as reachable when at least
# two answer correctly.  If each probe fails spuriously with probability p,
# requiring all of two misreports an outage with ≈2p, while "2 of 3" needs two
# simultaneous failures: 3p²(1-p) + p³ ≈ 3p² (p = 1% → 2% vs 0.03%).
PROBES = (
    Probe("微软", MICROSOFT_CHECK_URL, 200, MICROSOFT_CHECK_TEXT),
    Probe("华为", "http://connectivitycheck.platform.hicloud.com/generate_204", 204),
    Probe("vivo", "http://wifi.vivo.com.cn/generate_204", 204),
)
PROBES_REQUIRED = 2
PROBE_HOSTS = tuple(urlsplit(probe.url).hostname for probe in PROBES)
# An HTTP-only block is not a general outage. Both of these same hosts
# also return 204 over certificate-verified HTTPS on the deployed network.
HTTPS_PROBES = tuple(
    replace(probe, url=probe.url.replace("http://", "https://", 1))
    for probe in PROBES[1:]
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/124 Safari/537.36"
    )
}

ProgressCallback = Callable[[str], None]


@dataclass(frozen=True, slots=True)
class _ProbeReply:
    status_code: int
    headers: dict[str, str]
    text: str = ""


@dataclass(frozen=True, slots=True)
class ConnectionResult:
    connected: bool
    message: str
    latency_ms: int | None = None
    # True when this check had to log in again to bring the network back.
    reconnected: bool = False
    # A login was attempted. Explicit refusals must not trigger UU recovery.
    login_attempted: bool = False
    # Diagnostic lines (server status, online devices) for the local log.
    notes: tuple[str, ...] = ()
    all_unreachable: bool = False
    dormitory_portal: bool = False
    check_uu: bool = True
    app_state: str = ""
    dormitory_only: bool = False  # a specific portal, no success or competing response


class _PostReleaseVeto(Exception):
    """Return a fresh read-only decision from the first-byte callback."""

    def __init__(self, decision):
        super().__init__("复核未确认新的独立掉线")
        self.decision = decision


def _format_time(timestamp: int | None) -> str:
    if not timestamp:
        return ""
    return time.strftime("%H:%M:%S", time.localtime(timestamp))


def describe_devices(status: SrunStatus) -> str:
    # Neither IPs nor arbitrary device names from a server belong in the log.
    own = sum(bool(device.ip) and device.ip == status.online_ip for device in status.devices)
    text = f"账号在线设备 {len(status.devices)} 台，当前地址匹配 {own} 台"
    login_time = _format_time(status.login_time)
    if login_time:
        text += f"；本机本次登录于 {login_time}"
    return text


def _new_direct_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    session.headers.update(HEADERS)
    return session


def _parse_jsonp_object(text: str) -> dict[str, object]:
    match = re.search(r"^[^(]*\((.*)\)\s*;?\s*$", text.strip(), re.DOTALL)
    if not match:
        raise ConnectionError("宿舍区认证服务器返回了无法识别的数据")
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise ConnectionError("宿舍区认证服务器返回了无效 JSON") from exc
    if not isinstance(payload, dict):
        raise ConnectionError("宿舍区认证响应格式不正确")
    return payload


class NetworkClient:
    def __init__(
        self,
        session: requests.Session | None = None,
        portal_session: requests.Session | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        verify_delays: tuple[float, ...] = (2.0, 4.0, 8.0),
        recovery: Recovery | None = None,
        cancelled: Callable[[], bool] = lambda: False,
    ):
        self.session = session or _new_direct_session()
        self.portal_session = portal_session or (
            session if session is not None else _new_direct_session()
        )
        for active_session in {id(self.session): self.session, id(self.portal_session): self.portal_session}.values():
            active_session.trust_env = False
            active_session.headers.update(HEADERS)
        self.sleeper = sleeper
        self.verify_delays = verify_delays
        self.recovery = recovery or Recovery()
        self.cancelled = cancelled
        self._submitted = False
        self._duplicate_code = False
        self._refresh_since = None
        self._settings = None
        self._released_login = None
        self.protection = None  # Installed once by the production MonitorController.
        self._allow_direct_setup = session is None and portal_session is None
        self.direct_route: DirectRoute | None = None
        self._last_device_summary: str | None = None

    def _configure_direct(self, enabled: bool) -> None:
        if not self._allow_direct_setup:
            return
        if not enabled:
            if self.direct_route:
                self.session.close()
                self.portal_session.close()
                self.direct_route = None
                self.session = _new_direct_session()
                self.portal_session = _new_direct_session()
            return
        if self.direct_route:
            if self.direct_route.current():
                return
            self.recovery.reset_evidence()
            self.direct_route = None
        self.direct_route = DirectRoute.discover()
        self._fresh_sessions()

    def _fresh_sessions(self) -> None:
        if not self.direct_route or not self._allow_direct_setup:
            return
        self.session.close()
        self.portal_session.close()
        self.session = self.direct_route.session()
        self.portal_session = self.direct_route.session()
        self.session.headers.update(HEADERS)
        self.portal_session.headers.update(HEADERS)

    def _get_check_target(self, url: str) -> requests.Response | _ProbeReply:
        # Never follow redirects: a captive portal answers with one.  In
        # direct mode the session resolves names through the campus adapter.
        if not self._allow_direct_setup or not isinstance(self.direct_route, DirectRoute):
            return self.session.get(url, timeout=(3, 5), allow_redirects=False)

        def visit(session):
            response = None
            try:
                response = session.get(url, timeout=(3, 5), allow_redirects=False, stream=True,
                                       headers={**HEADERS, "Connection": "close", "Accept-Encoding": "identity",
                                                "Cache-Control": "no-store, no-cache"})
                if (response.headers.get("Age", "0").strip() != "0"
                        or "hit" in response.headers.get("X-Cache", "").casefold()):
                    return "unknown", None
                token = ""
                if url == MICROSOFT_CHECK_URL and response.status_code == 200:
                    # Never download an arbitrary page returned by a hotspot.
                    raw = getattr(response, "raw", None)
                    token = (raw.read(80).decode("ascii") if raw is not None else response.text)
                    if len(token) >= 80:
                        return "unknown", None
                reply = _ProbeReply(response.status_code, {"Location": response.headers.get("Location", "")}, token)
                if ((url == MICROSOFT_CHECK_URL and reply.status_code == 200
                        and reply.text.strip() == MICROSOFT_CHECK_TEXT)
                        or (url != MICROSOFT_CHECK_URL and reply.status_code == 204)):
                    return "passed", reply
                if 300 <= reply.status_code < 400:
                    kind = portal_hint(urlsplit(reply.headers["Location"]))
                    if kind in (Quality.DORM, Quality.TEACHING):
                        return kind, reply
                return "other", reply
            except requests.Timeout:
                return "timeout", None
            except (requests.RequestException, ValueError, OSError, TransportError):
                return "unknown", None
            finally:
                if getattr(response, "raw", None) is not None:
                    response.close()

        answers = self.direct_route.each_public(urlsplit(url).hostname, visit)
        # Any trustworthy success wins. Unclear answers beat a timeout
        # or portal redirect, preventing a false "every route is down".
        kinds = {kind for kind, _ in answers}
        if "passed" not in kinds and {Quality.DORM, Quality.TEACHING} <= kinds:
            raise requests.ConnectionError("同一站点出现不同认证入口")
        for kind in ("passed", "unknown", "other", Quality.DORM, Quality.TEACHING):
            for result, response in answers:
                if result == kind:
                    if response is None:
                        raise requests.ConnectionError("目标状态未确认")
                    return response
        raise requests.ConnectTimeout("本轮全部直连地址超时")

    def _probe_replies(self, passed):
        def fetch(probe):
            try:
                return self._get_check_target(probe.url)
            except (OSError, ValueError) as error:
                return error

        if not (self.recovery.fast and self._allow_direct_setup and isinstance(self.direct_route, DirectRoute)):
            for probe in (*PROBES, *HTTPS_PROBES):
                if probe.name not in passed:
                    yield probe, fetch(probe)
            return

        # The normal round starts just three independent providers. Once
        # all addresses are pinned, outage rechecks can also overlap the
        # two HTTPS fallbacks without concurrent resolution of a name.
        if self.recovery.count and not self.direct_route.fresh_answers(PROBE_HOSTS):
            # A new monitor cycle discovers a fresh physical route. Warm the
            # three hostnames once, so HTTPS need not wait for all HTTP
            # timeouts. An unresolved name falls back to isolated batches.
            for host in PROBE_HOSTS:
                if self.cancelled():
                    break
                try:
                    self.direct_route.resolve(host)
                except (OSError, ValueError):
                    continue
        simultaneous = self.recovery.count and self.direct_route.fresh_answers(PROBE_HOSTS)
        batches = ((*PROBES, *HTTPS_PROBES),) if simultaneous else (PROBES, HTTPS_PROBES)
        initial = self.cancelled()
        for batch in batches:
            targets = [item for item in batch if item.name not in passed]
            if not targets or not initial and self.cancelled():
                break
            with ThreadPoolExecutor(max_workers=len(targets), thread_name_prefix="guardian-direct") as pool:
                results = list(pool.map(fetch, targets))
            # No pending worker can complete or change this result later.
            yield from zip(targets, results)

    def check_connection(self) -> ConnectionResult:
        started = time.perf_counter()
        begin = self.recovery.clock()
        errors: list[str] = []
        passed: set[str] = set()
        unreachable = 0
        dormitory_portal = False
        clear_dorm = timeouts = 0
        for probe, response in self._probe_replies(passed):
            if self.recovery.fast and not 0 <= self.recovery.clock() - begin <= 20:
                return ConnectionResult(False, "直连复测超时，等待下一轮", check_uu=False)
            if probe.name in passed:
                continue
            label = probe.name + (" HTTPS" if probe.url.startswith("https:") else "")
            try:
                if isinstance(response, Exception):
                    raise response
                if response.status_code == probe.status and (
                    probe.text is None or probe.text == response.text.strip()
                ):
                    passed.add(probe.name)
                else:
                    errors.append(f"{label}返回 {response.status_code}")
                    if 300 <= response.status_code < 400:
                        location = urlsplit(response.headers.get("Location", ""))
                        hint = portal_hint(location)
                        if hint is Quality.TEACHING:
                            unreachable += 1
                        if location.hostname == "172.30.255.42":
                            dormitory_portal = True
                            if hint is Quality.DORM:
                                clear_dorm += 1
            except (DirectNetworkError, OSError, ValueError) as exc:
                # One failed DNS lookup (or an invalid/oversized answer
                # set) must not suppress evidence from the other providers.
                # It also cannot contribute to an all-down verdict.
                errors.append(f"{label} {type(exc).__name__}")
                if isinstance(exc, requests.Timeout):
                    unreachable += 1
                    timeouts += 1
            if len(passed) >= PROBES_REQUIRED:
                break  # two failures still require checking the third provider

        if len(passed) >= PROBES_REQUIRED:
            latency = round((time.perf_counter() - started) * 1000)
            mode = "（校园网直连）" if self.direct_route else ""
            fallback = "，HTTPS 复核通过" if probe.url.startswith("https:") else ""
            return ConnectionResult(True, f"网络连接正常{mode}{fallback}", latency)

        detail = " / ".join(errors) if errors else "无响应"
        return ConnectionResult(
            False, f"直连外网不可用（{len(passed)}/{len(PROBES)} 通过，{detail}）",
            all_unreachable=unreachable == len(PROBES) + len(HTTPS_PROBES),
            dormitory_portal=dormitory_portal,
            dormitory_only=bool(clear_dorm and clear_dorm + timeouts == len(PROBES) + len(HTTPS_PROBES)),
        )

    def _can_submit(self) -> bool:
        return self._current_route(self.direct_route)

    def _current_route(self, route) -> bool:
        return (
            not self.cancelled() and route is not None and route.current()
            and (not self.protection or self._settings is not None and self.protection.saved(self._settings))
            and (self._refresh_since is None or 0 <= self.recovery.clock() - self._refresh_since <= 45)
        )

    def _mark_submitted(self, after_pin=None) -> None:
        if self._released_login:
            # An ordinary automatic selection or new expiry after a completed
            # exit must still agree with both paths before the first byte.
            status, dormitory = self._released_login
            current = self.check_connection()
            verdict = self.protection.extra.expired_after_release(
                self, self._settings, status, [], current, at_wire=True)
            if verdict is not None:
                raise _PostReleaseVeto(verdict)
            if current.dormitory_only != dormitory:
                raise _PostReleaseVeto(ConnectionResult(
                    False, "认证区域已变化，等待新一轮检测", check_uu=False))
        if self.recovery.journal:
            started = self.recovery.clock()
            self.recovery.pin_submission()
            if (not self._can_submit() or after_pin and not after_pin() or self.cancelled()
                    or not 0 <= self.recovery.clock() - started <= self.recovery.COMMIT_MARGIN):
                raise UnsafeLogin("提交准备过期或已取消")
        self._submitted = True

    def _teaching_srun_client(self, config: AppConfig) -> SrunClient:
        # Real hostname with full TLS verification; in direct mode the
        # portal session resolves it through the campus adapter's DNS.
        return SrunClient(
            config.username,
            config.password,
            session=self.portal_session,
            base_url="https://net.szu.edu.cn",
            expected_ip=self.direct_route.source_ip if self.direct_route else None,
            can_submit=self._can_submit,
            # Production accounting must happen after DNS/TCP/TLS setup,
            # at the same verified GET boundary as a paired transaction.
            before_write=self._mark_submitted if self.recovery.journal else None,
            on_submit=None if self.recovery.journal else self._mark_submitted,
        )

    def _teaching_status(
        self,
        config: AppConfig,
        notes: list[str],
    ) -> SrunStatus | None:
        self._status_timeout = False
        try:
            status = self._teaching_srun_client(config).status()
        except RateLimited as exc:
            self.recovery.defer_auth(exc.seconds)
            notes.append("认证状态查询受限，保留冷却")
            if self.protection:
                raise
            return None
        except requests.Timeout:
            self._status_timeout = True
            notes.append("查询认证状态超时，未确认会话")
            return None
        except UnsafeLogin:
            notes.append("认证服务证书、地址或跳转检查失败，停止认证")
            return None
        except (ConnectionError, requests.RequestException) as exc:
            notes.append(f"查询认证状态失败（{type(exc).__name__}）")
            return None
        if status.online is None:
            notes.append(f"认证服务器返回未知状态：{status.describe()}")
        elif status.online and status.devices:
            summary = describe_devices(status)
            if summary != self._last_device_summary:
                self._last_device_summary = summary
                notes.append(summary)
        return status

    def _teaching_online_status(self, config: AppConfig) -> bool | None:
        status = self._teaching_status(config, [])
        return status.online if status else None

    def _login_dormitory(self, config: AppConfig) -> str:
        if self.recovery.extra_permitted:
            raise ProtectionError("禁止跨区追加登录")
        if not self._can_submit():
            raise UnsafeLogin("无法确认本机网卡，已取消认证")
        params = {"user_account": config.username, "user_password": config.password}
        if self.recovery.journal:
            from .direct_network import eportal_get
            response = eportal_get(self.portal_session, DORMITORY_LOGIN_URL, params,
                                   self.direct_route.source_ip, self._mark_submitted)
        else:
            self._mark_submitted()
            response = self.portal_session.get(DORMITORY_LOGIN_URL, params=params, timeout=(4, 10),
                                               allow_redirects=False)
        _check_http_limit(response)
        if response.status_code in (401, 403):
            raise LoginRefused("宿舍区认证被拒绝")
        if 300 <= response.status_code < 400:
            raise UnsafeLogin("宿舍认证返回跳转，未跟随")
        response.raise_for_status()
        payload = _parse_jsonp_object(response.text)
        _check_http_limit(response, payload)
        reply = login_reply(payload)
        if reply.rejected:
            raise LoginRefused("宿舍区认证被拒绝")
        if reply.already_online:
            return reply.message
        # A successful send, a duplicate or a later working connection does
        # not establish that this login was accepted. Require agreement from
        # the supplied result fields before authorizing a post-login UU check.
        result = payload.get("result")
        positive = result is True or type(result) in (int, str) and result in (1, "1")
        if "result" not in payload:
            positive = str(payload.get("msg", "")).strip().casefold() in ("success", "认证成功")
        neutral = {"", "0", "ok", "e0000"}
        messages = neutral | {"success", "认证成功", "登录成功"}
        for key, value in payload.items():
            name = key.casefold()
            if name in ("msg", "message", "suc_msg", "error_msg", "error", "res", "ecode", "errcode", "code", "result"):
                if name != key or (name != "result" and str(value).strip().casefold() not in
                                   (messages if name in ("msg", "message", "suc_msg") else neutral)):
                    positive = False
        if not positive:
            raise ConnectionError("宿舍区认证未确认")
        self._accepted = True
        return "宿舍区认证服务已接受登录"

    def _login_teaching(self, config: AppConfig) -> str:
        if self.protection and self.recovery.journal.record.extra == "sent":
            extra = self.protection.extra
            if not self.recovery.extra_permitted or not extra.incident:
                raise ProtectionError("未确认追加登录条件")
            # The guard performs its own status reads. Keep them separate
            # from the verified, single-use socket about to send the login.
            with self.direct_route.session() as session:
                service = SrunClient(config.username, config.password, session=session,
                    expected_ip=self.direct_route.source_ip, required_ac=extra.incident.access,
                    can_submit=self._can_submit,
                    before_write=lambda: extra.before_ordinary(self, self._settings, self._extra_refresh))
                result = service.login()
        else:
            result = self._teaching_srun_client(config).login()
        self._duplicate_code = result.duplicate_code
        self._accepted = result.success
        if result.limited:
            raise RateLimited(seconds=result.retry_after)
        if result.rejected:
            raise LoginRefused("教学 / 办公区认证被拒绝")
        if result.already_online:
            return "认证服务返回已在线"
        if not result.success:
            self.recovery.defer_auth()
            raise ConnectionError("教学 / 办公区认证未确认")
        return "教学 / 办公区认证服务已接受登录"

    def send_login(
        self,
        config: AppConfig,
        progress_callback: ProgressCallback | None = None,
    ) -> str:
        zone = config.zone
        if progress_callback:
            zone_name = "宿舍区" if zone == ZONE_DORMITORY else "教学 / 办公区"
            progress_callback(f"正在使用{zone_name}认证…")

        if (self.recovery.extra_permitted or self.recovery.journal
                and self.recovery.journal.record and self.recovery.journal.record.extra == "sent"):
            if (zone != ZONE_OFFICE or not self.protection or not self.recovery.extra_permitted
                    or self.recovery.journal.record.extra != "sent"):
                raise ProtectionError("追加登录未核实原教学区入口")
            return self._login_teaching(config)
        if zone == ZONE_DORMITORY:
            return self._login_dormitory(config)
        if zone in (ZONE_OFFICE, ZONE_AUTO):
            return self._login_teaching(config)
        raise ConnectionError("无法确定校园网区域")

    def ensure_connected(
        self,
        config: AppConfig,
        progress_callback: ProgressCallback | None = None,
    ) -> ConnectionResult:
        state = self.recovery
        if not state.lock.acquire(blocking=False):
            return ConnectionResult(False, "检测已在进行，本轮不重复认证")
        try:
            state.extra_permitted = False
            if state.journal:
                config.validate()
                self._settings = replace(config)
            try:
                state.configure(config.username, config.password, config.zone, config.direct_mode,
                                config.credential_revision, config.relogin)
                self._configure_direct(config.direct_mode)
            except Exception:
                # Even a transient missing physical route or unreadable
                # journal invalidates this in-process one-time authority.
                if self.protection and self.protection.extra.incident:
                    self.protection.extra.cancel()
                raise
            if self.protection and self.protection.extra.incident:
                from .remote_guard import inspection
                from .windows_state import exit_watch
                extra = self.protection.extra
                extra.incident.routes.observed.clear()
                monitored = exit_watch.set(extra.incident)
                watch = inspection.set(extra.observe_system)
                try:
                    result = self._check(config, progress_callback)
                    if extra.incident and extra.incident.revoked:
                        return extra._finish(extra.incident.revoked, list(result.notes))
                    if state.extra_permitted:
                        extra.conclude_poll(result)
                except (OSError, ValueError, ProtectionError, requests.RequestException):
                    if extra.incident and (extra.incident.revoked or extra.book.record.extra in
                                           ("watch", "closing", "cleanup", "retry", "armed", "sent")):
                        return extra._finish(extra.incident.revoked or "未核实当前网络或代理状态", [])
                    raise
                finally:
                    inspection.reset(watch)
                    exit_watch.reset(monitored)
            else:
                result = self._check(config, progress_callback)
            if result.connected and self.direct_route and not self.direct_route.current():
                state.reset_evidence()
                return ConnectionResult(
                    False, "检测或重连失败：测通时物理网卡已变化，重新检测",
                    check_uu=False, notes=result.notes,
                )
            return result
        except RateLimited:
            return ConnectionResult(False, "认证状态查询受限，等待冷却后重评", check_uu=False)
        except ProtectionError as exc:
            state.reset_evidence()
            return ConnectionResult(False, str(exc), check_uu=False)
        except DirectNetworkError as exc:
            state.reset_evidence()
            return ConnectionResult(False, f"校园出口未确认。{exc}。不提交认证", check_uu=False)
        except Exception:
            state.reset_evidence()
            raise
        finally:
            self._refresh_since = self._settings = self._released_login = None
            state.extra_permitted = False
            state.lock.release()

    def _check(self, config: AppConfig, progress: ProgressCallback | None) -> ConnectionResult:
        notes: list[str] = []
        teaching = config.zone in (ZONE_OFFICE, ZONE_AUTO)
        status = self._teaching_status(config, notes) if teaching else None
        if self.protection and self.recovery.journal.record.extra:
            decision = self.protection.extra.check(self, config, status, notes)
            if decision is not None:
                return decision
        if self.protection and teaching and self.recovery.journal.record.campus != "ready":
            return self.protection.reconcile(self, config, status, notes, progress)
        expired = status is not None and status.online is False

        if expired:
            if self.protection:
                self.protection.invalidate()
            # In automatic selection and after a completed extra round an
            # offline portal can outlive domestic recovery. Do not announce
            # or count an outage until the access checks below confirm it.
            self._last_device_summary = None
            self.recovery.reset_evidence()
            spent = self.protection and self.recovery.journal.record.extra == "spent"
            if progress and not spent and not (self.protection and config.zone == ZONE_AUTO):
                progress("检测到校园网认证已失效（not_online_error），正在核实网络…")
            if self.recovery.extra_permitted:
                # This is a continuation of the original verified SRun
                # session. An ePortal redirect must not change this path.
                current = self.check_connection()
                if current.dormitory_portal or not current.all_unreachable or current.connected:
                    return self.protection.extra._finish("接入区域、入口或直连状态有变化，取消追加登录", notes)
                config = replace(config, zone=ZONE_OFFICE)
            elif (spent and config.direct_mode) or (self.protection and config.zone == ZONE_AUTO):
                if not config.direct_mode:
                    self._configure_direct(True)
                current = self.check_connection()
                decision = self.protection.extra.expired_after_release(self, config, status, notes, current)
                if decision is not None:
                    return decision
                self._released_login = status, current.dormitory_only
                if current.dormitory_only:
                    config = replace(config, zone=ZONE_DORMITORY)
                    expired = False
                if progress:
                    progress("复测确认校园网认证已失效，准备普通登录…")
            elif config.zone == ZONE_AUTO:
                # A specific dormitory portal is evidence. An SRun
                # rejection, certificate failure or timeout is not.
                current = self.check_connection()
                if current.dormitory_only:
                    config = replace(config, zone=ZONE_DORMITORY)
                    expired = False
                elif not current.all_unreachable:
                    return replace(current, check_uu=False)
        else:
            current = self.check_connection()
            if self.protection and self.recovery.extra_permitted and current.dormitory_portal:
                return self.protection.extra._finish("发现其他区域认证入口，停止追加恢复", notes)
            if self.protection and teaching:
                decision = self.protection.assess(self, config, status, current, notes, progress)
                if decision is not None:
                    return decision
                if self.protection.report is None:
                    # No verified local teaching session, or forced binding
                    # disabled. A successful ordinary check may bypass the
                    # system proxy. Measure availability without authenticating.
                    self.recovery.reset_evidence()
                    if current.all_unreachable and status and status.online and len(status.devices) > 1:
                        notes.append("账号有其他设备在线，本轮只复测国内访问，不提交认证")
                    decision = self._access_guard(notes, connected=current.connected)
                    if decision is not None:
                        return decision
                    return self._healthy(replace(current, check_uu=False), notes)
            if current.connected:
                if not teaching and self.protection:
                    partial = self._access_guard(notes, connected=True)
                    if partial is not None:
                        return partial
                return self._healthy(replace(
                    current, check_uu=not teaching or not self._owner_problem(status)
                ), notes)
            if status and status.online:
                return self._online_outage(config, status, current, notes, progress)
            self.recovery.reset_evidence()
            if config.zone != ZONE_DORMITORY:
                return self._skip(current, notes, "无法确认认证状态")
            if not (current.dormitory_portal or current.all_unreachable):
                if self.protection:
                    # A partial or unreadable entry probe cannot authorize
                    # ePortal. Check actual access without scheduling UU.
                    return self._access_guard(notes, connected=False)
                return self._skip(current, notes, "未确认宿舍认证入口或整体断网")

        # Legacy explicit offline login still goes first, but a failed
        # request, untrusted DNS or a foreign gateway is not an expired login.
        if not config.direct_mode and self._allow_direct_setup:
            self._configure_direct(True)
            if expired:
                status = self._teaching_status(config, notes)
                if status is None or status.online is not False:
                    return ConnectionResult(False, "直连复核未确认认证已失效，不提交认证", notes=tuple(notes))
        if not self.direct_route:
            return ConnectionResult(False, "无法确认物理网卡，不提交认证", notes=tuple(notes))
        self.direct_route.validate_campus()
        if expired and (
            status.account_matches is False
            or (status.online_ip and status.online_ip != self.direct_route.source_ip)
            or any(device.ip != self.direct_route.source_ip for device in status.devices)
        ):
            return ConnectionResult(False, "认证失效信息与本机不符，不提交认证", notes=tuple(notes))
        if not teaching and self.protection and not self.recovery.blocked(False):
            # An application-only recovery can outlast the service cooldown.
            # Do not log in on the strength of the failed bound probes alone.
            usable = self._dormitory_guard(notes, connected=False)
            if usable is not None:
                return usable
        return self._attempt(config, notes, progress, refresh=False)

    def _healthy(self, result: ConnectionResult, notes: list[str]) -> ConnectionResult:
        if self.recovery.count:
            notes.append("外网复测通过，清除连续异常计时，保留重试限额")
        self.recovery.recovered()
        return replace(result, notes=tuple(notes))

    def _skip(self, current: ConnectionResult, notes: list[str], reason: str) -> ConnectionResult:
        self.recovery.reset_evidence()
        if current.connected:
            # A stale or cancelled positive probe must not keep its success
            # marker in the log or release a pending UU callback.
            return ConnectionResult(False, reason, check_uu=False, notes=tuple(notes))
        return replace(current, message=f"{current.message}；{reason}，不提交认证", notes=tuple(notes))

    def _owner_problem(self, status: SrunStatus | None) -> str:
        route = self.direct_route
        if not route or not route.adapter or not status or status.online is not True:
            return "缺少物理网卡或在线状态复核"
        if status.account_matches is not True or status.online_ip != route.source_ip:
            return "无法确认是本机保存的账号和地址"
        if len(status.devices) != 1 or status.devices[0].ip != route.source_ip:
            return "账号有其他设备或缺少唯一的本机设备记录"
        if not status.login_time:
            return "缺少本次登录时间"
        return ""

    def _outage_proof(self, status: SrunStatus):
        # Never carry three failed replies across an adapter, session,
        # portal route, proxy owner or system-proxy/TUN change.
        report = self.protection.report if self.protection else None
        return self.direct_route.adapter, status.identity(), report.routing if report else None

    def _online_outage(
        self, config: AppConfig, status: SrunStatus, current: ConnectionResult,
        notes: list[str], progress: ProgressCallback | None,
    ) -> ConnectionResult:
        current = replace(current, message=f"认证在线，但{current.message}")
        if not config.direct_mode:
            return self._skip(current, notes, "未开启物理网卡直连")
        if not current.all_unreachable:
            return self._skip(current, notes, "有目标响应或证据不足，未确认整体断网")
        reason = self._owner_problem(status)
        if reason:
            return self._skip(current, notes, reason)
        route = self.direct_route
        try:
            route.validate_campus(PROBE_HOSTS)
        except DirectNetworkError as exc:
            return self._skip(current, notes, str(exc))

        state = self.recovery
        if self.protection and (not self.protection.report or not self.protection.report.down):
            return self._skip(current, notes, "缺少本轮的独立出口复核")
        ready, timing = state.observe(self._outage_proof(status))
        if ready and state.armed and config.relogin and self.protection:
            # Evaluate a separate, fully guarded offline transaction.
            # There is no second online refresh to accelerate or bypass.
            return self.protection.relogin(self, config, status, current, notes, progress)
        blocked = state.blocked(refresh=True)
        if state.count == 1 or (ready and not blocked):
            # Re-open sockets on the freshly resolved route. Check on the
            # first failure and again right before any credential operation.
            started = state.clock()
            self._fresh_sessions()
            verified = self.check_connection()
            if verified.connected:
                notes.append("直连即时复核通过，取消本轮刷新")
                if self.protection:
                    state.reset_evidence()
                    partial = self._access_guard(notes, connected=True)
                    if partial is not None:
                        return partial
                return self._healthy(verified, notes)
            if not verified.all_unreachable:
                return self._skip(verified, notes, "直连复核未确认整体断网")
            confirmed = self._teaching_status(config, notes)
            reason = self._owner_problem(confirmed)
            if reason or confirmed.identity() != status.identity() or not route.current():
                return self._skip(current, notes, reason or "复核时网卡或会话已变化")
            if self.protection and ready:
                if not 0 <= state.clock() - started <= 45 or self.cancelled():
                    return self._skip(current, notes, "提交前认证状态过期或已取消")
                # Status and route queries can block. Refresh both web
                # paths afterwards and keep the entire group on one clock.
                reread = self.protection.paths(route, outage=state.fast)
                if (not reread.down or reread != self.protection.report
                        or not 0 <= state.clock() - started <= 45):
                    return self._skip(current, notes, "提交前应用路径恢复、变化或复核超时")
                self._refresh_since = started
        notes.append(f"本机唯一会话、物理网卡、网关和直连 DNS 通过，三目标均不可用；{timing}")
        if not ready or blocked:
            return replace(
                current, notes=tuple(notes),
                message=f"{current.message}；{blocked or '继续观察，暂不刷新'}",
            )
        if progress:
            progress(f"认证在线但外网持续中断，{timing}；复核仍异常，仅尝试本机登录，不登出")
        # Pin auto mode to verified SRun. Never fall through to ePortal
        # because of a duplicate login, certificate error or timeout.
        return self._attempt(replace(config, zone=ZONE_OFFICE), notes, progress, refresh=True)

    def _attempt(
        self, config: AppConfig, notes: list[str],
        progress: ProgressCallback | None, *, refresh: bool,
    ) -> ConnectionResult:
        if self.protection and self.recovery.extra_permitted:
            self._extra_refresh = refresh
            result = None
            try:
                result = self._send_attempt(config, notes, progress, refresh=refresh)
                return replace(result, check_uu=False)
            finally:
                self.protection.extra.after_attempt(self, self._settings, refresh, result)
        return self._send_attempt(config, notes, progress, refresh=refresh)

    def _dormitory_guard(self, notes, *, connected, waiting="", submitted=False):
        """Only the ordinary ePortal preflight can authorize a new login."""
        return self._access_guard(notes, connected=connected, waiting=waiting, submitted=submitted,
                                  allow_login=not connected and not waiting)

    def _access_guard(self, notes, *, connected, waiting="", submitted=False, allow_login=False):
        """Require fresh physical and application evidence before recovery.

        None lets the caller finish an already successful check, or continue
        a separately authorized ePortal login. No cached fault count, status
        reply or discovery of an adapter constitutes proof of recovery.
        """
        suffix = f"。{waiting}。{self.recovery.blocked(False)}" if waiting else ""

        def observe(available, message, app_state=""):
            return ConnectionResult(available, message + suffix, notes=tuple(notes), app_state=app_state,
                                    login_attempted=submitted, check_uu=False)

        started = self.recovery.clock()
        route = self.direct_route
        if not route and not allow_login and self._allow_direct_setup and not self.cancelled():
            # Read-only diagnosis. Do not bind the ordinary session or
            # change the route used for authentication when the option is off.
            try:
                route = DirectRoute.discover()
            except (OSError, ValueError):
                return observe(False, "无法核实物理校园出口，等待复测")
        if not self.protection or not self._current_route(route):
            return observe(False, "未核实国内访问，暂缓操作")
        report = self.protection.paths(route, outage=not connected, regions=True)
        notes.append(report.label())
        if not self._current_route(route) or not 0 <= self.recovery.clock() - started <= 45:
            return observe(False, "网络变化或复测超时，暂缓操作")
        if report.verified_up:
            if connected and not waiting:
                return None  # complete the caller's ordinary success handling
            self.recovery.recovered()
            return observe(True, "网络连接正常，国内直连与应用均已恢复")
        if report.partial_state:
            return observe(True, report.label() + "。尚未确认两路均恢复，保留现有连接", report.partial_state)
        if not report.routing or not report.routing.verified:
            return observe(False, "国内访问路径尚未核实，等待复测")
        if connected or Quality.PARTIAL in (report.direct, report.app):
            return observe(False, report.label() + "。检测结果不一致，等待复测")
        if not allow_login:
            # A service limit or an ePortal redirect alone does not establish
            # an outage for a user who explicitly selected the dormitory.
            if report.direct is report.app is Quality.DOWN:
                return observe(False, "直连外网不可用，国内应用也未测通")
            return observe(False, report.label())
        if not (report.ordinary_outage(True) or report.down):
            return observe(False, report.label() + "。未确认宿舍区断网，暂不认证")
        return None  # keep the ordinary ePortal decision and fixed endpoint

    def _send_attempt(self, config, notes, progress, *, refresh):
        state = self.recovery
        blocked = state.blocked(refresh)
        if blocked and config.zone == ZONE_DORMITORY and self.protection:
            return self._dormitory_guard(notes, connected=False, waiting="未重新提交宿舍区认证")
        if blocked or not self._can_submit():
            if refresh:
                state.reset_evidence()
            return ConnectionResult(
                False, f"直连外网不可用或认证已失效；{blocked or '已暂停或网卡变化，取消认证'}",
                notes=tuple(notes),
            )
        if state.extra_permitted:
            from .remote_guard import Activity
            if (not self.protection or self.protection.remote.confirm() is not Activity.IDLE
                    or not self._can_submit()):
                return ConnectionResult(False, "远控状态未确认，暂缓追加登录",
                                        notes=tuple(notes), check_uu=False)
        state.reserve(refresh)
        self._submitted = False
        self._duplicate_code = self._accepted = False
        teaching = config.zone in (ZONE_OFFICE, ZONE_AUTO)
        notes.append(f"已安排限频，{state.blocked(refresh)}")
        try:
            login_message = self.send_login(config, progress)
            if teaching and self.protection:
                notes.append("已提交登录请求并收到答复" if self._submitted else "登录准备阶段返回，未提交登录请求")
        except _PostReleaseVeto as stop:
            state.reset_evidence()
            return stop.decision
        except RateLimited as exc:
            state.defer_auth(exc.seconds)
            # The service deadline is already durable. A simultaneous
            # return of Internet access is not proof of a successful login
            # and must not schedule a UU operation or reset the deadline.
            if not teaching:
                return self._dormitory_guard(notes, connected=False, waiting="认证服务限流，未确认登录",
                                             submitted=self._submitted)
            return ConnectionResult(False, f"认证服务限流，已停止本轮操作。{state.blocked(refresh)}",
                                    notes=tuple(notes), login_attempted=self._submitted, check_uu=False)
        except LoginRefused:
            state.reject(config.username, config.password)
            if not teaching and self.protection:
                return self._dormitory_guard(notes, connected=False, waiting="宿舍区登录未通过",
                                             submitted=self._submitted)
            return ConnectionResult(
                False, f"检测或重连失败：{state.blocked(refresh)}",
                login_attempted=self._submitted, check_uu=False, notes=tuple(notes),
            )
        except UnsafeLogin:
            state.reset_evidence()
            return ConnectionResult(
                False, "检测或重连失败：证书、地址、网卡或设置变化，已停止提交",
                check_uu=False, notes=tuple(notes),
            )
        except (OSError, requests.RequestException) as exc:
            # A timeout may occur after the portal processed the request.
            # Never print an exception containing the query string.
            login_message = f"未确认认证结果（{type(exc).__name__}）"
        finally:
            # The write deadline must not cut short the independent
            # read-only checks which begin after authentication returns.
            self._refresh_since = None
        if progress:
            progress(f"{login_message}，正在复测外网…")

        verified = ConnectionResult(False, "直连外网不可用（未检测）")
        all_failed = 0
        for attempt, delay in enumerate(self.verify_delays, start=1):
            self.sleeper(delay)
            if not self._can_submit():
                state.reset_evidence()
                return ConnectionResult(
                    False, "检测或重连失败：已暂停或物理网卡变化，停止复查",
                    login_attempted=self._submitted, check_uu=False, notes=tuple(notes),
                )
            verified = self.check_connection()
            if verified.connected:
                ownership = self._teaching_status(config, notes) if teaching else None
                verified_owner = not teaching or not self._owner_problem(ownership)
                if self.protection:
                    partial = self._access_guard(notes, connected=True, submitted=self._submitted)
                    if partial is not None:
                        state.reset_evidence()
                        return partial
                state.recovered()
                if ((self.protection or not teaching)
                        and not (self._accepted and self._submitted and verified_owner)):
                    return ConnectionResult(True, "国内访问已恢复，未确认本次登录建立了新会话",
                                            verified.latency_ms, login_attempted=self._submitted,
                                            check_uu=False, notes=tuple(notes))
                return ConnectionResult(
                    True, "已自动重连，网络恢复正常（外网复测通过）" if self._submitted else "网络连接正常（复测通过）",
                    verified.latency_ms, reconnected=self._submitted, login_attempted=self._submitted,
                    check_uu=self._submitted and verified_owner,
                    notes=tuple(notes),
                )
            if not verified.all_unreachable:
                state.reset_evidence()
            else:
                all_failed += 1
            if progress and attempt < len(self.verify_delays):
                progress(f"外网尚未恢复，{self.verify_delays[attempt]:g} 秒后再次复查…")

        recheck = ""
        if teaching:
            status = self._teaching_status(config, notes)
            if status is None or status.online is None:
                recheck = "；复查认证状态未知"
            elif status.online:
                recheck = "；复查认证状态在线，不能据此判断外网恢复"
                if (refresh and self._submitted and self._duplicate_code and all_failed >= 3
                        and self._can_submit() and not self._owner_problem(status)
                        and status.local_session(self.direct_route.source_ip)):
                    proof_ok = True
                    if self.protection:
                        after_started = state.clock()
                        after = self.protection.paths(self.direct_route, outage=state.fast)
                        proof_ok = (after.down and after == self.protection.report
                                    and 0 <= state.clock() - after_started <= 45
                                    and self._can_submit() and self.direct_route.current())
                        notes.append("刷新后独立确认" + after.label())
                    if proof_ok:
                        state.duplicate(self._outage_proof(status))
                    else:
                        state.reset_evidence()
                    if state.duplicates:
                        notes.append("本机普通刷新返回已在线，三轮公网复测及应用路径均未通过")
                elif refresh:
                    state.duplicates = 0
            else:
                recheck = "；复查认证状态仍不在线"
        return ConnectionResult(
            False, f"{login_message}，外网仍不可用（{verified.message}{recheck}）；{state.blocked(refresh)}",
            login_attempted=self._submitted, notes=tuple(notes),
            # Only an explicitly accepted ePortal submission can leave a
            # pending health check. The monitor still requires the same
            # adapter and a separate verified recovery before invoking UU.
            check_uu=(not self.protection if teaching else
                      self._submitted and self._accepted and self._can_submit()),
        )
