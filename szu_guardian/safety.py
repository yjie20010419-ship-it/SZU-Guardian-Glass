"""Fail-closed journal for campus recovery.

Only time, stage, counters and an opaque settings revision belong here. The
physical route, device, session, address, login and request data stay in RAM.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Callable

from .storage import atomic_save, unique_fields

CAMPUS = {"ready", "logout", "offline", "login", "verify", "rejected", "hold"}
COOLDOWN = 6 * 3600
MAX_SERVICE_WAIT = 31 * 86400
EXTRA_WINDOW = 1800
EXTRA_STAGES = {"watch", "closing", "cleanup", "retry", "sent", "armed"}


class ProtectionError(RuntimeError):
    """A fixed local explanation. Never include a file name or raw exception."""


@dataclass(frozen=True)
class Record:
    serial: int = 0
    stamp: float = 0
    campus: str = "ready"
    campus_until: float = 0
    ticket: str = ""
    binding: str = ""
    previous: str = ""
    # DPAPI-protected timestamp for a strict order check after restart.
    previous_time: str = ""
    restore_until: float = 0
    prepares: int = 0
    refused: str = ""
    next_login: float = 0
    service_until: float = 0
    failures: int = 0
    logins: list[float] = field(default_factory=list)
    refreshes: list[float] = field(default_factory=list)
    all_refreshes: list[float] = field(default_factory=list)
    # A stage records consumption, never authority to act after restart.
    extra: str = ""
    extra_until: float = 0

    def validate(self):
        if (type(self.serial) is not int or self.serial < 1 or type(self.failures) is not int
                or not 0 <= self.failures <= 1_000_000 or self.campus not in CAMPUS
                or not isinstance(self.refused, str)
                or not re.fullmatch(r"(?:legacy|[0-9a-f]{32})?", self.refused)):
            raise ValueError
        if (self.extra not in EXTRA_STAGES | {"", "spent"}
                or type(self.extra_until) not in (float, int) or not math.isfinite(self.extra_until)):
            raise ValueError
        if self.extra in EXTRA_STAGES:
            if (not 0 < self.extra_until <= min(self.campus_until, self.stamp + EXTRA_WINDOW + 1)
                    or self.campus != ("ready" if self.extra in ("retry", "armed") else "verify")):
                raise ValueError
        elif self.extra_until or self.extra and not self.campus_until:
            raise ValueError
        if type(self.prepares) is not int or not 0 <= self.prepares <= 2:
            raise ValueError
        if not isinstance(self.previous_time, str) or len(self.previous_time) > 4096:
            raise ValueError
        if self.campus == "offline" or self.campus == "hold" and self.ticket:
            if (not re.fullmatch("[0-9a-f]{32}", self.ticket)
                    or not re.fullmatch("[0-9a-f]{64}", self.binding)
                    or not re.fullmatch("[0-9a-f]{64}", self.previous)
                    or not 0 < self.restore_until <= min(self.campus_until, self.stamp + 300.001)):
                raise ValueError
        elif self.ticket or self.binding or self.previous or self.previous_time or self.restore_until or self.prepares:
            raise ValueError
        for value in (self.stamp, self.campus_until, self.next_login, self.restore_until):
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError
        if (type(self.service_until) not in (float, int) or not math.isfinite(self.service_until)
                or self.service_until and not self.next_login < self.service_until <= self.stamp + MAX_SERVICE_WAIT + 1):
            raise ValueError
        if (self.campus != "ready" and not self.campus_until
                or self.campus == "rejected" and not self.refused
                or max(self.campus_until, self.next_login) > self.stamp + COOLDOWN + 1):
            raise ValueError
        for entries, limit in ((self.logins, 4), (self.refreshes, 3), (self.all_refreshes, 6)):
            if (not isinstance(entries, list) or len(entries) > limit or sorted(entries) != entries
                    or any(type(t) not in (int, float) or not 0 <= t <= self.stamp for t in entries)):
                raise ValueError
        if any(t not in self.all_refreshes for t in self.refreshes):
            raise ValueError


def default_journal() -> Path:
    # Stable even if the user moves the config folder from within Settings.
    root = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(root) / "SZUNetworkGuardian" / "Recovery" / "actions.json"


def _encode(record: Record) -> bytes:
    fields = asdict(record)
    if not record.service_until:
        fields.pop("service_until")
    if not record.previous_time:
        fields.pop("previous_time")
    if not record.extra and not record.extra_until:
        # Older records keep their original canonical bytes and checksum.
        fields.pop("extra")
        fields.pop("extra_until")
    payload = json.dumps(fields, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return json.dumps({"format": 1, "state": payload,
                       "checksum": hashlib.sha256(payload.encode("ascii")).hexdigest()},
                      separators=(",", ":")).encode("ascii")


@contextmanager
def _exclusive(path: Path):
    """Short OS lock + generation check. A crash releases the lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield lock


