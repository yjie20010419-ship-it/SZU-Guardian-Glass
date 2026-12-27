"""Per-monitor evidence and rate limits. Never persist an account or route."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Callable

from .models import ZONE_AUTO, ZONE_OFFICE
from .safety import COOLDOWN, MAX_SERVICE_WAIT, Journal, ProtectionError


class Recovery:
    MIN_CHECKS = 3
    MIN_SECONDS = 300.0
    MIN_SPACING = 20.0  # rapid manual requests are not independent observations
    MAX_GAP = 210.0  # longer than the 120 s retry plus network timeouts
    REFRESH_DELAYS = (600, 1800, 3600)
    OFFLINE_DELAYS = (60, 180, 600, 1800)
    # Sliding, not a lifetime limit. A long outage can recover unattended.
    REFRESH_LIMIT = 3
    REFRESH_WINDOW = 6 * 3600
    GLOBAL_REFRESH_LIMIT = 6
    LOGIN_LIMIT = 4
    LOGIN_WINDOW = 3600
    COMMIT_MARGIN = 0.25  # journal fsync and final local checks before release

    # Activated only for the journalled, source-bound teaching path.
    # One real failed refresh, three follow-up probes, and a new
    # independent round are required before a paired offline login.
    HEALTHY_POLL = 45
    FAST_MIN_SECONDS = 60
    DUPLICATES = 1
    ESCALATE_AFTER = 20
    RESTORE_WINDOW = 300

    def __init__(self, clock: Callable[[], float] = time.monotonic, journal: Journal | None = None):
        self.journal = journal
        self.fast = False
        # Set for one check only, after live validation of a bounded
        # post-FlClash round. A disk stage alone can never grant it.
        self.extra_permitted = False
        self._loaded = False
        self._revision = "legacy"
        self._pair_next = 0.0
        self.clock = clock
        self.lock = threading.Lock()
        self._attempts: deque[float] = deque()
        self._refreshes: deque[float] = deque()
        self._global_refreshes: deque[float] = deque()
        self._next = 0.0
        self._failures = 0
        self._rejected_for: tuple[str, str] | None = None
        self._scope: tuple[object, ...] | None = None
        self.reset_evidence()

    def configure(self, username: str, password: str, zone: str, direct: bool,
                  revision: str = "legacy", relogin: bool = True) -> None:
        if self.journal:
            record = self.journal.load()
            if not self._loaded:
                self._loaded = True
                now, wall = self.clock(), self.journal.now()
                def history(entries):
                    return deque(now - (wall - t) for t in entries)
                self._attempts = history(record.logins)
                self._refreshes = history(record.refreshes)
                self._global_refreshes = history(record.all_refreshes)
                self._next = now + max(0, max(record.next_login, record.service_until) - wall)
                self._pair_next = now + max(0, record.campus_until - wall)
                self._failures = record.failures
            self._revision = revision
            if record.refused and record.refused == revision:
                self._rejected_for = (username, password)
            elif record.refused:
                # The settings store changes revision only upon an actual
                # credential change. Reopening/saving switches is insufficient.
                self.journal.update(refused="", campus="ready" if record.campus == "rejected" else record.campus)
        self.fast = bool(self.journal and relogin is True and direct is True
                         and zone in (ZONE_AUTO, ZONE_OFFICE))
        scope = (username, password, zone, direct, revision, relogin)
        if self._scope != scope:
            self.reset_evidence()
            self._scope = scope
        # Rebuilding HTTP clients, pausing/resuming or toggling an option
        # must not unlock an explicitly rejected credential pair.
        if self._rejected_for != (username, password):
            self._rejected_for = None

    def reject(self, username: str, password: str) -> None:
        self._rejected_for = (username, password)
        self.reset_evidence()
        if self.journal:
            changes = {"refused": self._revision}
            if self.journal.record.extra:
                changes.update(extra="spent", extra_until=0)
            if self.journal.record.campus != "ready":
                changes["campus"] = "rejected"
            self.journal.update(**changes)

    def reset_evidence(self) -> None:
        self.duplicates = 0
        self.preflight_until = 0.0
        self.escalate_at = math.inf
        self._proof: object | None = None
        self._first = self._last = 0.0
        self.count = 0

    def recovered(self) -> None:
        self.reset_evidence()
        # Start a fresh incident only after verified internet access. Keep
        # the previous cooldown and cross-incident limits through any flaps.
        changed = bool(self._failures or self._refreshes)
        self._failures = 0
        self._refreshes.clear()
        if changed and self.journal:
            self._save_limits()

    def observe(self, proof: object) -> tuple[bool, str]:
        now = self.clock()
        if (not self.count or self._proof != proof
                or self.preflight_until and now >= self.preflight_until
                or not 0 <= now - self._last <= self.MAX_GAP):
            self.reset_evidence()
            self._first = self._last = now
            self._proof = proof
            self.count = 1
        elif now - self._last >= self.MIN_SPACING:
            self._last = now
            self.count += 1
        elapsed = now - self._first
        minimum = self.FAST_MIN_SECONDS if self.fast else self.MIN_SECONDS
        eligible = self.count >= self.MIN_CHECKS and elapsed >= minimum
        return eligible, f"连续 {self.count} 次、{int(elapsed)} 秒（至少 3 次且满 {minimum:g} 秒）"

    def check_delay(self, normal: float) -> float:
        """Schedule against the last completed evidence, including probe cost."""
        if (self.journal and self.journal.record and self.journal.record.campus == "offline"
                and self.journal.record.restore_until > self.journal.record.stamp):
            return min(normal, 30)  # re-evaluate holds, never send another logout
        if self.journal and self.journal.record and self.journal.record.extra in ("watch", "closing", "cleanup"):
            return min(normal, 20)
        if self.fast and self.count:
            now = self.clock()
            if self.duplicates:
                if self.escalate_at > now:
                    # A fast round after a slow one must not arrive before
                    # eligibility and cost a whole additional probe cycle.
                    return min(normal, self.escalate_at - now)
                # Re-evaluate transient remote vetoes. An indefinite hold
                # falls back to the usual cadence without any new refresh.
                if now - self._first < 300 and now >= self._pair_next:
                    return min(normal, 30)
                if now < self._pair_next:
                    return min(normal, max(1, self._pair_next - now))
                return normal
            eligible_at = self._first + self.FAST_MIN_SECONDS
            if self.count < self.MIN_CHECKS or now < eligible_at:
                # Wait only for the time still owed after the completed
                # probes. At the deadline take a NEW independent sample.
                # No prediction of how fast the next website will reply.
                target = self._last + self.MIN_SPACING
                if self.count == self.MIN_CHECKS - 1:
                    target = max(target, eligible_at)
                elif self.count >= self.MIN_CHECKS:
                    target = eligible_at
                return min(normal, max(1, target - now))
            if now < self._next:
                return min(normal, max(1, self._next - now))
            return normal
        if self.count >= self.MIN_CHECKS - 1:
            remaining = self._first + self.MIN_SECONDS - self.clock()
            if remaining > 0:
                return min(normal, max(1.0, remaining))
        return normal

    @property
    def login_window(self):
        # A charge placed just before fsync must not expire inside the
        # one-hour window measured from the actual submission.
        return self.LOGIN_WINDOW + (self.COMMIT_MARGIN if self.journal else 0)

    def blocked(self, refresh: bool) -> str:
        if self._rejected_for is not None:
            return "认证明确拒绝，已暂停自动登录，请检查并更新账号或密码"
        now = self.clock()
        until, reason = self._next, "冷却中"
        limits = [(self._attempts, self.login_window, self.LOGIN_LIMIT)]
        if refresh:
            limits += [
                (self._refreshes, self.REFRESH_WINDOW, self.REFRESH_LIMIT),
                (self._global_refreshes, self.REFRESH_WINDOW, self.GLOBAL_REFRESH_LIMIT),
            ]
        for history, window, limit in limits:
            while history and history[0] + window <= now:
                history.popleft()
            if len(history) >= limit and history[0] + window > until:
                until = history[0] + window
                reason = f"已达 {int(window // 3600)} 小时 {limit} 次上限"
        return f"{reason}，至少 {math.ceil(until - now)} 秒后才可重试" if until > now else ""

    def reserve(self, refresh: bool) -> None:
        """Called under lock, before any challenge or login can be submitted."""
        if self.blocked(refresh):
            raise RuntimeError("认证重试尚未获准")
        now = self.clock()
        self._attempts.append(now)
        if refresh:
            self._refreshes.append(now)
            self._global_refreshes.append(now)
        delays = self.REFRESH_DELAYS if refresh else self.OFFLINE_DELAYS
        self._next = now + delays[min(self._failures, len(delays) - 1)]
        self._failures += 1
        if self.journal:
            changes = {}
            if self.journal.record.extra in ("retry", "armed"):
                if (not self.extra_permitted or self.journal.record.extra != "retry"
                        or self.journal.now() >= self.journal.record.extra_until):
                    raise ProtectionError("追加登录未获授权")
                # Persist consumption even if the process dies before the
                # challenge returns. Only this live round may arm a pair.
                changes.update(campus="verify", extra="sent")
            self._save_limits(**changes)

    def _save_limits(self, **changes) -> None:
        now, wall = self.clock(), self.journal.now()
        def offsets(queue, window):
            return [wall - max(0, now - t) for t in queue if 0 <= now - t < window]
        delay = max(0, self._next - now)
        self.journal.update(
            logins=offsets(self._attempts, self.login_window),
            refreshes=offsets(self._refreshes, self.REFRESH_WINDOW),
            all_refreshes=offsets(self._global_refreshes, self.REFRESH_WINDOW),
            next_login=wall + min(COOLDOWN, delay), failures=self._failures,
            service_until=wall + delay if delay > COOLDOWN else 0, **changes,
        )

    def pin_submission(self, **changes) -> None:
        """Move the existing reservation, never charge another slot.

        The lock spans reservation, preparation, the wire callback and
        verification. A resumed pair cannot have a later ordinary submit.
        """
        if not self.journal:
            return
        if not self._attempts or not self.journal.record.logins:
            raise ProtectionError("登录额度记录不完整，停止提交")
        now = self.clock()
        if not 0 <= now - self._attempts[-1] < self.login_window:
            raise ProtectionError("登录预留已过期，停止提交")
        self._attempts[-1] = now
        self._save_limits(**changes)

    def defer_auth(self, seconds=0):
        """Keep a longer explicit wait. A rate limit cannot arm another action."""
        self.reset_evidence()
        delay = max(self.REFRESH_DELAYS[0], min(MAX_SERVICE_WAIT, seconds))
        self._next = max(self._next, self.clock() + delay)
        if self.journal:
            # A delayed resumption of a confirmed-offline transaction
            # would otherwise bypass the ordinary-login cooldown.
            self._save_limits(**({"campus": "hold"} if self.journal.record.campus == "offline" else {}))

    def duplicate(self, proof: object) -> None:
        if self.fast and proof == self._proof and self.count >= self.MIN_CHECKS:
            self.duplicates = min(self.duplicates + 1, self.DUPLICATES)
            self._last = self.clock()  # last confirmed, same-session failed probe
            if self.duplicates == self.DUPLICATES:
                self.escalate_at = self.clock() + self.ESCALATE_AFTER

    @property
    def armed(self) -> bool:
        return self.duplicates >= self.DUPLICATES and self.clock() >= self.escalate_at

    def pair_problem(self) -> str:
        """A paired offline login shares the hourly cap and has no refresh exemption."""
        if not self.journal or not self.journal.record:
            return "未准备持久保护记录"
        record = self.journal.record
        if record.campus != "ready" or self._rejected_for or record.refused:
            return "上次处理仍待核对或凭据被拒绝"
        now = self.clock()
        if not self.fast or not self.armed:
            return "普通刷新或持续观察尚未达标"
        if record.extra in ("armed", "retry"):
            if (record.extra != "armed" or not self.extra_permitted
                    or self.journal.now() >= record.extra_until):
                return "未能确认本轮唯一的追加重登，保留原限额"
        elif now < self._pair_next or self.journal.now() < record.campus_until:
            return "本机重登仍在 6 小时冷却中"
        if sum(t + self.login_window > now for t in self._attempts) >= self.LOGIN_LIMIT:
            return "本小时登录额度不足，保留当前会话"
        return ""

    def defer_preflight(self) -> bool:
        """One short retry of a read-only veto, never of a possible submission."""
        if self.preflight_until or not self.armed:
            return False
        self.preflight_until = self.clock() + 120
        self.escalate_at = self.clock() + 30
        return True

    def reserve_pair(self):
        problem = self.pair_problem()
        if problem:
            raise ProtectionError(problem)
        now = self.clock()
        old = self.journal.record, self._next, self._pair_next, self._attempts.copy()
        while self._attempts and self._attempts[0] + self.login_window <= now:
            self._attempts.popleft()
        self._attempts.append(now)
        self._next = max(self._next, now + 600)
        self._pair_next = now + COOLDOWN
        self._save_limits(campus="logout", campus_until=self.journal.now() + COOLDOWN,
                          extra="spent" if self.journal.record.extra == "armed" else "",
                          extra_until=0)
        return old, self.journal.record.serial

    def cancel_unwritten(self, reservation) -> None:
        """Only the same live first-byte callback can return a local reservation."""
        (prior, deadline, pair_next, attempts), serial = reservation
        record = self.journal.record
        if record.serial != serial or record.campus != "logout" or prior.campus != "ready":
            raise ProtectionError("安全记录已变化，保留重登冷却")
        # Journal.update also compares the entire record under its OS lock.
        # Any failure, ambiguity or crash leaves the durable intent in force.
        self.journal.update(campus="ready", campus_until=prior.campus_until,
                            next_login=prior.next_login, logins=prior.logins,
                            extra=prior.extra, extra_until=prior.extra_until)
        self._next, self._pair_next, self._attempts = deadline, pair_next, attempts
