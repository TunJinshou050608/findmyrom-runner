"""Regression tests for the catalogue-v3 cache and the staging-v4 collectors."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

import pytest

from fmr_tg_scanner import targets
from fmr_tg_scanner.device_snapshot import SNAPSHOT_FILENAME, SNAPSHOT_SCHEMA_VERSION


@pytest.fixture
def catalogue_root(tmp_path, monkeypatch):
    root = tmp_path / "catalogue-v3"
    root.mkdir()
    monkeypatch.setenv("FMR_CATALOGUE_STATE_DIR", str(root))
    monkeypatch.delenv("FMR_STAGING_V4_DIR", raising=False)

    def isolated_path(value):
        if value == "/var/lib/findmyrom/staging-v4":
            return tmp_path / "absent-global-staging"
        return Path(value)

    monkeypatch.setattr(targets, "Path", isolated_path)
    return root


def write_cache(root, generated_at):
    cache = root / SNAPSHOT_FILENAME
    cache.write_text(
        json.dumps({
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "generated_at": generated_at,
            "devices": {
                "lynx": {"brand_id": "google", "marketing_name": "Google Pixel 7a"},
            },
            "sources": [{"file": "old-cache.sqlite", "devices_read": 1}],
        }),
        encoding="utf-8",
    )
    return cache


def write_staging(staging):
    collectors = staging / "collectors"
    collectors.mkdir(parents=True)
    with closing(sqlite3.connect(collectors / "google.sqlite")) as db, db:
        db.execute("""
            CREATE TABLE collector_devices(
                codename TEXT, brand_id TEXT, marketing_name TEXT,
                model_numbers_json TEXT, updated_at INTEGER
            )
        """)
        db.executemany("INSERT INTO collector_devices VALUES (?, 'google', ?, '[]', 1)", [
            ("lynx", "Google Pixel 7a"),
            ("tangorpro", "Google Pixel Tablet"),
        ])
    with closing(sqlite3.connect(staging / "publisher_ledger.sqlite")) as db, db:
        db.execute("CREATE TABLE ledger_devices(codename TEXT)")
        db.execute("INSERT INTO ledger_devices VALUES ('google-lynx')")


def test_default_uses_staging_to_refresh_old_cache_and_resolve_publication(catalogue_root):
    cache = write_cache(catalogue_root, generated_at=1)
    write_staging(catalogue_root.parent / "staging-v4")

    fetch_names, sources = targets.read_catalogue()
    publication_names, _ = targets.read_catalogue(for_publication=True)

    assert set(fetch_names) == {"lynx", "tangorpro"}
    assert set(publication_names) == {"google-lynx", "tangorpro"}
    assert "lynx" in publication_names["google-lynx"]
    assert sources[0]["file"] == "google.sqlite"
    assert json.loads(cache.read_text(encoding="utf-8"))["generated_at"] > 1


def test_fresh_cache_still_uses_staging_ledger_for_publication(catalogue_root):
    write_cache(catalogue_root, generated_at=time.time())
    write_staging(catalogue_root.parent / "staging-v4")

    fetch_names, _ = targets.read_catalogue()
    publication_names, _ = targets.read_catalogue(for_publication=True)

    assert "lynx" in fetch_names
    assert "google-lynx" in publication_names
    assert "lynx" not in publication_names


def test_explicit_cache_isolated_from_env_and_sibling_staging(catalogue_root, monkeypatch):
    cache = write_cache(catalogue_root, generated_at=1)
    write_staging(catalogue_root.parent / "staging-v4")
    configured = catalogue_root.parent / "configured-staging"
    write_staging(configured)
    monkeypatch.setenv("FMR_STAGING_V4_DIR", str(configured))
    before = cache.read_bytes()

    names, sources = targets.read_catalogue(catalogue_root, for_publication=True)

    assert set(names) == {"lynx"}
    assert sources[0]["fallback_used"]
    assert cache.read_bytes() == before


def test_default_falls_back_to_local_snapshot_when_staging_is_missing(catalogue_root):
    cache = write_cache(catalogue_root, generated_at=1)
    before = cache.read_bytes()

    names, sources = targets.read_catalogue(for_publication=True)

    assert set(names) == {"lynx"}
    assert sources[0]["fallback_used"]
    assert cache.read_bytes() == before


def write_fold_cache(root, short_override=None, long_override=None, *, published=("google-felix",)):
    staging = root.parent / "staging-v4"
    (staging / "collectors").mkdir(parents=True)
    with closing(sqlite3.connect(staging / "publisher_ledger.sqlite")) as db, db:
        db.execute("CREATE TABLE ledger_devices(codename TEXT)")
        db.executemany("INSERT INTO ledger_devices VALUES (?)", [(code,) for code in published])

    cache = write_cache(root, generated_at=time.time())
    snapshot = json.loads(cache.read_text(encoding="utf-8"))
    snapshot["devices"] = {
        "felix": {
            "brand_id": "google",
            "marketing_name": "Google Pixel Fold",
            "model_numbers": [],
            "aliases": ["Pixel Fold"],
            **(short_override or {}),
        },
        "google-felix": {
            "brand_id": "google",
            "marketing_name": "Google Pixel Fold",
            "model_numbers": ["felix"],
            "aliases": ["felix", "Google Fold"],
            **(long_override or {}),
        },
    }
    cache.write_text(json.dumps(snapshot), encoding="utf-8")
    return cache


def test_publication_merges_confirmed_fold_keys_without_changing_fetch(catalogue_root):
    cache = write_fold_cache(catalogue_root)
    before = cache.read_bytes()
    fetch_names, _ = targets.read_catalogue()

    publication_names, _ = targets.read_catalogue(for_publication=True)

    assert set(fetch_names) == {"felix", "google-felix"}
    assert set(publication_names) == {"google-felix"}
    assert set(fetch_names["google-felix"]) <= set(publication_names["google-felix"])
    assert targets.read_catalogue()[0] == fetch_names
    assert cache.read_bytes() == before


@pytest.mark.parametrize(
    ("short_override", "long_override", "published"),
    [
        pytest.param({"brand_id": "sony"}, {}, ("google-felix",), id="short-brand"),
        pytest.param({}, {"brand_id": "sony"}, ("google-felix",), id="long-brand"),
        pytest.param({}, {"marketing_name": "Pixel Fold 2"}, ("google-felix",), id="different-name"),
        pytest.param({"model_numbers": ["G9FPL"]}, {}, ("google-felix",), id="short-extra-model"),
        pytest.param({}, {"model_numbers": ["G9FPL"]}, ("google-felix",), id="long-missing-short-code"),
        pytest.param({}, {}, ("felix", "google-felix"), id="both-published"),
        pytest.param({}, {}, (), id="no-confirmed-long-code"),
    ],
)
def test_publication_keeps_unconfirmed_fold_keys(catalogue_root, short_override, long_override, published):
    write_fold_cache(catalogue_root, short_override, long_override, published=published)

    fetch_names, _ = targets.read_catalogue()
    publication_names, _ = targets.read_catalogue(for_publication=True)

    assert set(fetch_names) == {"felix", "google-felix"}
    assert publication_names == fetch_names
