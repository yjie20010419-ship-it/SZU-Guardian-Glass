"""Read-only Windows snapshots. No WMI command lines, user names or packet data."""
from __future__ import annotations

from contextvars import ContextVar
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
import os
from pathlib import Path
import socket
import struct
import math
import time
import sys
import uuid


def dll(name: str):
    if sys.platform != "win32" or c.sizeof(c.c_void_p) != 8:
        raise OSError("需要 64 位 Windows")
    return c.WinDLL(name, use_last_error=True)


def api(lib, name, result, *types):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, list(types)
    return fn


def tcp_family_empty(version: int) -> bool:
    """Only an explicitly successful native query can establish an empty family.

    A truncated text listing cannot. A populated or oversized table, an
    unsupported API or a failed query is never evidence of absence.
    """
    family = {4: socket.AF_INET, 6: socket.AF_INET6}[version]
    get = api(dll("iphlpapi"), "GetExtendedTcpTable", w.DWORD,
              c.c_void_p, c.POINTER(w.DWORD), w.BOOL, w.ULONG, w.ULONG, w.ULONG)
    # TCP_TABLE_OWNER_PID_ALL includes both listeners and active sockets.
    # We need only the row count, not the endpoint or process information.
    data = c.create_string_buffer(256)
    size = w.DWORD(c.sizeof(data))
    count = w.DWORD.from_buffer(data)
    count.value = 0xffffffff
    code = get(data, c.byref(size), False, family, 5, 0)
    return code == 0 and c.sizeof(count) <= size.value <= c.sizeof(data) and count.value == 0


def single_adapter(adapter):
    from .direct_network import windows_adapter_dns_configs
    return windows_adapter_dns_configs() == [adapter]


def best_route(destination: str, source: str = "", index: int = 0) -> tuple[int, str]:
    """GetBestRoute2 for a pinned IPv4 route or the OS's IPv4/IPv6 choice."""
    family = socket.AF_INET6 if ":" in destination else socket.AF_INET
    if family == socket.AF_INET6 and source:
        raise OSError("不支持指定 IPv6 源地址")
    def address(ip):
        if family == socket.AF_INET6:
            return c.create_string_buffer(struct.pack("<HHI16sI", family, 0, 0,
                                                      socket.inet_pton(family, ip), 0), 28)
        return c.create_string_buffer(struct.pack("<HH4s20x", family, 0, socket.inet_aton(ip)), 28)
    # MIB_IPFORWARD_ROW2 starts with NET_LUID(8), index(4),
    # IP_ADDRESS_PREFIX(32), SOCKADDR_INET(28). Space for the entire row.
    row, chosen = c.create_string_buffer(256), c.create_string_buffer(28)
    call = api(dll("iphlpapi"), "GetBestRoute2", w.ULONG, c.c_void_p, w.ULONG, c.c_void_p,
               c.c_void_p, w.ULONG, c.c_void_p, c.c_void_p)
    if (call(None, index, address(source) if source else None, address(destination), 0, row, chosen)
            or struct.unpack_from("<H", chosen)[0] != family
            or (source and socket.inet_ntoa(chosen[4:8]) != source)):
        raise OSError("无法核实出接口")
    interface = struct.unpack_from("<I", row, 8)[0]
    if family == socket.AF_INET6:
        return interface, socket.inet_ntop(family, row[52:68])
    return interface, socket.inet_ntoa(row[48:52])


# Installed only on the monitor thread during the live optional exit.
# It sees each sample, including one which a later successful read replaces.
exit_watch = ContextVar("guardian_exit_watch", default=None)


class TunnelIndex(int):
    """Keep the interface extension data with this single GetIfEntry2 reading."""
    def __new__(cls, index, luid, guid, active=True):
        # Preserve a known inactive adapter's identity without treating it
        # as an active route. Plain 0 denotes the absence of this alias.
        item = super().__new__(cls, index if active else 0)
        item.binding = (int(index), luid, bytes(guid))
        return item

    def __getnewargs__(self):
        return (*self.binding, bool(self))


def same_tunnel(actual, original):
    # Full binding, not just an interface index which the OS can reuse.
    if not actual and not original and not (hasattr(actual, "binding") and hasattr(original, "binding")):
        return True  # an inactive interface can disappear after orderly teardown
    return (actual == original and getattr(actual, "binding", None)
            == getattr(original, "binding", None))


def tun_index() -> int:
    """Only the exact FlClash adapter. Never edit it or infer activity from a preference."""
    incident = exit_watch.get()
    try:
        sample = _tunnel_sample()
        if incident:
            incident.routes.check_tunnel(sample, before=not incident.terminated)
        return sample
    except (OSError, ValueError):
        if incident:
            incident.revoked = incident.revoked or "虚拟网卡身份或状态已改变，停止本轮操作"
        raise


