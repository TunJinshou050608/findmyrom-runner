"""Additive download health & probe host policy schema for FindMyROM."""

from __future__ import annotations

import argparse

DDL = """CREATE TABLE IF NOT EXISTS download_health (
  public_token TEXT NOT NULL,
  line TEXT NOT NULL DEFAULT '1',
  brand_id TEXT NOT NULL,
  target_host TEXT,
  last_probe_at INTEGER NOT NULL DEFAULT 0,
  last_probe_status INTEGER,
  last_probe_outcome TEXT,
  last_ttfb_ms INTEGER,
  last_probe_kbps INTEGER,
  last_content_length INTEGER,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  recent_reports INTEGER NOT NULL DEFAULT 0,
  recent_bounces INTEGER NOT NULL DEFAULT 0,
  needs_review INTEGER NOT NULL DEFAULT 0 CHECK (needs_review IN (0, 1)),
  review_reason TEXT,
  last_reviewed_at INTEGER,
  last_runner_outcome TEXT,
  updated_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
  PRIMARY KEY (public_token, line)
);
CREATE INDEX IF NOT EXISTS idx_download_health_review
  ON download_health(needs_review, consecutive_failures DESC, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_download_health_brand
  ON download_health(brand_id, updated_at DESC);
CREATE TABLE IF NOT EXISTS probe_host_policies (
  host TEXT PRIMARY KEY,
  brand_id TEXT NOT NULL,
  cf_blocked INTEGER NOT NULL DEFAULT 0 CHECK (cf_blocked IN (0, 1)),
  probe_interval_sec INTEGER NOT NULL DEFAULT 86400,
  consecutive_cf_403 INTEGER NOT NULL DEFAULT 0,
  note TEXT,
  updated_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER))
);"""

_EXPECTED_HEALTH_COLS = {
    "public_token",
    "line",
    "brand_id",
    "target_host",
    "last_probe_at",
    "last_probe_status",
    "last_probe_outcome",
    "last_ttfb_ms",
    "last_probe_kbps",
    "last_content_length",
    "consecutive_failures",
    "recent_reports",
    "recent_bounces",
    "needs_review",
    "review_reason",
    "last_reviewed_at",
    "last_runner_outcome",
    "updated_at",
}

_EXPECTED_POLICY_COLS = {
    "host",
    "brand_id",
    "cf_blocked",
    "probe_interval_sec",
    "consecutive_cf_403",
    "note",
    "updated_at",
}


def ensure(db, apply: bool = False) -> None:
    if getattr(db, "_download_health_ready", False):
        return
    if apply:
        db.execute_script(DDL)
    health_cols = {c["name"] for c in db.query("PRAGMA table_info(download_health)")}
    if not _EXPECTED_HEALTH_COLS.issubset(health_cols):
        raise RuntimeError("download_health schema not ready")
    policy_cols = {c["name"] for c in db.query("PRAGMA table_info(probe_host_policies)")}
    if not _EXPECTED_POLICY_COLS.issubset(policy_cols):
        raise RuntimeError("probe_host_policies schema not ready")
    if db.query("PRAGMA foreign_key_list(download_health)") or db.query(
        "PRAGMA foreign_key_list(probe_host_policies)"
    ):
        raise RuntimeError("Unexpected foreign key on download_health tables")
    db._download_health_ready = True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--sqlite-path", default=None)
    args = parser.parse_args()
    from .d1_client import D1Client

    db = D1Client(local_sqlite_path=args.sqlite_path, timeout=180.0)
    try:
        ensure(db, apply=args.apply)
    finally:
        db.close()


if __name__ == "__main__":
    main()
