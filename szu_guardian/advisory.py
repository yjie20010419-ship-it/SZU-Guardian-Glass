"""Domestic application-path advice. This module cannot submit any action."""
from __future__ import annotations

from .paths import Quality


class Advisory:
    """Only fresh, independent samples from the same path can raise or clear."""

    def __init__(self, clock):
        self.clock = clock
        self.reset()

    def reset(self):
        self.key = None
        self.first = self.last = 0
        self.failures = self.passes = 0
        self.alert = False

    def sample(self, route, status, diagnostic):
        routing = diagnostic.routing
        if not routing or not (routing.verified or routing.proxy_by_name):
            self.reset()
            return ""
        key = route.adapter, status.identity(), routing
        now = self.clock()
        if self.key != key or not 0 <= now - self.last <= 240:
            self.reset()
            self.key = key
        if not diagnostic.proxy_fault and diagnostic.app is not Quality.UP:
            self.failures = self.passes = 0
            return "uncertain" if self.alert else ""
        if self.failures + self.passes == 0 or now - self.last >= 20:
            self.last = now
            if diagnostic.proxy_fault:
                if not self.failures:
                    self.first = now
                self.passes = 0
                self.failures += 1
                if self.failures >= 3 and now - self.first >= 120:
                    self.alert = True
            else:
                self.failures = 0
                self.passes += 1
                if self.alert and self.passes >= 2:
                    self.reset()
                    return "resolved"
        if self.alert:
            return "recovering" if self.passes else "alert"
        return "checking" if self.failures else ""
