from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx

from fmr_core.d1_client import D1Client
from fmr_core import download_health_schema, firmware_metadata_schema
from fmr_ingest_stock.health_review import format_digest_html, run_health_review


def _seed_db(tmp_path: Path) -> D1Client:
    db_path = tmp_path / "test_health.sqlite"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE brands (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            bl_unlock_status TEXT NOT NULL
        );
        CREATE TABLE devices (
            codename TEXT PRIMARY KEY,
            brand_id TEXT NOT NULL,
            marketing_name TEXT NOT NULL
        );
        CREATE TABLE stock_firmwares (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            public_token TEXT UNIQUE NOT NULL,
            device_codename TEXT NOT NULL,
            model_code TEXT,
            region_code TEXT NOT NULL,
            version_str TEXT NOT NULL,
            android_version TEXT NOT NULL,
            package_type TEXT NOT NULL,
            original_official_url TEXT NOT NULL,
            fast_cdn_url TEXT NOT NULL,
            ed25519_signature TEXT NOT NULL
        );
        CREATE TABLE brand_universal_tools (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            public_token TEXT UNIQUE NOT NULL,
            brand_id TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            target_redirect_url TEXT NOT NULL
        );
        INSERT INTO brands VALUES ('xiaomi', 'Xiaomi', 'code_required'), ('vivo', 'vivo', 'impossible');
        INSERT INTO devices VALUES ('marble', 'xiaomi', 'Redmi Note 12 Turbo'), ('pd2324', 'vivo', 'vivo X100 Pro');
        INSERT INTO stock_firmwares(public_token, device_codename, region_code, version_str, android_version, package_type, original_official_url, fast_cdn_url, ed25519_signature)
        VALUES
          ('fw_dead0000001', 'marble', 'CN', 'OS1.0.1', '14', 'recovery_zip', 'https://bigota.d.miui.com/v1/dead.zip', 'https://bigota.d.miui.com/v1/dead.zip', 'sig'),
          ('fw_cf403000002', 'pd2324', 'CN', 'PD2324_A_14', '14', 'recovery_zip', 'https://sysupgrade.vivo.com/rom/vivo.zip', 'https://sysupgrade.vivo.com/rom/vivo.zip', 'sig'),
          ('fw_cftimeout04', 'pd2324', 'CN', 'PD2324_A_15', '15', 'recovery_zip', 'https://gauss-compota-c-cn.allawnfs.com/rom/oplus.zip', 'https://gauss-compota-c-cn.allawnfs.com/rom/oplus.zip', 'sig'),
          ('fw_slow0000003', 'marble', 'Global', 'OS1.0.2', '14', 'recovery_zip', 'https://bigota.d.miui.com/v2/ok.zip', 'https://bigota.d.miui.com/v2/ok.zip', 'sig');
        """
    )
    conn.commit()
    conn.close()

    db = D1Client(local_sqlite_path=str(db_path))
    download_health_schema.ensure(db, apply=True)
    firmware_metadata_schema.ensure(db, apply=True)
    db.execute_script(
        """
        INSERT INTO download_health (public_token, line, brand_id, target_host, last_probe_outcome, consecutive_failures, recent_reports, needs_review, review_reason)
        VALUES
          ('fw_dead0000001', '1', 'xiaomi', 'bigota.d.miui.com', 'http_404', 2, 2, 1, 'probe_fail'),
          ('fw_cf403000002', '1', 'vivo', 'sysupgrade.vivo.com', 'http_403', 5, 0, 1, 'cf_403_suspect'),
          ('fw_cftimeout04', '1', 'oneplus', 'gauss-compota-c-cn.allawnfs.com', 'timeout', 2, 0, 1, 'probe_fail'),
          ('fw_slow0000003', '1', 'xiaomi', 'bigota.d.miui.com', 'ok', 0, 3, 1, 'frustration_spike');
        """
    )
    return db


def test_runner_health_review_3way_self_healing(tmp_path: Path) -> None:
    db = _seed_db(tmp_path)
    zip_head = b"PK\x03\x04" + b"\x00" * 128

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "dead.zip" in url:
            return httpx.Response(404, text="Not Found")
        if "vivo.zip" in url or "ok.zip" in url or "oplus.zip" in url:
            return httpx.Response(
                206,
                content=zip_head,
                headers={
                    "Content-Type": "application/zip",
                    "Content-Range": "bytes 0-65535/4294967296",
                },
            )
        return httpx.Response(404)

    try:
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            summary = run_health_review(db, limit=20, resolve_dns=False, client=client)

        assert summary["reviewed"] == 4
        assert len(summary["marked_unavailable"]) == 1
        assert summary["marked_unavailable"][0]["token"] == "fw_dead0000001"
        assert len(summary["cf_waf_exempted"]) == 2
        assert {x["host"] for x in summary["cf_waf_exempted"]} == {
            "sysupgrade.vivo.com",
            "gauss-compota-c-cn.allawnfs.com",
        }
        assert len(summary["verified_ok"]) == 1
        assert summary["verified_ok"][0]["token"] == "fw_slow0000003"

        # Dead firmware must carry valid schema: 1 metadata with availability = unavailable
        meta_rows = db.query("SELECT metadata_json FROM firmware_metadata WHERE public_token = 'fw_dead0000001'")
        assert len(meta_rows) == 1
        meta = json.loads(meta_rows[0]["metadata_json"])
        assert meta["schema"] == 1
        assert meta["display_version"] == "OS1.0.1"
        assert meta["raw_version"] == "OS1.0.1"
        assert meta["availability"] == "unavailable"

        # CF-blocked host must be recorded in probe_host_policies
        policies = db.query("SELECT cf_blocked FROM probe_host_policies WHERE host = 'sysupgrade.vivo.com'")
        assert policies == [{"cf_blocked": 1}]

        # All 3 rows cleared needs_review
        pending = db.query("SELECT public_token FROM download_health WHERE needs_review = 1")
        assert pending == []

        digest = format_digest_html(summary)
        assert "fw_dead0000001" in digest
        assert "sysupgrade.vivo.com" in digest
        assert "fw_slow0000003" in digest
    finally:
        db.close()