class Journal:
    def __init__(self, path: Path, wall: Callable[[], float] = time.time):
        self.path, self.wall = path, wall
        self.record: Record | None = None
        self._seen = 0.0
        self._cancel_offline = False
        self._possible_hold: Record | None = None

    def now(self) -> float:
        now = self.wall()
        if not math.isfinite(now) or now < max(self._seen, self.record.stamp if self.record else 0):
            raise ProtectionError("系统时钟回拨，校准时间后再试")
        self._seen = now
        return now

    def _read(self, lock) -> Record:
        lock.seek(0)
        marker = lock.read(2)
        if marker == b"" and not self.path.exists() and self.record is None:
            # Leave a sentinel even if initialization is interrupted. Loss
            # of the journal alone must not look like a clean installation.
            lock.write(b"1")
            lock.flush()
            os.fsync(lock.fileno())
            atomic_save(self.path, _encode(Record(serial=1, stamp=self.now())))
        elif marker != b"1":
            raise ValueError
        with self.path.open("rb") as stream:
            raw = stream.read(8193)
        if len(raw) > 8192:
            raise ValueError
        outer = json.loads(raw, object_pairs_hook=unique_fields)
        candidate = Record(**json.loads(outer["state"], object_pairs_hook=unique_fields))
        candidate.validate()
        if raw != _encode(candidate):
            raise ValueError
        if self.record and self.record != candidate and candidate != self._possible_hold:
            raise ProtectionError("另一轮已更新安全记录，停止本次操作")
        if candidate.stamp > self.now():
            raise ProtectionError("系统时间早于上次安全记录，校准时间后再试")
        return candidate

    @contextmanager
    def _guard(self):
        try:
            with _exclusive(self.path) as lock:
                yield self._read(lock)
        except (OSError, KeyError, TypeError, ValueError, RecursionError, OverflowError) as exc:
            raise ProtectionError("保护记录缺失、损坏或不可写，已暂停自动操作，请检查本机存储") from exc

    @property
    def cancellation_pending(self) -> bool:
        return self._cancel_offline

    def load(self, *, cancel_offline=False) -> Record:
        # Mark the intent before the first fallible read. Every subsequent
        # load must finish cancelling this ticket or confirm that no such
        # automatic login is outstanding. Do not affect a later incident.
        self._cancel_offline |= cancel_offline
        with self._guard() as old:
            self.record = old
        if self._cancel_offline:
            if old.campus == "offline":
                old = self.update(campus="hold")
            self._cancel_offline = False
            self._possible_hold = None
        return old

    def update(self, **changes) -> Record:
        with self._guard() as old:
            if self._cancel_offline and (old.campus != "offline" or changes != {"campus": "hold"}):
                raise ProtectionError("补登取消尚未保存，暂停操作")
            if "campus" in changes and changes["campus"] not in ("offline", "hold"):
                changes.update(ticket="", binding="", previous="", previous_time="", restore_until=0, prepares=0)
            new = replace(old, serial=old.serial + 1, stamp=self.now(), **changes)
            new.validate()
            raw = _encode(new)
            if self._cancel_offline:
                # A write can succeed and its read-back fail. Accept only
                # this exact expected hold, never an unknown generation.
                self._possible_hold = new
            atomic_save(self.path, raw)
            if self.path.read_bytes() != raw:
                raise ValueError
            self.record = new
        return new
