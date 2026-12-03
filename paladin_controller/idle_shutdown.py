"""Count only continuously observed closed-shutter time, using a monotonic clock."""

import math
from threading import RLock
import time


class ClosedShutterTimer:
    def __init__(self, *, seconds=15 * 60, max_reading_gap=10, clock=time.monotonic):
        self.seconds = seconds
        self.max_reading_gap = max_reading_gap
        self.clock = clock
        self.enabled = True
        self._lock = RLock()
        self._revision = 0
        self._laser = None
        self._laser_at = None
        self._shutter_at = None
        self._since = None
        self._attempted = False
        self._outcome = ""

    def _reset(self):
        self._revision += 1
        self._since = None
        self._attempted = False
        self._outcome = ""

    def reset(self):
        with self._lock:
            self._reset()
            self._laser = self._laser_at = self._shutter_at = None

    def set_enabled(self, enabled):
        with self._lock:
            self.enabled = bool(enabled)
            self.reset()

    def _expire(self, now):
        if ((self._laser_at is not None and now - self._laser_at > self.max_reading_gap)
                or (self._shutter_at is not None and now - self._shutter_at > self.max_reading_gap)):
            self.reset()

    def observe_laser(self, on):
        with self._lock:
            now = self.clock()
            self._expire(now)
            self._laser, self._laser_at = on, now
            if on is not True:
                self._reset()

    def observe_shutter(self, reading):
        with self._lock:
            now = self.clock()
            self._expire(now)
            self._shutter_at = now
            if not self.enabled or reading != "closed" or self._laser is not True:
                self._reset()
            elif self._since is None:
                self._since = now

    def claim(self):
        """Return a cancellation ticket once per closed-shutter episode."""
        with self._lock:
            if self._attempted or not self.can_shutdown(self._revision):
                return None
            self._attempted = True
            return self._revision

    def can_shutdown(self, ticket):
        with self._lock:
            now = self.clock()
            self._expire(now)
            return (ticket == self._revision and self.enabled and self._laser is True
                    and self._since is not None and now - self._since >= self.seconds)

    def finish(self, message):
        with self._lock:
            self._outcome = message

    def description(self):
        with self._lock:
            now = self.clock()
            self._expire(now)
            if not self.enabled:
                return "Automatic shutdown disabled"
            if self._outcome:
                return self._outcome
            if self._attempted:
                return "Checking shutter before automatic shutdown…"
            if self._since is None:
                return "15-minute timer starts with confirmed laser ON + shutter CLOSED"
            remaining = max(0, math.ceil(self.seconds - (now - self._since)))
            return f"Laser off in {remaining // 60:02d}:{remaining % 60:02d} · opening shutter resets timer"
