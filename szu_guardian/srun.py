"""SRun (深澜) authentication used by SZU teaching/office networks.

The protocol implementation is a Python port of the MIT-licensed
Sleepstars/SZU-login and vidar-team/srun-login projects. See
THIRD_PARTY_NOTICES.md for attribution.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import ipaddress
import re
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from math import ceil
from time import time
from typing import Any, Callable

import requests

from .storage import unique_fields


SRUN_BASE_URL = "https://net.szu.edu.cn"
# SZU teaching/office areas use ac_id 12 (2026 portal); used only when the
# portal page cannot be read.
DEFAULT_AC_ID = "12"
SRUN_ALPHA = "LVoJPiCN2R8G90yg+hmFHuacZ1OWMnrsSTXkYpUq/3dlbfKwv6xztjI7DeBE45QA"
STANDARD_ALPHA = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
UINT32_MASK = 0xFFFFFFFF


def _words(content: bytes, include_length: bool) -> list[int]:
    values = [
        sum(
            (content[index + offset] if index + offset < len(content) else 0)
            << (offset * 8)
            for offset in range(4)
        )
        for index in range(0, len(content), 4)
    ]
    if include_length:
        values.append(len(content))
    return values


def xencode(content: str, key: str) -> bytes:
    """Encode SRun user information with the XXTEA-compatible routine."""
    if not content:
        return b""

    values = _words(content.encode("utf-8"), True)
    key_values = _words(key.encode("utf-8"), False)
    key_values.extend([0] * (4 - len(key_values)))

    n = len(values) - 1
    z = values[n]
    y = values[0]
    delta = 0x9E3779B9
    total = 0
    rounds = 6 + 52 // (n + 1)

    while rounds > 0:
        total = (total + delta) & UINT32_MASK
        e = (total >> 2) & 3
        for p in range(n):
            y = values[p + 1]
            mixed = ((z >> 5) ^ ((y << 2) & UINT32_MASK)) & UINT32_MASK
            mixed = (
                mixed
                + (((y >> 3) ^ ((z << 4) & UINT32_MASK)) ^ (total ^ y))
            ) & UINT32_MASK
            mixed = (mixed + (key_values[(p & 3) ^ e] ^ z)) & UINT32_MASK
            values[p] = (values[p] + mixed) & UINT32_MASK
            z = values[p]

        y = values[0]
        mixed = ((z >> 5) ^ ((y << 2) & UINT32_MASK)) & UINT32_MASK
        mixed = (
            mixed
            + (((y >> 3) ^ ((z << 4) & UINT32_MASK)) ^ (total ^ y))
        ) & UINT32_MASK
        mixed = (mixed + (key_values[(n & 3) ^ e] ^ z)) & UINT32_MASK
        values[n] = (values[n] + mixed) & UINT32_MASK
        z = values[n]
        rounds -= 1

    output = bytearray()
    for value in values:
        output.extend(
            (
                value & 0xFF,
                (value >> 8) & 0xFF,
                (value >> 16) & 0xFF,
                (value >> 24) & 0xFF,
            )
        )
    return bytes(output)


def srun_base64(value: bytes) -> str:
    encoded = base64.b64encode(value).decode("ascii")
    return encoded.translate(str.maketrans(STANDARD_ALPHA, SRUN_ALPHA))


def hmac_md5(password: str, challenge: str) -> str:
    return hmac.new(
        challenge.encode("utf-8"),
        password.encode("utf-8"),
        hashlib.md5,
    ).hexdigest()


def _parse_jsonp(text: str) -> dict[str, Any]:
    match = re.search(r"^[^(]*\((.*)\)\s*;?\s*$", text.strip(), re.DOTALL)
    if not match:
        raise ConnectionError("认证服务器返回了无法识别的数据")
    try:
        payload = json.loads(match.group(1), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError) as exc:
        raise ConnectionError("认证服务器返回了无效 JSON") from exc
    if not isinstance(payload, dict):
        raise ConnectionError("认证服务器响应格式不正确")
    return payload


@dataclass(frozen=True, slots=True)
class SrunDevice:
    name: str
    ip: str


@dataclass(frozen=True, slots=True)
class SrunStatus:
    """What ``rad_user_info`` reported, kept for diagnosis in the local log."""

    online: bool | None
    code: str
    detail: str = ""
    online_ip: str = ""
    login_time: int | None = None
    devices: tuple[SrunDevice, ...] = ()
    account_matches: bool | None = None
    consistent: bool = True
    device_token: str = ""
    access_id: str = ""
    hardware_address: str = ""

    def local_session(self, ip: str) -> bool:
        return (self.online is True and self.code == "ok" and self.consistent
                and self.account_matches is True and self.online_ip == ip
                and bool(self.login_time) and len(self.devices) == 1 and self.devices[0].ip == ip)

    def local_offline(self, ip: str) -> bool:
        return (self.online is False and self.code == "not_online_error" and self.consistent
                and self.account_matches is None and not self.login_time
                and self.online_ip in ("", ip) and not self.devices)

    def identity(self) -> tuple:
        # No user-supplied strings are logged or written to the journal.
        return self.online_ip, self.login_time, self.device_token, self.access_id, self.hardware_address

    def describe(self) -> str:
        # Do not put a server-supplied string (potentially a URL) in a log.
        return self.code if self.code in ("ok", "not_online_error") else "未知返回码"


def _parse_devices(raw: object) -> tuple[SrunDevice, ...]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw, object_pairs_hook=unique_fields) if raw.strip() else {}
        except (ValueError, RecursionError):
            return ()
    if not isinstance(raw, dict):
        return ()
    devices = []
    for value in raw.values():
        if not isinstance(value, dict):
            return ()  # an incomplete list cannot prove sole ownership
        name = str(value.get("class_name") or value.get("os_name") or "未知设备")
        devices.append(SrunDevice(name, str(value.get("ip") or "")))
    return tuple(sorted(devices, key=lambda device: (device.ip, device.name)))


def _int_or_none(value: object) -> int | None:
    if not (type(value) is int or isinstance(value, str) and re.fullmatch("[0-9]{1,11}", value)):
        return None
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if 0 < number <= 253402300799 else None


@dataclass(frozen=True, slots=True)
class SrunLoginResult:
    success: bool
    message: str
    client_ip: str = ""
    already_online: bool = False
    rejected: bool = False
    limited: bool = False
    duplicate_code: bool = False
    retry_after: int = 0


class UnsafeLogin(ConnectionError):
    """Never try another portal after a trust, identity or cancellation failure."""


class LoginRefused(ConnectionError):
    """A definite refusal; retries require a credential change."""


class RateLimited(ConnectionError):
    """Respect a service limit even if the remaining payload mentions login."""

    def __init__(self, reason="认证服务限流", *, seconds=0):
        super().__init__(reason)
        self.seconds = seconds


# Match a retry instruction, not incidental times, device counts or user IDs.
_RETRY_WAIT = re.compile(r"(?<![0-9])([0-9]{1,8})\s*(秒钟?|分钟|小时)\s*(?:以|之)?后\s*"
                         r"(?:再试|重试|再次尝试|再尝试|再请求|重新登录|再登录)")
_FAST_REQUEST = re.compile(
    r"(?:请求|登录|登陆|认证|访问|操作)\s*(?:速度)?(?:太快|过快|过于频繁)"
    r"|(?:请求|登录|登陆|认证|访问|操作)\s*次数\s*(?:已)?(?:超限|过多|(?:超过|达到|超出)(?:了)?(?:上限|限制))"
    r"|(?:降低|减慢|放慢)\s*(?:登录|认证|访问|请求)(?:请求)?速度|请稍候重试"
)


def _wait_seconds(text):
    return max((int(value) * {"秒": 1, "秒钟": 1, "分钟": 60, "小时": 3600}[unit]
                for value, unit in _RETRY_WAIT.findall(text)), default=0)


def retry_after_seconds(response) -> int:
    """Only used after a limit is established. Recovery also enforces its local floor."""
    headers = getattr(response, "headers", {})
    value = str(headers.get("Retry-After", "")).strip()
    if re.fullmatch(r"[0-9]{1,8}", value):
        return int(value)
    if not value or len(value) > 128:
        return 0

    def instant(text):
        try:
            stamp = parsedate_to_datetime(text)
            return stamp.timestamp() if stamp.tzinfo else None
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    target = instant(value)
    if target is None:
        return 0
    origin = instant(str(headers.get("Date", ""))[:128])
    return max(0, ceil(target - (time() if origin is None else origin)))


_REPLY_FIELDS = ("error", "res", "error_msg", "suc_msg", "ecode", "errcode",
                 "code", "msg", "message")


def _check_http_limit(response, payload=None):
    """A 429 is authoritative even if a portal also claims success or refusal.

    On a 2xx reply a Retry-After header alone is not evidence of a limit.
    Only trust retry instructions from recognized fields of a parsed reply.
    """
    if response.status_code == 429:
        try:
            payload = _parse_jsonp(getattr(response, "text", ""))
        except (ConnectionError, AttributeError, TypeError):
            payload = {}
    elif payload is None or not login_reply(payload).limited:
        return
    wait = max((_wait_seconds(payload[key]) for key in _REPLY_FIELDS
                if isinstance(payload.get(key), str)), default=0)
    raise RateLimited(seconds=max(retry_after_seconds(response), wait))


def login_reply(data: dict[str, Any], client_ip: str = "") -> SrunLoginResult:
    """Classify locally. Never echo raw server text, IPs or request parameters."""
    fields = _REPLY_FIELDS
    codes = {k: str(data[k]).strip().casefold() if type(data.get(k)) in (str, int) else ""
             for k in fields}
    detail = " ".join(codes.values())
    # Only explicit refusal is a sticky credential lock. Never upgrade an
    # unfamiliar vendor code (including E2532) into a password diagnosis.
    refused = any(word in detail for word in (
        "password", "passwd", "user not found", "unknown user", "user_not_found",
        "auth_error", "invalid user", "invalid account",
        "denied", "forbidden", "locked", "disabled", "banned", "captcha",
        "e2531", "e2553", "e2901", "e2902", "密码", "口令", "欠费", "禁用",
        "锁定", "冻结", "账号错误", "帐号错误", "用户不存在", "无权限",
        "拒绝", "验证码", "设备数", "用户数", "终端数", "并发数", "余额不足",
        "余额上限", "余额超出上限", "账号上限", "帐号上限", "账户上限",
    ))
    if refused:
        return SrunLoginResult(False, "认证明确拒绝", client_ip, rejected=True)
    # An explicit frequency limit is temporary even if the same message
    # contains the generic word "limit" or an already-online marker.
    retry_after = _wait_seconds(detail)
    if (retry_after or _FAST_REQUEST.search(detail) or "429" in codes.values()
            or re.search(r"\bhttp\s*429\b", detail)
            or any(word in detail for word in (
                "rate limit", "rate_limit", "speed_limit", "too many requests", "too_many",
                "frequent", "frequency", "频率", "频繁", "限流", "次数过多", "操作过快",
                "间隔太短", "间隔过短",
            ))):
        return SrunLoginResult(False, "认证服务限流", client_ip, limited=True, retry_after=retry_after)
    # A generic failure prefix can introduce an explicit frequency limit.
    # Specific credential errors above still require a user correction.
    if any(word in detail for word in ("认证失败", "authentication failed", "超出上限")):
        return SrunLoginResult(False, "认证明确拒绝", client_ip, rejected=True)
    if "稍后再试" in detail:
        return SrunLoginResult(False, "认证服务限流", client_ip, limited=True)

    unknown = SrunLoginResult(False, "认证回复不明确，保留冷却", client_ip)
    if (any(data.get(k) is not None and type(data[k]) not in (str, int) for k in fields)
            or any(k.casefold() != k for k in data if k.casefold() in fields)
            or any(codes[k] not in {"", "0", "e0000", "ok"} for k in ("ecode", "errcode", "code"))
            or re.search(r"\be(?!0000\b)\d{4}\b", detail)
            or any(k in detail for k in (
                "timeout", "timed out", "not responding", "busy", "try again", "unavailable",
                "超时", "稍后", "繁忙", "无响应", "无应答", "网络异常", "服务异常"))):
        return unknown
    if any(word in detail for word in (
        "already online", "already_online", "has_been_online", "已在线",
        "已经在线", "已登录", "已经登录", "重复登录",
    )):
        markers = {"ip_already_online_error", "already_online_error", "already_online",
                   "user_already_online_error", "has_been_online", "已在线", "已经在线"}
        # A human-readable hint is sufficient to display a message, never
        # to authorise logout. All supplied result fields must agree.
        duplicate = (any(codes[k] in markers for k in ("error", "res", "suc_msg", "error_msg"))
                     and all(value in markers or value in {"", "ok", "0", "e0000"}
                             for value in codes.values()))
        return SrunLoginResult(False, "认证服务返回已在线", client_ip, already_online=True,
                               duplicate_code=duplicate)
    if (data.get("error") in ("ok", None, "") and data.get("res") in ("ok", None, "")
            and (data.get("error") == "ok" or data.get("res") == "ok" or data.get("st") == 1)
            and codes["error_msg"] in ("", "ok")
            and not any(w in detail for w in ("error", "failed", "failure", "失败", "异常"))):
        return SrunLoginResult(True, "认证服务已接受登录", client_ip)
    return unknown


class SrunClient:
    def __init__(
        self,
        username: str,
        password: str,
        session: requests.Session | None = None,
        base_url: str = SRUN_BASE_URL,
        *,
        expected_ip: str | None = None,
        can_submit: Callable[[], bool] | None = None,
        on_submit: Callable[[], None] | None = None,
        required_ac: str = "",
        before_write: Callable[[], None] | None = None,
    ):
        self.username = username
        self.password = password
        self.base_url = base_url.rstrip("/")
        self.expected_ip = expected_ip
        self.can_submit = can_submit
        self.on_submit = on_submit
        self.required_ac = required_ac
        self.before_write = before_write
        self.session = session or requests.Session()
        self.session.trust_env = False
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 Chrome/124 Safari/537.36"
                )
            }
        )

    # Certificates are always verified: the login "info" field is the
    # password XXTEA-encrypted with a key (the challenge) sent over the same
    # connection, so anyone able to intercept it could recover the password.
    # Redirects are never followed, so credentials cannot be sent elsewhere.

    def _get(self, path: str, params: dict[str, str] | None = None, timeout=(4, 10)) -> requests.Response:
        if self.base_url != SRUN_BASE_URL or getattr(self.session, "verify", True) is False:
            raise UnsafeLogin("认证地址或证书设置不可信")
        try:
            return self.session.get(
                f"{self.base_url}{path}",
                params=params,
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.exceptions.SSLError as exc:
            raise UnsafeLogin(
                "认证服务器证书校验失败，为保护密码已停止认证（可能遭到中间人攻击，或学校证书出了问题）"
            ) from exc

    def _get_jsonp(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        if self.before_write and path == "/cgi-bin/srun_portal":
            from .direct_network import guarded_get
            response = guarded_get(self.session, self.base_url, path, params, self.expected_ip,
                                   self.before_write)
        else:
            response = self._get(path, params)
        _check_http_limit(response)
        if response.status_code in (401, 403):
            raise LoginRefused("认证服务拒绝请求")
        if 300 <= response.status_code < 400:
            raise UnsafeLogin("认证服务返回跳转，未跟随")
        response.raise_for_status()
        data = _parse_jsonp(response.text)
        _check_http_limit(response, data)
        return data

    def live_access_id(self) -> str:
        """No default, cross-host redirect, ambiguous access ID or unverified TLS."""
        from urllib.parse import urljoin, urlsplit
        for path in ("/", "/index_1.html"):
            response = self._get(path, timeout=(3, 5))
            _check_http_limit(response)
            location = response.headers.get("Location", "")
            if location:
                target = urlsplit(urljoin(SRUN_BASE_URL, location))
                if (target.scheme != "https" or target.hostname != "net.szu.edu.cn"
                        or target.port not in (None, 443) or target.username or target.password):
                    raise UnsafeLogin("认证入口已变化")
            if response.status_code not in (200, 301, 302, 303, 307, 308):
                raise UnsafeLogin("认证入口状态不可信")
            choices = set(re.findall(r"(?<![\w])ac_id=([1-9][0-9]{0,5})(?![\w])",
                                     response.text + " " + location))
            if len(choices) == 1:
                return choices.pop()
            if choices:
                break
        raise UnsafeLogin("无法核对当前认证入口")

    def check_challenge(self, access_id: str) -> None:
        """Check address and challenge availability. This cannot validate a password."""
        if (not self.username.strip() or not self.password or not self.expected_ip
                or self.base_url != SRUN_BASE_URL or self.session.verify is not True
                or self.session.trust_env or self.live_access_id() != access_id
                or not self.can_submit or not self.can_submit()):
            raise UnsafeLogin("不能确认重登条件")
        reply = self._get_jsonp("/cgi-bin/get_challenge",
                                {"callback": "_", "username": self.username, "ip": ""})
        classification = login_reply(reply)
        if classification.limited:
            raise RateLimited(seconds=classification.retry_after)
        if classification.rejected:
            raise LoginRefused("认证请求被拒绝")
        if (reply.get("error") != "ok" or reply.get("res") not in (None, "", "ok")
                or not isinstance(reply.get("challenge"), str) or not reply["challenge"].strip()
                or reply.get("client_ip") != self.expected_ip or not classification.success):
            raise UnsafeLogin("无法取得与本机匹配的登录挑战")

    def logout_local(self, status: SrunStatus, access_id: str) -> bool:
        """One fixed normal portal action. Always read back, including after a timeout."""
        if (not self.before_write or not self.can_submit or not self.can_submit()
                or not self.expected_ip or not self.username or not self.password
                or not status.local_session(self.expected_ip)
                or not re.fullmatch("[1-9][0-9]{0,5}", access_id)
                or status.access_id and status.access_id != access_id):
            raise UnsafeLogin("无法核对本机唯一会话")
        answer = self._get_jsonp("/cgi-bin/srun_portal", {
            "callback": "_", "action": "logout", "username": self.username,
            "ip": self.expected_ip, "ac_id": access_id,
        })
        result = login_reply(answer)
        if result.limited:
            raise RateLimited(seconds=result.retry_after)
        if result.rejected:
            raise LoginRefused()
        return result.success and answer.get("error") == "ok"

    def discover_ac_id(self) -> str:
        try:
            for path in ("/", "/index_1.html"):
                response = self._get(path, timeout=(3, 7))
                _check_http_limit(response)
                search_text = response.text + " " + response.headers.get("Location", "")
                match = re.search(r"ac_id=(\d+)", search_text)
                if match:
                    return match.group(1)
        except (UnsafeLogin, RateLimited):
            raise
        except (requests.RequestException, ConnectionError):
            pass
        return DEFAULT_AC_ID

    def status(self) -> SrunStatus:
        """Return the SRun session state reported by ``rad_user_info``."""
        status_data = self._get_jsonp(
            "/cgi-bin/rad_user_info",
            {"callback": "_"},
        )
        data = status_data
        code = data.get("error")
        if not isinstance(code, str):
            code = ""
        online = {"ok": True, "not_online_error": False}.get(code)
        user, ip = data.get("user_name", ""), data.get("online_ip", "")
        if online is False and not ip:
            ip = data.get("client_ip") or data.get("user_ip") or ""
        # A rate limit, contradictory result or alias in status data is
        # not a verified session, even if the normal identity fields exist.
        auxiliary = {k: v for k, v in data.items() if k.casefold() in
                     {"error_msg", "suc_msg", "ecode", "errcode", "msg", "message"}}
        if online is False and auxiliary.get("error_msg") in ("not_online_error", "用户不在线"):
            auxiliary.pop("error_msg")
        verdict = login_reply({"error": "ok", **auxiliary})
        full = login_reply(data)
        if verdict.limited or full.limited:
            raise RateLimited("认证状态查询受限", seconds=max(verdict.retry_after, full.retry_after))
        valid = (isinstance(user, str) and isinstance(ip, str) and "code" not in data
                 and verdict.success
                 and (data.get("res") in ("", None, code)
                      or online is False and data.get("res") in ("fail", "error"))
                 and not any(k.casefold() != k for k in data if k.casefold() in {
                     "error", "res", "code", "user_name", "online_ip", "add_time", "online_device_detail",
                     "online_device_count", "online_device_num", "device_count", "session_id", "ac_id",
                     "client_ip", "user_ip", "user_mac", "online_mac"}))
        raw = data.get("online_device_detail", {})
        if isinstance(raw, str):
            try:
                raw = json.loads(raw, object_pairs_hook=unique_fields) if raw.strip() else {}
            except (ValueError, RecursionError):
                valid = False
        devices = _parse_devices(raw)
        if not isinstance(raw, dict) or len(devices) != len(raw):
            valid = False
        if not valid:
            return SrunStatus(None, code, consistent=False)
        user = user.strip()
        login_time = _int_or_none(data.get("add_time"))
        if online is False and (user or devices or data.get("session_id")
                                or data.get("add_time") not in (None, "", "0", 0)):
            valid = False
        if online and "add_time" in data and login_time is None:
            valid = False
        for key in ("online_device_count", "online_device_num", "device_count"):
            if key in data and str(data[key]) != str(len(devices)):
                valid = False
        if ip:
            try:
                valid = valid and str(ipaddress.IPv4Address(ip)) == ip
            except ValueError:
                valid = False
        for key in ("client_ip", "user_ip"):
            if data.get(key) and data[key] != ip:
                valid = False
        token = hardware = ""
        if len(devices) == 1:
            key, device = next(iter(raw.items()))
            if (any(k.casefold() != k for k in device if k.casefold() in
                    {"user_name", "session_id", "ip", "mac"})
                    or not isinstance(device.get("ip"), str) or device.get("user_name", user) != user
                    or device.get("ip") != ip or not key):
                valid = False
            token = str((key, device.get("session_id"), data.get("session_id"), device.get("mac")))
            values = [re.sub("[:-]", "", str(v)).casefold() for v in
                      (data.get("user_mac"), data.get("online_mac"), device.get("mac")) if v]
            if values:
                hardware = values[0]
                if (not re.fullmatch("[0-9a-f]{12}", hardware)
                        or any(v != hardware for v in values)):
                    valid = False
        return SrunStatus(
            online=online if valid else None, code=code, online_ip=ip,
            login_time=login_time, devices=devices, consistent=valid,
            account_matches=user == self.username.strip() if user else None,
            device_token=token, access_id=str(data.get("ac_id") or ""), hardware_address=hardware,
        )

    def is_online(self) -> bool | None:
        """Return the SRun session state, or ``None`` when it is unknown."""
        return self.status().online

    def login(self) -> SrunLoginResult:
        ac_id = self.live_access_id() if self.required_ac else self.discover_ac_id()
        if self.required_ac and ac_id != self.required_ac:
            raise UnsafeLogin("认证入口已变化")
        if self.can_submit and not self.can_submit():
            raise UnsafeLogin("网卡或设置变化，已取消认证")
        challenge_data = self._get_jsonp(
            "/cgi-bin/get_challenge",
            {"callback": "_", "username": self.username, "ip": ""},
        )
        classification = login_reply(challenge_data)
        if (challenge_data.get("error") not in ("ok", None, "")
                or challenge_data.get("res") not in ("ok", None, "")
                or not classification.success and any(k in challenge_data for k in
                    ("error", "res", "error_msg", "suc_msg", "ecode", "errcode", "msg", "code", "message"))):
            return classification

        if self.required_ac and (challenge_data.get("error") != "ok"
                                 or not isinstance(challenge_data.get("challenge"), str)):
            raise UnsafeLogin("挑战回复不完整")
        challenge = str(challenge_data.get("challenge", ""))
        client_ip = str(challenge_data.get("client_ip", ""))
        if not challenge or not client_ip:
            return SrunLoginResult(False, "认证服务器未返回 challenge 或客户端 IP")
        if self.expected_ip and client_ip != self.expected_ip:
            raise UnsafeLogin("认证服务识别的地址与本机不一致")

        password_md5 = hmac_md5(self.password, challenge)
        info_json = json.dumps(
            {
                "username": self.username,
                "password": self.password,
                "ip": client_ip,
                "acid": ac_id,
                "enc_ver": "srun_bx1",
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        info = "{SRBX1}" + srun_base64(xencode(info_json, challenge))
        checksum_source = "".join(
            challenge + field
            for field in (
                self.username,
                password_md5,
                ac_id,
                client_ip,
                "200",
                "1",
                info,
            )
        )
        checksum = hashlib.sha1(checksum_source.encode("utf-8")).hexdigest()

        if self.can_submit and not self.can_submit():
            raise UnsafeLogin("网卡或设置变化，已取消认证")
        if self.on_submit:
            self.on_submit()
        portal_data = self._get_jsonp(
            "/cgi-bin/srun_portal",
            {
                "callback": "_",
                "action": "login",
                "username": self.username,
                "password": "{MD5}" + password_md5,
                "os": "Windows",
                "name": "Windows",
                "double_stack": "0",
                "info": info,
                "chksum": checksum,
                "ac_id": ac_id,
                "ip": client_ip,
                "n": "200",
                "type": "1",
            },
        )
        return login_reply(portal_data, client_ip)
