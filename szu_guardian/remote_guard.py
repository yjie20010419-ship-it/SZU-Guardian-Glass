"""Read-only remote-session veto for a current-device campus logout.

Independent of the existing, intentionally stricter UU *restart* probe.
No commands to establish/disconnect a session or read user/device lists.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from contextvars import ContextVar
from enum import Enum
from functools import lru_cache

from . import uu_remote as uu, windows_state as win
from .storage import unique_fields

SERVER = uu.ONLINE_IMAGE.lower()
CLIENT = uu.CLIENT_IMAGE.lower()
UU = {CLIENT, *(item.lower() for item in uu.SERVICE_IMAGES)}
REMOTE_TOOLS = {"sshd.exe", "sshd-session.exe", "mstsc.exe", "msrdc.exe", "rustdesk.exe",
                "teamviewer.exe", "sunloginclient.exe", "anydesk.exe", "todesk.exe",
                "uuyc-mux.exe", "conpty_bridge.exe", "gameviewerlite.exe", "ssh.exe", "plink.exe"}
FORWARDERS = {"flclash.exe", "flclashcore.exe", "clash-meta.exe", "mihomo.exe", "ssh.exe",
              "tailscaled.exe", "cloudflared.exe", "frpc.exe", "frps.exe", "socat.exe",
              "zerotier-one_x64.exe", "ngrok.exe"}


class Activity(Enum):
    IDLE = "未检测到远控"
    ACTIVE = "有远程会话或近期远控活动"
    UNKNOWN = "无法确认远控空闲"


@dataclass(frozen=True, repr=False)
class Sample:
    state: Activity
    # Process generations, listening/transport identities and counters
    # are used only within this monitor. Never log the sample.
    identity: tuple = ()
    server_io: int = 0
    client: win.Process | None = None
    server: win.Process | None = None
    reason: str = ""


def cli_state(text: str) -> Activity:
    """Require an affirmative idle response, never an empty stdout/exit code."""
    text = text.strip().lstrip("\ufeff")
    if text == "No active device connections":
        return Activity.IDLE
    try:
        result = json.loads(text, object_pairs_hook=unique_fields)
    except (TypeError, ValueError, RecursionError):
        return Activity.UNKNOWN
    if not isinstance(result, dict):
        return Activity.UNKNOWN
    data = result.get("data", result)
    if not isinstance(data, dict):
        return Activity.UNKNOWN
    layers = (result, data) if data is not result else (data,)
    flags = ("hasActiveConnections", "isControlled", "isControlling", "pending", "reconnecting",
             "handshaking", "isReconnecting", "isConnecting", "isBeingControlled")
    # Activity in either layer wins even when a nested list is empty.
    for layer in layers:
        if (any(layer.get(k) is True for k in flags)
                or isinstance(layer.get("connections"), list) and layer["connections"]
                or any(type(layer.get(k)) is int and layer[k] > 0 for k in ("total", "activeSessions"))):
            return Activity.ACTIVE
    for layer in layers:
        if (layer.get("success", True) is not True or layer.get("error") not in (None, "", False)
                or type(layer.get("code", 0)) is not int or layer.get("code", 0) not in (0, 200)
                or any(k in layer and type(layer[k]) is not bool for k in flags)
                or "connections" in layer and not isinstance(layer["connections"], list)
                or any(k in layer and type(layer[k]) is not int for k in ("total", "activeSessions"))
                or layer.get("activeSessions", 0) != 0 or layer.get("total", 0) != 0
                or layer.get("connectionState") not in (None, "idle", "disconnected")):
            return Activity.UNKNOWN
    if data.get("hasActiveConnections") is False and data.get("connections") == [] and data.get("total") == 0:
        return Activity.IDLE
    return Activity.UNKNOWN


@lru_cache(maxsize=8)
def _trusted_tools(main, cli, _version_stamp):
    client, tool = win.version_info(main), win.version_info(cli)
    return (client[0].lower() == CLIENT and tool[0].lower() == "uuyc-cli.exe"
            and client[1] == tool[1] == "NetEase" and client[2] == tool[2]
            and win.signed(main) and win.signed(cli))


def device_state(client: win.Process) -> Activity:
    # The CLI reports controller-side sessions. It is not sufficient to
    # exclude an incoming viewer. Check the server data plane separately.
    main = win.owned_image(client)
    tool = main.with_name("uuyc-cli.exe")
    if tool.resolve(strict=True) != tool:
        return Activity.UNKNOWN
    stamp = tuple((s.st_ino, s.st_size, s.st_mtime_ns) for s in (main.stat(), tool.stat()))
    if not _trusted_tools(main, tool, stamp):
        return Activity.UNKNOWN
    result = subprocess.run(
        [str(tool), "device", "status", "--json"], cwd=main.parent, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2, creationflags=0x08000000,
    )
    if result.returncode or not result.stdout or len(result.stdout) > 65536:
        return Activity.UNKNOWN
    return cli_state(result.stdout.decode("utf-8"))


def _port(text):
    return int(text.rsplit(":", 1)[-1])


def classify(processes, rows, rdp: bool, *, frontend_exited=False) -> Sample:
    """Conservative classification of already parsed snapshots."""
    busy, unknown = Sample(Activity.ACTIVE), Sample(Activity.UNKNOWN)
    if rdp:
        return Sample(Activity.ACTIVE, reason="检测到 Windows 远程桌面或协助会话")
    if not rows or not processes:
        return Sample(Activity.UNKNOWN, reason="无法完整读取进程与端点")
    viewers = [p for p in processes.values() if p.name in UU]
    required = UU - {CLIENT} if frontend_exited else UU
    if (viewers or frontend_exited) and (len(viewers) != len(required)
            or {p.name for p in viewers} != required or any(not p.born for p in viewers)):
        return unknown
    if any(p.name.startswith("gameviewer") and p.name not in UU for p in processes.values()):
        return unknown
    client = next((p for p in viewers if p.name == CLIENT), None)
    server = next((p for p in viewers if p.name == SERVER), None)
    if client and (os.getpid() not in processes or client.session != processes[os.getpid()].session):
        return unknown
    mappings = {}
    listeners = set()
    for row in rows:
        pid = int(row[-1])
        if row[0] == "TCP":
            if row[3] == "LISTENING":
                listeners.add((pid, _port(row[1])))
            elif row[3] == "ESTABLISHED":
                mappings.setdefault((row[1], row[2]), []).append(pid)
    uu_listeners = [row for row in rows if row[0] == "TCP" and row[3] == "LISTENING"
                    and int(row[-1]) in processes and processes[int(row[-1])].name in UU]
    server_ports = []
    udp, signaling = 0, 0
    for row in rows:
        pid = int(row[-1])
        who = processes.get(pid)
        if not who or not pid:
            if uu._listener_overlap(row, uu_listeners):
                return Sample(Activity.UNKNOWN, reason="UU 监听端口有归属不明的活动连接，稍后复查")
            # A disappearing process owning a live remote session port is
            # ambiguous. Unrelated TIME_WAIT rows often belong to PID zero.
            if row[0] == "TCP" and row[3] == "ESTABLISHED" and _port(row[1]) in (22, 3389):
                return unknown
            continue
        name = who.name
        if row[0] == "UDP":
            if name not in UU:
                continue
            if row[2] != "*:*":
                return busy
            if name != SERVER or not uu._endpoint(row[1]).is_unspecified:
                return unknown
            udp += 1
            if udp > 1:
                return busy
            server_ports.append(tuple(row))
            continue
        state = row[3]
        if state in ("TIME_WAIT", "CLOSED", "CLOSE_WAIT"):
            if name in UU and state == "CLOSE_WAIT":
                return Sample(Activity.UNKNOWN, reason="UU 连接正在退出，等待稳定")
            continue
        if state == "LISTENING":
            if name in UU:
                server_ports.append(tuple(row))
            continue
        remote = uu._endpoint(row[2])
        peers = mappings.get((row[2], row[1]), ())
        other = processes.get(peers[0]) if len(peers) == 1 else None
        peer = other.name if other else None
        if (_port(row[1]) in (22, 3389, 5900, 5901) or
                name in REMOTE_TOOLS and (not remote.is_loopback or not other or peer in FORWARDERS)):
            return busy
        if name in {"orca.exe", "orca-ide.exe", "orca-runtime.exe"}:
            # A local GUI or an ordinary outgoing web request is not a
            # forwarded remote listener. Include local reverse proxies.
            if (pid, _port(row[1])) in listeners:
                if not remote.is_loopback or peer in FORWARDERS:
                    return busy
                if (not other or other.session != who.session or peer not in
                        {"orca.exe", "orca-ide.exe", "orca-cli.exe", "orca-runtime.exe"}):
                    return unknown
            continue
        if name not in UU:
            continue
        if state != "ESTABLISHED":
            return Sample(Activity.UNKNOWN, reason="UU 连接正在建立、退出或状态未知")
        if remote.is_loopback:
            if not other or other.name not in UU or not uu._endpoint(row[1]).is_loopback:
                return unknown  # e.g. a local SOCKS forward
            continue
        if (not remote.is_global or _port(row[2]) != 443
                or name not in (SERVER, CLIENT) or (pid, _port(row[1])) in listeners):
            return busy
        if name == CLIENT:
            server_ports.append(tuple(row))  # controller transport changes invalidate an old sample
        if name == SERVER:
            signaling += 1
            if signaling > 1:
                return busy
            server_ports.append(tuple(row))
    if not viewers:
        return Sample(Activity.IDLE)
    if (not any(p == server.pid for p, _ in listeners)
            or not server.transferred or any(p.name in {"conpty_bridge.exe", "uuyc-mux.exe"}
                                            and p.parent in {v.pid for v in viewers} for p in processes.values())):
        return unknown
    identities = tuple(sorted(p.identity for p in viewers))
    return Sample(Activity.IDLE, (identities, tuple(sorted(server_ports))), server.transferred, client, server)


# During an opt-in exit transaction, the same OS snapshot must also
# veto ownership conflicts. No raw process or socket table is retained.
inspection = ContextVar("guardian_snapshot_check", default=None)


def system_sample() -> Sample:
    observer = inspection.get()
    first = win.processes()
    rdp = win.remote_desktop()
    code, raw = uu._run([uu._system_tool("netstat.exe"), "-ano"], timeout=1)
    rows = uu._socket_rows(raw) if code == 0 else None
    second = win.processes()
    if observer:
        observer(first, second, rows)
    def significant(snapshot):
        return {p.identity for p in snapshot.values()
                if p.name in UU | REMOTE_TOOLS | FORWARDERS or p.name.startswith("orca")}
    if significant(first) != significant(second):
        return Sample(Activity.UNKNOWN)
    result = classify(second, rows, rdp)
    if result.client:
        service = uu.query_service()
        if not service or not service.running or service.pid not in second or second[service.pid].name != "gameviewerservice.exe":
            return Sample(Activity.UNKNOWN, reason="UU 后台服务与进程身份不一致")
    return result


class RemoteGuard:
    """Quiet server *and* explicit device status, sampled across an interval.

    A persistent signalling socket or the server's idle UDP bind alone is
    neither proof of an active session nor permission to interrupt one.
    """
    QUIET = 60
    RECENT = 120
    MAX_GAP = 240
    MAX_RATE = 4096  # bytes/s of total server I/O, including non-network I/O

    def __init__(self, clock=time.monotonic, reader=system_sample, cli=device_state,
                 video=None):
        self.clock, self.reader, self.cli = clock, reader, cli
        self.video = video or win.video_activity
        self.reason = ""
        self.last = None
        self.since = self.stamp = self.hold_until = 0.0
        self.validated = None
        self.signals_at = None

    def observe(self):
        now = self.clock()
        try:
            sample = self.reader()
        except Exception:
            observer = inspection.get()
            if observer:
                observer(None, None, None)
            sample = Sample(Activity.UNKNOWN)
        self.reason = sample.reason
        previous, elapsed = self.last, now - self.stamp
        self.last, self.stamp = sample, now
        status = sample.state
        if previous and previous.state is Activity.IDLE and sample.state is Activity.IDLE:
            if previous.identity != sample.identity or not 0 <= elapsed <= self.MAX_GAP:
                status = Activity.UNKNOWN
                self.reason = "远程组件、端点或采样间隔变化，重新观察"
            elif sample.client:
                delta = sample.server_io - previous.server_io
                if delta < 0:
                    status = Activity.UNKNOWN
                elif delta > self.MAX_RATE * max(1.0, elapsed):
                    status = Activity.ACTIVE
        if status is not Activity.IDLE:
            self.reason = self.reason or status.value
            self.validated = None
            self.since = now
            self.hold_until = max(self.hold_until, now + self.RECENT)
        elif not previous or previous.state is not Activity.IDLE:
            self.since = now
        if status is Activity.IDLE:
            if now < self.hold_until:
                self.reason = "近期远程活动或状态变化，正在保护并重新观察"
                return Activity.UNKNOWN
            if sample.client and now - self.since < self.QUIET:
                self.reason = "正在核实 UU 待机，需连续稳定至少 60 秒"
                return Activity.UNKNOWN
        return status

    def confirm(self) -> Activity:
        self.validated = None
        self.signals_at = None
        start = self.clock()
        status = self.observe()
        if status is not Activity.IDLE:
            return status
        client = self.last.client
        if client:
            try:
                if not self.last.server:
                    raise OSError
                # Run the potentially slow controller tool first. Streaming
                # can start while it is reading a quiet controller report.
                state = self.cli(client)
                # Include video collection and *all* subsequent endpoint
                # scans in one freshness budget. None resets the clock.
                self.signals_at = self.clock()
                if state is Activity.IDLE and self.video(self.last.server.pid, client.pid):
                    self.reason = "UU 有视频传输迹象，保留远程连接"
                    state = Activity.ACTIVE
            except Exception:
                state = Activity.UNKNOWN
            if state is not Activity.IDLE:
                self.reason = self.reason or ("UU 有设备连接或正在建立连接" if state is Activity.ACTIVE
                                               else "无法核对 UU 设备或视频活动状态")
                self.hold_until = self.clock() + self.RECENT
                return state if state is Activity.ACTIVE else Activity.UNKNOWN
        if self.observe() is not Activity.IDLE or not 0 <= self.clock() - start <= 3:
            self.reason = self.reason or "远程状态复查超时"
            return Activity.UNKNOWN
        self.validated = self.last.identity, self.clock(), start
        return Activity.IDLE

    def fresh_signals(self, limit=1.0) -> bool:
        return self.signals_at is None or 0 <= self.clock() - self.signals_at <= limit

    def immediate(self) -> bool:
        start = self.clock()
        proof = self.validated
        self.validated = None
        if not proof or not 0 <= start - proof[1] <= 0.5:
            return False
        now_idle = self.observe() is Activity.IDLE
        return (now_idle and self.last.identity == proof[0] and self.fresh_signals(0.75)
                and 0 <= self.clock() - proof[1] <= 0.75
                and 0 <= self.clock() - proof[2] <= 3
                and 0 <= self.clock() - start <= 0.5)


class RestartGuard(RemoteGuard):
    """An additional veto for the pre-existing 3 × 10 s UU restart checks.

    Restart still requires a server without any active remote transport.
    Its three separate observations span 20 seconds. They do not authorize
    a campus logout, which has a separate, longer standby observation.
    """
    QUIET = 20

    def remember(self) -> bool:
        self.observe()
        return bool(self.last.state is Activity.IDLE and self.last.client and self.last.server
                    and not self.hold_until)

    def final(self) -> bool:
        return bool(self.last and self.last.client and self.confirm() is Activity.IDLE
                    and self.immediate())

    def listeners(self):
        return tuple(row for row in self.last.identity[1] if row[0] == "TCP" and row[3] == "LISTENING")

    def after_frontend(self, service, cancelled) -> bool:
        # The client has exited. Do not run a CLI that could start it again.
        # Rebuild the exact remaining inventory, excluding *only* that PID.
        try:
            start = self.clock()
            old = self.last
            if (not old or not old.client or not old.server or not service or not service.running
                    or cancelled() or uu.query_service() != service):
                return False
            expected = tuple(item for item in old.identity[0] if item[0] != CLIENT)
            listeners = tuple(row for row in self.listeners() if int(row[-1]) != old.client.pid)
            def matches(snapshot):
                return (tuple(sorted(p.identity for p in snapshot.values() if p.name in UU)) == expected
                        and snapshot[service.pid].name == "gameviewerservice.exe")
            if not matches(win.processes()):
                return False
            # Query the desktop first. Activity can begin while WTS is
            # blocked. Bound video + table + service as one final group.
            rdp = win.remote_desktop()
            signals = self.clock()
            if self.video(old.server.pid, old.client.pid):
                return False
            last_table = self.clock()
            code, raw = uu._run([uu._system_tool("netstat.exe"), "-ano"], timeout=0.5)
            rows = uu._socket_rows(raw) if code == 0 else None
            snapshot = win.processes()
            if not rows or not matches(snapshot):
                return False
            sample = classify(snapshot, rows, rdp, frontend_exited=True)
            # Any new listener, UDP bind, incoming connection, outbound
            # signalling or unknown owner vetoes a service restart.
            return (sample.state is Activity.IDLE and sample.identity == (expected, listeners)
                    and 0 <= sample.server_io - old.server_io <= self.MAX_RATE * max(1, start - self.stamp)
                    and uu.query_service() == service and not cancelled()
                    and 0 <= self.clock() - last_table <= 0.5 and 0 <= self.clock() - signals <= 0.75
                    and 0 <= self.clock() - start <= 1)
        except Exception:
            return False

    @staticmethod
    def frontend_absent():
        try:
            processes = win.processes()
            return bool(processes and not any(p.name == CLIENT for p in processes.values()))
        except Exception:
            return False
