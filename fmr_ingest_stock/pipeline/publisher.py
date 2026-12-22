"""Single-writer D1 Publisher with local SQLite Ledger and Hit-Quota-Stop-and-Checkpoint."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
import datetime
import hashlib
from itertools import permutations
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any

from fmr_core.crypto import generate_public_token, sign_firmware
from fmr_core.d1_client import D1Client, D1QuotaExceededError
from fmr_core.extraction_policy import extraction_eligible
from fmr_core.publish_spec import PublishSpecV1
from fmr_ingest_stock.download_refresh import (
    PREFIX as REFRESH_PREFIX,
    fingerprint as refresh_fingerprint,
)

from .locks import LockBusyError, acquire_file_lock
from fmr_core.outbox import commit_catalog_batch
from .outbox import DEFAULT_OUTBOX_BATCH_SIZE, OutboxSpool

LEDGER_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ledger_entries (
    identity_key TEXT PRIMARY KEY,
    d1_id INTEGER,
    public_token TEXT NOT NULL,
    spec_sha256 TEXT,
    enrichment_sha256 TEXT,
    delivery_sha256 TEXT,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS publisher_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quarantined_4tuple_collisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identity_key TEXT NOT NULL,
    four_tuple_key TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    detected_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger_brands (
    brand_id TEXT PRIMARY KEY,
    brand_name TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger_devices (
    codename TEXT PRIMARY KEY,
    device_sha256 TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
"""

DEFAULT_BRAND_DISPLAY_NAMES: dict[str, str] = {
    "asus": "ASUS",
    "google": "Google",
    "infinix": "Infinix",
    "itel": "itel",
    "motorola": "Motorola",
    "nothing": "Nothing",
    "oneplus": "OnePlus",
    "oppo": "OPPO",
    "realme": "Realme",
    "rog": "ROG",
    "samsung": "Samsung",
    "sony": "Sony",
    "tecno": "TECNO",
    "vivo": "Vivo",
    "xiaomi": "Xiaomi",
}

DEFAULT_BRAND_SORT_ORDERS: dict[str, int] = {
    "xiaomi": 10,
    "oneplus": 20,
    "sony": 30,
    "google": 40,
    "samsung": 50,
    "motorola": 60,
    "oppo": 65,
    "vivo": 66,
    "realme": 67,
    "rog": 68,
    "asus": 69,
    "nothing": 70,
    "tecno": 71,
    "infinix": 72,
    "itel": 73,
    "other": 99,
}

BOOTSTRAP_PAGE_SIZE = 1000


@dataclass(frozen=True)
class _D1Capabilities:
    has_idx_fw_identity: bool
    has_firmware_metadata: bool
    has_firmware_delivery_specs: bool


def _default_utc_day() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


class _UtcRolloverStop(Exception):
    """Internal control-flow signal when UTC day rolls over or approaches midnight."""

    def __init__(self, bootstrapped_rows: int = 0) -> None:
        super().__init__("UTC rollover brake triggered")
        self.bootstrapped_rows = bootstrapped_rows


def _should_stop_for_utc_rollover(
    day_clock: Callable[[], str],
    ts_clock: Callable[[], int],
    start_utc_day: str,
    stop_before_utc_midnight_seconds: int,
) -> bool:
    if day_clock() != start_utc_day:
        return True
    if stop_before_utc_midnight_seconds > 0:
        remaining_in_day = 86400 - (int(ts_clock()) % 86400)
        if remaining_in_day <= stop_before_utc_midnight_seconds:
            return True
    return False


_SONY_BUNDLE_PREFIX = "https://findmyrom.com/sony/bundles/"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _stable_sony_spec(spec: PublishSpecV1, previous: str | None) -> PublishSpecV1:
    """Preserve the signed delivery URL when ESS only reordered components."""
    rel = spec.release
    if rel.package_type != "sony_bundle" or rel.delivery_mode != "r2_bundle":
        return spec
    from fmr_ingest_stock.sony_source import manifest_digest, validate_manifest

    manifest = rel.resolver_meta
    if not isinstance(manifest, Mapping) or "files" not in manifest:
        return spec
    validate_manifest(manifest)
    current = manifest_digest(manifest)
    if rel.fast_cdn_url != _SONY_BUNDLE_PREFIX + current or rel.original_official_url != rel.fast_cdn_url:
        raise ValueError("Sony delivery URL does not match manifest")
    if current == previous:
        return spec
    files = sorted(manifest["files"], key=lambda f: f["name"])
    stable = dict(manifest, files=files)
    # Historical ESS bundles have 2-4 files. Cap recovery at 24 hashes.
    # Retain a legacy order only with an exact SHA-256 match, including all chunks.
    if previous and len(files) <= 4:
        for order in permutations(files):
            candidate = dict(manifest, files=list(order))
            if manifest_digest(candidate) == previous:
                stable = candidate
                break
    url = _SONY_BUNDLE_PREFIX + manifest_digest(stable)
    return replace(spec, release=replace(rel, resolver_meta=stable,
                                       original_official_url=url, fast_cdn_url=url))