def _tunnel_sample() -> int:
    ip = dll("iphlpapi")
    lookup = api(ip, "ConvertInterfaceAliasToLuid", w.ULONG, w.LPCWSTR, c.c_void_p)
    luid = c.c_uint64()
    error = lookup("FlClash", c.byref(luid))
    if error in (2, 87, 1168, 1231, 1232):  # unknown alias, including ERROR_INVALID_PARAMETER
        return 0
    if error or not luid.value:
        raise OSError("不能检查虚拟网卡")
    row = c.create_string_buffer(2048)
    struct.pack_into("<Q", row, 0, luid.value)
    if api(ip, "GetIfEntry2", w.ULONG, c.c_void_p)(row):
        raise OSError("不能检查接口状态")
    # offsetof(MIB_IF_ROW2, OperStatus) = 1156 on Windows.
    index = struct.unpack_from("<I", row, 8)[0]
    guid = row[12:28]
    if not index or not any(guid) or struct.unpack_from("<Q", row, 0)[0] != luid.value:
        raise OSError("虚拟网卡身份缺失")
    status = struct.unpack_from("<I", row, 1156)[0]
    if status in (2, 6, 7):
        return TunnelIndex(index, luid.value, guid, active=False)
    if status != 1:
        raise OSError("暂不能确认虚拟网卡是否仍接管")
    return TunnelIndex(index, luid.value, guid)


@dataclass(frozen=True, repr=False)
class Process:
    name: str
    pid: int
    born: int
    parent: int
    session: int
    transferred: int

    @property
    def identity(self):
        return (self.name, self.pid, self.born, self.session)


def processes() -> dict[int, Process]:
    """x64 SYSTEM_PROCESS_INFORMATION, including creation time and I/O counts."""
    query = api(dll("ntdll"), "NtQuerySystemInformation", w.ULONG,
                w.ULONG, c.c_void_p, w.ULONG, c.POINTER(w.ULONG))
    size = 2**20
    used = w.ULONG()
    for _ in range(4):
        buffer = c.create_string_buffer(size)
        status = query(5, buffer, size, c.byref(used))
        if status == 0xC0000004 and used.value < 32 * 2**20:
            size = max(used.value + 2**18, size * 2)
            continue
        if status or not 256 <= used.value <= size:
            raise OSError("系统进程清单不完整")
        break
    else:
        raise OSError("进程快照不稳定")
    output = {}
    offset = 0
    while True:
        if offset + 256 > used.value:
            raise OSError("进程条目不完整")
        step = struct.unpack_from("<I", buffer, offset)[0]
        end = offset + step if step else used.value
        if end > used.value or end < offset + 256:
            raise OSError("进程快照越界")
        length, room, pointer = struct.unpack_from("<HH4xQ", buffer, offset + 56)
        pid, parent, _, session = struct.unpack_from("<QQII", buffer, offset + 80)
        born = struct.unpack_from("<Q", buffer, offset + 32)[0]
        reads, writes = struct.unpack_from("<QQ", buffer, offset + 232)
        if pid:
            start = pointer - c.addressof(buffer)
            if (not length or length > room or length % 2 or pid in output
                    or start < offset + 256 or start + length > end):
                raise OSError("进程名称或编号无法核对")
            name = buffer[start:start + length].decode("utf-16-le").casefold()
            output[pid] = Process(name, pid, born, parent, session, reads + writes)
        if not step:
            break
        offset = end
    if os.getpid() not in output:
        raise OSError("进程清单缺少本进程")
    return output


