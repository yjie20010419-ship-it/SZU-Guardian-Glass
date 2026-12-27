"""Observe the installed Windows app. No tray automation, synthetic input,
process control, third-party settings writes or private controller traffic.
"""
from __future__ import annotations

from pathlib import Path
from functools import lru_cache
import hashlib
import re

from . import uu_remote as system

from . import windows_state as win


def installed_main(path: Path, version: str) -> bool:
    """Match the machine-wide installer, never a working-directory executable."""
    import winreg
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                            0, winreg.KEY_READ | view) as base:
            for i in range(winreg.QueryInfoKey(base)[0]):
                try:
                    with winreg.OpenKey(base, winreg.EnumKey(base, i)) as key:
                        def get(name):
                            return winreg.QueryValueEx(key, name)[0]
                        if (get("DisplayName").startswith("FlClash ")
                                and get("Publisher") == "chen08209"
                                and get("DisplayVersion") == version
                                and Path(get("InstallLocation")) == path.parent):
                            return True
                except (OSError, TypeError, ValueError, AttributeError):
                    continue
    return False


@lru_cache(maxsize=8)
def _same_file(binary, packaged, stamp):
    def digest(filename):
        with filename.open("rb") as stream:
            checksum = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(block)
            return checksum.digest()
    return digest(binary) == digest(packaged)


def _helper_matches(main, helper):
    import winreg
    service = system.query_service("FlClashHelperService")
    if (not service or not service.running or service.pid != helper.pid
            or helper.name != "flclashhelperservice.exe" or helper.session != 0):
        return False
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                        r"SYSTEM\CurrentControlSet\Services\FlClashHelperService") as key:
        image = winreg.QueryValueEx(key, "ImagePath")[0]
    name = re.match(r'^"?([^"]+?FlClashHelperService\.exe)"?(?:\s|$)', image, re.I)
    if not name:
        return False
    binary, packaged = Path(name[1]), main.with_name("FlClashHelperService.exe")
    if (not binary.is_absolute() or binary.drive.startswith("\\\\")
            or binary.resolve(strict=True) != binary or packaged.resolve(strict=True) != packaged):
        return False
    stamp = tuple((v.st_ino, v.st_size, v.st_mtime_ns) for v in (binary.stat(), packaged.stat()))
    return _same_file(binary, packaged, stamp)


def _owns_listener(core, port):
    code, table = system._run([system._system_tool("netstat.exe"), "-ano", "-p", "TCP"], timeout=1)
    rows = system._socket_rows(table) if code == 0 else None
    if not rows:
        return False
    matching = {int(row[-1]) for row in rows if row[0] == "TCP" and row[3] == "LISTENING"
                and int(row[1].rsplit(":", 1)[-1]) == port and
                (system._endpoint(row[1]).is_loopback or system._endpoint(row[1]).is_unspecified)}
    return matching == {core.pid}


def proxy_identity(port: int, tunnel: int) -> tuple:
    """Prove the active app path independently from its control capability."""
    if not port and not tunnel:
        return ()
    inventory = win.processes()
    def only(name):
        found = [p for p in inventory.values() if p.name == name]
        if len(found) != 1:
            raise OSError("代理实例归属不明确")
        return found[0]
    main, core = only("flclash.exe"), only("flclashcore.exe")
    path = win.owned_image(main)
    filename, company, version = win.version_info(path)
    if (filename.casefold() != "flclash.exe" or company != "com.follow"
            or not installed_main(path, version)):
        raise OSError("代理程序身份未确认")
    parent = inventory.get(core.parent)
    if (not parent or parent.born >= core.born or
            (parent != main and not _helper_matches(path, parent))):
        raise OSError("代理内核归属不明确")
    if port and not _owns_listener(core, port):
        raise OSError("应用代理端口没有对应监听")
    if tunnel and win.tun_index() != tunnel:
        raise OSError("代理虚拟网卡变化")
    return main.identity, core.identity, parent.identity
