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
    zip_head = b"PK\x03\x04" + b"\x00" * 60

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
                    "Content-Range": "bytes 0-63/4294967296",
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


def test_runner_auto_heals_in_place_and_bridges_superseded_samsung(tmp_path: Path, monkeypatch) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from fmr_core.crypto import build_firmware_payload, verify_signature
    from fmr_ingest_stock import download_refresh, health_review
    from fmr_ingest_stock.adapters.base import AdapterRelease

    priv = Ed25519PrivateKey.generate()
    priv_hex = priv.private_bytes_raw().hex()
    pub_hex = priv.public_key().public_bytes_raw().hex()

    db_path = tmp_path / "test_auto_heal.sqlite"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE brands (id TEXT PRIMARY KEY, name TEXT NOT NULL, bl_unlock_status TEXT NOT NULL);
        CREATE TABLE devices (
            codename TEXT PRIMARY KEY,
            brand_id TEXT NOT NULL,
            marketing_name TEXT NOT NULL,
            model_numbers_json TEXT NOT NULL DEFAULT '[]',
            boot_partition_type TEXT NOT NULL DEFAULT 'init_boot',
            has_vbmeta INTEGER DEFAULT 1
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
            file_size_str TEXT,
            md5_or_sha256 TEXT,
            original_official_url TEXT NOT NULL,
            fast_cdn_url TEXT NOT NULL,
            published_date TEXT,
            ed25519_signature TEXT NOT NULL,
            extract_status TEXT DEFAULT 'pending',
            updated_at INTEGER DEFAULT 0
        );
        CREATE TABLE brand_universal_tools (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            public_token TEXT UNIQUE NOT NULL,
            brand_id TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            target_redirect_url TEXT NOT NULL
        );
        CREATE TABLE firmware_delivery_specs (
            public_token TEXT PRIMARY KEY,
            delivery_mode TEXT NOT NULL,
            resolver_json TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        );
        INSERT INTO brands VALUES ('oneplus', 'OnePlus', 'supported'), ('samsung', 'Samsung', 'supported');
        INSERT INTO devices(codename, brand_id, marketing_name, model_numbers_json)
        VALUES ('oneplus-pjz110', 'oneplus', 'OnePlus 13', '["PJZ110"]'),
               ('samsung-sm-s936b', 'samsung', 'Galaxy S25+', '["SM-S936B"]');
        """
    )

    old_sam_src = {
        "schema": 1,
        "vendor": "samsung",
        "model": "SM-S936B",
        "region": "EUX",
        "version": "S936BXXS1OLD/S936BOXM1OLD/S936BXXS1OLD/S936BXXS1OLD",
        "filename": "SM-S936B_1_old.zip.enc4",
        "path": "/SM-S936B/EUX/",
        "size": 5000000000,
    }
    old_sam_hash = download_refresh.fingerprint(old_sam_src)
    old_sam_url = f"https://findmyrom.com/stock/refresh/{old_sam_hash}"

    conn.execute(
        "INSERT INTO stock_firmwares(public_token, device_codename, model_code, region_code, version_str, android_version, package_type, original_official_url, fast_cdn_url, ed25519_signature) VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("fw_oplus0000001", "oneplus-pjz110", "PJZ110", "CN", "PJZ110_15.0.0.205", "15", "recovery_zip", "https://gauss-opexcostmanual-cn.allawnfs.com/expired.zip", "https://gauss-opexcostmanual-cn.allawnfs.com/expired.zip", "old_sig"),
    )
    conn.execute(
        "INSERT INTO stock_firmwares(public_token, device_codename, model_code, region_code, version_str, android_version, package_type, original_official_url, fast_cdn_url, ed25519_signature) VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("fw_samold000001", "samsung-sm-s936b", "SM-S936B", "EUX", old_sam_src["version"], "15", "samsung_encrypted", old_sam_url, old_sam_url, "old_sam_sig"),
    )
    conn.execute(
        "INSERT INTO firmware_delivery_specs VALUES (?,?,?,?,1)",
        ("fw_samold000001", "resolver_fus", json.dumps({"source": old_sam_src}), old_sam_hash),
    )
    conn.commit()
    conn.close()

    db = D1Client(local_sqlite_path=str(db_path))
    download_health_schema.ensure(db, apply=True)
    firmware_metadata_schema.ensure(db, apply=True)
    db.execute_script(
        """
        INSERT INTO download_health (public_token, line, brand_id, target_host, last_probe_outcome, consecutive_failures, needs_review, review_reason)
        VALUES
          ('fw_oplus0000001', '1', 'oneplus', 'gauss-opexcostmanual-cn.allawnfs.com', 'http_404', 2, 1, 'probe_fail'),
          ('fw_samold000001', '1', 'samsung', 'neofussvr.sslcs.cdngc.net', 'http_404', 2, 1, 'probe_fail');
        """
    )

    class FakeSmartFUS:
        def __init__(self, _client):
            pass
        def binary_info(self, model, region, version):
            raise health_review.FirmwareUnavailable("superseded")

    oplus_ref_src = {
        "schema": 1,
        "vendor": "oneplus",
        "version": "PJZ110_15.0.0.205",
        "gate_url": "https://component-ota-cn.allawntech.com/downloadCheck?token=fresh",
        "filename": "PJZ110.zip",
    }
    oplus_ref_url = f"https://findmyrom.com/stock/refresh/{download_refresh.fingerprint(oplus_ref_src)}"

    new_sam_src = {
        "schema": 1,
        "vendor": "samsung",
        "model": "SM-S936B",
        "region": "EUX",
        "version": "S936BXXS2NEW/S936BOXM2NEW/S936BXXS2NEW/S936BXXS2NEW",
        "filename": "SM-S936B_2_new.zip.enc4",
        "path": "/SM-S936B/EUX/",
        "size": 5200000000,
    }
    new_sam_url = f"https://findmyrom.com/stock/refresh/{download_refresh.fingerprint(new_sam_src)}"

    class FakeAdapter:
        def __init__(self, kind):
            self.kind = kind
        def fetch_releases(self, device, http):
            if self.kind == "oneplus":
                return [
                    AdapterRelease(
                        device_codename=device.codename,
                        model_code="PJZ110",
                        region_code="CN",
                        version_str="PJZ110_15.0.0.205",
                        android_version="15",
                        package_type="recovery_zip",
                        original_official_url=oplus_ref_url,
                        fast_cdn_url=oplus_ref_url,
                        delivery_mode="resolver_oplus",
                        resolver_meta={"source": oplus_ref_src},
                    )
                ]
            return [
                AdapterRelease(
                    device_codename=device.codename,
                    model_code="SM-S936B",
                    region_code="EUX",
                    version_str=new_sam_src["version"],
                    android_version="15",
                    package_type="samsung_encrypted",
                    original_official_url=new_sam_url,
                    fast_cdn_url=new_sam_url,
                    delivery_mode="resolver_fus",
                    resolver_meta={"source": new_sam_src},
                )
            ]

    monkeypatch.setattr(health_review, "SmartFUS", FakeSmartFUS)
    monkeypatch.setattr(health_review, "get_adapter", lambda brand, **_kw: FakeAdapter(brand))

    def handler(request: httpx.Request) -> httpx.Response:
        if "expired.zip" in str(request.url):
            return httpx.Response(404)
        return httpx.Response(404)

    try:
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            summary = run_health_review(
                db,
                limit=20,
                resolve_dns=False,
                client=client,
                private_key_hex=priv_hex,
            )

        assert summary["reviewed"] == 2
        assert len(summary["healed_in_place"]) == 1
        assert summary["healed_in_place"][0]["token"] == "fw_oplus0000001"
        assert len(summary["superseded_healed"]) == 1
        assert summary["superseded_healed"][0]["token"] == "fw_samold000001"
        rep_token = summary["superseded_healed"][0]["replacement_token"]

        # Verify in-place healed OPlus row has new refresh URL + valid Ed25519 signature
        opl = db.query("SELECT fast_cdn_url, ed25519_signature FROM stock_firmwares WHERE public_token = 'fw_oplus0000001'")[0]
        assert opl["fast_cdn_url"] == oplus_ref_url
        assert verify_signature(build_firmware_payload("fw_oplus0000001", oplus_ref_url), opl["ed25519_signature"], pub_hex)

        # Verify new Samsung row exists with valid Ed25519 signature and old row bridges to it
        sam_new = db.query("SELECT fast_cdn_url, ed25519_signature FROM stock_firmwares WHERE public_token = ?", (rep_token,))[0]
        assert sam_new["fast_cdn_url"] == new_sam_url
        assert verify_signature(build_firmware_payload(rep_token, new_sam_url), sam_new["ed25519_signature"], pub_hex)

        old_meta = json.loads(db.query("SELECT metadata_json FROM firmware_metadata WHERE public_token = 'fw_samold000001'")[0]["metadata_json"])
        assert old_meta["availability"] == "unavailable"
        assert old_meta["superseded_by_token"] == rep_token
        assert old_meta["superseded_by_version"] == new_sam_src["version"]

        digest = format_digest_html(summary)
        assert "fw_oplus0000001" in digest
        assert rep_token in digest
    finally:
        db.close()


def test_health_budget_does_not_change_download_state(tmp_path, monkeypatch):
    import pytest
    from fmr_core.traffic import TrafficLimit

    db = _seed_db(tmp_path)
    monkeypatch.setenv("FMR_TRAFFIC_DIR", str(tmp_path))
    monkeypatch.setenv("FMR_STOCK_DAILY_BYTES", "4")
    calls = []
    def handler(req):
        calls.append(req.url.host)
        return httpx.Response(404, content=b"not found")
    try:
        before = db.query("SELECT * FROM download_health ORDER BY public_token")
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            for _ in range(2):
                with pytest.raises(TrafficLimit):
                    run_health_review(db, client=client, resolve_dns=False)
                assert not client.event_hooks["request"] and not client.event_hooks["response"]
        assert len(calls) == 1
        assert db.query("SELECT * FROM download_health ORDER BY public_token") == before
        with sqlite3.connect(tmp_path / "stock_traffic.sqlite") as ledger:
            assert ledger.execute("SELECT vendor,requests,download_bytes FROM traffic").fetchall() == [("health",1,9)]
    finally:
        db.close()


def test_health_probe_stops_after_prefix_and_checks_redirects():
    from fmr_ingest_stock.health_review import probe_url_off_cf
    class Prefix(httpx.SyncByteStream):
        closed = False
        def __iter__(self):
            yield b"PK"
            yield b"\x03\x04"+b"x"*12
            raise AssertionError("probe read beyond required prefix")
        def close(self):
            self.closed = True
    for status in (200,206):
        seen=[]
        body=Prefix()
        def handle(req):
            seen.append(req.headers['range'])
            assert req.headers['accept-encoding']=='identity'
            if len(seen)==1:
                return httpx.Response(302, headers={"location":"/firmware.zip"})
            headers=({"Content-Range":"bytes 0-63/2000000","Content-Length":"64"}
                     if status==206 else {"Content-Length":"2000000"})
            return httpx.Response(status,headers=headers,stream=body)
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            res=probe_url_off_cf(client,url="https://bigota.d.miui.com/start.zip",
                brand="xiaomi",token="fw_probe",package_type="recovery_zip",resolve_dns=False)
        assert res.outcome=="ok" and body.closed
        assert seen==["bytes=0-63"]*2


def test_uncertain_prefix_neither_approves_nor_retires_downloads(tmp_path):
    db=_seed_db(tmp_path)
    def handle(req):
        name=req.url.path.split("/")[-1]
        cr={"dead.zip":"bytes 1024-1087/2000000","vivo.zip":"bytes 0-63/2000000",
            "oplus.zip":"bytes 0-63/32","ok.zip":"invalid"}[name]
        body=b"P" if name=="vivo.zip" else b"PK\x03\x04"+bytes(60)
        return httpx.Response(206,headers={"Content-Range":cr},content=body)
    try:
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            report=run_health_review(db,limit=20,resolve_dns=False,client=client)
        assert len(report["skipped"])==4
        assert not any(report[k] for k in ("verified_ok","marked_unavailable","cf_waf_exempted"))
        rows=db.query("SELECT needs_review,last_runner_outcome FROM download_health")
        assert len(rows)==4 and all(r["needs_review"]==1 and r["last_runner_outcome"]=="deferred:http_error" for r in rows)
    finally:
        db.close()