def owned_image(process: Process, *, held=None) -> Path:
    """Check creation time, session, SID and canonical local image path."""
    k, adv = dll("kernel32"), dll("advapi32")
    close = api(k, "CloseHandle", w.BOOL, w.HANDLE)
    handle = held if held is not None else api(
        k, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)(0x1000, False, process.pid)
    if not handle:
        raise OSError("无法读取实例")
    def sid(h):
        token = w.HANDLE()
        if not api(adv, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, c.c_void_p)(h, 8, c.byref(token)):
            raise OSError("用户信息不可用")
        try:
            value, used = c.create_string_buffer(512), w.DWORD()
            if not api(adv, "GetTokenInformation", w.BOOL, w.HANDLE, w.DWORD, c.c_void_p,
                       w.DWORD, c.c_void_p)(token, 1, value, len(value), c.byref(used)):
                raise OSError("用户身份不可用")
            return value
        finally:
            close(token)
    try:
        if held is not None and api(k, "GetProcessId", w.DWORD, w.HANDLE)(handle) != process.pid:
            raise OSError("进程句柄与实例不符")
        local, other = sid(w.HANDLE(-1)), sid(handle)
        if not api(adv, "EqualSid", w.BOOL, c.c_void_p, c.c_void_p)(
                c.c_void_p.from_buffer(local), c.c_void_p.from_buffer(other)):
            raise OSError("实例不属于本用户")
        session, born = w.DWORD(), c.c_uint64()
        times = [c.c_uint64() for _ in range(3)]
        session_of = api(k, "ProcessIdToSessionId", w.BOOL, w.DWORD, c.POINTER(w.DWORD))
        if (not session_of(os.getpid(), c.byref(session)) or session.value != process.session
                or not api(k, "GetProcessTimes", w.BOOL, w.HANDLE, *([c.c_void_p] * 4))(
                    handle, c.byref(born), *map(c.byref, times)) or born.value != process.born):
            raise OSError("进程或会话已变化")
        length = w.DWORD(32768)
        path = c.create_unicode_buffer(length.value)
        if not api(k, "QueryFullProcessImageNameW", w.BOOL, w.HANDLE, w.DWORD, w.LPWSTR,
                   c.c_void_p)(handle, 0, path, c.byref(length)):
            raise OSError("安装位置未知")
        image = Path(path.value)
        if (image.name.casefold() != process.name or not image.is_absolute() or image.drive.startswith("\\")
                or api(k, "GetDriveTypeW", w.UINT, w.LPCWSTR)(image.anchor) != 3
                or image.resolve(strict=True) != image):
            raise OSError("安装位置不可信")
        return image
    finally:
        if held is None:
            close(handle)


def version_info(path: Path, fields=("OriginalFilename", "CompanyName", "ProductVersion")) -> tuple[str, ...]:
    v = dll("version")
    size = api(v, "GetFileVersionInfoSizeW", w.DWORD, w.LPCWSTR, c.c_void_p)(str(path), None)
    if not 0 < size < 2**20:
        raise OSError("版本信息缺失")
    data = c.create_string_buffer(size)
    if not api(v, "GetFileVersionInfoW", w.BOOL, w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p)(
            str(path), 0, size, data):
        raise OSError("版本信息不可读")
    def lookup(name):
        p, n = c.c_void_p(), w.UINT()
        if (not api(v, "VerQueryValueW", w.BOOL, c.c_void_p, w.LPCWSTR, c.c_void_p, c.c_void_p)(
                data, name, c.byref(p), c.byref(n)) or not p.value or not n.value):
            raise OSError("版本字段缺失")
        return p, n.value
    location, count = lookup(r"\VarFileInfo\Translation")
    if count < 4:
        raise OSError("版本语言未知")
    lang, code = struct.unpack("<HH", c.string_at(location, 4))
    def field(name):
        value, n = lookup(f"\\StringFileInfo\\{lang:04x}{code:04x}\\{name}")
        return c.wstring_at(value, n).strip("\x00 ")
    return tuple(field(key) for key in fields)


def signed(path: Path) -> bool:
    """Offline Authenticode validation. No network lookups or prompts."""
    class File(c.Structure):
        _fields_ = [("size", w.DWORD), ("name", w.LPCWSTR), ("handle", w.HANDLE), ("subject", c.c_void_p)]
    class Trust(c.Structure):
        _fields_ = [
            ("size", w.DWORD), ("callbacks", c.c_void_p), ("sip", c.c_void_p), ("ui", w.DWORD),
            ("revocation", w.DWORD), ("choice", w.DWORD), ("file", c.POINTER(File)),
            ("state", w.DWORD), ("data", w.HANDLE), ("url", w.LPWSTR), ("flags", w.DWORD),
            ("context", w.DWORD), ("settings", c.c_void_p),
        ]
    action = uuid.UUID("00aac56b-cd44-11d0-8cc2-00c04fc295ee").bytes_le
    file = File(c.sizeof(File), str(path))
    spec = Trust(size=c.sizeof(Trust), ui=2, choice=1, file=c.pointer(file), flags=0x1010)
    verify = api(dll("wintrust"), "WinVerifyTrust", w.LONG, w.HWND, c.c_void_p, c.c_void_p)
    return verify(w.HWND(-1), action, c.byref(spec)) == 0


