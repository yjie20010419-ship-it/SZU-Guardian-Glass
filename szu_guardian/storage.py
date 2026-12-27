from __future__ import annotations

import base64
import ctypes
import json
import hashlib
import re
import secrets
import tempfile
import os
import sys
from ctypes import wintypes
from pathlib import Path

from .models import AppConfig, ZONE_AUTO


APP_DIRECTORY = "SZUNetworkGuardian"


class DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _blob_from_bytes(data: bytes) -> tuple[DATA_BLOB, ctypes.Array]:
    buffer = ctypes.create_string_buffer(data, max(1, len(data)))
    blob = DATA_BLOB(
        len(data),
        ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)),
    )
    return blob, buffer


def protect_secret(secret: str) -> str:
    if not secret:
        return ""
    if sys.platform != "win32":
        raise OSError("安全保存密码仅支持 Windows")

    raw = secret.encode("utf-8")
    input_blob, input_buffer = _blob_from_bytes(raw)
    output_blob = DATA_BLOB()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    description = "SZU Network Guardian"

    ok = crypt32.CryptProtectData(
        ctypes.byref(input_blob),
        description,
        None,
        None,
        None,
        0,
        ctypes.byref(output_blob),
    )
    _ = input_buffer
    if not ok:
        raise ctypes.WinError()
    try:
        protected = ctypes.string_at(output_blob.pbData, output_blob.cbData)
        return base64.b64encode(protected).decode("ascii")
    finally:
        kernel32.LocalFree(output_blob.pbData)


def unprotect_secret(encoded: str) -> str:
    if not encoded:
        return ""
    if sys.platform != "win32":
        return ""

    protected = base64.b64decode(encoded, validate=True)
    input_blob, input_buffer = _blob_from_bytes(protected)
    output_blob = DATA_BLOB()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(input_blob),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(output_blob),
    )
    _ = input_buffer
    if not ok:
        raise ctypes.WinError()
    try:
        raw = ctypes.string_at(output_blob.pbData, output_blob.cbData)
        return raw.decode("utf-8")
    finally:
        kernel32.LocalFree(output_blob.pbData)


def default_config_path() -> Path:
    from .data_dir import current_data_dir

    return current_data_dir() / "config.json"


def unique_fields(pairs):
    result = {}
    keys = set()
    for key, value in pairs:
        if key.casefold() in keys:
            raise ValueError("重复字段")
        keys.add(key.casefold())
        result[key] = value
    return result


def atomic_save(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(filename, path)
    finally:
        Path(filename).unlink(missing_ok=True)


class ConfigStore:
    def __init__(self, path: Path | None = None):
        self.path = path or default_config_path()
        self.problem = False
        self._fingerprint: bytes | None = None
        self._saved: AppConfig | None = None

    def unchanged(self, config: AppConfig) -> bool:
        """Check the exact saved bytes again without decrypting anything."""
        try:
            return (not self.problem and self._saved == config
                    and self._saved.credential_revision == config.credential_revision
                    and self._fingerprint == config.settings_stamp
                    and self._fingerprint == hashlib.sha256(self.path.read_bytes()).digest())
        except OSError:
            return False

    def load(self) -> AppConfig:
        self._fingerprint = self._saved = None
        self.problem = False
        try:
            raw = self.path.read_bytes()
            if len(raw) > 256 * 1024:
                raise ValueError
            payload = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_fields)
            if not isinstance(payload, dict):
                raise ValueError
            defaults = AppConfig()
            flags = {}
            for field in ("autostart", "start_on_launch", "direct_mode",
                          "restart_uu_remote", "relogin", "exit_flclash"):
                flags[field] = payload.get(field, getattr(defaults, field))
                if type(flags[field]) is not bool:
                    raise ValueError
            version = payload.get("schema_version", 1)
            if type(version) is not int or not 1 <= version <= 4:
                raise ValueError
            zone = payload.get("zone", ZONE_AUTO) if version >= 2 else ZONE_AUTO
            revision = payload.get("credential_revision", "legacy")
            if not isinstance(revision, str) or not re.fullmatch("legacy|[a-f0-9]{32}", revision):
                raise ValueError
            reserved = set(flags) | {"schema_version", "zone", "interval_minutes", "credential_revision",
                                     "username", "username_dpapi", "password_dpapi", "options_only"}
            if any(k.casefold() in reserved and k != k.casefold() for k in payload):
                raise ValueError
            if version == 4 and ("username" in payload or "credential_revision" not in payload
                                 or "relogin" not in payload or type(payload.get("options_only")) is not bool):
                raise ValueError
            protected = payload.get("password_dpapi", "")
            user = payload.get("username_dpapi" if version == 4 else "username", "")
            minutes = payload.get("interval_minutes", 5)
            if not isinstance(user, str) or not isinstance(protected, str) or type(minutes) is not int:
                raise ValueError
            config = AppConfig(
                username=unprotect_secret(user) if version == 4 else user,
                password=unprotect_secret(protected), zone=zone, interval_minutes=minutes,
                credential_revision=revision, **flags,
            )
            if config.username or config.password:
                config.validate()
            elif version == 4 and not payload.get("options_only"):
                raise ValueError
            from dataclasses import replace
            self._fingerprint = config.settings_stamp = hashlib.sha256(raw).digest()
            self._saved = replace(config)
            return config
        except FileNotFoundError:
            return AppConfig()
        except (OSError, ValueError, TypeError, RecursionError, OverflowError):
            self.problem = True
            return AppConfig(relogin=False, start_on_launch=False)

    def save(self, config: AppConfig, *, options_only: bool = False) -> None:
        from dataclasses import replace
        if self._saved is None and self._fingerprint is None and self.path.exists():
            self.load()
        if self.problem:
            raise ValueError("原设置损坏或无法解密，已暂停守护。请先保留原文件并修复设置。")
        if self._saved and not self.unchanged(self._saved):
            raise ValueError("设置文件已在外部更改，请重新打开卫士后核对")
        if not options_only:
            config.validate()
        elif config.username or config.password or (self._saved and self._saved.username):
            raise ValueError("请先保存完整的账号信息")
        previous = self._saved
        same = previous and (previous.username, previous.password) == (config.username, config.password)
        revision = previous.credential_revision if same else secrets.token_hex(16)
        payload = config.public_dict()
        payload.pop("username", None)
        payload.update(schema_version=4, credential_revision=revision, options_only=options_only,
                       username_dpapi=protect_secret(config.username), password_dpapi=protect_secret(config.password))
        raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        atomic_save(self.path, raw)
        self._fingerprint = config.settings_stamp = hashlib.sha256(raw).digest()
        config.credential_revision = revision
        self._saved = replace(config)
