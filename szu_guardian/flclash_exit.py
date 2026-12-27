"""Bounded, opt-in termination of the current user’s one official main process.

The service and cross-session core are observed only. A successful API
return is never proof of cleanup, native routing or restored access.
"""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
import ipaddress
from pathlib import Path

from . import flclash, paths, proxy_cleanup, windows_state as win

VERSION = "0.9.7+2026122018"
APP_ID = "728b3532-c74b-4870-9068-be70fe12a3e6"
ACCESS = 0x1000 | 0x100000 | 0x0001  # QUERY_LIMITED_INFORMATION, SYNCHRONIZE, TERMINATE
WAIT_TIMEOUT = 0x102
MAIN = "flclash.exe"
CORE = "flclashcore.exe"


@dataclass(frozen=True, repr=False)
class Target:
    instance: tuple
    core: tuple
    path: Path


def _install_matches(path):
    """Reject ambiguous machine installations. Ignore current-user registrations."""
    import winreg
    folders = set()
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                            0, winreg.KEY_READ | view) as root:
            for index in range(winreg.QueryInfoKey(root)[0]):
                key_name = winreg.EnumKey(root, index)
                name_id = key_name.casefold().removesuffix("_is1").strip("{}")
                with winreg.OpenKey(root, key_name) as key:
                    try:
                        name = winreg.QueryValueEx(key, "DisplayName")[0]
                    except FileNotFoundError:
                        if name_id == APP_ID:
                            return False
                        continue
                    matches = isinstance(name, str) and name.startswith("FlClash ")
                    if name_id != APP_ID and not matches:
                        continue
                    if (name_id != APP_ID or not matches
                            or winreg.QueryValueEx(key, "Publisher")[0] != "chen08209"
                            or winreg.QueryValueEx(key, "DisplayVersion")[0] != VERSION):
                        return False
                    folders.add(Path(winreg.QueryValueEx(key, "InstallLocation")[0]))
    return folders == {path.parent}


def instances():
    # A helper service can be running even after a clean exit.
    return [p for p in win.processes().values() if p.name in (MAIN, CORE)]


def identify(routing) -> Target:
    if (not routing or not routing.verified or not routing.intercepted
            or len(routing.owner) != 3
            or flclash.proxy_identity(routing.proxy_port, routing.tunnel) != routing.owner):
        raise OSError("代理归属变化")
    main, core, _ = routing.owner
    inventory = instances()
    if (len(inventory) != 2 or {p.identity for p in inventory} != {main, core}
            or main[0] != MAIN or core[0] != CORE
            or any(identity[1] <= 0 or identity[2] <= 0 for identity in routing.owner)):
        raise OSError("代理实例或内核变化")
    process = next(p for p in inventory if p.identity == main)
    path = win.owned_image(process)
    if not registered(path):
        raise OSError("仅支持已核验的官方安装版")
    return Target(main, core, path)


def registered(path):
    fields = ("CompanyName", "ProductName", "FileDescription", "OriginalFilename",
              "InternalName", "FileVersion", "ProductVersion")
    return (win.version_info(path, fields) == ("com.follow", "clash", "FlClash", "FlClash.exe",
                                             "clash", VERSION, VERSION) and _install_matches(path))


