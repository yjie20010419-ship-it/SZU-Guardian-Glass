"""Per-monitor recovery policy. Never write account or route data to disk."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Callable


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

    def __init__(self, clock: Callable[[], float] = time.monotonic):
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

    def configure(self, username: str, password: str, zone: str, direct: bool) -> None:
        if self._scope != (username, zone, direct):
            self.reset_evidence()
            self._scope = (username, zone, direct)
        # Rebuilding HTTP clients, pausing/resuming or toggling an option
        # must not unlock an explicitly rejected credential pair.
        if self._rejected_for != (username, password):
            self._rejected_for = None

    def reject(self, username: str, password: str) -> None:
        self._rejected_for = (username, password)
        self.reset_evidence()

    def reset_evidence(self) -> None:
        self._proof: object | None = None
        self._first = self._last = 0.0
        self.count = 0

    def recovered(self) -> None:
        self.reset_evidence()
        self._failures = 0
        # Start a fresh incident only after verified internet access. Keep
        # the previous cooldown and cross-incident limits through any flaps.
        self._refreshes.clear()

    def observe(self, proof: object) -> tuple[bool, str]:
        now = self.clock()
        if (not self.count or self._proof != proof
                or not 0 <= now - self._last <= self.MAX_GAP):
            self._first = self._last = now
            self._proof = proof
            self.count = 1
        elif now - self._last >= self.MIN_SPACING:
            self._last = now
            self.count += 1
        elapsed = now - self._first
        eligible = self.count >= self.MIN_CHECKS and elapsed >= self.MIN_SECONDS
        return eligible, f"连续 {self.count} 次、{int(elapsed)} 秒（至少 3 次且满 300 秒）"

    def check_delay(self, normal: float) -> float:
        """Keep the 30/60/120 s cadence, shortening the last wait if needed."""
        if self.count >= self.MIN_CHECKS - 1:
            remaining = self._first + self.MIN_SECONDS - self.clock()
            if remaining > 0:
                return min(normal, max(1.0, remaining))
        return normal

    def blocked(self, refresh: bool) -> str:
        if self._rejected_for is not None:
            return "认证明确拒绝，已暂停自动登录，请检查并更新账号或密码"
        now = self.clock()
        until, reason = self._next, "冷却中"
        limits = [(self._attempts, self.LOGIN_WINDOW, self.LOGIN_LIMIT)]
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
                reason = f"已达 {window // 3600} 小时 {limit} 次上限"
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