def _compute_delivery_sha256(spec: PublishSpecV1) -> str | None:
    resolver_meta = spec.release.resolver_meta
    if resolver_meta is None:
        return None
    if isinstance(resolver_meta, Mapping):
        meta_dict = dict(resolver_meta)
        raw_source = (
            dict(meta_dict["source"])
            if "source" in meta_dict and isinstance(meta_dict["source"], Mapping)
            else meta_dict
        )
        if (
            spec.release.delivery_mode in ("resolver_fus", "resolver_oplus")
            or spec.release.fast_cdn_url.startswith(REFRESH_PREFIX)
        ):
            digest = refresh_fingerprint(raw_source)
            if (
                spec.release.fast_cdn_url.startswith(REFRESH_PREFIX)
                and spec.release.fast_cdn_url != REFRESH_PREFIX + digest
            ):
                raise ValueError(
                    "fast_cdn_url refresh hash does not match resolver_meta source fingerprint"
                )
            return digest
        if spec.release.fast_cdn_url.startswith(_SONY_BUNDLE_PREFIX):
            suffix = spec.release.fast_cdn_url[len(_SONY_BUNDLE_PREFIX) :]
            if _HEX64_RE.fullmatch(suffix):
                return suffix
    payload = {
        "delivery_mode": spec.release.delivery_mode,
        "resolver_meta": dict(resolver_meta) if isinstance(resolver_meta, Mapping) else resolver_meta,
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _four_tuple_key(spec: PublishSpecV1) -> str:
    r = spec.release
    return json.dumps(
        [r.device_codename, r.region_code, r.version_str, r.package_type],
        separators=(",", ":"),
    )


def _publisher_device_sha256(dev: Any) -> str:
    payload = {
        "codename": dev.codename,
        "brand_id": dev.brand_id,
        "marketing_name": dev.marketing_name,
        "model_numbers": list(dev.model_numbers),
        "soc_name": dev.soc_name,
        "boot_partition_type": dev.boot_partition_type,
        "has_vbmeta": dev.has_vbmeta,
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _open_ledger_db(ledger_path: Path) -> sqlite3.Connection:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(ledger_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.executescript(LEDGER_SCHEMA_SQL)
    cols = conn.execute("PRAGMA table_info(ledger_entries)").fetchall()
    if any(str(col["name"]) == "spec_sha256" and int(col["notnull"]) == 1 for col in cols):
        conn.executescript(
            """
            CREATE TABLE ledger_entries_v2 (
                identity_key TEXT PRIMARY KEY,
                d1_id INTEGER,
                public_token TEXT NOT NULL,
                spec_sha256 TEXT,
                enrichment_sha256 TEXT,
                delivery_sha256 TEXT,
                updated_at INTEGER NOT NULL
            );
            INSERT INTO ledger_entries_v2 (
                identity_key, d1_id, public_token, spec_sha256,
                enrichment_sha256, delivery_sha256, updated_at
            )
            SELECT
                identity_key, d1_id, public_token, spec_sha256,
                enrichment_sha256, delivery_sha256, updated_at
            FROM ledger_entries;
            DROP TABLE ledger_entries;
            ALTER TABLE ledger_entries_v2 RENAME TO ledger_entries;
            """
        )
    conn.commit()
    return conn


def _get_state(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM publisher_state WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row is not None else default


def _set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO publisher_state (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, value),
    )


def _delete_state(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM publisher_state WHERE key = ?", (key,))


def _detect_d1_capabilities(db: D1Client) -> _D1Capabilities:
    rows = db.query(
        """
        SELECT type, name FROM sqlite_master
        WHERE (type = 'index' AND name = 'idx_fw_identity')
           OR (type = 'table' AND name IN ('firmware_metadata', 'firmware_delivery_specs'))
        """
    )
    found = {(str(r["type"]), str(r["name"])) for r in rows}
    return _D1Capabilities(
        has_idx_fw_identity=("index", "idx_fw_identity") in found,
        has_firmware_metadata=("table", "firmware_metadata") in found,
        has_firmware_delivery_specs=("table", "firmware_delivery_specs") in found,
    )


def _bootstrap_ledger_from_d1(
    *,
    conn: sqlite3.Connection,
    db: D1Client,
    now_fn: Callable[[], int],
    bootstrap_page_size: int = BOOTSTRAP_PAGE_SIZE,
    stop_check: Callable[[], bool] | None = None,
) -> int:
    """Zero-write D1 pagination populating existing `public_token`s into `ledger_entries`."""
    last_id = int(_get_state(conn, "bootstrap_last_id", "0") or "0")
    bootstrapped_rows = 0

    while True:
        if stop_check is not None and stop_check():
            raise _UtcRolloverStop(bootstrapped_rows)
        rows = db.query(
            """
            SELECT
                id,
                public_token,
                device_codename,
                COALESCE(NULLIF(model_code, ''), device_codename) AS model_key,
                region_code,
                version_str,
                package_type,
                fast_cdn_url,
                md5_or_sha256,
                file_size_str
            FROM stock_firmwares
            WHERE id > ?
            ORDER BY id ASC
            LIMIT ?
            """,
            (last_id, bootstrap_page_size),
        )
        now_ts = now_fn()
        if rows:
            params: list[tuple[Any, ...]] = []
            for row in rows:
                identity_tuple = (
                    str(row["device_codename"]),
                    str(row["model_key"]),
                    str(row["region_code"]),
                    str(row["version_str"]),
                    str(row["package_type"]),
                )
                ikey = json.dumps(identity_tuple, separators=(",", ":"))
                params.append(
                    (
                        ikey,
                        int(row["id"]),
                        str(row["public_token"]),
                        "bootstrapped",
                        None,
                        None,
                        now_ts,
                    )
                )
                last_id = int(row["id"])

            conn.executemany(
                """
                INSERT INTO ledger_entries (
                    identity_key, d1_id, public_token, spec_sha256,
                    enrichment_sha256, delivery_sha256, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(identity_key) DO UPDATE SET
                    d1_id = excluded.d1_id,
                    public_token = excluded.public_token,
                    updated_at = excluded.updated_at
                """,
                params,
            )
            _set_state(conn, "bootstrap_last_id", str(last_id))
            conn.commit()
            bootstrapped_rows += len(rows)

        if len(rows) < bootstrap_page_size:
            _set_state(conn, "bootstrap_complete", "1")
            conn.commit()
            break

    return bootstrapped_rows


class FirmwareDigestConflict(ValueError):
    """Unsafe change to a previously identified firmware object."""


def _check_catalogue_digests(db: D1Client, specs: Sequence[PublishSpecV1], *, by_model: bool) -> None:
    """Read before journaling under the publisher lock. Never replace a known, different digest."""
    candidates = specs
    model = "AND COALESCE(NULLIF(f.model_code, ''), f.device_codename) = p.model" if by_model else ""
    for start in range(0, len(candidates), 14):
        chunk = candidates[start:start + 14]
        values = ",".join(["(?,?,?,?,?,?,?)"] * len(chunk))
        params = [v for spec in chunk for v in (*spec.identity_tuple, spec.release.md5_or_sha256, spec.release.fast_cdn_url)]
        hits = db.query(f"""
            WITH p(device,model,region,version,kind,digest,url) AS (VALUES {values})
            SELECT f.public_token FROM p JOIN stock_firmwares AS f
              ON f.device_codename = p.device {model} AND f.region_code = p.region
             AND f.version_str = p.version AND f.package_type = p.kind
            WHERE NULLIF(trim(f.md5_or_sha256), '') IS NOT NULL
              AND (lower(trim(f.md5_or_sha256)) <> lower(trim(p.digest))
                   OR (p.digest IS NULL AND f.fast_cdn_url IS NOT p.url))
            LIMIT 1
        """, params)
        if hits:
            raise FirmwareDigestConflict(f"Firmware digest conflict: {hits[0]['public_token']}")


def _build_batch_statements_and_ledger_updates(
    *,
    specs: Sequence[PublishSpecV1],
    ledger_map: dict[str, dict[str, Any]],
    ledger_brands_map: Mapping[str, str],
    ledger_devices_map: Mapping[str, str],
    four_tuple_owners: dict[str, str],
    caps: _D1Capabilities,
    private_key_hex: str,
    now_ts: int,
    brand_names: Mapping[str, str],
    conn: sqlite3.Connection,
    db: D1Client | None = None,
    touched: set[str] | None = None,
) -> tuple[
    list[tuple[str, Sequence[Any]]],
    list[tuple[Any, ...]],
    list[tuple[str, str, int]],
    list[tuple[str, str, int]],
    int,
]:
    """Construct atomic D1 batch SQL statements and matching ledger updates."""
    statements: list[tuple[str, Sequence[Any]]] = []
    ledger_updates: list[tuple[Any, ...]] = []
    brand_updates: list[tuple[str, str, int]] = []
    device_updates: list[tuple[str, str, int]] = []
    quarantined_4tuple = 0

    seen_brands: set[str] = set()
    seen_devices: set[str] = set()

    publishable_specs: list[PublishSpecV1] = []
    for spec in specs:
        ikey = spec.identity_key
        if not caps.has_idx_fw_identity:
            ft_key = _four_tuple_key(spec)
            owner = four_tuple_owners.get(ft_key)
            if owner is not None and owner != ikey:
                conn.execute(
                    """
                    INSERT INTO quarantined_4tuple_collisions (
                        identity_key, four_tuple_key, spec_json, detected_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        ikey,
                        ft_key,
                        json.dumps(spec.to_dict(), sort_keys=True, separators=(",", ":")),
                        now_ts,
                    ),
                )
                quarantined_4tuple += 1
                continue
            four_tuple_owners[ft_key] = ikey
        publishable_specs.append(spec)

    if quarantined_4tuple:
        conn.commit()

    if not publishable_specs:
        return [], [], [], [], quarantined_4tuple

    if db is not None:
        _check_catalogue_digests(db, publishable_specs, by_model=caps.has_idx_fw_identity)

    delivery_hashes: dict[str, str | None] = {
        spec.identity_key: _compute_delivery_sha256(spec) for spec in publishable_specs
    }

    prejournal_rows: list[tuple[Any, ...]] = []
    for spec in publishable_specs:
        ikey = spec.identity_key
        if ikey not in ledger_map:
            pub_tok = generate_public_token("fw")
            prejournal_rows.append((ikey, None, pub_tok, None, None, None, now_ts))

    if prejournal_rows:
        conn.executemany(
            """
            INSERT OR IGNORE INTO ledger_entries (
                identity_key, d1_id, public_token, spec_sha256,
                enrichment_sha256, delivery_sha256, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            prejournal_rows,
        )
        conn.commit()
        for ikey, *_ in prejournal_rows:
            persisted = conn.execute(
                "SELECT * FROM ledger_entries WHERE identity_key = ?",
                (ikey,),
            ).fetchone()
            if persisted is not None:
                ledger_map[ikey] = dict(persisted)

    for spec in publishable_specs:
        brand_id = spec.device.brand_id
        if brand_id not in seen_brands:
            seen_brands.add(brand_id)
            brand_label = brand_names.get(brand_id) or DEFAULT_BRAND_DISPLAY_NAMES.get(
                brand_id, brand_id.capitalize()
            )
            if ledger_brands_map.get(brand_id) != brand_label:
                sort_order = DEFAULT_BRAND_SORT_ORDERS.get(brand_id, 95)
                statements.append(
                    (
                        "INSERT OR IGNORE INTO brands (id, name, bl_unlock_status, sort_order) VALUES (?, ?, ?, ?)",
                        (brand_id, brand_label, "unlockable", sort_order),
                    )
                )
                brand_updates.append((brand_id, brand_label, now_ts))

    new_device_candidates = [
        spec.device
        for spec in publishable_specs
        if spec.device.codename not in ledger_devices_map
    ]
    if db is not None and new_device_candidates:
        check_codes: list[str] = []
        for d in new_device_candidates:
            pref = f"{d.brand_id}-{d.codename}"
            if not d.codename.startswith(f"{d.brand_id}-"):
                check_codes.extend((d.codename, pref))
        dedup_codes = list(dict.fromkeys(check_codes))
        if dedup_codes:
            placeholders = ",".join("?" for _ in dedup_codes)
            found_rows = db.query(
                f"SELECT codename FROM devices WHERE codename IN ({placeholders})",
                tuple(dedup_codes),
            )
            found_set = {str(r["codename"]) for r in found_rows}
            for d in new_device_candidates:
                pref = f"{d.brand_id}-{d.codename}"
                if d.codename not in found_set and pref in found_set:
                    raise ValueError(
                        f"Refusing to create duplicate unprefixed device {d.codename!r}; "
                        f"canonical {pref!r} already exists in D1"
                    )

    for spec in publishable_specs:
        dev = spec.device
        if dev.codename in seen_devices:
            continue
        seen_devices.add(dev.codename)
        dev_sha = _publisher_device_sha256(dev)
        if ledger_devices_map.get(dev.codename) != dev_sha:
            statements.append(
                (
                    """
                    INSERT INTO devices (
                        codename, brand_id, marketing_name, model_numbers_json,
                        soc_name, boot_partition_type, has_vbmeta, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(codename) DO UPDATE SET
                        marketing_name = excluded.marketing_name,
                        model_numbers_json = excluded.model_numbers_json,
                        boot_partition_type = excluded.boot_partition_type,
                        updated_at = excluded.updated_at
                    WHERE devices.marketing_name IS NOT excluded.marketing_name
                       OR devices.model_numbers_json IS NOT excluded.model_numbers_json
                       OR devices.boot_partition_type IS NOT excluded.boot_partition_type
                    """,
                    (
                        dev.codename,
                        dev.brand_id,
                        dev.marketing_name,
                        json.dumps(list(dev.model_numbers)),
                        dev.soc_name,
                        dev.boot_partition_type,
                        dev.has_vbmeta,
                        now_ts,
                    ),
                )
            )
            device_updates.append((dev.codename, dev_sha, now_ts))

    conflict_clause = (
        "ON CONFLICT(device_codename, COALESCE(NULLIF(model_code, ''), device_codename), region_code, version_str, package_type)"
        if caps.has_idx_fw_identity
        else "ON CONFLICT(device_codename, region_code, version_str, package_type)"
    )

    # A concurrent writer may change D1 after the read. Fail the entire atomic
    # batch via fast_cdn_url NOT NULL; a skipped UPDATE would advance the ledger.
    fw_upsert_sql = f"""
        INSERT INTO stock_firmwares (
            public_token, device_codename, region_code, model_code, version_str,
            android_version, package_type, file_size_str, md5_or_sha256,
            original_official_url, fast_cdn_url, published_date,
            ed25519_signature, extract_status, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        {conflict_clause} DO UPDATE SET
            model_code = excluded.model_code,
            android_version = excluded.android_version,
            file_size_str = COALESCE(excluded.file_size_str, stock_firmwares.file_size_str),
            md5_or_sha256 = COALESCE(excluded.md5_or_sha256, stock_firmwares.md5_or_sha256),
            original_official_url = excluded.original_official_url,
            fast_cdn_url = CASE
                WHEN NULLIF(trim(stock_firmwares.md5_or_sha256), '') IS NOT NULL
                  AND (lower(trim(stock_firmwares.md5_or_sha256)) <> lower(excluded.md5_or_sha256)
                       OR (excluded.md5_or_sha256 IS NULL AND stock_firmwares.fast_cdn_url IS NOT excluded.fast_cdn_url))
                THEN NULL
                ELSE excluded.fast_cdn_url
            END,
            published_date = COALESCE(excluded.published_date, stock_firmwares.published_date),
            ed25519_signature = CASE
                WHEN stock_firmwares.fast_cdn_url IS NOT excluded.fast_cdn_url
                THEN excluded.ed25519_signature
                ELSE stock_firmwares.ed25519_signature
            END,
            extract_status = CASE
                WHEN stock_firmwares.fast_cdn_url IS NOT excluded.fast_cdn_url
                THEN excluded.extract_status
                ELSE stock_firmwares.extract_status
            END,
            extract_retries = CASE
                WHEN stock_firmwares.fast_cdn_url IS NOT excluded.fast_cdn_url
                THEN 0
                ELSE stock_firmwares.extract_retries
            END,
            extract_error = CASE
                WHEN stock_firmwares.fast_cdn_url IS NOT excluded.fast_cdn_url
                THEN NULL
                ELSE stock_firmwares.extract_error
            END,
            updated_at = excluded.updated_at
        WHERE stock_firmwares.model_code IS NOT excluded.model_code
           OR stock_firmwares.android_version IS NOT excluded.android_version
           OR stock_firmwares.file_size_str IS NOT COALESCE(excluded.file_size_str, stock_firmwares.file_size_str)
           OR stock_firmwares.md5_or_sha256 IS NOT COALESCE(excluded.md5_or_sha256, stock_firmwares.md5_or_sha256)
           OR stock_firmwares.original_official_url IS NOT excluded.original_official_url
           OR stock_firmwares.fast_cdn_url IS NOT excluded.fast_cdn_url
           OR stock_firmwares.published_date IS NOT COALESCE(excluded.published_date, stock_firmwares.published_date)
    """

    for spec in publishable_specs:
        ikey = spec.identity_key
        rel = spec.release
        dev = spec.device
        prior = ledger_map.get(ikey)

        public_token = str(prior["public_token"]) if prior is not None else generate_public_token("fw")
        d1_id = prior["d1_id"] if prior is not None else None

        signature = sign_firmware(
            public_token=public_token,
            fast_cdn_url=rel.fast_cdn_url,
            private_key_hex=private_key_hex,
        )
        ext_status = (
            "pending"
            if extraction_eligible(dev.brand_id, rel.package_type, rel.fast_cdn_url)
            else "skipped"
        )

        spec_hash = spec.spec_sha256
        enrich_hash = spec.enrichment_sha256
        delivery_hash = delivery_hashes[ikey]

        before = len(statements)
        if prior is None or prior.get("spec_sha256") != spec_hash:
            statements.append(
                (
                    fw_upsert_sql,
                    (
                        public_token,
                        rel.device_codename,
                        rel.region_code,
                        rel.model_code,
                        rel.version_str,
                        rel.android_version,
                        rel.package_type,
                        rel.file_size_str,
                        rel.md5_or_sha256,
                        rel.original_official_url,
                        rel.fast_cdn_url,
                        rel.published_date,
                        signature,
                        ext_status,
                        now_ts,
                    ),
                )
            )

        effective_enrich_hash = prior.get("enrichment_sha256") if prior is not None else None
        if caps.has_firmware_metadata and enrich_hash is not None:
            if prior is None or prior.get("enrichment_sha256") != enrich_hash:
                meta_doc = spec.to_firmware_metadata_dict()
                assert meta_doc is not None
                meta_json = json.dumps(meta_doc, sort_keys=True, separators=(",", ":"))
                statements.append(
                    (
                        """
                        INSERT INTO firmware_metadata (
                            public_token, metadata_json, content_hash, updated_at
                        )
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(public_token) DO UPDATE SET
                            metadata_json = excluded.metadata_json,
                            content_hash = excluded.content_hash,
                            updated_at = excluded.updated_at
                        WHERE firmware_metadata.content_hash IS NOT excluded.content_hash
                        """,
                        (public_token, meta_json, enrich_hash, now_ts),
                    )
                )
            effective_enrich_hash = enrich_hash
        elif not caps.has_firmware_metadata:
            # Record enrichment_sha256 locally if table is absent so unchanged runs don't re-hit D1
            effective_enrich_hash = enrich_hash

        effective_delivery_hash = prior.get("delivery_sha256") if prior is not None else None
        if caps.has_firmware_delivery_specs and rel.resolver_meta is not None and delivery_hash is not None:
            if prior is None or prior.get("delivery_sha256") != delivery_hash:
                resolver_payload = (
                    dict(rel.resolver_meta)
                    if isinstance(rel.resolver_meta, Mapping)
                    else rel.resolver_meta
                )
                resolver_json = json.dumps(
                    resolver_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                )
                statements.append(
                    (
                        """
                        INSERT INTO firmware_delivery_specs (
                            public_token, delivery_mode, resolver_json, content_hash, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(public_token) DO UPDATE SET
                            delivery_mode = excluded.delivery_mode,
                            resolver_json = excluded.resolver_json,
                            content_hash = excluded.content_hash,
                            updated_at = excluded.updated_at
                        WHERE firmware_delivery_specs.content_hash IS NOT excluded.content_hash
                        """,
                        (public_token, rel.delivery_mode, resolver_json, delivery_hash, now_ts),
                    )
                )
            effective_delivery_hash = delivery_hash
        elif not caps.has_firmware_delivery_specs:
            effective_delivery_hash = delivery_hash

        if touched is not None and len(statements) > before:
            touched.add(dev.codename)
        ledger_updates.append(
            (
                ikey,
                d1_id,
                public_token,
                spec_hash,
                effective_enrich_hash,
                effective_delivery_hash,
                now_ts,
            )
        )

    return statements, ledger_updates, brand_updates, device_updates, quarantined_4tuple


def run_publisher(
    *,
    state_dir: str | Path,
    db: D1Client,
    private_key_hex: str,
    batch_size: int = DEFAULT_OUTBOX_BATCH_SIZE,
    bootstrap_page_size: int = BOOTSTRAP_PAGE_SIZE,
    utc_day_fn: Callable[[], str] | None = None,
    now_fn: Callable[[], int] | None = None,
    brand_names: Mapping[str, str] | None = None,
    stop_before_utc_midnight_seconds: int = 0,
    vendor_filter: str | None = None,
    max_batches: int | None = None,
) -> dict[str, Any]:
    """Drain `outbox/pending/*.jsonl` into D1 with Hit-Quota-Stop-and-Checkpoint."""
    if batch_size <= 0:
        raise ValueError(f"batch_size must be positive, got {batch_size}")
    if stop_before_utc_midnight_seconds < 0:
        raise ValueError(
            f"stop_before_utc_midnight_seconds must be non-negative, got {stop_before_utc_midnight_seconds}"
        )

    root = Path(state_dir)
    day_clock = utc_day_fn or _default_utc_day
    ts_clock = now_fn or (lambda: int(time.time()))
    lock_path = root / "locks" / "d1-publisher.lock"

    try:
        with acquire_file_lock(lock_path):
            return _execute_publisher_locked(
                root=root,
                db=db,
                private_key_hex=private_key_hex,
                batch_size=batch_size,
                bootstrap_page_size=bootstrap_page_size,
                day_clock=day_clock,
                ts_clock=ts_clock,
                brand_names=brand_names or DEFAULT_BRAND_DISPLAY_NAMES,
                stop_before_utc_midnight_seconds=stop_before_utc_midnight_seconds,
                vendor_filter=vendor_filter,
                max_batches=max_batches,
            )
    except LockBusyError:
        return {
            "status": "skipped_locked",
            "lock_path": str(lock_path),
            "published_specs": 0,
            "skipped_unchanged": 0,
        }


def _execute_publisher_locked(
    *,
    root: Path,
    db: D1Client,
    private_key_hex: str,
    batch_size: int,
    bootstrap_page_size: int,
    day_clock: Callable[[], str],
    ts_clock: Callable[[], int],
    brand_names: Mapping[str, str],
    stop_before_utc_midnight_seconds: int = 0,
    vendor_filter: str | None = None,
    max_batches: int | None = None,
) -> dict[str, Any]:
    ledger_path = root / "publisher_ledger.sqlite"
    conn = _open_ledger_db(ledger_path)
    outbox = OutboxSpool(root)

    def save_pause(exc: D1QuotaExceededError) -> dict[str, Any]:
        if exc.rate_pause_seconds is None:
            _set_state(conn, "blocked_until_utc_day", current_utc_day)
            conn.commit()
            return {"status": "paused_d1_quota"}
        until = ts_clock() + exc.rate_pause_seconds
        _set_state(conn, "rate_retry_at", str(until))
        conn.commit()
        return {"status": "paused_d1_rate_limit", "retry_at": until}

    start_utc_day = day_clock()
    current_utc_day = start_utc_day
    published_specs = 0
    skipped_unchanged = 0
    batches_committed = 0
    files_completed = 0
    bootstrapped_rows = 0
    quarantined_4tuple_total = 0

    try:
        retry_at = _get_state(conn, "rate_retry_at")
        if retry_at is not None:
            if ts_clock() < int(retry_at):
                return {
                    "status": "paused_d1_rate_limit", "retry_at": int(retry_at),
                    "phase": "circuit_breaker", "utc_day": current_utc_day,
                    "published_specs": 0, "skipped_unchanged": 0, "batches_committed": 0,
                    "pending_files_remaining": len(outbox.list_pending()),
                }
            _delete_state(conn, "rate_retry_at")
            conn.commit()
        # 1. Quota circuit breaker: 0 D1 calls if blocked for the current UTC day
        blocked_day = _get_state(conn, "blocked_until_utc_day")
        if blocked_day == current_utc_day:
            return {
                "status": "paused_d1_quota",
                "phase": "circuit_breaker",
                "utc_day": current_utc_day,
                "published_specs": 0,
                "skipped_unchanged": 0,
                "batches_committed": 0,
                "pending_files_remaining": len(outbox.list_pending()),
            }
        if blocked_day is not None:
            _delete_state(conn, "blocked_until_utc_day")
            conn.commit()

        # 2. Automatic zero-write D1 ledger bootstrap (resumable across quota days)
        if _get_state(conn, "bootstrap_complete") != "1":
            try:
                bootstrapped_rows = _bootstrap_ledger_from_d1(
                    conn=conn,
                    db=db,
                    now_fn=ts_clock,
                    bootstrap_page_size=bootstrap_page_size,
                    stop_check=lambda: _should_stop_for_utc_rollover(
                        day_clock,
                        ts_clock,
                        start_utc_day,
                        stop_before_utc_midnight_seconds,
                    ),
                )
            except _UtcRolloverStop as rstop:
                return {
                    "status": "paused_utc_rollover",
                    "phase": "bootstrap",
                    "utc_day": day_clock(),
                    "start_utc_day": start_utc_day,
                    "bootstrapped_rows": rstop.bootstrapped_rows,
                    "published_specs": 0,
                    "skipped_unchanged": 0,
                    "batches_committed": 0,
                    "pending_files_remaining": len(outbox.list_pending()),
                }
            except D1QuotaExceededError as qe:
                return {
                    **save_pause(qe),
                    "phase": "bootstrap",
                    "utc_day": current_utc_day,
                    "bootstrapped_rows": bootstrapped_rows,
                    "published_specs": 0,
                    "skipped_unchanged": 0,
                    "batches_committed": 0,
                    "error": str(qe),
                    "pending_files_remaining": len(outbox.list_pending()),
                }

        pruned_done = outbox.prune_done(now_ts=float(ts_clock()))
        pending_files = outbox.list_pending()
        if vendor_filter:
            allowed_vendors = {v.strip().lower() for v in vendor_filter.split(",") if v.strip()}
            pending_files = [p for p in pending_files if p.name.split("_", 1)[0].lower() in allowed_vendors]
        if not pending_files:
            return {
                "status": "ok",
                "utc_day": current_utc_day,
                "bootstrapped_rows": bootstrapped_rows,
                "published_specs": 0,
                "skipped_unchanged": 0,
                "batches_committed": 0,
                "files_completed": 0,
                "pruned_done_files": pruned_done,
                "pending_files_remaining": 0,
            }

        ledger_map: dict[str, dict[str, Any]] = {
            str(r["identity_key"]): dict(r)
            for r in conn.execute("SELECT * FROM ledger_entries").fetchall()
        }
        ledger_brands_map: dict[str, str] = {
            str(r["brand_id"]): str(r["brand_name"])
            for r in conn.execute("SELECT brand_id, brand_name FROM ledger_brands").fetchall()
        }
        ledger_devices_map: dict[str, str] = {
            str(r["codename"]): str(r["device_sha256"])
            for r in conn.execute("SELECT codename, device_sha256 FROM ledger_devices").fetchall()
        }
        four_tuple_owners: dict[str, str] = {}
        for ikey in ledger_map:
            try:
                parts = json.loads(ikey)
                if isinstance(parts, list) and len(parts) == 5:
                    ft = json.dumps([parts[0], parts[2], parts[3], parts[4]], separators=(",", ":"))
                    four_tuple_owners.setdefault(ft, ikey)
            except Exception:
                continue

        caps: _D1Capabilities | None = None

        @dataclass
        class _PendingFileCursor:
            path: Path
            specs: list[PublishSpecV1]
            committed: int = 0
            staged_end: int = 0

        loaded_files: dict[int, _PendingFileCursor] = {}

        def _get_file(idx: int) -> _PendingFileCursor:
            cur = loaded_files.get(idx)
            if cur is None:
                p = pending_files[idx]
                cur = _PendingFileCursor(path=p, specs=outbox.read_specs(p))
                loaded_files[idx] = cur
            return cur

        def _finalize_pauses() -> None:
            for cur in loaded_files.values():
                if cur.committed >= len(cur.specs):
                    outbox.mark_done(cur.path)
                elif cur.committed > 0:
                    outbox.rewrite_uncommitted(cur.path, cur.specs[cur.committed :])

        known_objects: dict[str, tuple[str, str]] = {}
        cur_file_idx = 0
        cur_spec_idx = 0

        while cur_file_idx < len(pending_files):
            if max_batches is not None and batches_committed >= max_batches:
                _finalize_pauses()
                return {
                    "status": "paused_max_batches",
                    "phase": "publish",
                    "utc_day": day_clock(),
                    "start_utc_day": start_utc_day,
                    "bootstrapped_rows": bootstrapped_rows,
                    "published_specs": published_specs,
                    "skipped_unchanged": skipped_unchanged,
                    "batches_committed": batches_committed,
                    "files_completed": files_completed,
                    "quarantined_4tuple_collisions": quarantined_4tuple_total,
                    "pending_files_remaining": len(outbox.list_pending()),
                }
            batch_dirty_map: dict[str, PublishSpecV1] = {}
            batch_touched_files: list[_PendingFileCursor] = []
            batch_touched_ids: set[int] = set()
            # At most three package writes plus device, brand and outbox per
            # distinct device. Reserve room BEFORE moving the durable cursor.
            batch_devices = set()
            batch_limit = batch_size

            while cur_file_idx < len(pending_files) and len(batch_dirty_map) < batch_limit:
                if _should_stop_for_utc_rollover(
                    day_clock,
                    ts_clock,
                    start_utc_day,
                    stop_before_utc_midnight_seconds,
                ):
                    _finalize_pauses()
                    return {
                        "status": "paused_utc_rollover",
                        "phase": "publish",
                        "utc_day": day_clock(),
                        "start_utc_day": start_utc_day,
                        "bootstrapped_rows": bootstrapped_rows,
                        "published_specs": published_specs,
                        "skipped_unchanged": skipped_unchanged,
                        "batches_committed": batches_committed,
                        "files_completed": files_completed,
                        "quarantined_4tuple_collisions": quarantined_4tuple_total,
                        "pending_files_remaining": len(outbox.list_pending()),
                    }

                cursor = _get_file(cur_file_idx)
                if cur_file_idx not in batch_touched_ids:
                    batch_touched_ids.add(cur_file_idx)
                    batch_touched_files.append(cursor)

                while cur_spec_idx < len(cursor.specs) and len(batch_dirty_map) < batch_limit:
                    spec = cursor.specs[cur_spec_idx]
                    prior = ledger_map.get(spec.identity_key)
                    spec = _stable_sony_spec(spec, prior.get("delivery_sha256") if prior else None)
                    digest = spec.release.md5_or_sha256
                    url = spec.release.fast_cdn_url
                    seen = known_objects.get(spec.identity_key)
                    if seen and ((digest and digest.lower() != seen[0]) or (not digest and url != seen[1])):
                        _finalize_pauses()
                        raise FirmwareDigestConflict("Firmware digest conflict within pending batch")
                    if digest:
                        known_objects[spec.identity_key] = (digest.lower(), url)
                    delivery_hash = _compute_delivery_sha256(spec)
                    if (
                        prior is not None
                        and prior.get("spec_sha256") == spec.spec_sha256
                        and prior.get("enrichment_sha256") == spec.enrichment_sha256
                        and prior.get("delivery_sha256") == delivery_hash
                    ):
                        skipped_unchanged += 1
                    else:
                        batch_dirty_map[spec.identity_key] = spec
                        batch_devices.add(spec.device.codename)
                        if 3 * (len(batch_dirty_map) + len(batch_devices)) + 6 > 100:
                            batch_limit = len(batch_dirty_map)
                    cur_spec_idx += 1
                    cursor.staged_end = cur_spec_idx

                if cur_spec_idx >= len(cursor.specs):
                    # File had zero dirty specs across this empty scan and no earlier uncommitted work -> mark done immediately
                    if not batch_dirty_map and cursor.committed == 0:
                        outbox.mark_done(cursor.path)
                        files_completed += 1
                        loaded_files.pop(cur_file_idx, None)
                        batch_touched_files.pop()
                        batch_touched_ids.discard(cur_file_idx)
                    cur_file_idx += 1
                    cur_spec_idx = 0

            if not batch_dirty_map:
                continue

            if _should_stop_for_utc_rollover(
                day_clock,
                ts_clock,
                start_utc_day,
                stop_before_utc_midnight_seconds,
            ):
                _finalize_pauses()
                return {
                    "status": "paused_utc_rollover",
                    "phase": "publish",
                    "utc_day": day_clock(),
                    "start_utc_day": start_utc_day,
                    "bootstrapped_rows": bootstrapped_rows,
                    "published_specs": published_specs,
                    "skipped_unchanged": skipped_unchanged,
                    "batches_committed": batches_committed,
                    "files_completed": files_completed,
                    "quarantined_4tuple_collisions": quarantined_4tuple_total,
                    "pending_files_remaining": len(outbox.list_pending()),
                }

            try:
                if caps is None:
                    caps = _detect_d1_capabilities(db)

                now_ts = ts_clock()
                touched = set()
                (
                    statements,
                    ledger_updates,
                    brand_updates,
                    device_updates,
                    q4,
                ) = _build_batch_statements_and_ledger_updates(
                    specs=list(batch_dirty_map.values()),
                    ledger_map=ledger_map,
                    ledger_brands_map=ledger_brands_map,
                    ledger_devices_map=ledger_devices_map,
                    four_tuple_owners=four_tuple_owners,
                    caps=caps,
                    private_key_hex=private_key_hex,
                    now_ts=now_ts,
                    brand_names=brand_names,
                    conn=conn,
                    db=db, touched=touched,
                )
                quarantined_4tuple_total += q4

                if statements:
                    touched.update(code for code, _, _ in device_updates)
                    if touched:
                        commit_catalog_batch(db, statements, touched,
                            event=[c.path.name for c in batch_touched_files], operation="stock",
                            payload=[[row[:-1] for row in ledger_updates],
                                     [row[:-1] for row in device_updates]])
                    else:
                        db.execute_batch(statements)  # brand-only maintenance
                    batches_committed += 1

                if ledger_updates or brand_updates or device_updates:
                    if ledger_updates:
                        conn.executemany(
                            """
                            INSERT INTO ledger_entries (
                                identity_key, d1_id, public_token, spec_sha256,
                                enrichment_sha256, delivery_sha256, updated_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(identity_key) DO UPDATE SET
                                d1_id = COALESCE(excluded.d1_id, ledger_entries.d1_id),
                                public_token = excluded.public_token,
                                spec_sha256 = excluded.spec_sha256,
                                enrichment_sha256 = excluded.enrichment_sha256,
                                delivery_sha256 = excluded.delivery_sha256,
                                updated_at = excluded.updated_at
                            """,
                            ledger_updates,
                        )
                    if brand_updates:
                        conn.executemany(
                            """
                            INSERT INTO ledger_brands (brand_id, brand_name, updated_at)
                            VALUES (?, ?, ?)
                            ON CONFLICT(brand_id) DO UPDATE SET
                                brand_name = excluded.brand_name,
                                updated_at = excluded.updated_at
                            """,
                            brand_updates,
                        )
                    if device_updates:
                        conn.executemany(
                            """
                            INSERT INTO ledger_devices (codename, device_sha256, updated_at)
                            VALUES (?, ?, ?)
                            ON CONFLICT(codename) DO UPDATE SET
                                device_sha256 = excluded.device_sha256,
                                updated_at = excluded.updated_at
                            """,
                            device_updates,
                        )
                    conn.commit()
                    for (
                        ikey,
                        d1_id,
                        pub_tok,
                        s_hash,
                        e_hash,
                        d_hash,
                        upd_ts,
                    ) in ledger_updates:
                        ledger_map[ikey] = {
                            "identity_key": ikey,
                            "d1_id": d1_id,
                            "public_token": pub_tok,
                            "spec_sha256": s_hash,
                            "enrichment_sha256": e_hash,
                            "delivery_sha256": d_hash,
                            "updated_at": upd_ts,
                        }
                    for b_id, b_label, _ in brand_updates:
                        ledger_brands_map[b_id] = b_label
                    for d_code, d_sha, _ in device_updates:
                        ledger_devices_map[d_code] = d_sha
                    published_specs += len(ledger_updates)

                for cursor in batch_touched_files:
                    cursor.committed = cursor.staged_end
                    if cursor.committed >= len(cursor.specs):
                        outbox.mark_done(cursor.path)
                        files_completed += 1
                        for k, v in list(loaded_files.items()):
                            if v is cursor:
                                loaded_files.pop(k, None)

            except FirmwareDigestConflict:
                _finalize_pauses()
                raise
            except D1QuotaExceededError as qe:
                _finalize_pauses()
                return {
                    **save_pause(qe),
                    "phase": "publish",
                    "utc_day": current_utc_day,
                    "bootstrapped_rows": bootstrapped_rows,
                    "published_specs": published_specs,
                    "skipped_unchanged": skipped_unchanged,
                    "batches_committed": batches_committed,
                    "files_completed": files_completed,
                    "quarantined_4tuple_collisions": quarantined_4tuple_total,
                    "error": str(qe),
                    "pending_files_remaining": len(outbox.list_pending()),
                }

        return {
            "status": "ok",
            "utc_day": current_utc_day,
            "bootstrapped_rows": bootstrapped_rows,
            "published_specs": published_specs,
            "skipped_unchanged": skipped_unchanged,
            "batches_committed": batches_committed,
            "files_completed": files_completed,
            "quarantined_4tuple_collisions": quarantined_4tuple_total,
            "pruned_done_files": pruned_done,
            "pending_files_remaining": len(outbox.list_pending()),
        }
    finally:
        conn.close()


def get_pipeline_status(
    *,
    state_dir: str | Path,
    vendors_yaml_path: str | Path | None = None,
) -> dict[str, Any]:
    """Inspect local collector SQLite states, Outbox queue depths, and Publisher Ledger state."""
    from fmr_ingest_stock.adapters import load_vendor_configs

    root = Path(state_dir)
    outbox = OutboxSpool(root)
    configs = load_vendor_configs(vendors_yaml_path)

    ledger_path = root / "publisher_ledger.sqlite"
    ledger_info: dict[str, Any] = {
        "exists": ledger_path.is_file(),
        "entries_count": 0,
        "bootstrap_complete": False,
        "blocked_until_utc_day": None,
    }
    if ledger_path.is_file():
        conn = _open_ledger_db(ledger_path)
        try:
            cnt = conn.execute("SELECT COUNT(*) AS c FROM ledger_entries").fetchone()
            ledger_info["entries_count"] = int(cnt["c"]) if cnt else 0
            ledger_info["bootstrap_complete"] = _get_state(conn, "bootstrap_complete") == "1"
            ledger_info["blocked_until_utc_day"] = _get_state(conn, "blocked_until_utc_day")
        finally:
            conn.close()

    vendors_summary: dict[str, Any] = {}
    for vid, cfg in sorted(configs.items()):
        vdb = root / "collectors" / f"{vid}.sqlite"
        entry: dict[str, Any] = {
            "enabled": cfg.enabled,
            "status": cfg.status,
            "bucket": cfg.bucket,
            "collector_db_exists": vdb.is_file(),
        }
        if vdb.is_file():
            vconn = sqlite3.connect(str(vdb))
            vconn.row_factory = sqlite3.Row
            try:
                dev_cnt = vconn.execute("SELECT COUNT(*) AS c FROM collector_devices").fetchone()
                rel_cnt = vconn.execute("SELECT COUNT(*) AS c FROM collector_releases").fetchone()
                col_cnt = vconn.execute("SELECT COUNT(*) AS c FROM quarantined_collisions").fetchone()
                entry["devices"] = int(dev_cnt["c"]) if dev_cnt else 0
                entry["releases"] = int(rel_cnt["c"]) if rel_cnt else 0
                entry["quarantined_collisions"] = int(col_cnt["c"]) if col_cnt else 0
            except sqlite3.OperationalError:
                pass
            finally:
                vconn.close()
        vendors_summary[vid] = entry

    return {
        "state_dir": str(root),
        "outbox": {
            "pending_files": len(outbox.list_pending()),
            "done_files": len(outbox.list_done()),
        },
        "publisher_ledger": ledger_info,
        "vendors": vendors_summary,
    }


__all__ = [
    "BOOTSTRAP_PAGE_SIZE",
    "DEFAULT_BRAND_DISPLAY_NAMES",
    "LEDGER_SCHEMA_SQL",
    "get_pipeline_status",
    "run_publisher",
]
