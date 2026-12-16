"""Tests for v2 unified atomic device snapshot and runtime targets resolution."""
import json
import sqlite3
import time

import pytest

from fmr_tg_scanner.device_snapshot import (
    SNAPSHOT_FILENAME,
    SNAPSHOT_SCHEMA_VERSION,
    build_snapshot_from_staging,
    refresh_or_load_snapshot,
)
from fmr_tg_scanner.targets import read_catalogue


def _seed_collector_db(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute(
            """
            CREATE TABLE collector_devices (
                codename TEXT PRIMARY KEY,
                brand_id TEXT NOT NULL,
                marketing_name TEXT NOT NULL,
                model_numbers_json TEXT NOT NULL,
                boot_partition_type TEXT NOT NULL,
                device_sha256 TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                last_checked_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        for code, brand, name, models, updated in rows:
            db.execute(
                "INSERT INTO collector_devices VALUES (?, ?, ?, ?, 'boot', 'sha', ?, 0)",
                (code, brand, name, json.dumps(models), updated),
            )


def _seed_ledger_db(path, brands, devices):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE ledger_brands(brand_id TEXT PRIMARY KEY, brand_name TEXT NOT NULL, updated_at INTEGER NOT NULL)")
        db.execute("CREATE TABLE ledger_devices(codename TEXT PRIMARY KEY, device_sha256 TEXT NOT NULL, updated_at INTEGER NOT NULL)")
        for bid, bname in brands:
            db.execute("INSERT INTO ledger_brands VALUES (?, ?, 1)", (bid, bname))
        for code in devices:
            db.execute("INSERT INTO ledger_devices VALUES (?, 'sha', 1)", (code,))


def test_build_snapshot_from_staging_interleaves_brands_and_extracts_aliases(tmp_path):
    staging = tmp_path / "staging-v4"
    _seed_collector_db(
        staging / "collectors" / "xiaomi.sqlite",
        [
            ("alioth", "xiaomi", "POCO F3 / Redmi K40", ["M2012K11AC"], 100),
            ("marble", "xiaomi", "POCO F5", ["23049PCD8G"], 90),
            ("__global__", "xiaomi", "Global Anchor", [], 10),
        ],
    )
    _seed_collector_db(
        staging / "collectors" / "google.sqlite",
        [
            ("panther", "google", "Pixel 7", ["GVU6C"], 80),
            ("asus-cb", "asus", "ASUS Chromebook", [], 70),
        ],
    )
    _seed_ledger_db(staging / "publisher_ledger.sqlite", [("xiaomi", "Xiaomi"), ("google", "Google")], ["alioth", "marble", "panther"])

    snap = build_snapshot_from_staging(staging, representative_codenames=("alioth", "marble"), now=1000.0)
    assert snap["schema_version"] == SNAPSHOT_SCHEMA_VERSION
    assert set(snap["devices"]) == {"alioth", "marble", "panther"}
    assert "POCO F3" in snap["devices"]["alioth"]["aliases"]
    assert "Redmi K40" in snap["devices"]["alioth"]["aliases"]
    assert "M2012K11AC" in snap["devices"]["alioth"]["aliases"]
    # Brand interleaving: xiaomi has lower sort order than google
    assert snap["ordered_devices"][0] == "alioth"
    assert snap["ordered_devices"][1] == "panther"


def test_refresh_or_load_snapshot_falls_back_to_previous_valid_snapshot_on_failure(tmp_path):
    staging = tmp_path / "staging-v4"
    _seed_collector_db(
        staging / "collectors" / "xiaomi.sqlite",
        [("alioth", "xiaomi", "POCO F3", ["M2012K11AC"], 100), ("marble", "xiaomi", "POCO F5", [], 90)],
    )
    snap1, meta1 = refresh_or_load_snapshot(staging, max_age_seconds=100, now=1000.0)
    assert meta1["refreshed"] is True and meta1["fallback_used"] is False
    assert (staging / SNAPSHOT_FILENAME).is_file()

    # Corrupt/delete collectors to simulate upstream failure after expiry
    (staging / "collectors" / "xiaomi.sqlite").unlink()
    snap2, meta2 = refresh_or_load_snapshot(staging, max_age_seconds=100, now=1500.0)
    assert meta2["fallback_used"] is True
    assert meta2["snapshot_age_seconds"] == 500.0
    assert "RuntimeError" in meta2["refresh_error"]
    assert set(snap2["devices"]) == {"alioth", "marble"}


def test_read_catalogue_auto_resolves_v4_staging_when_catalogue_v3_has_no_sqlite(tmp_path, monkeypatch):
    cat_v3 = tmp_path / "catalogue-v3"
    cat_v3.mkdir()
    staging = tmp_path / "staging-v4"
    _seed_collector_db(
        staging / "collectors" / "xiaomi.sqlite",
        [("alioth", "xiaomi", "POCO F3", ["M2012K11AC"], 100), ("marble", "xiaomi", "POCO F5", [], 90)],
    )
    monkeypatch.setenv("FMR_CATALOGUE_STATE_DIR", str(cat_v3))
    monkeypatch.setenv("FMR_STAGING_V4_DIR", str(staging))

    names, sources = read_catalogue()
    assert set(names) == {"alioth", "marble"}
    assert sources and "snapshot_age_seconds" in sources[0]


def test_build_snapshot_rejects_missing_representative_device(tmp_path):
    staging = tmp_path / "staging-v4"
    _seed_collector_db(staging / "collectors" / "xiaomi.sqlite", [("alioth", "xiaomi", "POCO F3", [], 100)])
    with pytest.raises(RuntimeError, match="missing representative"):
        build_snapshot_from_staging(staging, representative_codenames=("alioth", "marble"))


@pytest.mark.parametrize('published,expected',[
    (['google-panther'],'google-panther'),
    (['panther','google-panther'],'panther'),
    (['google-other'],'panther'),
])
def test_cleaner_uses_confirmed_public_codes_without_changing_fetch_checkpoints(tmp_path,published,expected):
    from fmr_tg_scanner.attributed_extractor import DeviceLookupIndex, resolve_target_devices
    staging=tmp_path/'staging-v4'
    _seed_collector_db(staging/'collectors/google.sqlite',[('panther','google','Pixel 7',['GVU6C'],80)])
    _seed_ledger_db(staging/'publisher_ledger.sqlite',[('google','Google')],published)
    original,_=read_catalogue(staging)
    assert set(original)=={'panther'}
    names,_=read_catalogue(staging,for_publication=True)
    assert set(names)=={expected}
    lookup=DeviceLookupIndex(names)
    assert lookup.resolve_codename('panther')==expected
    assert lookup.resolve_marketing('Pixel 7')==expected
    assert not resolve_target_devices(['panther'],[],[expected],[],lookup)['resolved_codenames']
    assert read_catalogue(staging)[0]==original


def test_cleaner_keeps_brand_collisions_and_underscores_distinct(tmp_path):
    staging=tmp_path/'staging-v4'
    _seed_collector_db(staging/'collectors/google.sqlite',[
        ('flounder_lte','google','Nexus 9 LTE',[],80),('google-lynx','google','Pixel 7a',[],80)])
    _seed_collector_db(staging/'collectors/xiaomi.sqlite',[('marble','xiaomi','POCO F5',[],90)])
    _seed_ledger_db(staging/'publisher_ledger.sqlite',[('google','Google')],
                    ['google-flounder_lte','google-google-lynx','google-marble'])
    names,_=read_catalogue(staging,for_publication=True)
    assert set(names)=={'google-flounder_lte','google-lynx','marble'}


def test_short_alias_never_adds_unrelated_brand_to_a_release():
    from fmr_tg_scanner.attributed_extractor import DeviceLookupIndex, resolve_target_devices
    lookup=DeviceLookupIndex({'tecno-y3':['TECNO Y3','Y3'],'onc':['Redmi Y3','Redmi 7'],'onclite':['Redmi 7']})
    for tag in ('Y3','y3','#y3'):
        result=resolve_target_devices(['onc','onclite',tag],[tag,'Redmi Y3'],[],[],lookup)
        assert result['resolved_codenames']==['onc','onclite']
        assert not resolve_target_devices([tag],[],[],[],lookup)['resolved_codenames']
    assert lookup.resolve_marketing('TECNO Y3')=='tecno-y3'
    assert lookup.resolve_codename('tecno-y3')=='tecno-y3'


def test_public_model_alias_is_exact_and_preserves_sibling_variants(tmp_path):
    from fmr_tg_scanner.attributed_extractor import DeviceLookupIndex
    staging=tmp_path/'staging-v4'
    _seed_collector_db(staging/'collectors/oppo.sqlite',[
        ('oppo-rmx1941','oppo','realme C2',['RMX1941'],80),
        ('oppo-rmx1942','oppo','realme C2',['RMX1942'],80)])
    names,_=read_catalogue(staging,for_publication=True)
    lookup=DeviceLookupIndex(names)
    assert lookup.resolve_marketing('RMX1941')=='realme-realme-c2'
    assert lookup.resolve_marketing('RMX1942')=='oppo-rmx1942'
    assert lookup.resolve_marketing('realme C2') is None
    assert 'realme-c2' in names['realme-realme-c2']
    assert 'oppo-rmx1941' in read_catalogue(staging)[0]


@pytest.mark.parametrize('name,models',[('Other',['RMX1941']),('realme C2',['RMX1941','RMX1942'])])
def test_changed_model_evidence_cannot_reuse_reviewed_identity(tmp_path,name,models):
    staging=tmp_path/'staging-v4'
    _seed_collector_db(staging/'collectors/oppo.sqlite',[('oppo-rmx1941','oppo',name,models,80)])
    assert set(read_catalogue(staging,for_publication=True)[0])=={'oppo-rmx1941'}