def terminate_main(target, allowed):
    """No name-based action. Verify and operate through the same live handle."""
    k = win.dll("kernel32")
    process_open = win.api(k, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    close = win.api(k, "CloseHandle", w.BOOL, w.HANDLE)
    wait = win.api(k, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
    terminate = win.api(k, "TerminateProcess", w.BOOL, w.HANDLE, w.UINT)
    inventory = instances()
    if len(inventory) != 2 or {p.identity for p in inventory} != {target.instance, target.core}:
        return False, "代理进程已变化，未结束"
    current = next(p for p in inventory if p.identity == target.instance)
    handle = process_open(ACCESS, False, current.pid)
    if not handle:
        return False, "权限不足，未结束 FlClash" if c.get_last_error() == 5 else "无法打开原 FlClash 主进程"
    try:
        # held validates the handle PID, creation time, user SID, session
        # and canonical local executable, including across PID reuse.
        if (win.owned_image(current, held=handle) != target.path or wait(handle, 0) != WAIT_TIMEOUT
                or not allowed() or wait(handle, 0) != WAIT_TIMEOUT):
            return False, "进程或保护状态已变化，未结束"
        if not terminate(handle, 1):
            return False, "结束 FlClash 权限不足" if c.get_last_error() == 5 else "未确认结束请求"
        # TerminateProcess is asynchronous. A return code alone must
        # never authorise the optional residual-proxy write.
        if wait(handle, 1500) != 0:
            return False, "未确认原主程序已结束，保留系统代理"
        return True, "已确认原 FlClash 主程序结束，等待内核与接管释放"
    finally:
        close(handle)


class ReleaseLost(OSError):
    """Observation that permanently revokes this incident's authority."""


MANUAL_PENDING = "系统代理仍启用，请检查失效的本地代理"
CORE_PENDING = "FlClash 内核仍在运行，未停止内核或辅助服务"
MAIN_PENDING = "FlClash 主程序仍在运行"


same_tunnel = win.same_tunnel


class ExitRoutes:
    """In-memory path continuity for one incident, including orderly TUN teardown."""
    def __init__(self, route, original):
        self.old = original
        self.removed = not original.tunnel
        self.destinations = ()
        self.application = {}
        self.observed = set()  # all addresses seen in this monitor pass, even if DNS rotates
        self.tunnel_routes = set()
        self.returned = set()
        self.physical_routes = {}
        self.verify(route, refresh=True, before=True)

    def check_tunnel(self, tunnel, *, before):
        original = self.old.tunnel
        if (hasattr(tunnel, "binding") and tunnel.binding != getattr(original, "binding", None)):
            raise ReleaseLost("虚拟网卡绑定发生变化，无法沿用原许可")
        if (before and not same_tunnel(tunnel, original)
                or tunnel and (self.removed or not same_tunnel(tunnel, original))):
            raise ReleaseLost("虚拟网卡新增、换代或再次接管")
        if not tunnel:
            self.removed = True

    def _destination(self, adapter, destination, tunnel, *, before, current):
        addr = ipaddress.ip_address(destination)
        fake = addr.version == 4 and addr in paths.FAKE_IP_NETWORK
        if addr.is_multicast or not (addr.is_global or fake):
            raise ReleaseLost("应用解析与原出口不符")
        idx, gateway = win.best_route(destination)
        if idx == self.old.physical:
            if (fake and current or addr.version == 4 and gateway != adapter.gateway):
                raise ReleaseLost("物理路由或虚拟地址不符")
            # IPv4 already has a verified campus gateway. IPv6 next hops
            # can differ by target. Compare each with its own prior sample.
            key = addr.version, addr.packed
            native = idx, ipaddress.ip_address(gateway)
            if (native[1].version != addr.version
                    or self.physical_routes.setdefault(key, native) != native):
                raise ReleaseLost("同一目标的物理出口或下一跳已变化")
            self.returned.add(destination)
        elif idx and idx == tunnel:
            key = (addr.version, gateway)
            if (destination in self.returned or not before and key not in self.tunnel_routes):
                raise ReleaseLost("检测到新的虚拟接管路由")
            self.tunnel_routes.add(key)
        else:
            raise ReleaseLost("普通应用实际出口新增或归属不明")
        return idx

    def observe(self, route, tunnel, host, *, before):
        """Consume the actual system answer once and check every route now."""
        self.check_tunnel(tunnel, before=before)
        ordinary = tuple(paths._app_addresses(host))
        if not 1 <= len(ordinary) <= 16:
            raise ReleaseLost("应用出口无法核实")
        indices = {self._destination(route.adapter, address, tunnel, before=before, current=True)
                   for address in ordinary}
        self.observed.update(ordinary)
        self.application[host] = ordinary
        return indices

    def verify(self, route, *, refresh=False, before=False, observed=None):
        old, adapter = self.old, route.adapter
        tunnel = win.tun_index() if observed is None else observed
        if (not route.current() or not win.single_adapter(adapter) or adapter.if_index != old.physical
                or route.resolve(paths.PORTAL)[0] != old.portal
                or win.best_route(old.portal, route.source_ip, old.physical)
                != (old.physical, adapter.gateway)):
            raise ReleaseLost("原物理网卡、认证路由或网关发生变化")
        self.check_tunnel(tunnel, before=before)

        if refresh:
            selected = set()
            for host in paths.DOMESTIC:
                physical = route.public_answers(host)
                if not physical:
                    raise ReleaseLost("未确认原物理出口")
                selected.update(physical)
                self.observe(route, tunnel, host, before=before)
                selected.update(self.application[host])
            self.destinations = tuple(sorted(selected))
        if not self.destinations:
            raise ReleaseLost("缺少实际出口依据")
        # Include transient answers from both sides of the most recent
        # application GETs. Never redo DNS after the final remote vote.
        for destination in sorted(self.observed.union(self.destinations)):
            self._destination(adapter, destination, tunnel, before=before, current=refresh)
        final = win.tun_index()
        self.check_tunnel(final, before=before)
        if not same_tunnel(final, tunnel):
            raise ReleaseLost("核验期间虚拟出口发生变化")
        return tunnel


def current_manual(routing):
    try:
        manual = paths.windows_proxy()
    except (OSError, ValueError):
        raise ReleaseLost("系统代理或自动配置脚本（PAC）无法核实") from None
    if manual not in ((0, ()), (routing.proxy_port, routing.bypass)):
        raise ReleaseLost("系统代理设置已改变")
    return bool(manual[0])


def direct_settings():
    state = proxy_cleanup._query()
    if (state.pac or state.flags != 1 or state.effective != 1 or not proxy_cleanup.per_user()):
        raise ReleaseLost("手动代理或自动配置状态不一致")
    return state


def manual_state(routing, baseline=None, expected_off=None):
    manual = current_manual(routing)
    if manual:
        if not baseline or not baseline.matches():
            raise ReleaseLost("手动代理接管、策略或设置已改变")
    elif expected_off is None or direct_settings() != expected_off:
        raise ReleaseLost("手动代理已关，但原目标、例外或自动配置已变化")
    return manual


def released(target, routing, *, route, evidence, refresh=False, baseline=None, expected_off=None):
    """Distinguish known shutdown in progress from a lost chain of evidence.

    Sample all relevant resources even if the original core is still
    listed. A later good observation cannot undo a witnessed replacement.
    """
    remaining = instances()
    if any(p.identity not in (target.instance, target.core) for p in remaining) or len(remaining) > 2:
        raise ReleaseLost("检测到其他代次的代理进程，停止本轮处理")
    manual = manual_state(routing, baseline, expected_off)
    owners = proxy_cleanup.listeners(routing.proxy_port)
    if owners and (not any(p.identity == target.core for p in remaining)
                   or {pid for _, pid in owners} != {target.core[1]}):
        raise ReleaseLost("原代理端口已被其他进程占用或归属不明")
    if evidence is None:
        raise ReleaseLost("缺少结束前出口基线")
    tunnel = evidence.verify(route, refresh=refresh)
    if any(p.name == MAIN for p in remaining):
        return MAIN_PENDING
    if remaining:
        return CORE_PENDING
    if manual:
        return MANUAL_PENDING
    if tunnel:
        return "虚拟网卡（TUN）尚未释放"
    return ""


def residual_paths(route, prior, *, strict=False):
    """Display only. Never identify an unknown proxy as an authorised route."""
    unknown = paths.Quality.UNKNOWN
    direct = app = unknown
    try:
        route.validate_campus(paths.DOMESTIC)
        direct = paths.probe(route, prior, direct=True)
        # No PAC, proxy credentials or new third-party proxy destinations.
        # Probe only the original verified loopback port or native settings.
        port, bypass = paths.windows_proxy()
        if (port, bypass) not in ((0, ()), (prior.proxy_port, prior.bypass)):
            raise ReleaseLost("代理设置发生变化")
        used = paths.Routing(prior.physical, prior.portal, port, bypass=bypass)
        app = paths.probe(route, used, direct=False)
        if paths.windows_proxy() != (port, bypass) or not route.current():
            raise ReleaseLost("检测期间代理或出口发生变化")
    except (OSError, ValueError):
        if strict:
            raise ReleaseLost("残留复测期间设置或网络状态无法核对") from None
        app = unknown
    # No routing proof is returned. Even two timeouts cannot arm a write.
    return paths.Diagnosis(direct, app)
