"""Per-vendor official host rate limits. No credentials or URLs are stored."""
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from threading import Lock


def retry_seconds(raw: str, now: int) -> int | None:
    value = raw.strip()
    if value.isascii() and value.isdigit():
        digits = value.lstrip("0") or "0"
        seconds = int(digits) if len(digits) <= 5 else 86400
    else:
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                return None
            seconds = int(when.timestamp()) - now
        except (TypeError, ValueError, IndexError, OverflowError, OSError):
            return None
    return max(60, min(86400, seconds))


class HostCooldown:
    """Per-collector shared state. Only the collector thread reads/writes SQLite."""
    def __init__(self, clock: Callable[[], int], deadlines: dict[str, int]) -> None:
        self.clock = clock
        self.deadlines = deadlines
        self.lock = Lock()
        self.pending: dict[str, int] = {}

    def remaining(self, host: str) -> int:
        with self.lock:
            return max(0, self.deadlines.get(host, 0) - self.clock())

    def hold(self, host: str, seconds: int) -> None:
        with self.lock:
            until = max(self.deadlines.get(host, 0), self.clock() + seconds)
            self.deadlines[host] = self.pending[host] = until

    def drain(self) -> dict[str, int]:
        with self.lock:
            pending, self.pending = self.pending, {}
            return pending
