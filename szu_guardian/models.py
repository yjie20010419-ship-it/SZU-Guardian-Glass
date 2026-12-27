from __future__ import annotations

from dataclasses import asdict, dataclass, field


ZONE_AUTO = "auto"
ZONE_OFFICE = "office"
ZONE_DORMITORY = "dormitory"
VALID_ZONES = {ZONE_AUTO, ZONE_OFFICE, ZONE_DORMITORY}


@dataclass(slots=True)
class AppConfig:
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    zone: str = ZONE_OFFICE
    interval_minutes: int = 5
    autostart: bool = False
    start_on_launch: bool = True
    direct_mode: bool = True
    restart_uu_remote: bool = True
    relogin: bool = True
    exit_flclash: bool = False
    # Opaque revision changes only after saving a different credential pair.
    credential_revision: str = field(default="legacy", repr=False, compare=False)
    # Digest of the exact bytes saved by ConfigStore, including DPAPI
    # ciphertext. Only used in memory to bind a pending recovery to a file.
    settings_stamp: bytes = field(default=b"", repr=False, compare=False)

    def validate(self) -> None:
        if any(type(option) is not bool for option in (
            self.direct_mode, self.restart_uu_remote, self.relogin, self.exit_flclash,
            self.start_on_launch, self.autostart,
        )):
            raise ValueError("守护开关的值无效，请重新保存设置")
        if not isinstance(self.username, str) or not isinstance(self.password, str):
            raise ValueError("账号或密码格式无效")
        self.username = self.username.strip()
        if not self.username:
            raise ValueError("请输入校园网账号")
        if not self.password.strip():
            raise ValueError("请输入校园网密码")
        if self.zone not in VALID_ZONES:
            raise ValueError("请选择正确的网络区域")
        try:
            self.interval_minutes = int(self.interval_minutes)
        except (TypeError, ValueError) as exc:
            raise ValueError("监控间隔必须是整数分钟") from exc
        if not 1 <= self.interval_minutes <= 1440:
            raise ValueError("监控间隔应在 1 到 1440 分钟之间")

    def public_dict(self) -> dict[str, object]:
        data = asdict(self)
        data.pop("password", None)
        data.pop("credential_revision", None)
        data.pop("settings_stamp", None)
        return data
