"""One guarded SRun recovery transaction shared by timer and manual request."""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import astuple, dataclass, replace

import requests

from . import windows_state as win
from .advisory import Advisory
from .direct_network import DirectNetworkError
from .models import AppConfig, ZONE_OFFICE, ZONE_AUTO
from .extra_round import ExtraRound
from .network import ConnectionResult, PROBE_HOSTS
from .paths import (Diagnosis, PORTAL, Quality, VETO_BUDGET, VETO_CONNECT, diagnose,
                    final_paths, recovery_seen, windows_proxy)
from .remote_guard import Activity, RemoteGuard
from .safety import ProtectionError
from .storage import protect_secret, unprotect_secret
from .srun import LoginRefused, RateLimited, SrunClient, SrunStatus, UnsafeLogin


def checked_link(route, routing) -> bool:
    """Fast, non-network checks after slow lookups, including at the wire."""
    adapter = route.adapter
    if (not adapter or not adapter.identity or not adapter.hardware or not route.current()
            or not win.single_adapter(adapter) or adapter.if_index != routing.physical
            or route.resolve(PORTAL)[0] != routing.portal
            or win.best_route(routing.portal, route.source_ip, adapter.if_index)
                != (adapter.if_index, adapter.gateway)):
        return False
    from .flclash import proxy_identity
    return (routing.verified and proxy_identity(routing.proxy_port, routing.tunnel) == routing.owner
            and windows_proxy() == (routing.proxy_port, routing.bypass)
            and win.same_tunnel(win.tun_index(), routing.tunnel))


def _same(status, initial, route):
    return bool(status and status.local_session(route.source_ip)
                and status.identity() == initial.identity()
                and (not status.hardware_address or status.hardware_address == route.adapter.mac.hex()))


class RemoteHold(ProtectionError):
    """A read-only veto. Only a time budget can defer the logout preflight."""

    def __init__(self, reason, *, timeout=False):
        super().__init__(reason)
        self.timeout = timeout


def _tag(ticket, *parts):
    return hashlib.sha256(ticket.encode("ascii") + repr(parts).encode("utf-8")).hexdigest()


def _binding(ticket, cfg, route, routing, access_id):
    # Use a fresh per-action nonce and the encrypted settings file digest.
    # Never store an address, adapter identifier, credential or portal token.
    return _tag(ticket, cfg.settings_stamp, cfg.credential_revision, cfg.zone, cfg.direct_mode,
                cfg.relogin, astuple(route.adapter), astuple(routing), access_id)


@dataclass(repr=False)
class Context:
    settings: AppConfig
    route: object
    previous: SrunStatus | None
    diagnosis: Diagnosis
    access_id: str = ""
    logout_written: bool = False
    login_written: bool = False
    deadline: float = 0
    ticket: str = ""
    prior_tag: str = ""
    prior_time: int = 0
    saved_time: str = ""
    manual: bool = False


