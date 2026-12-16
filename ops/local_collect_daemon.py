#!/usr/bin/env python3
"""24/7 continuous per-vendor stock firmware collector daemon."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any
import yaml

DEFAULT_FRESHNESS_SECONDS = 1800
DEFAULT_MIN_SLEEP_SECONDS = 30
DEFAULT_MAX_SLEEP_SECONDS = 300
DEFAULT_GIT_PULL_INTERVAL_SECONDS = 1800


def load_enabled_vendors(vendors_yaml_path: Path) -> dict[str, dict[str, Any]]:
    data = yaml.safe_load(vendors_yaml_path.read_text(encoding="utf-8")) or {}
    vendors = data.get("vendors") or {}
    return {
        str(vid).strip().lower(): dict(cfg)
        for vid, cfg in vendors.items()
        if isinstance(cfg, dict) and cfg.get("enabled") is True
    }


def _vendor_refresh(config: dict[str, Any], requested: int) -> int:
    interval = config.get("min_refresh_seconds", 0)
    if type(interval) is not int or not 0 <= interval <= 604800:
        raise ValueError("Invalid min_refresh_seconds")
    return max(requested, interval)


def _due_delay(db_path: Path, now_ts: int, freshness_seconds: int) -> int:
    """Seconds until work is due. A missing, empty or unreadable DB needs a discovery pass."""
    if not db_path.is_file():
        return 0
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)) as conn:
            due = conn.execute(
                """
                SELECT MIN(MAX(retry_at, CASE
                    WHEN last_checked_at=0 THEN 0
                    WHEN deferred_at IS NULL THEN last_checked_at + ?
                    ELSE MIN(last_checked_at + ?, deferred_at) END))
                FROM collector_schedule_v1
                """,
                (freshness_seconds, freshness_seconds),
            ).fetchone()[0]
    except sqlite3.Error:
        # Existing databases acquire the scheduling view on the first pass.
        return 0
    return max(0, int(due or 0) - now_ts)


def compute_vendor_sleep_seconds(
    db_path: Path,
    *,
    now_ts: int,
    freshness_seconds: int = DEFAULT_FRESHNESS_SECONDS,
    min_sleep_seconds: int = DEFAULT_MIN_SLEEP_SECONDS,
    max_sleep_seconds: int = DEFAULT_MAX_SLEEP_SECONDS,
    last_rc: int = 0,
    last_result: dict[str, Any] | None = None,
    vendor_cfg: dict[str, Any] | None = None,
    elapsed_seconds: float = 0.0,
    stalled_passes: int = 0,
) -> int:
    """A batch cap describes its size, not whether the next device is due."""
    floor = max(1, min_sleep_seconds)
    ceiling = max(floor, max_sleep_seconds)
    if last_rc != 0 or stalled_passes:
        return min(ceiling, floor * 2 ** min(20, max(0, stalled_passes - 1)))
    return max(floor, min(ceiling, _due_delay(db_path, now_ts, freshness_seconds)))


def _made_progress(db_path: Path, result: dict[str, Any] | None, started_at: int) -> bool:
    """A valid scan advances last_checked_at even when no new firmware was found."""
    if not result or result.get("status") != "ok":
        return False
    if result.get("spooled_specs"):
        return True
    if not result.get("devices_checked") or not db_path.is_file():
        return False
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)) as conn:
            return conn.execute(
                "SELECT 1 FROM collector_devices WHERE last_checked_at >= ? LIMIT 1",
                (started_at,),
            ).fetchone() is not None
    except sqlite3.Error:
        return False


def _record_pass(path: Path, started: int, *, finished: int | None = None,
                 rc: int | None = None, result: dict[str, Any] | None = None) -> None:
    """Last 24 UTC hours per vendor. Never copy stderr, URLs or free-form fields."""
    hour = started // 3600
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
        history = previous["hours"]
        if not isinstance(history, dict):
            history = {}
    except (OSError, ValueError, TypeError, KeyError):
        history = {}
    history = {str(h): history[str(h)] for h in range(hour - 23, hour + 1)
               if isinstance(history.get(str(h)), dict)}
    totals = history.setdefault(str(hour), {})
    latest = {"start": started}
    counts = {"started": 1}
    if finished is not None:
        latest.update(end=finished, exit=rc)
        counts = {"finished": 1, "nonzero": int(rc != 0), "missing_report": int(result is None),
                  "traffic_stopped": int(bool(result and result.get("status") == "traffic_stopped"))}
        for key in ("devices_discovered", "devices_checked", "device_fetch_errors", "spooled_specs"):
            value = (result or {}).get(key)
            if type(value) is int and value >= 0:
                counts[key] = latest[key] = value
    for key, value in counts.items():
        old = totals.get(key)
        totals[key] = (old if type(old) is int else 0) + value
    try:
        path.parent.mkdir(exist_ok=True, parents=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"latest": latest, "hours": history}), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        print(f"WARNING: cannot save collector summary: {exc}", file=sys.stderr, flush=True)


def _read_cooldown(path: Path, now: int, ceiling: int) -> tuple[int, int]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        remaining = min(ceiling, max(0, int(state["until"]) - now))
        return remaining, max(0, min(21, int(state["stalled"])))
    except (OSError, ValueError, TypeError, KeyError):
        return 0, 0


def _save_cooldown(path: Path, until: int, stalled: int) -> None:
    try:
        path.parent.mkdir(exist_ok=True, parents=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"until": until, "stalled": stalled}), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        print(f"WARNING: cannot save collector cooldown: {exc}", file=sys.stderr, flush=True)


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sync_git_checkout(runner_dir: Path) -> bool:
    """Pull origin/main non-fatally; return True if daemon/venv files changed and restart is advised."""
    if os.environ.get("FMR_TRAFFIC_PIN") or not (runner_dir / ".git").exists():
        return False

    watched = (
        runner_dir / "requirements.txt",
        runner_dir / "config" / "vendors.yaml",
        runner_dir / "ops" / "local_collect_daemon.py",
        runner_dir / "ops" / "run_local_collect.sh",
    )
    before_hashes = {p: _sha256_file(p) for p in watched}

    try:
        fetch = subprocess.run(
            ["git", "-C", str(runner_dir), "fetch", "--depth=1", "origin", "main"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if fetch.returncode != 0:
            print(
                f"WARNING: git fetch failed (rc={fetch.returncode}): {fetch.stderr.strip()}",
                file=sys.stderr,
                flush=True,
            )
            return False

        reset = subprocess.run(
            ["git", "-C", str(runner_dir), "reset", "--hard", "origin/main"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if reset.returncode != 0:
            print(
                f"WARNING: git reset failed (rc={reset.returncode}): {reset.stderr.strip()}",
                file=sys.stderr,
                flush=True,
            )
            return False
    except Exception as exc:
        print(f"WARNING: git sync error: {exc}", file=sys.stderr, flush=True)
        return False

    after_hashes = {p: _sha256_file(p) for p in watched}
    return before_hashes != after_hashes


def _parse_collect_result(raw_stdout: str) -> dict[str, Any] | None:
    stripped = raw_stdout.strip()
    if not stripped:
        return None
    try:
        data = json.loads(stripped)
        results = data.get("results") or [data]
        if results and isinstance(results[0], dict):
            return results[0]
    except Exception:
        return None
    return None


def _run_vendor_once(
    *,
    vendor: str,
    python_bin: str,
    runner_dir: Path,
    state_dir: Path,
    vendors_yaml_path: Path,
    active_procs: dict[str, subprocess.Popen[str]],
    proc_lock: threading.Lock,
    freshness_seconds: int | None = None,
) -> tuple[int, dict[str, Any] | None, float]:
    cmd = [
        python_bin,
        "-m",
        "fmr_ingest_stock.pipeline.cli",
        "--vendors-yaml",
        str(vendors_yaml_path),
        "collect",
        "--vendor",
        vendor,
        "--state-dir",
        str(state_dir),
    ]
    if freshness_seconds is not None:
        cmd.extend(["--freshness-seconds", str(freshness_seconds)])
    started = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=str(runner_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    with proc_lock:
        active_procs[vendor] = proc
    try:
        stdout_text, stderr_text = proc.communicate()
    finally:
        with proc_lock:
            active_procs.pop(vendor, None)
    elapsed = time.monotonic() - started

    if stderr_text:
        for line in stderr_text.splitlines():
            print(f"[{vendor} stderr] {line}", file=sys.stderr, flush=True)

    parsed = _parse_collect_result(stdout_text or "")
    if proc.returncode != 0:
        print(f"[{vendor}] FAILED (exit={proc.returncode})", file=sys.stderr, flush=True)
        if stdout_text and stdout_text.strip():
            print(stdout_text.strip(), file=sys.stderr, flush=True)
    elif parsed is not None:
        print(json.dumps(parsed, separators=(",", ":"), sort_keys=True), flush=True)
    elif stdout_text and stdout_text.strip():
        print(f"[{vendor}] {stdout_text.strip()}", flush=True)

    return proc.returncode, parsed, elapsed


def _acquire_daemon_lock(state_dir: Path) -> Any:
    if os.environ.get("FMR_DAEMON_LOCK_HELD") == "1":
        return None
    lock_dir = state_dir / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / "local-collect-daemon.lock"
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        print(
            json.dumps({"status": "skipped_locked", "lock_file": str(lock_path)}),
            flush=True,
        )
        raise SystemExit(0)
    return fh


def run_daemon(
    *,
    runner_dir: Path,
    state_dir: Path,
    vendors_yaml_path: Path,
    once: bool = False,
    freshness_seconds: int = DEFAULT_FRESHNESS_SECONDS,
    min_sleep_seconds: int = DEFAULT_MIN_SLEEP_SECONDS,
    max_sleep_seconds: int = DEFAULT_MAX_SLEEP_SECONDS,
    git_pull_interval_seconds: int = DEFAULT_GIT_PULL_INTERVAL_SECONDS,
    python_bin: str | None = None,
    now_fn: Callable[[], int] | None = None,
) -> int:
    lock_fh = _acquire_daemon_lock(state_dir)
    py_bin = python_bin or sys.executable
    clock = now_fn or (lambda: int(time.time()))

    try:
        enabled_vendors = load_enabled_vendors(vendors_yaml_path)
        if not enabled_vendors:
            print(f"ERROR: No enabled vendors found in {vendors_yaml_path}", file=sys.stderr)
            return 1

        stop_event = threading.Event()
        active_procs: dict[str, subprocess.Popen[str]] = {}
        proc_lock = threading.Lock()
        failures: dict[str, int] = {}
        failures_lock = threading.Lock()

        def _handle_signal(signum: int, _frame: Any) -> None:
            print(f"Received signal {signum}; shutting down collector workers cleanly...", flush=True)
            stop_event.set()
            with proc_lock:
                procs = list(active_procs.values())
            for p in procs:
                if p.poll() is None:
                    try:
                        p.terminate()
                    except OSError:
                        pass

        prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
        prev_sigint = signal.signal(signal.SIGINT, _handle_signal)

        try:
            def _worker(vendor: str) -> None:
                db_path = state_dir / "collectors" / f"{vendor}.sqlite"
                floor = max(1, min_sleep_seconds)
                ceiling = max(floor, max_sleep_seconds)
                cooldown = state_dir / "locks" / f"collect-{vendor}.cooldown.json"
                remaining, stalled = _read_cooldown(cooldown, clock(), ceiling)
                if not once and remaining and stop_event.wait(timeout=remaining):
                    return
                while not stop_event.is_set():
                    try:
                        vendor_config = load_enabled_vendors(vendors_yaml_path).get(vendor)
                        if vendor_config is None:
                            return
                        refresh = _vendor_refresh(vendor_config, freshness_seconds)
                    except (OSError, ValueError, yaml.YAMLError):
                        if once:
                            with failures_lock:
                                failures[vendor] = 1
                            return
                        stop_event.wait(timeout=ceiling)
                        continue

                    if not once:
                        # Recheck locally after a long sleep, including on service restart.
                        delay = _due_delay(db_path, clock(), refresh)
                        if delay:
                            stop_event.wait(timeout=min(delay, ceiling))
                            continue
                        _save_cooldown(cooldown, clock() + floor, stalled)

                    started_at = clock()
                    summary = state_dir / "locks" / f"collect-{vendor}.summary.json"
                    _record_pass(summary, started_at)
                    rc, parsed, _ = _run_vendor_once(
                        vendor=vendor,
                        python_bin=py_bin,
                        runner_dir=runner_dir,
                        state_dir=state_dir,
                        vendors_yaml_path=vendors_yaml_path,
                        active_procs=active_procs,
                        proc_lock=proc_lock,
                        freshness_seconds=None if once else refresh,
                    )
                    _record_pass(summary, started_at, finished=clock(), rc=rc, result=parsed)
                    if rc != 0:
                        with failures_lock:
                            failures[vendor] = rc

                    if once:
                        break

                    if rc == 0 and _made_progress(db_path, parsed, started_at):
                        stalled = 0
                    else:
                        stalled = min(stalled + 1, 21)
                    sleep_sec = compute_vendor_sleep_seconds(
                        db_path,
                        now_ts=clock(),
                        freshness_seconds=refresh,
                        min_sleep_seconds=min_sleep_seconds,
                        max_sleep_seconds=max_sleep_seconds,
                        last_rc=rc,
                        stalled_passes=stalled,
                    )
                    if rc == 3 and parsed and parsed.get("status") == "traffic_stopped":
                        # No repeated subprocess startups while the day's budget is exhausted.
                        sleep_sec = 86400 - clock() % 86400
                    _save_cooldown(cooldown, clock() + sleep_sec, stalled)
                    if not stop_event.is_set():
                        print(
                            json.dumps(
                                {
                                    "vendor": vendor,
                                    "status": "sleeping",
                                    "sleep_seconds": sleep_sec,
                                    "stalled_passes": stalled,
                                },
                                separators=(",", ":"),
                                sort_keys=True,
                            ),
                            flush=True,
                        )
                        stop_event.wait(timeout=sleep_sec)

            threads = [
                threading.Thread(
                    target=_worker,
                    args=(vid,),
                    name=f"collect-{vid}",
                    daemon=False,
                )
                for vid in enabled_vendors
            ]
            for t in threads:
                t.start()

            if once:
                for t in threads:
                    t.join()
                return 1 if failures else 0

            # An offline service still waits for shutdown; a zero interval
            # must not turn the polling loop into a tight Git retry loop.
            if git_pull_interval_seconds <= 0 or os.environ.get("FMR_TRAFFIC_PIN"):
                stop_event.wait()
            last_git_sync = time.monotonic()
            while not stop_event.is_set():
                if stop_event.wait(timeout=min(30.0, float(git_pull_interval_seconds))):
                    break
                if (time.monotonic() - last_git_sync) >= git_pull_interval_seconds:
                    last_git_sync = time.monotonic()
                    if _sync_git_checkout(runner_dir):
                        print(
                            "Detected runner/requirements update on origin/main; stopping cleanly for systemd restart.",
                            flush=True,
                        )
                        stop_event.set()
                        break

            for t in threads:
                t.join(timeout=30.0)
            return 0
        finally:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)
    finally:
        if lock_fh is not None:
            lock_fh.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-collect-daemon",
        description="Continuous 24/7 per-vendor local collector daemon",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--daemon",
        action="store_true",
        help="Run continuous 24/7 per-vendor worker loops (default).",
    )
    mode.add_argument(
        "--once",
        action="store_true",
        help="Run a single parallel pass across all enabled vendors and exit.",
    )
    parser.add_argument(
        "--runner-dir",
        default=os.environ.get("FMR_RUNNER_DIR", "/opt/findmyrom-stock-runner"),
    )
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("FMR_STAGING_V4_DIR", "/var/lib/findmyrom/staging-v4"),
    )
    parser.add_argument("--vendors-yaml", default=None)
    parser.add_argument("--freshness-seconds", type=int, default=DEFAULT_FRESHNESS_SECONDS)
    parser.add_argument("--min-sleep-seconds", type=int, default=DEFAULT_MIN_SLEEP_SECONDS)
    parser.add_argument("--max-sleep-seconds", type=int, default=DEFAULT_MAX_SLEEP_SECONDS)
    parser.add_argument(
        "--git-pull-interval-seconds",
        type=int,
        default=DEFAULT_GIT_PULL_INTERVAL_SECONDS,
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    runner_dir = Path(args.runner_dir)
    state_dir = Path(args.state_dir)
    vendors_yaml = Path(args.vendors_yaml) if args.vendors_yaml else (runner_dir / "config" / "vendors.yaml")
    return run_daemon(
        runner_dir=runner_dir,
        state_dir=state_dir,
        vendors_yaml_path=vendors_yaml,
        once=bool(args.once),
        freshness_seconds=args.freshness_seconds,
        min_sleep_seconds=args.min_sleep_seconds,
        max_sleep_seconds=args.max_sleep_seconds,
        git_pull_interval_seconds=args.git_pull_interval_seconds,
    )


if __name__ == "__main__":
    raise SystemExit(main())
