"""Bounded optional recovery after a verified first login.

Only the live first transaction can create an opportunity. The journal is
a durable consumption record, not a queue to resume on another desktop.
No timer, repeated click or process restart can recreate an exit request.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from . import flclash_exit as windows, proxy_cleanup, windows_state as win
from .models import AppConfig, ZONE_AUTO, ZONE_OFFICE
from .network import ConnectionResult
from .paths import AppWindow, Diagnosis, Quality, VETO_CONNECT, application_returned, final_paths, recovery_seen
from .remote_guard import Activity, inspection
from .safety import EXTRA_STAGES, EXTRA_WINDOW, ProtectionError
from .srun import SrunStatus

EXIT_HELP = "请检查代理、内核和虚拟网卡。确认释放后自动复测，不重复结束"


@dataclass(repr=False)
class Incident:
    config: AppConfig
    adapter: object
    original: object
    session: SrunStatus
    access: str
    target: windows.Target
    deadline: float
    started: float
    stable_at: float | None = None
    native: object = None
    offline: bool = False
    sent: bool = False
    reason: str = ""
    terminated: bool = False
    baseline: proxy_cleanup.Baseline | None = None
    # Keep the full in-memory comparison even after closing the one-use
    # change notification handle. No server, bypass or address goes to disk.
    expected_off: proxy_cleanup.Settings | None = None
    routes: windows.ExitRoutes | None = None
    core_gone: bool = False
    revoked: str = ""
    tcp_seen: set[int] = field(default_factory=set)

    def disarm(self):
        if self.baseline is not None:
            self.baseline.close()
            self.baseline = None


def _app_failed(sample):
    return (sample.routing and sample.routing.verified and sample.routing.intercepted
            and sample.app in (Quality.DOWN, Quality.PROXY_ERROR)
            and sample.direct in (Quality.UP, Quality.DOWN))


class ExtraRound:
    def __init__(self, flow):
        self.flow, self.state, self.book = flow, flow.state, flow.book
        self.incident = None
        self.last_hold = ""

    def observe_system(self, first, second, rows):
        """A foreign owner in *any* terminal remote sample is a sticky veto."""
        i = self.incident
        if not i or i.revoked:
            return
        try:
            if first is None or second is None or not rows:
                raise OSError
            before = not i.terminated
            expected = {i.target.instance, i.target.core} if before else set()
            for table in (first, second):
                live = {p.identity for p in table.values() if p.name in (windows.MAIN, windows.CORE)}
                if before and live != expected or not before and live - {i.target.core}:
                    i.revoked = "末检发现 FlClash 进程已换代"
                    return
                if not before:
                    if live and i.core_gone:
                        i.revoked = "原内核消失后又检测到内核进程"
                        return
                    i.core_gone |= not live
                if before:
                    parent = i.original.owner[2]
                    core = table[i.target.core[1]]
                    if (core.parent != parent[1] or not table.get(parent[1])
                            or table[parent[1]].identity != parent):
                        i.revoked = "末检发现内核父进程或服务身份已变化"
                        return
            listeners = proxy_cleanup.listener_rows(rows, i.original.proxy_port, seen=i.tcp_seen)
            pid = i.target.core[1]
            if (before and i.original.proxy_port and not proxy_cleanup.sole_owner(listeners, pid)
                    or listeners and (i.core_gone or {owner for _, owner in listeners} != {pid})):
                i.revoked = "末检发现代理监听或归属已变化"
        except (OSError, TypeError, ValueError, AttributeError):
            i.revoked = "末检进程或监听信息不完整"

    def _last_snapshot(self):
        """One final pair of process lists bracketing ONE full TCP/UDP table.

        The same sample has to satisfy RemoteGuard and exit ownership.
        After this point no separate netstat or process list may supersede
        either vote. No raw table or PID is written to the journal.
        """
        i = self.incident
        if not i:
            return self.flow.remote.immediate()
        count = 0

        def check(first, second, rows):
            nonlocal count
            self.observe_system(first, second, rows)
            if i.revoked:
                return
            if i.terminated and not i.core_gone:
                i.revoked = "末检发现内核尚未退出"
                return
            if not i.terminated and i.original.owner[2] != i.target.instance:
                helper = second[i.original.owner[2][1]]
                if not windows.flclash._helper_matches(i.target.path, helper):
                    i.revoked = "末检发现内核服务的归属已变化"
                    return
            count += 1

        token = inspection.set(check)
        try:
            return (self.flow.remote.immediate() and count == 1 and not i.revoked
                    and self.incident is i)
        finally:
            inspection.reset(token)

    def _live(self, client):
        i = self.incident
        return bool(i and not i.revoked and not client.cancelled()
                    and self.state.clock() < i.deadline and self.book.now() < self.book.record.extra_until)

    def _result(self, reason, notes, *, hint=False):
        return ConnectionResult(False, reason, check_uu=False, notes=tuple(notes),
                                app_state="exit_wait" if hint else "")

    def cancel(self):
        if self.incident:
            self.incident.disarm()
        self.incident = None
        self.state.extra_permitted = False

    def _finish(self, reason, notes, *, recovered=False):
        if self.incident and self.incident.revoked:
            reason, recovered = self.incident.revoked, False
        self.cancel()
        self.state.reset_evidence()
        if self.book.record.extra in EXTRA_STAGES:
            self.book.update(extra="spent", extra_until=0, campus="ready" if recovered else "verify")
        elif self.book.record.extra == "spent" and self.book.record.campus == "offline":
            self.flow.abandon()
            reason += "。已确认本机离线，未提交补登，请在本机手动登录"
        if recovered:
            self.state.recovered()
            return ConnectionResult(True, "网络连接正常，国内直连与应用均已复测通过。" + reason,
                                    notes=tuple(notes), check_uu=False)
        self.last_hold = "追加恢复已停止。" + reason + "。请检查校园网和系统代理，必要时手动登录"
        return self._result(self.last_hold, notes, hint=True)

    def _current(self, client, cfg):
        old, route = self.incident, client.direct_route
        return bool(old and cfg.exit_flclash is True and cfg.relogin is True and cfg.direct_mode is True
                    and cfg.zone in (ZONE_AUTO, ZONE_OFFICE) and cfg == old.config
                    and cfg.credential_revision == old.config.credential_revision
                    and cfg.settings_stamp and cfg.settings_stamp == old.config.settings_stamp
                    and self.flow.saved(cfg) and self.state.clock() < old.deadline
                    and self.book.now() < self.book.record.extra_until
                    and not self.book.record.refused and route and route.adapter == old.adapter
                    and route.current() and self._live(client))

    def _identity(self, status, *, offline=False):
        i = self.incident
        if not i or not status or status.access_id and status.access_id != i.access:
            return False
        if status.hardware_address and status.hardware_address != i.adapter.mac.hex():
            return False
        if offline:
            return status.local_offline(i.adapter.source_ip)
        return (status.local_session(i.adapter.source_ip)
                and status.identity() == i.session.identity())

    def offer(self, client, cfg, ctx, confirmed, samples, notes):
        # A successful POST alone is insufficient. Require the same new,
        # unique local session and sustained multi-site application failure.
        if (not cfg.exit_flclash or not confirmed or self.book.record.extra or len(samples) != 3
                or not self.flow._allowed(client, cfg, ctx) or not cfg.settings_stamp):
            return None
        status, last = samples[-1]
        if (not status or not status.local_session(ctx.route.source_ip)
                or status.access_id and status.access_id != ctx.access_id
                or not ctx.previous or status.login_time <= ctx.previous.login_time
                or status.hardware_address and status.hardware_address != ctx.route.adapter.mac.hex()
                or not all(s and s.local_session(ctx.route.source_ip)
                           and s.identity() == status.identity() and _app_failed(d)
                           and d.routing == ctx.diagnosis.routing for s, d in samples)):
            return None
        try:
            target = windows.identify(last.routing)
        except (OSError, TypeError, ValueError):
            return self._result("已确认本机重登，国内应用仍不通。无法核验官方 FlClash 主进程，"
                                "请手动检查代理，不追加注销", notes)
        try:
            routes = windows.ExitRoutes(ctx.route, last.routing)
        except (OSError, ValueError):
            return self._result("未核实 FlClash 的原物理网卡和实际应用出口，保留代理", notes)
        if not self.flow._allowed(client, cfg, ctx):
            return None
        now = self.state.clock()
        self.book.update(extra="watch", extra_until=min(self.book.record.campus_until,
                                                        self.book.now() + EXTRA_WINDOW))
        self.incident = Incident(replace(cfg), ctx.route.adapter, last.routing, status,
                                 ctx.access_id, target, now + EXTRA_WINDOW, now)
        self.last_hold = ""
        self.incident.routes = routes
        try:
            if last.routing.proxy_port:
                baseline = self.incident.baseline = proxy_cleanup.Baseline(last.routing, target)
                self.incident.expected_off = replace(baseline.settings, flags=proxy_cleanup.DIRECT,
                                                     effective=proxy_cleanup.DIRECT)
            else:
                self.incident.expected_off = windows.direct_settings()
                windows.manual_state(last.routing, expected_off=self.incident.expected_off)
        except (OSError, ValueError):
            return self._finish("未核实当前用户默认连接和代理监听归属，未结束 FlClash", notes)
        self.state.reset_evidence()
        return self._result("首轮重登已确认，国内应用多站仍不通。下一轮复核远控和 FlClash 后再决定是否退出", notes)

    def expired_after_release(self, client, cfg, status, notes, current, *, at_wire=False):
        """Guard a new ordinary expiry after an exit or in automatic mode.

        No old action ticket is used. Recheck both paths even after restart
        and keep each path's redirect evidence until the first byte.
        """
        route = client.direct_route
        if not route:
            return self._result("未确认真实校园出口，等待重新检测", notes)
        started = self.state.clock()
        if not at_wire:
            client._fresh_sessions()
        report = self.flow.paths(route, outage=True, regions=cfg.zone == ZONE_AUTO)
        notes.append(report.label())
        if (client.cancelled() or not route.current() or not 0 <= self.state.clock() - started <= 45):
            return self._result("复核期间已暂停、换网或超时，等待重新检测", notes)
        if report.good:
            self.state.recovered()
            return ConnectionResult(True, "网络连接正常，国内直连与应用均已复测通过。认证页仍显示离线，暂不登录",
                                    notes=tuple(notes), check_uu=False)
        if not report.ordinary_outage(current.dormitory_only):
            available = report.app is Quality.UP or report.direct is Quality.UP
            return ConnectionResult(available, report.label() + "。未确认新的整体断网，暂不登录",
                                    notes=tuple(notes), check_uu=False)
        if not current.all_unreachable and not (current.dormitory_only and cfg.zone == ZONE_AUTO):
            return self._result("认证入口存在冲突或可用路径，等待重新检测", notes)
        if at_wire:
            # Do not recycle the ePortal or SRun socket awaiting release.
            from .srun import RateLimited, SrunClient
            import requests
            try:
                with route.session() as session:
                    latest = SrunClient(cfg.username, cfg.password, session,
                                        expected_ip=route.source_ip).status()
            except RateLimited as limit:
                # ConnectionError can be wrapped as an ordinary transport
                # failure by urllib3. Persist here, before it leaves send().
                self.state.defer_auth(limit.seconds)
                return self._result("提交前认证服务限流，已停止登录并保留冷却", notes)
            except (OSError, requests.RequestException, ValueError):
                return self._result("提交前无法确认认证状态，等待下一次检测", notes)
        else:
            latest = self.flow._fresh_status(client, cfg, notes)
        if (not status.local_offline(route.source_ip) or not latest or not latest.local_offline(route.source_ip)
                or client.cancelled() or not self.flow.link(route, report.routing)
                or not 0 <= self.state.clock() - started <= 45):
            return self._result("未确认本机新增掉线或网络状态有变化，暂不登录", notes)
        return None

    def _close(self, client, cfg, status, notes):
        i, route = self.incident, client.direct_route
        if not self._identity(status) or windows.identify(i.original) != i.target:
            return self._finish("校园会话或代理实例变化，不请求退出", notes)
        if self.state.clock() - i.started < self.state.MIN_SPACING:
            return self._result("仍在确认国内应用是否持续中断", notes)
        if self.flow.remote.confirm() is not Activity.IDLE:
            return self._result(self.flow.remote.reason + "，暂缓退出 FlClash", notes)
        start = self.state.clock()
        client._fresh_sessions()
        if client._teaching_srun_client(cfg).live_access_id() != i.access:
            return self._finish("认证入口变化，不请求退出", notes)
        if not self._identity(self.flow._fresh_status(client, cfg, notes)):
            return self._finish("原校园会话无法核实", notes)
        sample = self.flow.paths(route, outage=True)
        if sample.good and sample.routing == i.original:
            return self._finish("不退出 FlClash", notes, recovered=True)
        if not _app_failed(sample) or sample.routing != i.original:
            return self._finish("国内应用已有响应或路径不明，保留代理", notes)
        end = self.state.clock()
        if (not self._identity(self.flow._fresh_status(client, cfg, notes))
                or windows.identify(i.original) != i.target
                or not self.flow.link(route, i.original) or not self._current(client, cfg)):
            return self._finish("用户、出口或代理已变化，保留现状", notes)
        i.routes.verify(route, before=True, refresh=True)
        if i.baseline and (not i.baseline.matches() or not i.baseline.owned()):
            return self._finish("手动代理设置或唯一监听归属发生变化，保留现状", notes)
        if not 0 <= self.state.clock() - end <= 3 or not 0 <= end - start <= 45:
            return self._result("退出前复核超时，保留 FlClash 并等待新观察", notes)
        if self.state.clock() - end > 1:
            # A slow ownership check can hide a just-restored application
            # route. Only the app has to be down after a verified pair.
            observed = application_returned(route, AppWindow(i.original, i.routes.application, end + 3))
            if observed:
                return self._finish("应用已响应或状态变化，不结束 FlClash", notes)
            if observed is None or not 0 <= self.state.clock() - end <= 3:
                return self._result("复核用时过长，保留代理，等待下一次新观察", notes)
        if self.flow.remote.confirm() is not Activity.IDLE:
            return self._result(self.flow.remote.reason + "，暂缓退出 FlClash", notes)
        # Commit before the single external action. Failed or uncertain
        # delivery only permits read-back. It is never retried.
        self.book.update(extra="closing")

        def allowed():
            i.routes.verify(route, before=True)
            if not (self._current(client, cfg) and self.book.record.extra == "closing"
                    and self._last_snapshot() and self._live(client)):
                return False
            i.routes.verify(route, before=True)
            return (windows.registered(i.target.path)
                    and windows.manual_state(i.original, i.baseline, i.expected_off) == bool(i.original.proxy_port)
                    and win.same_tunnel(win.tun_index(), i.original.tunnel)
                    and self.flow.remote.fresh_signals(0.75)
                    and self._live(client) and 0 <= self.state.clock() - end <= 4)

        try:
            i.terminated, i.reason = windows.terminate_main(i.target, allowed)
        except OSError:
            i.reason = "未能核对主进程或结束结果"
        if not i.terminated:
            return self._finish(i.reason + "。未确认结束，保留系统设置", notes)
        return self._result(i.reason + "。" + EXIT_HELP, notes, hint=True)

    def _cleanup(self, client, cfg, status, notes, sample):
        # A dead listener is not proof of ownership. Require the live
        # baseline captured before termination and unchanged since then.
        i, route = self.incident, client.direct_route
        original, baseline = i.original, i.baseline

        def invalid(reason):
            return self._finish(reason + "。" + sample.label() + "。不继续修改代理", notes)

        def physical():
            i.routes.verify(route)
            return self._current(client, cfg)

        try:
            live = windows.instances()
            if any(p.identity not in (i.target.instance, i.target.core) for p in live):
                return invalid("出现其他代次的代理进程")
            if not baseline.matches():
                return invalid("代理设置已变或无法核对")
            if live:
                return invalid("再次检测到原代理进程")
            if proxy_cleanup.listeners(original.proxy_port):
                return invalid("原代理端口仍有监听，不能确认归属")
            if sample.app not in (Quality.DOWN, Quality.PROXY_ERROR):
                return invalid("应用已有响应或未确认代理失效")
            offline = bool(status and status.online is False)
            if not self._identity(status, offline=offline) or not physical():
                return invalid("账号、出口或设备变化")
            start = self.state.clock()
            route.validate_campus()
            i.routes.verify(route, refresh=True)
            if (client._teaching_srun_client(cfg).live_access_id() != i.access
                    or not self._identity(self.flow._fresh_status(client, cfg, notes), offline=offline)
                    or not baseline.matches() or not physical()):
                return invalid("未核实原认证状态、设置或校园出口")
            if self.flow.remote.confirm() is not Activity.IDLE:
                return self._result(self.flow.remote.reason + "。保留手动代理，等待复核。" + sample.label(),
                                    notes, hint=True)
            # Mark the attempt before the only permitted system write. A
            # crash here leaves no authorisation in the next process.
            self.book.update(extra="cleanup")

            def ready():
                return (self.book.load().extra == "cleanup" and physical()
                        and self._last_snapshot() and self._live(client)
                        and physical() and self.flow.remote.fresh_signals(0.75)
                        and self._live(client) and 0 <= self.state.clock() - start <= 6)

            def verify():
                return (not windows.instances() and physical() and proxy_cleanup.per_user()
                        and not proxy_cleanup.listeners(original.proxy_port))

            def valid_now():
                return (self._live(client) and self.flow.remote.fresh_signals(0.75)
                        and 0 <= self.state.clock() - start <= 6)

            if not baseline.disable(ready, verify, client.sleeper, valid_now):
                return self._finish("关闭手动代理未获确认，不重写。请核对系统代理和自动配置", notes)
            i.disarm()
            return self._result("已回读确认仅关闭本用户残留手动代理，等待虚拟网卡和路由释放后重新验网", notes)
        except (OSError, ValueError):
            if self.book.record.extra == "cleanup":
                return self._finish("关闭手动代理结果不明，不重写。请检查系统代理", notes)
            return invalid("未能确认代理归属和原出口")

    def _blocked(self, route, *, refresh=False):
        i = self.incident
        try:
            reason = windows.released(i.target, i.original, route=route, evidence=i.routes,
                                      refresh=refresh, baseline=i.baseline, expected_off=i.expected_off)
        except (OSError, TypeError, ValueError) as exc:
            i.revoked = str(exc) if isinstance(exc, windows.ReleaseLost) else "出口、系统设置或监听表无法核对"
            raise
        if (reason != windows.CORE_PENDING and reason != windows.MANUAL_PENDING
                and i.baseline and i.terminated):
            i.disarm()
        if reason == windows.CORE_PENDING:
            if i.core_gone:
                raise windows.ReleaseLost("已消失的代理内核再度出现")
        elif reason == windows.MAIN_PENDING:
            raise windows.ReleaseLost("已确认结束的主程序再次出现")
        else:
            i.core_gone = True
        return reason

    def _check_native(self, client, cfg, status, notes):
        i, route, stage = self.incident, client.direct_route, self.book.record.extra
        try:
            blocked = self._blocked(route, refresh=True)
        except (OSError, ValueError) as exc:
            why = str(exc) if isinstance(exc, windows.ReleaseLost) else "进程、设置、路由或监听表读取不完整"
            report = windows.residual_paths(route, i.original)
            return self._finish(why + "。" + report.label(), notes)
        if not self._identity(status, offline=bool(status and status.online is False)):
            return self._finish("账号、本机会话或认证入口已变化", notes)
        if blocked:
            i.stable_at = None
            if stage not in ("closing", "cleanup"):
                return self._finish("代理再次启动或仍有接管，不再退出", notes)
            sample = windows.residual_paths(route, i.original, strict=True)
            if self._blocked(route) != blocked:
                return self._result("正在核对接管释放进度，重新采样后再判断。" + sample.label(), notes)
            if blocked == windows.MANUAL_PENDING:
                if stage == "closing" and i.terminated and i.baseline:
                    return self._cleanup(client, cfg, status, notes, sample)
                return self._finish("手动代理再次启用，不继续处理。" + sample.label(), notes)
            if blocked == windows.CORE_PENDING and i.baseline:
                active = windows.manual_state(i.original, i.baseline, i.expected_off)
                if active and not i.baseline.matches():
                    return self._finish("系统代理设置发生变化。" + sample.label(), notes)
                if not active:
                    i.disarm()
            return self._result(blocked + "。" + sample.label() + "。检查代理和虚拟网卡，释放后再测",
                                notes, hint=True)
        i.disarm()
        offline = bool(status and status.online is False)
        if not self._identity(status, offline=offline):
            return self._finish("原账号或本机身份不明，不自动继续", notes)
        start = self.state.clock()
        client._fresh_sessions()
        report = self.flow.paths(route, outage=True)
        clear = (report.routing and report.routing.native and report.routing.portal == i.original.portal
                 and self.flow.link(route, report.routing)
                 and not self._blocked(route))
        if not clear or not 0 <= self.state.clock() - start <= 45:
            return self._finish("国内路径或实际出口不明", notes)
        if (not self._current(client, cfg)
                or not self._identity(self.flow._fresh_status(client, cfg, notes), offline=offline)):
            return self._finish("网络、会话或设置变化，已取消", notes)
        if report.good:
            return self._finish("不再操作，也不启动 FlClash", notes, recovered=True)
        if not report.down:
            return self._finish("国内已有响应或未确认全断，保留现有连接", notes)
        if i.stable_at is None:
            i.stable_at, i.native, i.offline = self.state.clock(), report.routing, offline
            return self._result("已观察到 FlClash 退出，等待物理出口和应用路径稳定后复测", notes)
        if i.native != report.routing or i.offline and not offline:
            return self._finish("恢复期间路由或校园会话变化", notes)
        if self.state.clock() - i.stable_at < 5:
            return self._result("等待物理出口稳定，暂不认证", notes)
        if stage == "armed" and (not self.state.duplicates or offline):
            return self._finish("刷新后的会话或证据变化，不重发", notes)
        if self.flow.remote.observe() is not Activity.IDLE:
            return self._result(self.flow.remote.reason + "，暂缓追加恢复", notes)
        if stage in ("closing", "cleanup"):
            self.state.reset_evidence()
            self.book.update(campus="ready", extra="retry")
        i.offline = offline
        self.state.extra_permitted = True
        notes.append("已确认 FlClash 退出、接管释放和本机出口稳定。仅追加一轮，沿用原登录限额")
        # Continue through the existing monitor: original rechecks, sustained
        # outage, ordinary refresh and the shared protected pair, or a single
        # expired-session login. The previous refresh cannot arm this pair.
        return None

    def check(self, client, cfg, status, notes):
        stage = self.book.record.extra
        if stage not in EXTRA_STAGES:
            if (stage == "spent" and self.book.record.campus == "offline" and
                    (not self.incident or self.incident.revoked or self.state.clock() >= self.incident.deadline)):
                self.flow.abandon()
            if self.book.record.campus == "offline" and self.incident:
                return None
            self.cancel()
            return None
        try:
            if stage == "sent" or not self._current(client, cfg):
                return self._finish("已暂停、重启、超时或设置与出口变化，不重放上次操作", notes)
            if stage == "watch":
                return self._close(client, cfg, status, notes)
            return self._check_native(client, cfg, status, notes)
        except windows.ReleaseLost as exc:
            return self._finish(str(exc), notes)
        except (OSError, ValueError, TypeError):
            return self._finish("未能核对本机代理、认证入口或网络状态，不重复操作", notes)

    def conclude_poll(self, result):
        # The ordinary scheduler makes its own fresh observations after
        # authorisation. A recovery there cannot carry this one-time
        # exception over to a future outage.
        i = self.incident
        if (i and self.book.record.extra in ("retry", "armed")
                and (result.connected or not i.offline and not self.state.count)):
            self.book.update(extra="spent", extra_until=0,
                             campus="ready" if result.connected else "verify")
            self.cancel()
            self.state.reset_evidence()

    def permits_pair(self, client, cfg):
        if self.book.record.extra != "armed":
            return True
        i = self.incident
        return bool(self.state.extra_permitted and self._current(client, cfg)
                    and not i.offline and not self._blocked(client.direct_route))

    def after_pin(self, client, previous):
        """Revalidate the original native path without another DNS/HTTP wait."""
        i, route = self.incident, client.direct_route
        if not i:
            return previous.extra != "armed" and self._last_snapshot()
        try:
            if not self._last_snapshot():
                return False
            if (i.revoked or client.cancelled() or route.adapter != i.adapter
                    or windows.manual_state(i.original, expected_off=i.expected_off) or i.routes.verify(route)
                    or previous.extra_until and self.book.now() >= previous.extra_until):
                i.revoked = i.revoked or "提交时代理、网卡或追加许可已变化"
                return False
            return not i.revoked and self.state.clock() < i.deadline and not client.cancelled()
        except (OSError, ValueError, AttributeError):
            i.revoked = "提交时出口、代理目标或例外无法核对，请在本机检查并按需手动登录"
            return False

    def before_ordinary(self, client, cfg, refresh):
        """Final check on the physical TLS socket for the one extra ordinary send."""
        i, route = self.incident, client.direct_route
        if (not self.state.extra_permitted or not self._current(client, cfg)
                or self.book.load().extra != "sent" or i.sent or refresh == i.offline):
            raise ProtectionError("本次追加登录已失效")
        start = self.state.clock()
        paths = Diagnosis(Quality.DOWN, Quality.DOWN, i.native)
        if (not self._identity(self.flow._fresh_status(client, cfg, []), offline=i.offline)
                or not final_paths(route, paths, offline=False)):
            raise ProtectionError("国内已响应或认证状态变化，停止追加登录")
        end = self.state.clock()
        if (not self._identity(self.flow._fresh_status(client, cfg, []), offline=i.offline)
                or self._blocked(route)
                or not self.flow.link(route, i.native) or not self._current(client, cfg)
                or not 0 <= self.state.clock() - end <= 3):
            raise ProtectionError("远控、代理或校园状态变化，未提交追加登录")
        if (self.state.clock() - end > 1
                and recovery_seen(route, paths, offline=False, timeout=VETO_CONNECT)):
            raise ProtectionError("国内路径已有响应或状态改变，停止追加登录")
        if not self._current(client, cfg) or self.flow.remote.confirm() is not Activity.IDLE:
            raise ProtectionError("远控或网络状态变化，停止追加登录")
        def permitted():
            return (self.after_pin(client, self.book.record)
                    and self.flow.remote.fresh_signals(0.75) and self._live(client)
                    and 0 <= self.state.clock() - start <= 16 and 0 <= self.state.clock() - end <= 4)

        client._mark_submitted(permitted)
        i.sent = True

    def after_attempt(self, client, cfg, refresh, result):
        if self.book.record.extra != "sent":
            return
        i = self.incident
        if (result and refresh and i and i.sent and self.state.duplicates
                and self._current(client, cfg) and self.flow.report and self.flow.report.down
                and self.flow.report.routing == i.native):
            self.book.update(campus="ready", extra="armed")
        else:
            # Includes unknown replies and send failures. Only a fresh
            # verified dual-path recovery can release read-only monitoring.
            self.book.update(campus="ready" if result and result.connected else "verify",
                             extra="spent", extra_until=0)
            # Let the enclosing monitor report the precise cause of a
            # terminal veto before discarding this in-memory incident.
            if not i or not i.revoked:
                self.cancel()
            self.state.reset_evidence()