class ProtectedFlow:
    def __init__(self, recovery, saved, *, remote=None, paths=diagnose, link=checked_link):
        if recovery.journal is None:
            raise ValueError("安全重登需要持久化记录")
        self.state = recovery
        self.book = recovery.journal
        self.saved, self.paths, self.link = saved, paths, link
        self.remote = remote or RemoteGuard(recovery.clock)
        self.report = None
        self.advisory = Advisory(recovery.clock)
        self.active = None
        self.pending = None
        self.manual = False
        self.manual_until = 0
        self.extra = ExtraRound(self)

    def abandon(self):
        self.pending = None
        # Stop and rebind can beat the first journal read after startup.
        # Allow a brief local read/write fault, including during exit.
        for _ in range(3):
            try:
                self.book.load(cancel_offline=True)
                return
            except (OSError, ProtectionError):
                continue
        raise ProtectionError("未能保存取消补登，恢复读写后将先取消再检测")

    def invalidate(self):
        self.state.reset_evidence()
        self.report = None
        self.advisory.reset()
        self.active = None

    def _allowed(self, client, cfg, context):
        return (self.active is context and not client.cancelled() and self.saved(cfg)
                and context.settings == cfg and cfg.relogin is True and cfg.direct_mode is True
                and cfg.zone in (ZONE_OFFICE, ZONE_AUTO) and client.direct_route is context.route
                and context.route.current() and self.state.clock() <= context.deadline)

    def assess(self, client, cfg, status, current, notes, progress):
        """The advisory branch never requests authentication or proxy control."""
        self.report = None
        route = client.direct_route
        if not route or not cfg.direct_mode or not status or not status.local_session(route.source_ip):
            self.advisory.reset()
            return None
        if cfg.relogin:
            self.remote.observe()
        sampled = self.state.clock()
        diagnosis = self.report = self.paths(route, outage=self.state.fast and current.all_unreachable)
        if not 0 <= self.state.clock() - sampled <= 45:
            self.invalidate()
            return client._skip(current, notes, "国内路径样本过期，等待新一轮检测")
        if not route.current() or client.cancelled():
            self.invalidate()
            return client._skip(current, notes, "网络或设置已变化")
        if current.connected or diagnosis.app is Quality.UP:
            advice = self.advisory.sample(route, status, diagnosis)
            if diagnosis.verified_up:
                if current.connected and not advice:
                    return None
                # The advisory may need another healthy sample to clear.
                # The first verified dual success already ends the outage.
                result = self._available(current, diagnosis, advice, notes)
                return replace(result, message="网络连接正常。" + result.message, app_state=advice)
            return self._available(current, diagnosis, advice, notes)
        self.advisory.reset()
        notes.append(diagnosis.label())
        if not diagnosis.down:
            if diagnosis.routing and diagnosis.routing.proxy_by_name and not diagnosis.routing.verified:
                return client._skip(current, notes, "本机应用 DNS 未确认，经代理按域名访问也未通过")
            return client._skip(current, notes, "国内仍有可用路径，或实际出口、应用状态不明，暂缓重登")
        if diagnosis.routing.intercepted:
            notes.append("检测到 FlClash 接管，卫士未改代理。独立核查物理校园出口")
        return None

    def _available(self, current, diagnosis, advice, notes):
        # Even one working path vetoes refresh/logout. The campus
        # connection remains usable and must not count as a dropout.
        self.state.recovered()
        notes.append(diagnosis.label())
        messages = {
            "alert": "国内直连可用，应用代理持续异常。请手动暂停 FlClash 复测，检查节点或虚拟网卡",
            "checking": "国内直连可用，正在复核应用代理路径。保留校园会话",
            "recovering": "应用路径已有响应，等待下一次独立复核",
            "uncertain": "应用路径尚未确认恢复，请检查代理或虚拟网卡",
            "resolved": "国内直连和应用访问均已连续复测通过" if diagnosis.good else "普通应用国内访问已复测通过",
        }
        fallback = ("国内直连及代理访问通过" if diagnosis.good else
                    "普通应用国内访问通过，物理直连尚未恢复，保留校园会话"
                    if not current.connected else f"直连有响应，{diagnosis.label()}。请手动检查应用路径")
        message = messages.get(advice, fallback)
        if diagnosis.routing and diagnosis.routing.proxy_by_name and not diagnosis.routing.verified:
            message += "。本机应用 DNS 未确认，已按域名经代理检测，暂停认证操作"
        if not advice:
            if not current.connected and diagnosis.app is Quality.UP:
                advice = "app_only"
            elif current.connected and not diagnosis.good:
                advice = "direct_only"
        return ConnectionResult(True, message, current.latency_ms, check_uu=False,
                                notes=tuple(notes), app_state=advice)

    def _fresh_status(self, client, cfg, notes):
        client._fresh_sessions()
        return client._teaching_status(cfg, notes)

    def entry_id(self, client, cfg):
        # A final read can run inside urllib3's send(). Save the deadline
        # before an OSError is converted into a generic connection failure.
        try:
            return client._teaching_srun_client(cfg).live_access_id()
        except RateLimited as limit:
            self.state.defer_auth(limit.seconds)
            raise ProtectionError("认证入口限流，已保留冷却并停止本轮操作") from None

    def _authority(self, client, cfg, ctx, *, offline):
        if not self._allowed(client, cfg, ctx):
            raise ProtectionError("已取消、换网或设置变化，停止本次重登")
        try:
            status = client._teaching_status(cfg, [])
        except RateLimited:
            # The status reader has already persisted the service deadline.
            # Keep this veto distinct from a retryable transport error when
            # urllib3 calls us immediately before writing a protected GET.
            raise ProtectionError("认证状态查询限流，已停止准备并保留冷却") from None
        if status is None and getattr(client, "_status_timeout", False) and self._allowed(client, cfg, ctx):
            raise RemoteHold("只读身份查询超时", timeout=True)
        ok = (status and status.local_offline(ctx.route.source_ip)) if offline else _same(status, ctx.previous, ctx.route)
        if (not ok or ctx.access_id and status.access_id and status.access_id != ctx.access_id
                or not self._allowed(client, cfg, ctx)):
            raise ProtectionError("未确认本机已离线" if offline else "本机会话、设备或账号已变化")
        return status

    def _final(self, client, cfg, ctx, *, offline):
        """Run on a TLS-authenticated socket before the first request byte."""
        if not self._allowed(client, cfg, ctx):
            raise ProtectionError("提交前已取消或网络改变")
        # Count even a slow first portal page. Do the potentially long
        # entry lookup *before* probing the domestic paths on new sockets.
        began = self.state.clock()
        client._fresh_sessions()
        if self.entry_id(client, cfg) != ctx.access_id or client.cancelled():
            raise ProtectionError("提交前认证入口已变化或已取消")
        if not 0 <= self.state.clock() - began <= 6:
            raise RemoteHold("认证入口复核超时", timeout=True)

        entry_seconds = self.state.clock() - began

        def authority():
            requested = self.state.clock()
            self._authority(client, cfg, ctx, offline=offline)
            age = self.state.clock() - requested
            if not 0 <= age <= 3:
                raise RemoteHold("身份复核超时", timeout=True)
            return age

        # On either side of the disconnect, bracket one complete set of
        # fresh connections with two independent readings of the required
        # state. A slow first lookup cannot hide a recovery, and a session
        # change during the probes invalidates the second reading. Do not
        # spend the shared 16 seconds on a discarded round of web probes.
        def veto():
            if offline:
                # We have a confirmed offline ticket and no login wire
                # intent. Check again within the original window. A single
                # success may be brief and never proves a new session.
                raise RemoteHold("国内路径有响应，先复测，不重复注销")
            raise ProtectionError("国内路径恢复或不再确认全断，停止操作")

        first = authority()
        scanning = self.state.clock()
        if client.cancelled():
            raise ProtectionError("已取消本次操作")
        if not final_paths(ctx.route, ctx.diagnosis, offline=offline):
            veto()
        start = self.state.clock()
        path_seconds = start - scanning
        if not 0 <= path_seconds <= start - began <= 16:
            raise RemoteHold("路径复核超时", timeout=True)
        last = authority()
        authority_seconds = max(first, last)
        confirmed_at = self.state.clock()
        if last > 1:
            # The complete set above remains mandatory and keeps its
            # original age. A slow second read may conceal a recovery.
            # Fit a concurrent success-only veto inside the existing
            # deadlines, leaving room for two app addresses and headers.
            room = min(3 - (confirmed_at - start), 16 - (confirmed_at - began))
            if room < 0.30:
                raise RemoteHold("身份查询后复核时间不足", timeout=True)
            enough = room >= VETO_BUDGET
            # On narrow windows reserve more of the remaining time for
            # headers than for each of the two potential address attempts.
            # Even a negative result cannot authorise a logout unless the
            # full short-check allowance fit. A confirmed offline login
            # retains its independent recovery window.
            timeout = VETO_CONNECT if enough else (room - 0.12) / 4
            if recovery_seen(ctx.route, ctx.diagnosis, offline=offline, timeout=timeout):
                veto()
            if not offline and not enough:
                raise RemoteHold("身份查询后复测余量不足，保留现有会话", timeout=True)
        expected = ("hold" if ctx.manual else "offline") if offline else "ready"
        previous = self.book.load()
        if (previous.campus != expected or not self.extra.permits_pair(client, cfg)
                or not self.link(ctx.route, ctx.diagnosis.routing)
                or not self._allowed(client, cfg, ctx)):
            raise ProtectionError("最后复核时网卡、身份或设置已变化")
        if not 0 <= self.state.clock() - start <= 3 or not 0 <= self.state.clock() - began <= 16:
            raise RemoteHold("最后复核超时", timeout=True)
        # The status read and route checks may block. Re-read video and
        # device status AFTER all of them, then take the last socket sample.
        if self.remote.confirm() is not Activity.IDLE:
            raise RemoteHold(self.remote.reason or "远程活动或状态不明，暂缓重登")
        if client.cancelled():
            raise RemoteHold("远程状态变化或已暂停")
        final_window = 4.0
        if not 0 <= self.state.clock() - start <= final_window or not 0 <= self.state.clock() - began <= 16:
            raise RemoteHold("最后复核超时", timeout=True)

        commit = self.state.clock()
        if not offline:
            # The paired login may cross the slow-read threshold even
            # when this logout did not. Reserve the entire final window,
            # measured from the start of the SECOND status request through
            # any short probes, route/remote checks and journal fsync. Do
            # not add their measured times again. Estimate only the first
            # status read with the slower of the two observed readings.
            pairing_cost = entry_seconds + path_seconds + authority_seconds + final_window
            if pairing_cost > 16 or commit + pairing_cost >= ctx.deadline:
                raise RemoteHold("复核耗时过长，暂时无法保证完成补登", timeout=True)

        def timely():
            # Take the final endpoint snapshot AFTER the durable intent.
            # Only a veto inside this same first-byte callback can return
            # an unused reservation. A crash keeps the conservative intent.
            if client.cancelled() or not self.extra.after_pin(client, previous):
                return False
            return (not client.cancelled() and 0 <= self.state.clock() - commit <= self.state.COMMIT_MARGIN
                    and self.state.clock() < ctx.deadline and self.remote.fresh_signals(0.75)
                    and 0 <= self.state.clock() - start <= final_window and 0 <= self.state.clock() - began <= 16)
        if offline:
            if (ctx.login_written or not ctx.logout_written or self.book.record.ticket != ctx.ticket
                    or not ctx.manual and self.book.now() >= self.book.record.restore_until):
                raise ProtectionError("本次配对登录已处理或已过期")
            # From this fsynced transition on, even a lost response or a
            # process crash is treated as a possible submission.
            self.state.pin_submission(campus="login")
            if not timely():
                # The first byte has not left this callback. Re-establish
                # only this transaction, with the same absolute expiry.
                self.book.update(campus=previous.campus, ticket=previous.ticket,
                                 previous=previous.previous, previous_time=previous.previous_time,
                                 binding=previous.binding,
                                 restore_until=previous.restore_until, prepares=previous.prepares)
                raise RemoteHold("写入安全记录期间远控或网络状态变化，未提交登录", timeout=True)
            ctx.login_written = True
        else:
            if ctx.logout_written:
                raise ProtectionError("本次注销已处理")
            # Charge the six-hour limit only once every read-only check
            # has passed, still before releasing the very first wire byte.
            reservation = self.state.reserve_pair()
            if not timely():
                self.state.cancel_unwritten(reservation)
                raise RemoteHold("写入安全记录期间远控或网络状态变化，未提交注销", timeout=True)
            ctx.logout_written = True

    def _client(self, client, cfg, ctx, *, offline):
        session = ctx.route.session()
        service = SrunClient(cfg.username, cfg.password, session, expected_ip=ctx.route.source_ip,
                             required_ac=ctx.access_id, can_submit=lambda: self._allowed(client, cfg, ctx),
                             before_write=lambda: self._final(client, cfg, ctx, offline=offline))
        return service

    def relogin(self, client, cfg, status, current, notes, progress):
        problem = self.state.pair_problem()
        route, diagnosis = client.direct_route, self.report
        if problem:
            return self._stop(problem, notes)
        if (not diagnosis or not diagnosis.down or not diagnosis.routing.verified
                or not _same(status, status, route)):
            return self._stop("实际出口或本机身份不明，保留当前会话", notes)
        ctx = self.active = Context(replace(cfg), route, status, diagnosis,
                                    deadline=self.state.clock() + self.state.RESTORE_WINDOW)
        try:
            if not self._allowed(client, cfg, ctx) or not self.link(route, diagnosis.routing):
                raise ProtectionError("配置、路由或物理网卡已变化")
            if self.remote.confirm() is not Activity.IDLE or not self.remote.immediate():
                return self._stop(self.remote.reason or "远程连接正在使用、状态不明或采样超时，稍后复查", notes)
            if progress:
                progress("普通刷新后三轮复测仍全断，核对本机重登条件。暂停可取消")
            route.validate_campus(PROBE_HOSTS)
            confirmed = self._authority(client, cfg, ctx, offline=False)
            gate = client._teaching_srun_client(cfg)
            ctx.access_id = gate.live_access_id()
            if confirmed.access_id and ctx.access_id != confirmed.access_id:
                raise ProtectionError("登录入口与本机会话不一致")
            if not self._allowed(client, cfg, ctx):
                raise ProtectionError("已取消本机重登")
            # Challenge is read-only. The TLS write guard rechecks the
            # budget and persists the paired intent immediately before GET.
            gate.check_challenge(ctx.access_id)
            # Prepare this before logout. A restart must compare ordering,
            # not just inequality with the previous login time.
            ctx.prior_time = confirmed.login_time
            ctx.saved_time = protect_secret(str(ctx.prior_time))
            if not ctx.saved_time or unprotect_secret(ctx.saved_time) != str(ctx.prior_time):
                raise ProtectionError("无法保存恢复依据，未注销")
            if progress:
                progress("仅注销本机唯一会话，随后独立核对离线状态")
            service = self._client(client, cfg, ctx, offline=False)
            try:
                accepted = service.logout_local(confirmed, ctx.access_id)
                notes.append("注销请求收到确认，仍需核实离线" if accepted else "注销响应未确认，先查本机状态")
            except (RateLimited, LoginRefused):
                raise
            except (OSError, requests.RequestException):
                if not ctx.logout_written:
                    raise
                notes.append("注销结果不明，仅查询本机状态，不重复发送")
            finally:
                service.session.close()
            return self._after_logout(client, cfg, ctx, notes, progress)
        except LoginRefused:
            self.state.reject(cfg.username, cfg.password)
            return self._stop("认证被拒绝，已停试。请在本机检查并更新账号或密码", notes)
        except (ProtectionError, OSError, requests.RequestException, ValueError) as exc:
            if isinstance(exc, RateLimited):
                self.state.defer_auth(exc.seconds)
            reason = ("认证服务限流，已停试" if isinstance(exc, RateLimited) else
                      str(exc) if isinstance(exc, ProtectionError) else "认证入口或网络未确认")
            if not ctx.logout_written:
                if (isinstance(exc, RemoteHold) and exc.timeout and self.book.record.campus == "ready"
                        and self._allowed(client, cfg, ctx) and self.state.defer_preflight()):
                    return self._stop(reason + "，未注销。30 秒后重新核对一次", notes)
                self.state.reset_evidence()
            if ctx.logout_written:
                return self._stop(reason + "。请在本机核对校园网并按需手动登录，不再注销", notes)
            return self._stop(reason + "，本轮未注销", notes)
        finally:
            self.active = None

    def _after_logout(self, client, cfg, ctx, notes, progress):
        for seconds in (1, 2, 3):
            client.sleeper(seconds)
            # After cancellation we may read the result but never start a
            # new action, even if the old network later comes back.
            if not ctx.route.current():
                return self._stop("注销后已换网，停止并请在本机核对登录", notes)
            status = self._fresh_status(client, cfg, notes)
            if status and status.local_offline(ctx.route.source_ip):
                if status.access_id and status.access_id != ctx.access_id:
                    return self._stop("离线状态与原认证入口不符，请手动核对", notes)
                break
            if status and status.online and not _same(status, ctx.previous, ctx.route):
                return self._stop("注销后会话已变化，保留新连接并停止", notes)
            if not self._allowed(client, cfg, ctx):
                return self._stop("注销结果待核对，已暂停。必要时请在本机手动登录", notes)
        else:
            return self._stop("尚未确认本机离线，停止重登并只读复查", notes)
        if not self._allowed(client, cfg, ctx):
            self.book.update(campus="hold")
            return self._stop("已取消，未提交登录。请在本机按需手动登录", notes)
        ctx.ticket = secrets.token_hex(16)
        ctx.prior_tag = _tag(ctx.ticket, ctx.previous.login_time)
        ctx.deadline = self.state.clock() + self.state.RESTORE_WINDOW
        self.book.update(campus="offline", ticket=ctx.ticket, previous=ctx.prior_tag,
                         previous_time=ctx.saved_time,
                         binding=_binding(ctx.ticket, cfg, ctx.route, ctx.diagnosis.routing, ctx.access_id),
                         restore_until=self.book.now() + self.state.RESTORE_WINDOW)
        self.pending = ctx
        if progress:
            progress("已确认本机离线，正在核实同一网络和重登条件")
        notes.append("已单独确认本机离线")
        return self._restore(client, cfg, ctx, notes, progress)

    def _waiting(self, reason, notes):
        left = max(0, int(self.book.record.restore_until - self.book.now()))
        return self._stop(f"已离线，未提交登录。{reason}，将在剩余 {left} 秒内只复核补登条件", notes)

    def _restore(self, client, cfg, ctx, notes, progress):
        try:
            return self._paired(client, cfg, ctx, notes, progress)
        except RemoteHold as exc:
            if (not ctx.login_written and self.book.record.campus == "offline"
                    and self.book.record.prepares < 2 and self._allowed(client, cfg, ctx)):
                return self._waiting(str(exc), notes)
            self.abandon()
            return self._stop("安全复核未通过，已停止补登。请在本机手动登录", notes)
        except LoginRefused:
            self.state.reject(cfg.username, cfg.password)
            return self._stop("认证被拒绝，已停试。请检查并更新账号或密码", notes)
        except (ProtectionError, OSError, requests.RequestException, ValueError) as exc:
            self.abandon()
            if isinstance(exc, RateLimited):
                self.state.defer_auth(exc.seconds)
            reason = ("认证服务限流" if isinstance(exc, RateLimited) else
                      str(exc) if isinstance(exc, ProtectionError) else "认证入口或网络已变化")
            return self._stop(reason + "。请在本机检查校园网并按需手动登录，不重复注销", notes)
        finally:
            if self.book.record.campus != "offline":
                self.pending = None

    def _paired(self, client, cfg, ctx, notes, progress):
        confirmed = False
        for attempt in range(1 if ctx.manual else self.book.record.prepares, 2):
            record = self.book.record
            if record.ticket != ctx.ticket or record.campus != ("hold" if ctx.manual else "offline"):
                raise ProtectionError("原补登事务已变化，停止准备")
            if not self._allowed(client, cfg, ctx) or not ctx.manual and self.book.now() >= self.book.record.restore_until:
                raise ProtectionError("已取消或网络改变，请在本机手动登录")
            ctx.route.validate_campus()
            if not self.link(ctx.route, ctx.diagnosis.routing):
                raise ProtectionError("注销后路由变化")
            self._authority(client, cfg, ctx, offline=True)
            if self.remote.confirm() is not Activity.IDLE:
                raise RemoteHold(self.remote.reason or "远程状态变化")
            if not self._allowed(client, cfg, ctx) or not ctx.manual and self.book.now() >= self.book.record.restore_until:
                raise ProtectionError("恢复已取消或过期")
            if ctx.manual:
                # Explicit, one-use authorization after the automatic
                # window. Re-check the ordinary budget but keep all wire
                # and identity guards and the original login-intent latch.
                if self.state.blocked(False):
                    raise ProtectionError("当前普通登录额度不足")
                self.state.reserve(False)
            else:
                self.book.update(prepares=attempt + 1)
            service = self._client(client, cfg, ctx, offline=True)
            try:
                reply = service.login()
                if reply.rejected:
                    raise LoginRefused()
                if reply.limited:
                    raise RateLimited(seconds=reply.retry_after)
                if not ctx.login_written:
                    raise ProtectionError("登录前置条件不满足")
                confirmed = reply.success
                notes.append("已提交一次配对登录，将独立核对会话及国内访问")
                break
            except (LoginRefused, RateLimited, UnsafeLogin, DirectNetworkError):
                raise
            except (OSError, requests.RequestException):
                if ctx.login_written:
                    notes.append("登录结果不明，只核对新会话和外网")
                    break
                # Even if a transport masks the original reason, only the
                # same still-unwritten, automatic offline ticket may retry.
                record = self.book.record
                if (record.campus != "offline" or record.ticket != ctx.ticket
                        or not self._allowed(client, cfg, ctx) or self.book.now() >= record.restore_until):
                    raise ProtectionError("补登条件已变化，停止本轮准备")
                if attempt:
                    raise ProtectionError("两次登录准备均失败")
                notes.append("取得登录挑战前网络异常，稍后仅再准备一次")
                client.sleeper(5)
            finally:
                service.session.close()
        if not ctx.login_written:
            raise ProtectionError("两次登录准备均失败")
        self.book.update(campus="verify")
        if progress:
            progress("登录已发送，正在分别复测物理直连和应用路径")
        samples = []
        for delay in (2, 4, 8):
            client.sleeper(delay)
            if not self._allowed(client, cfg, ctx):
                break
            current = self._fresh_status(client, cfg, notes)
            if current and current.online and not current.local_session(ctx.route.source_ip):
                break
            verified = client.check_connection()
            report = self.paths(ctx.route)
            samples.append((current, report))
            notes.append(report.label())
            if (verified.connected and report.good and report.routing == ctx.diagnosis.routing
                    and self._allowed(client, cfg, ctx) and self.link(ctx.route, report.routing)
                    and current and current.local_session(ctx.route.source_ip)
                    and _tag(ctx.ticket, current.login_time) != ctx.prior_tag
                    and ctx.prior_time and current.login_time > ctx.prior_time
                    and (not current.access_id or current.access_id == ctx.access_id)
                    and _same(self._fresh_status(client, cfg, notes), current, ctx.route)):
                self.book.update(campus="ready")
                self.state.recovered()
                return ConnectionResult(True, "已确认本机新会话，国内直连与应用均已恢复",
                                        verified.latency_ms, reconnected=True, login_attempted=True,
                                        notes=tuple(notes), check_uu=False)
        extra = self.extra.offer(client, cfg, ctx, confirmed, samples, notes)
        if extra:
            return extra
        return self._stop("已尝试本机登录，尚未确认新会话和国内访问，请检查校园网或手动登录", notes)

    def _resume(self, client, cfg, status, notes, progress, *, manual=False):
        record = self.book.load()
        old = self.pending
        if not record.ticket:
            return self._stop("上次没有保存可核对的离线事务，请到学校认证页面手动登录", notes)
        remaining = self.manual_until - self.state.clock() if manual else record.restore_until - self.book.now()
        deadline = self.manual_until if manual else self.state.clock() + remaining
        if (remaining <= 0 or remaining > self.state.RESTORE_WINDOW or not manual and record.prepares >= 2
                or old and (old.ticket != record.ticket or self.state.clock() >= old.deadline)):
            self.abandon()
            return self._stop("补登窗口已结束。请在本机手动登录，或点安全重登仅复核普通登录", notes)
        if (not self.saved(cfg) or not cfg.relogin or not cfg.direct_mode or cfg.zone not in (ZONE_AUTO, ZONE_OFFICE)
                or not cfg.settings_stamp or old and old.settings != cfg):
            self.abandon()
            return self._stop("设置已变，原补登已取消。请在本机手动登录", notes)
        if client.cancelled():
            return self._waiting("正在暂停或交接", notes)
        if not status or status.online is None:
            return self._waiting("认证状态不明", notes)
        route = client.direct_route
        if not route or old and route.adapter != old.route.adapter or not status.local_offline(route.source_ip):
            self.abandon()
            return self._stop("会话已变化，已取消补登并保留现有连接", notes)
        if self.remote.observe() is not Activity.IDLE:
            if manual:
                return self._stop(self.remote.reason + "，本次手动授权失效，请稍后重新确认", notes)
            return self._waiting(self.remote.reason, notes)
        report = self.paths(route)
        if not report.routing:
            if manual:
                return self._stop("无法核对物理出口，请稍后重新确认手动登录", notes)
            return self._waiting("物理出口暂未核实", notes)
        try:
            access = self.entry_id(client, cfg)
            if (not self.link(route, report.routing)
                    or _binding(record.ticket, cfg, route, report.routing, access) != record.binding):
                self.abandon()
                return self._stop("原网络已改变，取消补登。请在本机核对", notes)
            if (report.direct in (Quality.UP, Quality.PARTIAL) or report.app in (Quality.UP, Quality.PARTIAL)):
                # The same portal still says offline. Do not equate one
                # reachable site with a new campus login. Keep the original
                # expiry and challenge count, never queue a manual request.
                if manual:
                    return self._stop(report.label() + "。本次未登录，请按需手动确认", notes)
                return self._waiting(report.label() + "，有响应时暂缓补登", notes)
            prior_time = int(unprotect_secret(record.previous_time)) if record.previous_time else 0
            if (record.previous_time and (prior_time <= 0 or _tag(record.ticket, prior_time) != record.previous)
                    or status.access_id and status.access_id != access):
                self.abandon()
                return self._stop("原会话或认证入口无法核对，请手动登录", notes)
            if manual and self.state.clock() >= deadline:
                return self._stop("本次手动确认已超过 90 秒，请重新确认", notes)
            ctx = self.active = Context(replace(cfg), route, old.previous if old else None, report,
                                        access_id=access, logout_written=True, ticket=record.ticket, manual=manual,
                                        deadline=min(old.deadline if old else float("inf"), deadline),
                                        prior_tag=record.previous, prior_time=prior_time)
            self.pending = ctx
            return self._restore(client, cfg, ctx, notes, progress)
        except (OSError, ValueError, requests.RequestException) as exc:
            if isinstance(exc, RateLimited):
                self.state.defer_auth(exc.seconds)
            self.abandon()
            return self._stop("无法核实原认证入口，已停止补登。请在本机手动登录", notes)
        finally:
            self.active = None

    def reconcile(self, client, cfg, status, notes, progress):
        """Resume only a confirmed offline transaction with no login wire intent."""
        route = client.direct_route
        if self.book.record.campus == "offline":
            return self._resume(client, cfg, status, notes, progress)
        if self.book.record.campus == "hold" and route and status and status.local_offline(route.source_ip):
            # Keep a current quiet baseline even when the button is used
            # hours apart. Waiting alone never grants permission to log in.
            observed = self.remote.observe()
            requested, self.manual = self.manual, False
            if not self.book.record.ticket:
                return self._stop("无法核对上次离线事务，请在学校认证页手动登录", notes)
            if observed is not Activity.IDLE:
                return self._stop(self.remote.reason + "，未登录，保持只读复核", notes)
            if not requested:
                return self._stop("补登已取消或过期。请手动登录，或点安全重登仅复核普通登录", notes)
            problem = self.state.blocked(False)
            if problem:
                return self._stop(problem + "。可在本机使用学校认证页", notes)
            return self._resume(client, cfg, status, notes, progress, manual=True)
        if not route or not status or not status.local_session(route.source_ip):
            if self.book.record.campus == "rejected":
                return self._stop("认证被拒绝，已停试。请检查并更新账号或密码", notes)
            return self._stop("上次注销或登录尚待核对，暂不重发。请在本机检查校园网并按需手动登录", notes)
        started = self.state.clock()
        current = client.check_connection()
        paths = self.paths(route)
        if ((current.connected or paths.app is Quality.UP) and not client.cancelled()
                and _same(self._fresh_status(client, cfg, notes), status, route)
                and route.current() and not client.cancelled() and 0 <= self.state.clock() - started <= 45):
            advice = self.advisory.sample(route, status, paths)
            if current.connected and paths.good and paths.routing and paths.routing.verified:
                notes.append(paths.label())
                self.book.update(campus="ready")
                self.state.recovered()
                return ConnectionResult(True, "已重新测通国内直连与应用，保留原操作限额",
                                        current.latency_ms, notes=tuple(notes), check_uu=False, app_state=advice)
            # Preserve the on-disk latch. A partial recovery should be
            # visible, with normal advice, but cannot prove a new login.
            partial = self._available(current, paths, advice, notes)
            return replace(partial, message=partial.message + "。上次操作仅只读复查，不再提交")
        self.advisory.reset()
        notes.append(paths.label())
        if self.book.record.extra == "spent" and self.extra.last_hold:
            return self._stop(self.extra.last_hold + "。保持只读复查", notes)
        return self._stop("上次请求结果待核对。认证仍在线，国内未完全恢复，仅只读复查。请在本机检查校园网", notes)

    @staticmethod
    def _stop(message, notes):
        return ConnectionResult(False, "本机重登暂缓 · " + message, notes=tuple(notes), check_uu=False)
