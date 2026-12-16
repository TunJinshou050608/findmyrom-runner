"""Read-only UTC body-traffic report and conservative Runner restart preflight."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3

from fmr_core.traffic import BUDGETS, _limit, ledger_pin, interface_usage, ledger_turn

EPOCH = date(1970, 1, 1)
FIELDS = ("requests", "upload_bytes", "download_bytes", "not_modified")
LEDGER = "stock_traffic.sqlite"
BOUNDARIES = [
    "HTTPX body bytes for stock collect, managed health probes and TG local_runtime fetch/clean only.",
    "Declared upload length, received raw body chunks including in-flight overruns.",
    "Excludes network overhead, proxy billing multipliers, Git, pip, D1, other jobs and clients.",
    "Current process settings only. Compare fingerprints across service and Actions contexts.",
]


def _read(path: Path, day: int, today: int):
    # A readonly SQLite connection can still create WAL sidecars. The metering
    # database uses rollback journals. Refuse WAL ledgers rather than ignore frames.
    if any(Path(str(path) + ext).exists() for ext in ("-wal", "-shm")):
        raise ValueError("wal_not_supported")
    with path.open("rb") as fh:
        header = fh.read(20)
        if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
            raise ValueError("invalid_or_wal_ledger")
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=30)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN")
        schema = db.execute("PRAGMA table_info(traffic)").fetchall()
        if (tuple(c[1] for c in schema) != ("day", "vendor", "task", *FIELDS)
                or tuple(c[5] for c in schema) != (1,2,3,0,0,0,0)):
            raise ValueError("invalid_schema")
        if db.execute("SELECT 1 FROM traffic WHERE day>? OR typeof(day)!='integer' OR day<0 LIMIT 1",
                      (today,)).fetchone():
            raise ValueError("unexpected_ledger_day")
        rows = db.execute("""SELECT vendor,task,requests,upload_bytes,download_bytes,not_modified
                             FROM traffic WHERE day=? ORDER BY vendor,task""", (day,)).fetchall()
    for name, task, *values in rows:
        if (not isinstance(name,str) or not re.fullmatch(r"@tg:(?:fetch-[0-3]|clean)|[a-z0-9_-]{1,32}", name)
                or task not in {"metadata","range","combined","search","directory","fetch_llm","clean_llm","dispatch"}
                or not all(type(n) is int and n >= 0 for n in values)):
            raise ValueError("invalid_traffic_row")
    return rows


def _usage(counter, limit):
    total = counter["upload_bytes"] + counter["download_bytes"]
    return {**{key: counter[key] for key in FIELDS}, "used_bytes": total, "limit_bytes": limit,
            "remaining_bytes": max(0,limit-total) if limit is not None else None,
            "overrun_bytes": max(0,total-limit) if limit is not None else None}


def inspect(mode: str, directory: Path | None = None, day: date | None = None):
    today = datetime.now(timezone.utc).date()
    day = day or today
    checks = mode == "preflight"
    errors, warnings = [], []
    report = dict(mode=mode, date_utc=str(day),
                  boundaries=BOUNDARIES, errors=errors, warnings=warnings)
    if day > today or (checks and day != today):
        errors.append("invalid_day")
        return report
    report["next_reset_utc"] = str(day + timedelta(days=1)) + "T00:00:00Z"
    budgets = {}
    for scope,key in BUDGETS.items():
        try:
            budgets[scope] = _limit(key)
        except ValueError:
            errors.append("invalid:"+key)
            budgets[scope] = None
            continue
        if budgets[scope] is None:
            (errors if checks else warnings).append("unset:"+key)
        elif budgets[scope] == 0 and checks:
            errors.append("zero_budget:"+key)
    report["configured_bytes"] = budgets
    try:
        window = interface_usage()
        if window is not None:
            report["container_eth0"] = window
            if checks and not window["remaining_bytes"]:
                errors.append("container_window_exhausted")
    except (OSError, ValueError):
        errors.append("invalid_container_window")
    configured = os.environ.get("FMR_TRAFFIC_DIR")
    if not configured and (checks or directory is None):
        errors.append("missing_shared_directory")
    root = directory or (Path(configured) if configured else None)
    if root is None:
        return report
    if not root.is_absolute() or (configured and not Path(configured).is_absolute()):
        errors.append("absolute_directory_required")
        return report
    try:
        if configured and root.resolve() != Path(configured).resolve():
            (errors if checks else warnings).append("shared_directory_mismatch")
        if not root.is_dir():
            errors.append("directory_unavailable")
            return report
        if not os.access(root, os.R_OK | os.X_OK):
            errors.append("directory_not_accessible")
            return report
        path = root / LEDGER
        if path.is_symlink() or not path.is_file():
            errors.append("ledger_missing_or_symlink")
            return report
        if not os.access(path, os.R_OK):
            errors.append("ledger_not_readable")
            return report
        if not os.access(root, os.W_OK) or not os.access(path, os.W_OK):
            (errors if checks else warnings).append("runtime_write_permission_missing")
        if checks:
            for var in ("FMR_STAGING_V4_DIR","FMR_PIPELINE_STATE_DIR","FMR_TG_STATE_DIR"):
                if os.getenv(var):
                    alternate = Path(os.environ[var]) / LEDGER
                    if alternate.is_file() and not alternate.samefile(path):
                        errors.append("separate_ledger:"+var)
        report["configuration_fingerprint"] = ledger_pin(path,budgets)
        with ledger_turn(root, read_only=True):
            rows = _read(path,(day-EPOCH).days,(today-EPOCH).days)
    except ValueError as exc:
        errors.append(str(exc) if str(exc) in {"wal_not_supported","invalid_or_wal_ledger",
                      "invalid_schema","unexpected_ledger_day","invalid_traffic_row"} else "invalid_config")
        return report
    except (sqlite3.Error, OSError, RuntimeError):
        errors.append("ledger_inaccessible_or_locked")
        return report

    totals = {name:Counter() for name in ("global","stock","tg")}
    owners, tasks = defaultdict(Counter), []
    for name, task, *values in rows:
        counts = Counter(dict(zip(FIELDS,values)))
        family = "tg" if name.startswith("@tg:") else "stock"
        tasks.append(dict(owner=name, task=task, **counts))
        for counter in (totals["global"],totals[family],owners[name]):
            counter.update(counts)
    report["tasks"] = tasks
    if not rows:
        warnings.append("no_traffic_recorded")
    report["totals"] = {k:_usage(v,budgets[k]) for k,v in totals.items()}
    report["owners"] = {}
    for name,counts in owners.items():
        is_tg = name.startswith("@tg:")
        data = _usage(counts,budgets["worker" if is_tg else "vendor"])
        applicable = [data["remaining_bytes"],report["totals"]["global"]["remaining_bytes"],
                      report["totals"]["tg" if is_tg else "stock"]["remaining_bytes"]]
        data["effective_remaining_bytes"] = min((v for v in applicable if v is not None),default=None)
        report["owners"][name] = data
    for section in ("totals","owners"):
        for key, data in report[section].items():
            limit = data["limit_bytes"]
            if limit is not None and data["used_bytes"] >= limit:
                (errors if checks else warnings).append("exhausted:"+key)
            elif limit is not None and data["used_bytes"] * 5 >= limit * 4:
                warnings.append("at_least_80_percent:"+key)
    if checks and datetime.now(timezone.utc).date() != today:
        errors.append("day_rolled_during_check")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["report","preflight"])
    parser.add_argument("--ledger-dir", type=Path, help="Absolute ledger directory, expected path for preflight")
    parser.add_argument("--day",type=date.fromisoformat,help="UTC date YYYY-MM-DD, report only")
    parser.add_argument("--print-pin", action="store_true", help="Only print a successful preflight fingerprint")
    parser.add_argument("--scope", choices=["stock","initialize","clean",*(f"fetch-{i}" for i in range(4))],
                        help="Only enforce applicable exhaustion checks for this runtime")
    args = parser.parse_args(argv)
    if args.scope and not args.print_pin:
        parser.error("--scope requires --print-pin")
    if args.print_pin and args.mode != "preflight":
        parser.error("--print-pin requires preflight")
    if args.mode == "preflight" and args.day is not None:
        parser.error("--day is only supported for report")
    report = inspect(args.mode,args.ledger_dir,args.day)
    if args.scope:
        # All limits and ledger integrity are mandatory. A different vendor or
        # shard exhausting its personal cap must not starve other workers.
        family = "stock" if args.scope == "stock" else "tg"
        applicable = {"global",family}
        if args.scope not in ("stock","initialize"):
            applicable.add("@tg:" + args.scope)
        report["errors"] = [e for e in report["errors"]
                            if not e.startswith("exhausted:") or e.removeprefix("exhausted:") in applicable]
    if args.print_pin and "FMR_TRAFFIC_EXPECTED_PIN" in os.environ:
        if os.environ["FMR_TRAFFIC_EXPECTED_PIN"] != report.get("configuration_fingerprint"):
            report["errors"].append("deployment_fingerprint_mismatch")
    report["ok"] = not report["errors"]
    if args.print_pin:
        if not report["ok"]:
            import sys
            print(json.dumps({"traffic_preflight_errors": report["errors"]}),file=sys.stderr)
            return 2
        print(report["configuration_fingerprint"])
        return 0
    print(json.dumps(report,indent=2,sort_keys=True))
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
