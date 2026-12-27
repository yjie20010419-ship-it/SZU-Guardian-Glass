from __future__ import annotations

import threading
import time
from dataclasses import dataclass, replace
from typing import Callable

from .models import AppConfig
from .network import NetworkClient
from .recovery import Recovery
from .safety import Journal, ProtectionError
from .uu_remote import RestartResult

UuRestarter = Callable[[Callable[[str], None]], RestartResult]


def _connection_settings(config: AppConfig) -> tuple[object, ...]:
    return (config.username, config.password, config.zone, config.direct_mode,
            config.relogin, config.exit_flclash, config.credential_revision)


@dataclass(frozen=True, slots=True)
class MonitorEvent:
    state: str
    message: str
    level: str = "info"
    latency_ms: int | None = None
    # For "waiting" events: seconds until the next check.
    next_in_seconds: float | None = None
    duplicates: int = 0
    app_state: str = ""
    generation: int = -1
    issued_at: float = 0


class MonitorController:
    WAIT_SLICE_SECONDS = 15.0
    RESUME_GAP_SECONDS = 30.0
    # After a failed check, look again sooner than the normal interval:
    # 30 s, then 60 s, then every 120 s (never later than the interval).
    RETRY_DELAYS = (30.0, 60.0, 120.0)
    UU_COOLDOWN = 1800.0

    @classmethod
    def next_delay(cls, config: AppConfig, failures: int) -> float:
        interval = config.interval_minutes * 60.0
        if not failures:
            return interval
        return min(interval, cls.RETRY_DELAYS[min(failures, len(cls.RETRY_DELAYS)) - 1])

    def __init__(
        self,
        event_callback: Callable[[MonitorEvent], None],
        client_factory: Callable[[], NetworkClient] = NetworkClient,
        uu_restarter: UuRestarter | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        observe_only_seconds: float = 0,
        journal: Journal | None = None,
        saved: Callable[[AppConfig], bool] | None = None,
        flow_factory=None,
    ):
        self.event_callback = event_callback
        self.client_factory = client_factory
        # Restarts UU Remote after a reconnect.  ``None`` disables the feature,
        # so nothing outside the guardian is touched unless a caller opts in.
        self.uu_restarter = uu_restarter
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._lock = threading.Lock()
        self._pending_config: AppConfig | None = None
        self._rebind = threading.Event()
        self.recovery = Recovery(clock, journal)
        self.flow = None
        self.generation = 0
        self._inhibit = threading.Event()
        self._cancel_warning = False
        self._manual = None
        if journal is not None:
            if not saved:
                raise ValueError("请提供已保存设置的核对方法")
            if flow_factory is None:
                from .relogin import ProtectedFlow
                self.flow = ProtectedFlow(self.recovery, saved)
            else:
                self.flow = flow_factory(self.recovery, saved)
        self._observe_until = clock() + observe_only_seconds
        self._uu_next = 0.0
        self._uu_client: NetworkClient | None = None
        self._uu_deadline = 0.0

    def actions_cancelled(self) -> bool:
        return (
            self._stop_event.is_set() or self._rebind.is_set() or self._inhibit.is_set()
            or self._pending_config is not None or self.recovery.clock() < self._observe_until
        )

    def uu_cancelled(self) -> bool:
        """A stale successful check cannot justify interrupting a remote client."""
        route = getattr(self._uu_client, "direct_route", None)
        if self.actions_cancelled() or self.recovery.clock() >= self._uu_deadline or route is None:
            return True
        try:
            return not route.current()
        except OSError:
            return True

    def uu_network_ready(self) -> bool:
        """Read-only internet recheck after UU's grace period, without login."""
        if self.uu_cancelled():
            return False
        return self._uu_client.check_connection().connected and not self.uu_cancelled()

    def _client(self) -> NetworkClient:
        client = self.client_factory()
        if isinstance(client, NetworkClient):
            # A failed probe rebuilds sockets; it must not rebuild retry history.
            client.recovery = self.recovery
            client.protection = self.flow
            client.cancelled = self.actions_cancelled
            if client.sleeper is time.sleep:
                client.sleeper = self._stop_event.wait
        return client

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self, config: AppConfig) -> None:
        with self._lock:
            if self.running:
                self._wake_event.set()
                return
            self.generation += 1
            self._stop_event.clear()
            self._inhibit.clear()
            self._manual = None
            if self.flow:
                self.flow.invalidate()
            self._wake_event.clear()
            self._rebind.clear()
            self._pending_config = None
            self.recovery.reset_evidence()
            copied = replace(config)
            self._thread = threading.Thread(
                target=self._run_loop,
                args=(copied,),
                name="szu-network-monitor",
                daemon=True,
            )
            self._thread.start()

    def inhibit(self) -> None:
        """Cancel uncommitted work before editing or saving, including on failure."""
        self.generation += 1
        self._inhibit.set()
        self._manual = None

    def request_relogin(self) -> str:
        """Enqueue one fresh assessment. No second network worker or bypass."""
        if not self.running or not self.flow or self.actions_cancelled():
            return "守护未运行、正在交接或设置待保存，请稍后再试"
        if not self.recovery.lock.acquire(blocking=False):
            return "正在检测或修复，本次不重复提交"
        try:
            with self._lock:
                if self._manual is not None or self.actions_cancelled():
                    return "已有待复核请求或守护已暂停"
                held = self.recovery.journal and self.recovery.journal.record
                if held and held.campus == "hold":
                    self._manual = self.recovery.clock() + 90
                    self._wake_event.set()
                    return "已请求复核普通登录。不会再次注销"
                if not self.recovery.armed:
                    return "需先确认持续断网，普通刷新返回已在线且三轮复测无效后才可复核"
                self._manual = self.recovery.clock() + 90
            self._wake_event.set()
            return "已请求受保护重登，正在按自动守护的相同条件复核"
        finally:
            self.recovery.lock.release()

    def check_now(self) -> None:
        if self.running:
            self._wake_event.set()

    def invalidate_writes(self) -> None:
        # This runs directly on the watcher thread. A pending logout
        # cannot wait for the UI or for address-notification debounce.
        self.generation += 1
        self._manual = None
        self._rebind.set()

    def network_changed(self) -> None:
        """Invalidate sockets but let the actual adapter identity decide continuity."""
        self.invalidate_writes()
        self.check_now()

    def update_config(self, config: AppConfig) -> None:
        """Hand new settings to the running loop and check right away."""
        with self._lock:
            self._manual = None
            self.generation += 1
            self._pending_config = replace(config)
            self._inhibit.clear()
        self.check_now()

    def _take_pending_config(self) -> AppConfig | None:
        with self._lock:
            pending, self._pending_config = self._pending_config, None
        return pending

    def stop(self) -> None:
        self._manual = None
        self.generation += 1
        self._stop_event.set()
        self._wake_event.set()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=2)
        else:
            self.event_callback(MonitorEvent("stopped", "监控已停止"))

    def _emit(self, event: MonitorEvent) -> None:
        self.event_callback(event)

    def _report_cancel(self, warning=""):
        pending = bool(warning)
        if pending != self._cancel_warning:
            self._cancel_warning = pending
            self._emit(MonitorEvent("note", warning or "已核对保存记录，原自动补登已取消",
                                    "warning" if pending else "info",
                                    app_state="cancel_pending" if pending else "cancel_saved"))

    def retry_cancellation(self):
        """Retry only the unsaved cancellation, without restarting monitoring."""
        if (not self.flow or self.running or not self._cancel_warning
                or not self.recovery.lock.acquire(blocking=False)):
            return False
        try:
            self.flow.abandon()
            self._report_cancel()
            return True
        except (OSError, ProtectionError):
            return False
        finally:
            self.recovery.lock.release()

    def _run_loop(self, config: AppConfig) -> None:
        client = self._client()
        self._emit(MonitorEvent("checking", "正在检测网络状态…"))
        # Only a login in this network context can schedule a UU health check.
        uu_restart_owed = False
        uu_route = None
        failures = 0

        while not self._stop_event.is_set():
            self._wake_event.clear()
            if self._rebind.is_set():
                self._rebind.clear()
                if self.flow:
                    self.flow.invalidate()
                    try:
                        self.flow.abandon()
                    except ProtectionError:
                        self._report_cancel("取消补登未保存，恢复读写后会先取消，期间不自动补登")
                    uu_restart_owed = False
                client = self._client()
            pending = self._take_pending_config()
            if pending is not None:
                if _connection_settings(pending) != _connection_settings(config):
                    self.recovery.reset_evidence()
                    if self.flow:
                        self.flow.invalidate()
                        self.flow.extra.cancel()
                    uu_restart_owed = False
                    client = self._client()
                if not pending.restart_uu_remote:
                    uu_restart_owed = False
                config = pending
            with self._lock:
                request, self._manual = self._manual, None
            if self.flow:
                self.flow.manual = request is not None and request > self.recovery.clock()
                self.flow.manual_until = request if self.flow.manual else 0
            if request is not None and request >= self.recovery.clock():
                self._emit(MonitorEvent("note", "手动请求已进入本轮安全复核"))
            generation = self.generation
            app_state = ""
            check_started = self.recovery.clock()
            try:
                result = client.ensure_connected(
                    config,
                    progress_callback=lambda message: self._emit(
                        MonitorEvent("reconnecting", message, "warning")
                    ),
                )
                if self._cancel_warning and not self.recovery.journal.cancellation_pending:
                    self._report_cancel()
                if self.flow and generation != self.generation:
                    self.flow.invalidate()
                    uu_restart_owed = False
                    if not self._inhibit.is_set():
                        continue
                app_state = getattr(result, "app_state", "")
                for note in getattr(result, "notes", ()):
                    self._emit(MonitorEvent("note", note))
                adapter = getattr(getattr(client, "direct_route", None), "adapter", None)
                if self.flow:
                    count = self.recovery.duplicates
                    detail = result.message
                    if count and "外网仍不可用" in detail:
                        detail = "普通刷新后仍全断，下轮复核远控与本机身份"
                    elif detail.startswith(("认证在线，但", "直连外网不可用")):
                        detail = detail.rsplit("；", 1)[-1]
                    self._emit(MonitorEvent("protection", detail, duplicates=count, app_state=app_state,
                                            generation=generation, issued_at=time.monotonic()))
                if not result.check_uu or (
                    uu_restart_owed and uu_route != adapter and (adapter or result.connected)
                ):
                    uu_restart_owed = False
                if (result.reconnected or result.login_attempted) and result.check_uu:
                    uu_restart_owed = config.restart_uu_remote
                    uu_route = adapter
                if result.connected:
                    failures = 0
                    self._emit(
                        MonitorEvent(
                            "online",
                            result.message,
                            "success",
                            result.latency_ms,
                        )
                    )
                    if uu_restart_owed:
                        uu_restart_owed = False
                        self._uu_client = client
                        self._uu_deadline = self.recovery.clock() + 90
                        try:
                            self._restart_uu_remote(config, result.latency_ms)
                        finally:
                            self._uu_client = None
                else:
                    failures += 1
                    self._emit(MonitorEvent("offline", result.message, "warning"))
                    # A sleep/wake cycle or DHCP renewal can invalidate the
                    # bound source address, DNS route, and HTTP sessions.
                    client = self._client()
            except Exception as exc:
                failures += 1
                self.recovery.reset_evidence()
                self._emit(
                    MonitorEvent(
                        "offline",
                        f"检测或重连失败（{type(exc).__name__}），将重新检查物理网卡",
                        "error",
                    )
                )
                client = self._client()

            if self._stop_event.is_set():
                break
            delay = self.next_delay(config, failures)
            if self.recovery.fast and (not failures or failures == 1 and not self.recovery.count):
                # The outage can begin just after the first successful
                # request, while sibling probes are still waiting. Charge
                # their time to this poll. Never spin after an unusually
                # long check (e.g. waking the machine or restarting UU).
                cost = max(0, int(self.recovery.clock() - check_started))
                delay = min(delay, max(10, self.recovery.HEALTHY_POLL - cost))
            if app_state in ("checking", "recovering", "alert", "uncertain"):
                delay = min(delay, 60 if app_state in ("checking", "recovering") else 120)
            if failures:
                delay = self.recovery.check_delay(delay)
                text = f"{delay:g} 秒后复查（连续第 {failures} 次异常）"
            else:
                text = (f"{delay:g} 秒后复查应用路径" if app_state in ("checking", "recovering", "alert", "uncertain")
                        else f"安全重登已开启，{delay:g} 秒后检测" if self.recovery.fast
                        else f"下次检测将在 {config.interval_minutes} 分钟内进行")
            self._emit(MonitorEvent("waiting", text, next_in_seconds=delay))
            wait_reason = self._wait_until_next_check(delay)
            if wait_reason == "stop" or self._stop_event.is_set():
                break
            if wait_reason == "resume":
                with self._lock:
                    self._manual = None
                interrupted = bool(self.flow and self.flow.extra.incident)
                if self.flow:
                    self.flow.invalidate()
                    if interrupted:
                        # This live opportunity requires uninterrupted
                        # observation. A journal never recreates it. Cancel
                        # any still-unsent paired continuation separately.
                        self.flow.extra.cancel()
                        try:
                            self.flow.abandon()
                        except ProtectionError:
                            self._report_cancel("取消补登未保存，恢复读写后会先取消，期间不自动补登")
                self.recovery.reset_evidence()
                uu_restart_owed = False
                client = self._client()
                self._emit(
                    MonitorEvent(
                        "checking",
                        ("守护等待中断，已撤销本轮附加恢复，正在重新核对网络…" if interrupted
                         else "守护等待中断，正在重新建立直连…"),
                        "warning",
                    )
                )
            else:
                self._emit(MonitorEvent("checking", "正在检测网络状态…"))
        if self.flow and self._stop_event.is_set():
            try:
                self.flow.extra.cancel()
                self.flow.abandon()
                self._report_cancel()
            except (OSError, ProtectionError):
                self._report_cancel("取消补登未保存，请保持暂停，重启前核对存储和校园登录")
        self._emit(MonitorEvent("stopped", "监控已停止"))

    def _restart_uu_remote(
        self,
        config: AppConfig,
        latency_ms: int | None,
    ) -> None:
        """Run at most one automatic UU health check per recovery window."""
        if not config.restart_uu_remote or self.uu_restarter is None:
            return
        if self.actions_cancelled():
            return
        now = self.recovery.clock()
        if now < self._uu_next:
            self._emit(MonitorEvent("note", "30 分钟内已检查过 UU 远程，跳过重复操作"))
            return
        self._uu_next = now + self.UU_COOLDOWN
        try:
            result = self.uu_restarter(
                lambda message: self._emit(
                    MonitorEvent("restarting", message, "warning")
                )
            )
        except Exception as exc:
            self._emit(
                MonitorEvent(
                    "online",
                    f"重启 UU 远程时出错（{type(exc).__name__}）",
                    "error",
                    latency_ms,
                )
            )
            return
        self._emit(MonitorEvent("online", result.message, result.level, latency_ms))

    def _wait_until_next_check(self, interval_seconds: float) -> str:
        """Wait for a manual check, the normal deadline, or a wake-up gap."""
        deadline = self.recovery.clock() + interval_seconds
        while not self._stop_event.is_set():
            remaining = max(0.0, deadline - self.recovery.clock())
            if remaining == 0:
                return "interval"

            wait_started = time.time()
            signaled = self._wake_event.wait(min(self.WAIT_SLICE_SECONDS, remaining))
            if self._stop_event.is_set():
                return "stop"
            # A wakeup (including Check now) can coincide with a gap.
            # Measure this one wait, not total idle time or lock duration.
            if time.time() - wait_started >= self.RESUME_GAP_SECONDS:
                return "resume"
            if signaled:
                return "manual"
        return "stop"
