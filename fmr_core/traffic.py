"""Shared UTC-day Runner HTTP body ledger. No URLs, headers or client identifiers."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import hashlib
import fcntl
import json
import os
import re
from pathlib import Path
import sqlite3
import sys
import threading
import time

import httpx


class TrafficLimit(RuntimeError):
    """Stop the current vendor immediately, outside HTTP retry handlers."""


def _limit(key: str) -> int | None:
    raw = os.environ.get(key)
    if raw is None:
        return None
    if not raw.isascii() or not raw.isdecimal() or int(raw) > 2**63 - 1:
        raise ValueError(f"{key} must be a nonnegative integer in bytes")
    return int(raw)


TRAFFIC_SCHEMA = """
CREATE TABLE IF NOT EXISTS traffic (
    day INTEGER, vendor TEXT, task TEXT,
    requests INTEGER, upload_bytes INTEGER, download_bytes INTEGER, not_modified INTEGER,
    PRIMARY KEY(day,vendor,task))
"""


# The reporter checks all owners before any job can start. Reject unsupported
# dimensions before attaching a client hook or writing to the shared ledger.
TRAFFIC_TASKS = frozenset({
    "metadata", "range", "combined", "search", "directory", "fetch_llm", "clean_llm", "dispatch",
})


def valid_owner(name: str) -> bool:
    return isinstance(name, str) and re.fullmatch(r"@tg:(?:fetch-[0-3]|clean)|[a-z0-9_-]{1,32}", name) is not None


def valid_task(task: str) -> bool:
    return isinstance(task, str) and task in TRAFFIC_TASKS


BUDGETS = {
    "global": "FMR_TRAFFIC_DAILY_BYTES",
    "stock": "FMR_STOCK_DAILY_BYTES",
    "tg": "FMR_TG_DAILY_BYTES",
    "vendor": "FMR_STOCK_VENDOR_DAILY_BYTES",
    "worker": "FMR_TG_WORKER_DAILY_BYTES",
}


def interface_snapshot() -> tuple[int, int, int, int]:
    """One 103 network namespace, one eth0 device, both directions."""
    base = Path("/sys/class/net/eth0")
    return (Path("/proc/self/ns/net").stat().st_ino, int((base / "ifindex").read_text()),
            int((base / "statistics/rx_bytes").read_text()), int((base / "statistics/tx_bytes").read_text()))


def interface_window(byte_limit: int, seconds: int) -> str:
    if not 0 < byte_limit < 2**63 or not 0 < seconds <= 86400:
        raise ValueError("invalid interface window")
    return ",".join(map(str, (*interface_snapshot(), int(time.time()), seconds, byte_limit)))


def interface_usage() -> dict[str, int] | None:
    raw = os.environ.get("FMR_ETH0_WINDOW")
    if raw is None:
        return None
    parts = raw.split(",")
    if len(parts) != 7 or not all(v.isascii() and v.isdecimal() and len(v) <= 20 for v in parts):
        raise ValueError("invalid interface window")
    namespace, index, rx, tx, start, duration, limit = map(int, parts)
    ns_now, idx_now, rx_now, tx_now = interface_snapshot()
    if (namespace != ns_now or index != idx_now or rx_now < rx or tx_now < tx
            or not 0 < duration <= 86400 or not 0 < limit < 2**63 or not 0 <= int(time.time()) - start < duration):
        raise ValueError("invalid or expired interface window")
    used = rx_now - rx + tx_now - tx
    return dict(used_bytes=used, limit_bytes=limit, remaining_bytes=max(0, limit-used), expires=start+duration)


def ledger_pin(path: Path, budgets: dict[str, int | None]) -> str:
    stat = path.stat()
    fingerprint = (str(path.resolve()), stat.st_dev, stat.st_ino, budgets)
    if "FMR_ETH0_WINDOW" in os.environ:
        fingerprint += (os.environ["FMR_ETH0_WINDOW"],)
    return hashlib.sha256(json.dumps(fingerprint).encode()).hexdigest()[:20]


def _check_pin(path: Path, pin: str) -> None:
    budgets = {scope: _limit(key) for scope, key in BUDGETS.items()}
    if (not pin or not os.getenv("FMR_TRAFFIC_DIR") or not all(budgets.values())
            or path.is_symlink() or not path.is_file() or ledger_pin(path, budgets) != pin):
        raise TrafficLimit("shared traffic ledger or limits changed; repeat preflight")


class _MeteredBody(httpx.SyncByteStream):
    def __init__(self, source: httpx.SyncByteStream, report: Callable[[int], None]):
        self.source = source
        self.report = report

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.source:
            self.report(len(chunk))
            yield chunk

    def close(self) -> None:
        self.source.close()


class _AsyncMeteredBody(httpx.AsyncByteStream):
    def __init__(self, source: httpx.AsyncByteStream, report: Callable[[int], None]):
        self.source = source
        self.report = report

    async def __aiter__(self):
        async for chunk in self.source:
            self.report(len(chunk))
            yield chunk

    async def aclose(self) -> None:
        await self.source.aclose()


@contextmanager
def ledger_turn(directory: Path, *, read_only: bool = False):
    # One local ledger per directory. Avoid SQLite busy-loop starvation
    # under concurrent chunk writers. Never open a second fd on the database
    # itself (closing it can release the process's POSIX byte-range locks).
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH if read_only else fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


class TrafficMeter:
    def __init__(self, root: Path, vendor: str, clock: Callable[[], float] = time.time):
        if not valid_owner(vendor):
            raise ValueError("invalid traffic owner")
        self.vendor = vendor
        self.clock = clock
        self.family = "tg" if vendor.startswith("@tg:") else "stock"
        self.limits = {
            "global": _limit("FMR_TRAFFIC_DAILY_BYTES"),
            self.family: _limit(f"FMR_{self.family.upper()}_DAILY_BYTES"),
            "worker" if self.family == "tg" else "vendor": _limit(
                "FMR_TG_WORKER_DAILY_BYTES" if self.family == "tg" else "FMR_STOCK_VENDOR_DAILY_BYTES"
            ),
        }
        shared = os.environ.get("FMR_TRAFFIC_DIR")
        if shared is not None:
            if not Path(shared).is_absolute():
                raise ValueError("FMR_TRAFFIC_DIR must be an absolute path")
            root = Path(shared)
        elif self.limits["global"] is not None:
            raise ValueError("FMR_TRAFFIC_DAILY_BYTES requires a shared FMR_TRAFFIC_DIR")
        self.lock = threading.Lock()
        self.counters: dict[str, dict[str, int]] = {}
        self.stopped = False
        self.path = root / "stock_traffic.sqlite"
        self.pin = os.getenv("FMR_TRAFFIC_PIN")
        self.window = os.getenv("FMR_ETH0_WINDOW") if self.pin is not None else None
        if self.pin is not None:
            _check_pin(self.path, self.pin)
            # mode=rw cannot create an empty replacement ledger.
            self.db = sqlite3.connect(self.path.as_uri()+"?mode=rw", uri=True,
                                      timeout=15, check_same_thread=False)
        else:
            root.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        try:
            # Readers must enter between writes too. SQLite busy timeouts alone
            # can expire when many chunk writers continually reacquire the lock.
            with ledger_turn(root, read_only=self.pin is not None):
                if self.pin is not None:
                    _check_pin(self.path, self.pin)
                    self.db.execute("SELECT day,vendor,task,requests,upload_bytes,download_bytes,not_modified FROM traffic LIMIT 0")
                    return
                self.db.execute(TRAFFIC_SCHEMA)
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()

    def _event(self, event, day, scope, used, limit):
        print(json.dumps(dict(event=event.replace("stock_", self.family + "_"), vendor=self.vendor, day_utc=day, scope=scope,
                              used_bytes=used, limit_bytes=limit)), file=sys.stderr, flush=True)

    def _record(self, task: str, *, request: bool = False, up: int = 0,
                down: int = 0, cached: bool = False) -> None:
        if not valid_task(task):
            raise ValueError("invalid traffic task")
        if type(up) is not int or type(down) is not int or up < 0 or down < 0:
            raise ValueError("invalid traffic bytes")
        if type(request) is not bool or type(cached) is not bool:
            raise ValueError("invalid traffic flags")
        try:
            self._charge(task, request=request, up=up, down=down, cached=cached)
        except (sqlite3.Error, OverflowError, OSError) as exc:
            self.stopped = True
            raise TrafficLimit("traffic accounting unavailable") from exc

    def _guard_window(self, up: int = 0) -> None:
        if self.window is None:
            return
        try:
            if os.getenv("FMR_ETH0_WINDOW") != self.window:
                raise ValueError("interface window changed")
            window = interface_usage()
            if window is None:
                raise ValueError("interface window missing")
        except (OSError, ValueError, RuntimeError) as exc:
            self.stopped = True
            raise TrafficLimit("container interface check failed") from exc
        if not window["remaining_bytes"] or up > window["remaining_bytes"]:
            self.stopped = True
            raise TrafficLimit("container interface budget exhausted")

    def _charge(self, task: str, *, request: bool, up: int, down: int, cached: bool) -> None:
        # Serialize read/charge decisions across threads AND independent collect processes.
        # Bill all chunks already received, including the chunk that crossed the limit.
        with self.lock, ledger_turn(self.path.parent):
            if request and self.pin is not None:
                try:
                    _check_pin(self.path, self.pin)
                    self._guard_window(up)
                except TrafficLimit:
                    self.stopped = True
                    raise
                except (OSError, ValueError, RuntimeError) as exc:
                    self.stopped = True
                    raise TrafficLimit("traffic ledger check failed") from exc
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                day = int(self.clock()) // 86400
                totals = self.db.execute("""
                    SELECT COALESCE(SUM(upload_bytes+download_bytes),0),
                           COALESCE(SUM(CASE WHEN (vendor GLOB '@tg:*')=? THEN upload_bytes+download_bytes END),0),
                           COALESCE(SUM(CASE WHEN vendor=? THEN upload_bytes+download_bytes END),0)
                    FROM traffic WHERE day=?
                """, (self.family == "tg", self.vendor, day)).fetchone()
                if request:
                    for (scope, limit), used in zip(self.limits.items(), totals):
                        if limit is not None and (used >= limit or used + up > limit):
                            if not self.stopped:
                                self._event("stock_traffic_stop", day, scope, used, limit)
                            self.stopped = True
                    if self.stopped:
                        raise TrafficLimit(f"{self.family} traffic budget exhausted")
                self.db.execute("""
                    INSERT INTO traffic VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(day,vendor,task) DO UPDATE SET
                      requests=requests+excluded.requests,
                      upload_bytes=upload_bytes+excluded.upload_bytes,
                      download_bytes=download_bytes+excluded.download_bytes,
                      not_modified=not_modified+excluded.not_modified
                """, (day, self.vendor, task, int(request), up, down, int(cached)))
            stats = self.counters.setdefault(task, dict(requests=0, upload_bytes=0,
                                                         download_bytes=0, not_modified=0))
            stats["requests"] += int(request)
            stats["upload_bytes"] += up
            stats["download_bytes"] += down
            stats["not_modified"] += int(cached)
            for (scope, limit), used in zip(self.limits.items(), totals):
                if limit is None:
                    continue
                after = used + up + down
                if used * 5 < limit * 4 <= after * 5:
                    self._event("stock_traffic_warning", day, scope, after, limit)
                if after > limit:
                    if not self.stopped:
                        self._event("stock_traffic_stop", day, scope, after, limit)
                    self.stopped = True
            # Commit received bytes before refusing to deliver this chunk.
            # A different process may have exhausted eth0 during a long stream.
            if not request:
                self._guard_window()
            if self.stopped:
                raise TrafficLimit(f"{self.family} traffic budget exhausted")

    def check(self) -> None:
        # Some adapter helpers legitimately catch errors from optional lookups.
        # Never let a swallowed budget exception advance a device checkpoint.
        if self.stopped:
            raise TrafficLimit(f"{self.family} traffic budget exhausted")

    @contextmanager
    def watch(self, client: httpx.Client | httpx.AsyncClient, task: str):
        """Count raw HTTPX chunks before decoding and preserve client/proxy configuration."""
        if not valid_task(task):
            raise ValueError("invalid traffic task")

        def before(request: httpx.Request):
            size = request.headers.get("content-length")
            if size is None and "transfer-encoding" in request.headers:
                self.stopped = True
                self._event("stock_traffic_stop", int(self.clock()) // 86400, "unknown_upload", 0, None)
                raise TrafficLimit(f"{self.family} request has unknown upload size")
            self._record(task, request=True, up=int(size or 0))

        def after(response: httpx.Response):
            if response.status_code == 304:
                self._record(task, cached=True)
            if response.is_stream_consumed:
                # Already buffered response, e.g. an in-memory test transport.
                self._record(task, down=response.num_bytes_downloaded or len(response.content))
            elif isinstance(response.stream, httpx.AsyncByteStream):
                response.stream = _AsyncMeteredBody(response.stream, lambda n: self._record(task, down=n))
            else:
                response.stream = _MeteredBody(response.stream, lambda n: self._record(task, down=n))

        async def async_before(request):
            before(request)

        async def async_after(response):
            after(response)

        is_async = isinstance(client, httpx.AsyncClient)
        request_hook = async_before if is_async else before
        response_hook = async_after if is_async else after
        hooks = client.event_hooks
        hooks["request"].append(request_hook)
        hooks["response"].append(response_hook)
        try:
            yield
        finally:
            hooks["request"].remove(request_hook)
            hooks["response"].remove(response_hook)
