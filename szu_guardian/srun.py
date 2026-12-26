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
import re
from dataclasses import dataclass
from typing import Any, Callable

import requests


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
        payload = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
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

    def describe(self) -> str:
        # Do not put a server-supplied string (potentially a URL) in a log.
        return self.code if self.code in ("ok", "not_online_error") else "未知返回码"


def _parse_devices(raw: object) -> tuple[SrunDevice, ...]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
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
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


@dataclass(frozen=True, slots=True)
class SrunLoginResult:
    success: bool
    message: str
    client_ip: str = ""
    already_online: bool = False
    rejected: bool = False


class UnsafeLogin(ConnectionError):
    """Never try another portal after a trust, identity or cancellation failure."""


class LoginRefused(ConnectionError):
    """A definite refusal; retries require a credential change."""


def login_reply(data: dict[str, Any], client_ip: str = "") -> SrunLoginResult:
    """Classify locally. Never echo raw server text, IPs or request parameters."""
    detail = " ".join(
        str(data.get(k) or "") for k in (
            "error", "res", "error_msg", "suc_msg", "ecode", "errcode", "msg", "message"
        )
    ).strip().casefold()
    refused = any(word in detail for word in (
        "password", "passwd", "user not found", "unknown user", "user_not_found",
        "authentication failed", "auth_error", "invalid user", "invalid account",
        "denied", "forbidden", "locked", "disabled", "banned", "captcha",
        "e2531", "e2553", "e2901", "e2902", "密码", "口令", "欠费", "禁用",
        "锁定", "冻结", "认证失败", "账号错误", "帐号错误", "用户不存在", "无权限",
        "拒绝", "验证码", "设备数", "用户数", "终端数", "并发数", "超出上限",
    ))
    if refused:
        return SrunLoginResult(False, "认证明确拒绝", client_ip, rejected=True)
    if any(word in detail for word in (
        "already online", "already_online", "has_been_online", "已在线",
        "已经在线", "已登录", "已经登录", "重复登录",
    )):
        return SrunLoginResult(False, "认证服务返回已在线", client_ip, already_online=True)
    if (data.get("error") in ("ok", None, "") and data.get("res") in ("ok", None, "")
            and (data.get("error") == "ok" or data.get("res") == "ok" or data.get("st") == 1)):
        return SrunLoginResult(True, "认证服务已接受登录", client_ip)
    transient = any(word in detail for word in (
        "timeout", "timed out", "not responding", "busy", "try again", "unavailable",
        "network", "超时", "稍后", "繁忙", "无响应", "无应答", "网络异常", "服务异常",
    ))
    # An unrecognised explicit denial is safer to stop on than to repeat.
    return SrunLoginResult(
        False, "认证服务暂未接受登录" if transient else "认证服务未批准登录",
        client_ip, rejected=bool(detail) and not transient,
    )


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
    ):
        self.username = username
        self.password = password
        self.base_url = base_url.rstrip("/")
        self.expected_ip = expected_ip
        self.can_submit = can_submit
        self.on_submit = on_submit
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
        response = self._get(path, params)
        if response.status_code in (401, 403):
            raise LoginRefused("认证服务拒绝请求")
        if 300 <= response.status_code < 400:
            raise UnsafeLogin("认证服务返回跳转，未跟随")
        response.raise_for_status()
        return _parse_jsonp(response.text)

    def discover_ac_id(self) -> str:
        try:
            for path in ("/", "/index_1.html"):
                response = self._get(path, timeout=(3, 7))
                search_text = response.text + " " + response.headers.get("Location", "")
                match = re.search(r"ac_id=(\d+)", search_text)
                if match:
                    return match.group(1)
        except UnsafeLogin:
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
        code = str(
            status_data.get("error") or status_data.get("res") or ""
        ).strip()
        result = code.lower()
        online: bool | None = None
        if result == "not_online_error":
            online = False
        elif result == "ok":
            online = True
        user = str(status_data.get("user_name") or "").strip()
        return SrunStatus(
            online=online,
            code=code,
            detail=str(status_data.get("error_msg") or "").strip(),
            online_ip=str(status_data.get("online_ip") or ""),
            login_time=_int_or_none(status_data.get("add_time")),
            devices=_parse_devices(status_data.get("online_device_detail")),
            account_matches=user == self.username.strip() if user else None,
        )

    def is_online(self) -> bool | None:
        """Return the SRun session state, or ``None`` when it is unknown."""
        return self.status().online

    def login(self) -> SrunLoginResult:
        ac_id = self.discover_ac_id()
        if self.can_submit and not self.can_submit():
            raise UnsafeLogin("网卡或设置变化，已取消认证")
        challenge_data = self._get_jsonp(
            "/cgi-bin/get_challenge",
            {"callback": "_", "username": self.username, "ip": ""},
        )
        if (challenge_data.get("error") not in ("ok", None, "")
                or challenge_data.get("res") not in ("ok", None, "")):
            return login_reply(challenge_data)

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