def video_activity(server: int, client: int) -> bool:
    """Veto positive video-engine activity for the two pinned processes.

    No matching video instance is *neutral*, never evidence of an idle
    session. Bad or missing provider data raises instead of returning zero.
    """
    class Value(c.Structure):
        _fields_ = [("status", w.DWORD), ("value", c.c_double)]

    class Item(c.Structure):
        _fields_ = [("name", w.LPWSTR), ("counter", Value)]

    pdh = dll("pdh")
    handle = c.c_void_p
    query, counter = handle(), handle()
    new = api(pdh, "PdhOpenQueryW", w.ULONG, w.LPCWSTR, c.c_size_t, handle)
    add = api(pdh, "PdhAddEnglishCounterW", w.ULONG, handle, w.LPCWSTR, c.c_size_t, handle)
    collect = api(pdh, "PdhCollectQueryData", w.ULONG, handle)
    array = api(pdh, "PdhGetFormattedCounterArrayW", w.ULONG, handle, w.DWORD, handle, handle, handle)
    if new(None, 0, c.byref(query)):
        raise OSError("视频计数源不可用")
    try:
        if add(query, r"\GPU Engine(*)\Utilization Percentage", 0, c.byref(counter)) or collect(query):
            raise OSError("视频计数器不可用")
        time.sleep(0.15)
        if collect(query):
            raise OSError("视频计数采样失败")
        size, count = w.DWORD(), w.DWORD()
        # PDH_FMT_DOUBLE and PDH_MORE_DATA
        for _ in range(3):
            if (array(counter, 0x200, c.byref(size), c.byref(count), None) != 0x800007D2
                    or not 0 < size.value <= 16 * 1024 * 1024):
                raise OSError("视频计数不可读")
            buffer = c.create_string_buffer(size.value)
            code = array(counter, 0x200, c.byref(size), c.byref(count), buffer)
            if code != 0x800007D2:
                break
            size.value = 0
        if code or not 0 < count.value <= len(buffer) // c.sizeof(Item):
            raise OSError("视频计数不完整")
        for row in (Item * count.value).from_buffer(buffer):
            name = row.name.casefold()
            if not ((name.startswith(f"pid_{server}_") and "_engtype_videoencode" in name)
                    or (name.startswith(f"pid_{client}_") and "_engtype_videodecode" in name)):
                continue
            if row.counter.status not in (0, 1) or not math.isfinite(row.counter.value) or row.counter.value < 0:
                raise OSError("视频计数无效")
            if row.counter.value > 0:
                return True
        return False
    finally:
        api(pdh, "PdhCloseQuery", w.ULONG, handle)(query)


def remote_desktop() -> bool:
    """RDP/shadow sessions. Avoid reading user names, network addresses or secrets."""
    class Row(c.Structure):
        _fields_ = [("session", w.DWORD), ("station", c.c_void_p), ("state", w.DWORD)]
    user, wts = dll("user32"), dll("wtsapi32")
    if user.GetSystemMetrics(0x1000) or user.GetSystemMetrics(0x2001):
        return True
    enum = api(wts, "WTSEnumerateSessionsW", w.BOOL, w.HANDLE, w.DWORD, w.DWORD,
               c.c_void_p, c.c_void_p)
    info = api(wts, "WTSQuerySessionInformationW", w.BOOL, w.HANDLE, w.DWORD, w.DWORD,
               c.c_void_p, c.c_void_p)
    release = api(wts, "WTSFreeMemory", None, c.c_void_p)
    rows, count = c.POINTER(Row)(), w.DWORD()
    if not enum(None, 0, 1, c.byref(rows), c.byref(count)) or not count.value:
        raise OSError("桌面会话清单不完整")
    try:
        # Only the optional exit has an original interactive owner. Its
        # process and HKCU can survive fast user switching. Reuse this
        # very WTS table; don't collect users or infer a switch from a
        # locked desktop, a background session or a disconnected bystander.
        incident = exit_watch.get()
        if incident:
            own = incident.target.instance[3]
            own_states = [rows[n].state for n in range(count.value) if rows[n].session == own]
            other_active = any(rows[n].session not in (0, own) and rows[n].state == 0 for n in range(count.value))
            if other_active and 4 in own_states:  # WTSActive elsewhere, WTSDisconnected here
                incident.revoked = incident.revoked or "已检测到交互会话切换，原许可失效"
            elif other_active and not own_states:
                incident.revoked = incident.revoked or "无法核实原交互会话，停止本轮操作"
        for i in range(count.value):
            row = rows[i]
            if not row.session or row.state not in (0, 1, 2, 3):
                continue
            value, size = c.c_void_p(), w.DWORD()
            if not info(None, row.session, 16, c.byref(value), c.byref(size)):
                raise OSError("远程桌面状态不明")
            try:
                if size.value < 2 or not value.value:
                    raise OSError("远程桌面状态不全")
                if c.c_ushort.from_address(value.value).value or row.state == 3:
                    return True
            finally:
                release(value)
        return False
    finally:
        release(rows)
