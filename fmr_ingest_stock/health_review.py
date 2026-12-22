"""Off-Cloudflare secondary verification and self-healing for flagged downloads."""

from __future__ import annotations

from dataclasses import dataclass
from contextlib import ExitStack
from pathlib import Path
from fmr_core.traffic import TrafficLimit, TrafficMeter
import hashlib
import html
import json
import os
import re
import time
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from fmr_ingest_stock.probe_headers import UncertainProbe, probe_size

from fmr_core import download_health_schema, firmware_metadata_schema
from fmr_core.outbox import commit_catalog_batch
from fmr_core.crypto import generate_public_token, sign_firmware
from fmr_core.extraction_policy import extraction_eligible
from fmr_core.publish_spec import canonical_version_str
from fmr_ingest_stock import download_refresh
from fmr_ingest_stock.adapters import AdapterDevice, OfficialMetadataHTTP, get_adapter
from fmr_ingest_stock.cdn_rewriter import FAST_HOST, rewrite_to_fast_cdn, validate_official_download_url
from fmr_ingest_stock.oplus_ota import clean_oplus_cdn_url
from fmr_ingest_stock.samsung_fus import FirmwareUnavailable, FUSAuthError, SmartFUS

FORBIDDEN_CONTENT_TYPES = (
    "text/html",
    "application/xml",
    "text/xml",
    "application/json",
    "text/plain",
)
ZIP_MAGIC = b"PK\x03\x04"
ZIP_EMPTY_MAGIC = b"PK\x05\x06"
OZIP_MAGIC = b"OPPOENCRYPT!"
GZIP_MAGIC = b"\x1f\x8b"
_RE_REFRESH_URL = re.compile(r"^https://findmyrom\.com/stock/refresh/([0-9a-f]{64})$")
_OPLUS_BROWSER_HOST_REWRITE = {
    "gauss-componentotacostmanual-cn.allawnfs.com": "gauss-opexcostmanual-cn.allawnfs.com",
    "gauss-compotacostauto-cn.allawnfs.com": "gauss-opexcostmanual-cn.allawnfs.com",
    "gauss-cdnctrltrialmanual-cn.allawnfs.com": "gauss-opexcostmanual-cn.allawnfs.com",
    "gauss-componentotacostmanual-eu.allawnofs.com": "gauss-opexcostmanual-eu.allawnofs.com",
    "gauss-componentotacostmanual-sg.allawnofs.com": "gauss-opexcostmanual-sg.allawnofs.com",
    "gauss-componentotacostmanual-in.allawnofs.com": "gauss-opexcostmanual-in.allawnofs.com",
}


@dataclass(frozen=True)
class RunnerProbeResult:
    outcome: str  # 'ok' | 'http_403' | 'http_404' | 'http_error' | 'soft_html' | 'bad_magic' | 'small_body' | 'timeout' | 'unsafe_url'
    http_status: int
    reason: str
    final_host: str


def _valid_magic(head: bytes, package_type: str, pathname: str) -> bool:
    if len(head) < 4:
        return False
    pkg = package_type.strip().lower()
    path = pathname.strip().lower()
    if pkg.endswith("_ozip") or path.endswith(".ozip"):
        return head.startswith(ZIP_MAGIC) or head.startswith(OZIP_MAGIC)
    if pkg.endswith("_zip") or path.endswith(".zip") or path.endswith(".apk"):
        return head.startswith(ZIP_MAGIC) or head.startswith(ZIP_EMPTY_MAGIC)
    if pkg.endswith("_tgz") or path.endswith(".tgz") or path.endswith(".tar.gz") or path.endswith(".gz"):
        return head.startswith(GZIP_MAGIC)
    return True


def _validate_url(brand: str, url: str, token: str, resolve_dns: bool) -> str:
    if token.startswith("tl_"):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("Invalid tool URL")
        return url
    return validate_official_download_url(brand, url, resolve_dns=resolve_dns)


def probe_url_off_cf(
    client: httpx.Client,
    *,
    url: str,
    brand: str,
    token: str,
    package_type: str = "",
    resolve_dns: bool = True,
) -> RunnerProbeResult:
    current = url
    try:
        current = _validate_url(brand, current, token, resolve_dns)
    except Exception as exc:
        return RunnerProbeResult("unsafe_url", 0, str(exc), urlsplit(url).hostname or "")

    for hop in range(4):
        try:
            with client.stream(
                "GET",
                current,
                follow_redirects=False,
                headers={
                    "Range": "bytes=0-63",
                    "Accept-Encoding": "identity",
                    "User-Agent": "Mozilla/5.0 (Linux; Android 14) FindMyROM-RunnerVerifier/1.0",
                },
            ) as resp:
                status = resp.status_code
                host = (urlsplit(current).hostname or "").lower()
                if status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc or hop == 3:
                        return RunnerProbeResult("http_error", status, f"redirect_limit:{status}", host)
                    nxt = urljoin(current, loc)
                    try:
                        current = _validate_url(brand, nxt, token, resolve_dns)
                    except Exception as exc:
                        return RunnerProbeResult("unsafe_url", 0, str(exc), host)
                    continue

                if status == 403:
                    return RunnerProbeResult("http_403", status, "http_403", host)
                if status in (404, 410):
                    return RunnerProbeResult("http_404", status, f"http_{status}", host)
                if status not in (200, 206):
                    return RunnerProbeResult("http_error", status, f"http_{status}", host)

                ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                if any(ctype.startswith(prefix) for prefix in FORBIDDEN_CONTENT_TYPES):
                    return RunnerProbeResult("soft_html", status, f"soft_html:{ctype}", host)

                try:
                    total_size = probe_size(status, resp.headers)
                except UncertainProbe as exc:
                    return RunnerProbeResult("http_error", status, str(exc), host)
                min_bytes = 1024 if token.startswith("tl_") else 1048576
                if total_size < min_bytes:
                    return RunnerProbeResult("small_body", status, f"small_body:{total_size}", host)

                # All known signatures fit in 16 bytes. Stop even if Range was ignored.
                head = next(resp.iter_bytes(chunk_size=16), b"")
                if len(head) < 16:
                    return RunnerProbeResult("http_error", status, "incomplete_probe_prefix", host)
                if token.startswith("fw_") and not _valid_magic(head, package_type, urlsplit(current).path):
                    return RunnerProbeResult("bad_magic", status, "bad_magic", host)
                return RunnerProbeResult("ok", status, "ok", host)
        except TrafficLimit:
            raise
        except httpx.TimeoutException:
            return RunnerProbeResult("timeout", 0, "timeout", (urlsplit(current).hostname or "").lower())
        except Exception as exc:
            return RunnerProbeResult("http_error", 0, str(exc)[:120], (urlsplit(current).hostname or "").lower())

    return RunnerProbeResult("http_error", 0, "redirect_exhausted", (urlsplit(current).hostname or "").lower())


def _load_refresh_source(db: Any, raw_url: str) -> dict[str, Any] | None:
    m = _RE_REFRESH_URL.match(str(raw_url or ""))
    if not m:
        return None
    try:
        spec = db.query(
            "SELECT resolver_json FROM firmware_delivery_specs WHERE content_hash = ? LIMIT 1",
            (m.group(1),),
        )
    except Exception:
        spec = []
    if not spec:
        return None
    try:
        parsed = json.loads(spec[0]["resolver_json"])
        source = parsed.get("source") if isinstance(parsed, dict) and "source" in parsed else parsed
    except Exception:
        return None
    return source if isinstance(source, dict) else None


def _resolve_target_url(db: Any, client: httpx.Client, row: dict[str, Any]) -> tuple[str | None, str]:
    token = str(row["public_token"])
    line = str(row.get("line") or "1")
    if token.startswith("tl_"):
        return row.get("target_redirect_url"), ""
    raw = row.get("original_official_url") if line == "2" else row.get("fast_cdn_url")
    if not raw:
        return None, ""
    if not _RE_REFRESH_URL.match(str(raw)):
        return str(raw), str(row.get("package_type") or "")

    source = _load_refresh_source(db, str(raw))
    if not source:
        return None, str(row.get("package_type") or "")
    if source.get("vendor") in ("oneplus", "oppo", "realme") and source.get("gate_url"):
        resp = client.get(
            str(source["gate_url"]),
            headers={"userId": "oplus-ota|16001011", "Accept": "application/json"},
        )
        if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
            resolved = urljoin(str(source["gate_url"]), resp.headers["location"])
            parts = urlsplit(resolved)
            rewritten = _OPLUS_BROWSER_HOST_REWRITE.get((parts.hostname or "").lower())
            if rewritten:
                resolved = parts._replace(netloc=rewritten).geturl()
            return clean_oplus_cdn_url(resolved), "recovery_zip"
    return None, str(row.get("package_type") or "")


def _probe_row(
    db: Any,
    client: httpx.Client,
    row: dict[str, Any],
    *,
    resolve_dns: bool,
) -> tuple[RunnerProbeResult | None, str]:
    token = str(row["public_token"])
    line = str(row.get("line") or "1")
    brand_id = str(row.get("brand_id") or "other")
    raw = row.get("original_official_url") if line == "2" else row.get("fast_cdn_url")
    if token.startswith("fw_") and raw and _RE_REFRESH_URL.match(str(raw)):
        source = _load_refresh_source(db, str(raw))
        if source and source.get("vendor") == "samsung":
            try:
                info = SmartFUS(client).binary_info(
                    str(source["model"]),
                    str(source["region"]),
                    str(source["version"]),
                )
                if info.get("version") == str(source["version"]):
                    return RunnerProbeResult("ok", 200, "ok", "neofussvr.sslcs.cdngc.net"), "samsung_encrypted"
                return RunnerProbeResult("http_404", 404, "fus_superseded", "neofussvr.sslcs.cdngc.net"), "samsung_encrypted"
            except FirmwareUnavailable:
                return RunnerProbeResult("http_404", 404, "fus_superseded", "neofussvr.sslcs.cdngc.net"), "samsung_encrypted"
            except (FUSAuthError, ValueError, httpx.HTTPError) as exc:
                return RunnerProbeResult("http_error", 502, str(exc)[:120], "neofussvr.sslcs.cdngc.net"), "samsung_encrypted"

    target_url, pkg_type = _resolve_target_url(db, client, row)
    if not target_url:
        return None, pkg_type
    res = probe_url_off_cf(
        client,
        url=target_url,
        brand=brand_id,
        token=token,
        package_type=pkg_type,
        resolve_dns=resolve_dns,
    )
    return res, pkg_type


def _build_unavailable_metadata(
    row: dict[str, Any],
    reason: str,
    *,
    superseded_by_token: str | None = None,
    superseded_by_version: str | None = None,
) -> tuple[str, str]:
    existing: dict[str, Any] = {}
    raw_json = row.get("metadata_json")
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            loaded = json.loads(raw_json)
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    version_str = str(row.get("version_str") or row.get("public_token") or "unknown")
    merged = {
        **existing,
        "schema": 1,
        "display_version": existing.get("display_version") or version_str,
        "raw_version": existing.get("raw_version") or version_str,
        "region": existing.get("region") or row.get("region_code") or "Global",
        "availability": "unavailable",
        "unavailable_reason": f"RunnerHealthVerified:{reason}",
    }
    if superseded_by_token:
        merged["superseded_by_token"] = superseded_by_token
    if superseded_by_version:
        merged["superseded_by_version"] = superseded_by_version
    serialized = json.dumps(merged, separators=(",", ":"), sort_keys=True)
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return serialized, digest


def _upsert_metadata_row(db: Any, token: str, meta_doc: dict[str, Any], now_sec: int) -> None:
    serialized = json.dumps(meta_doc, separators=(",", ":"), sort_keys=True)
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    db.execute(
        """
        INSERT INTO firmware_metadata (public_token, metadata_json, content_hash, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(public_token) DO UPDATE SET
          metadata_json = excluded.metadata_json,
          content_hash = excluded.content_hash,
          updated_at = excluded.updated_at
        """,
        (token, serialized, digest, now_sec),
    )


def _upsert_delivery_spec_row(db: Any, token: str, rel: Any, now_sec: int) -> None:
    if not getattr(rel, "resolver_meta", None):
        return
    resolver_meta = dict(rel.resolver_meta) if isinstance(rel.resolver_meta, dict) else rel.resolver_meta
    if not isinstance(resolver_meta, dict):
        return
    raw_source = resolver_meta.get("source") if isinstance(resolver_meta.get("source"), dict) else resolver_meta
    if rel.delivery_mode in ("resolver_fus", "resolver_oplus") or str(rel.fast_cdn_url).startswith("https://findmyrom.com/stock/refresh/"):
        content_hash = download_refresh.fingerprint(raw_source)
    else:
        canonical = json.dumps(resolver_meta, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        content_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    resolver_json = json.dumps(resolver_meta, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    try:
        db.execute(
            """
            INSERT INTO firmware_delivery_specs (public_token, delivery_mode, resolver_json, content_hash, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(public_token) DO UPDATE SET
              delivery_mode = excluded.delivery_mode,
              resolver_json = excluded.resolver_json,
              content_hash = excluded.content_hash,
              updated_at = excluded.updated_at
            """,
            (token, rel.delivery_mode, resolver_json, content_hash, now_sec),
        )
    except Exception:
        pass


def _find_existing_sibling(db: Any, *, device_codename: str | None, region_code: str | None, exclude_token: str) -> tuple[str, str] | None:
    if not device_codename or not region_code:
        return None
    try:
        rows = db.query(
            """
            SELECT f.public_token, f.version_str, m.metadata_json
            FROM stock_firmwares f
            LEFT JOIN firmware_metadata m ON m.public_token = f.public_token
            WHERE f.device_codename = ? AND f.region_code = ? AND f.public_token != ?
            ORDER BY COALESCE(f.published_date, '') DESC, f.id DESC
            LIMIT 8
            """,
            (device_codename, region_code, exclude_token),
        )
    except Exception:
        return None
    for r in rows:
        raw_meta = r.get("metadata_json")
        if isinstance(raw_meta, str) and raw_meta.strip():
            try:
                if json.loads(raw_meta).get("availability") == "unavailable":
                    continue
            except Exception:
                pass
        return str(r["public_token"]), str(r.get("version_str") or r["public_token"])
    return None


def _build_targeted_adapter_device(db: Any, row: dict[str, Any], brand_id: str) -> AdapterDevice | None:
    codename = str(row.get("device_codename") or "").strip()
    if not codename:
        return None
    dev_rows: list[dict[str, Any]] = []
    try:
        dev_rows = db.query(
            "SELECT codename, brand_id, marketing_name, model_numbers_json, boot_partition_type, has_vbmeta FROM devices WHERE codename = ? LIMIT 1",
            (codename,),
        )
    except Exception:
        dev_rows = []
    dev = dev_rows[0] if dev_rows else {}
    models: list[str] = []
    raw_models = dev.get("model_numbers_json")
    if isinstance(raw_models, str) and raw_models.strip():
        try:
            for item in json.loads(raw_models):
                s = str(item).strip()
                if s and s not in models:
                    models.append(s)
        except Exception:
            pass
    for extra in (row.get("model_code"),):
        if extra and str(extra).strip() not in models:
            models.append(str(extra).strip())
    ver_str = str(row.get("version_str") or "").strip()
    if brand_id in ("oneplus", "oppo", "realme") and "_" in ver_str:
        prefix = ver_str.split("_", 1)[0].strip()
        if prefix and prefix not in models:
            models.append(prefix)

    vendor_meta: dict[str, Any] = {"models": list(models)}
    region = str(row.get("region_code") or "").strip()
    if brand_id == "xiaomi":
        m = re.search(r"\.([A-Z])([A-Z]{2})([A-Z]{2}XM)$", ver_str.split("__", 1)[0], re.IGNORECASE)
        if m:
            letter_map = {"O": 8, "P": 9, "Q": 10, "R": 11, "S": 12, "T": 13, "U": 14, "V": 15, "W": 16, "X": 17}
            av = letter_map.get(m.group(1).upper())
            vendor_meta["tag"] = m.group(2).upper()
            if region:
                vendor_meta["regions"] = [region]
            if av:
                vendor_meta["android_versions"] = [av]

    return AdapterDevice(
        codename=codename,
        brand_id=brand_id,
        marketing_name=str(dev.get("marketing_name") or codename),
        model_numbers=tuple(models),
        boot_partition_type=str(dev.get("boot_partition_type") or "init_boot"),
        has_vbmeta=int(dev.get("has_vbmeta") if dev.get("has_vbmeta") is not None else 1),
        vendor_meta=vendor_meta,
    )


def _attempt_static_sanitize_heal(
    db: Any,
    client: httpx.Client,
    *,
    row: dict[str, Any],
    brand_id: str,
    token: str,
    line: str,
    pkg_type: str,
    private_key_hex: str,
    resolve_dns: bool,
    now_sec: int,
) -> str | None:
    fast_url = str(row.get("fast_cdn_url") or "")
    if not fast_url or _RE_REFRESH_URL.match(fast_url):
        return None
    candidate: str | None = None
    if brand_id in ("oneplus", "oppo", "realme"):
        cleaned = clean_oplus_cdn_url(fast_url)
        parts = urlsplit(cleaned)
        rewritten = _OPLUS_BROWSER_HOST_REWRITE.get((parts.hostname or "").lower())
        if rewritten:
            cleaned = parts._replace(netloc=rewritten).geturl()
        if cleaned != fast_url:
            candidate = cleaned
    elif brand_id == "xiaomi":
        try:
            rewritten = rewrite_to_fast_cdn("xiaomi", fast_url)
            if rewritten != fast_url:
                candidate = rewritten
        except Exception:
            candidate = None

    if not candidate:
        return None
    probe = probe_url_off_cf(client, url=candidate, brand=brand_id, token=token, package_type=pkg_type, resolve_dns=resolve_dns)
    if probe.outcome != "ok":
        return None

    sig = sign_firmware(public_token=token, fast_cdn_url=candidate, private_key_hex=private_key_hex)
    db.execute(
        "UPDATE stock_firmwares SET original_official_url = ?, fast_cdn_url = ?, ed25519_signature = ?, updated_at = ? WHERE public_token = ?",
        (candidate, candidate, sig, now_sec, token),
    )
    db.execute(
        """
        UPDATE download_health
        SET needs_review = 0,
            consecutive_failures = 0,
            recent_reports = 0,
            recent_bounces = 0,
            target_host = ?,
            last_reviewed_at = ?,
            last_runner_outcome = 'healed_in_place',
            updated_at = ?
        WHERE public_token = ? AND line = ?
        """,
        (probe.final_host, now_sec, now_sec, token, line),
    )
    return candidate


def _upsert_replacement_release(
    db: Any,
    *,
    rel: Any,
    brand_id: str,
    private_key_hex: str,
    now_sec: int,
) -> tuple[str, str]:
    existing = db.query(
        """
        SELECT public_token FROM stock_firmwares
        WHERE device_codename = ?
          AND COALESCE(NULLIF(model_code, ''), device_codename) = COALESCE(NULLIF(?, ''), ?)
          AND region_code = ?
          AND version_str = ?
          AND package_type = ?
        LIMIT 1
        """,
        (
            rel.device_codename,
            rel.model_code or "",
            rel.device_codename,
            rel.region_code,
            rel.version_str,
            rel.package_type,
        ),
    )
    rep_token = str(existing[0]["public_token"]) if existing else generate_public_token("fw")
    sig = sign_firmware(public_token=rep_token, fast_cdn_url=rel.fast_cdn_url, private_key_hex=private_key_hex)
    ext_status = "pending" if extraction_eligible(brand_id, rel.package_type, rel.fast_cdn_url) else "skipped"

    if existing:
        db.execute(
            """
            UPDATE stock_firmwares
            SET model_code = ?, android_version = ?, file_size_str = COALESCE(?, file_size_str),
                md5_or_sha256 = COALESCE(?, md5_or_sha256), original_official_url = ?,
                fast_cdn_url = ?, published_date = COALESCE(?, published_date),
                ed25519_signature = ?, updated_at = ?
            WHERE public_token = ?
            """,
            (
                rel.model_code,
                rel.android_version,
                rel.file_size_str,
                rel.md5_or_sha256,
                rel.original_official_url,
                rel.fast_cdn_url,
                rel.published_date,
                sig,
                now_sec,
                rep_token,
            ),
        )
    else:
        db.execute(
            """
            INSERT INTO stock_firmwares (
                public_token, device_codename, region_code, model_code, version_str,
                android_version, package_type, file_size_str, md5_or_sha256,
                original_official_url, fast_cdn_url, published_date,
                ed25519_signature, extract_status, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rep_token,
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
                sig,
                ext_status,
                now_sec,
            ),
        )

    _upsert_delivery_spec_row(db, rep_token, rel, now_sec)
    meta_doc = {
        "schema": 1,
        "vendor": brand_id,
        "display_version": getattr(rel, "display_version", None) or rel.version_str,
        "raw_version": getattr(rel, "raw_version", None) or rel.version_str,
        "region": rel.region_code,
        "availability": "available",
    }
    _upsert_metadata_row(db, rep_token, meta_doc, now_sec)
    return rep_token, str(rel.version_str)


def _attempt_auto_heal_firmware(
    db: Any,
    client: httpx.Client,
    *,
    row: dict[str, Any],
    brand_id: str,
    token: str,
    line: str,
    pkg_type: str,
    reason: str,
    private_key_hex: str | None,
    resolve_dns: bool,
    now_sec: int,
    summary: dict[str, Any],
    traffic: TrafficMeter | None = None,
) -> bool:
    if private_key_hex:
        healed_url = _attempt_static_sanitize_heal(
            db,
            client,
            row=row,
            brand_id=brand_id,
            token=token,
            line=line,
            pkg_type=pkg_type,
            private_key_hex=private_key_hex,
            resolve_dns=resolve_dns,
            now_sec=now_sec,
        )
        if healed_url:
            summary["healed_in_place"].append(
                {"token": token, "brand": brand_id, "device": row.get("device_codename"), "method": "static_sanitize"}
            )
            return True

        adapter_device = _build_targeted_adapter_device(db, row, brand_id)
        if adapter_device is not None:
            try:
                if brand_id == "samsung" and row.get("region_code"):
                    adapter = get_adapter("samsung", cscs=(str(row["region_code"]),))
                else:
                    adapter = get_adapter(brand_id)
                http = OfficialMetadataHTTP(client=client)
                releases = adapter.fetch_releases(adapter_device, http)
            except TrafficLimit:
                raise
            except Exception:
                releases = []
            if traffic:
                traffic.check()

            verified: list[Any] = []
            for rel in releases:
                if rel.delivery_mode in ("resolver_fus", "resolver_oplus", "r2_bundle"):
                    verified.append(rel)
                else:
                    p = probe_url_off_cf(
                        client,
                        url=rel.fast_cdn_url,
                        brand=brand_id,
                        token=token,
                        package_type=rel.package_type,
                        resolve_dns=resolve_dns,
                    )
                    if p.outcome == "ok":
                        verified.append(rel)

            target_region = str(row.get("region_code") or "")
            target_ver = str(row.get("version_str") or "")
            target_model = str(row.get("model_code") or "").strip()
            same_build = next(
                (
                    r
                    for r in verified
                    if r.region_code == target_region
                    and r.version_str == target_ver
                    and (not target_model or not r.model_code or r.model_code == target_model)
                ),
                None,
            )
            if same_build is not None:
                sig = sign_firmware(public_token=token, fast_cdn_url=same_build.fast_cdn_url, private_key_hex=private_key_hex)
                db.execute(
                    """
                    UPDATE stock_firmwares
                    SET original_official_url = ?, fast_cdn_url = ?,
                        file_size_str = COALESCE(?, file_size_str),
                        md5_or_sha256 = COALESCE(?, md5_or_sha256),
                        ed25519_signature = ?, updated_at = ?
                    WHERE public_token = ?
                    """,
                    (
                        same_build.original_official_url,
                        same_build.fast_cdn_url,
                        same_build.file_size_str,
                        same_build.md5_or_sha256,
                        sig,
                        now_sec,
                        token,
                    ),
                )
                _upsert_delivery_spec_row(db, token, same_build, now_sec)
                _upsert_metadata_row(
                    db,
                    token,
                    {
                        "schema": 1,
                        "vendor": brand_id,
                        "display_version": getattr(same_build, "display_version", None) or target_ver,
                        "raw_version": getattr(same_build, "raw_version", None) or target_ver,
                        "region": target_region or "Global",
                        "availability": "available",
                    },
                    now_sec,
                )
                db.execute(
                    """
                    UPDATE download_health
                    SET needs_review = 0, consecutive_failures = 0, recent_reports = 0, recent_bounces = 0,
                        last_reviewed_at = ?, last_runner_outcome = 'healed_in_place', updated_at = ?
                    WHERE public_token = ? AND line = ?
                    """,
                    (now_sec, now_sec, token, line),
                )
                summary["healed_in_place"].append(
                    {"token": token, "brand": brand_id, "device": row.get("device_codename"), "method": "adapter_refresh"}
                )
                return True

            newer = [
                r
                for r in verified
                if r.region_code == target_region
                and r.version_str != target_ver
                and (not target_model or not r.model_code or r.model_code == target_model)
            ]
            if newer:
                rep_token = ""
                rep_ver = ""
                for idx, rel in enumerate(newer):
                    if rel.device_codename != row["device_codename"]:
                        raise ValueError("Replacement belongs to a different device")
                    # Publish overflow independently. Only the final transaction
                    # supersedes the old token after its replacement exists.
                    if len(db.writes) >= 90:
                        db.commit("replacement")
                    up_token, up_ver = _upsert_replacement_release(
                        db, rel=rel, brand_id=brand_id, private_key_hex=private_key_hex, now_sec=now_sec
                    )
                    if idx == 0:
                        rep_token, rep_ver = up_token, up_ver
                meta_json, content_hash = _build_unavailable_metadata(
                    row,
                    f"SupersededBy:{rep_ver}",
                    superseded_by_token=rep_token,
                    superseded_by_version=rep_ver,
                )
                db.execute(
                    """
                    INSERT INTO firmware_metadata (public_token, metadata_json, content_hash, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(public_token) DO UPDATE SET
                      metadata_json = excluded.metadata_json,
                      content_hash = excluded.content_hash,
                      updated_at = excluded.updated_at
                    """,
                    (token, meta_json, content_hash, now_sec),
                )
                db.execute(
                    """
                    UPDATE download_health
                    SET needs_review = 0, consecutive_failures = 0,
                        last_reviewed_at = ?, last_runner_outcome = 'superseded_healed', updated_at = ?
                    WHERE public_token = ? AND line = ?
                    """,
                    (now_sec, now_sec, token, line),
                )
                summary["superseded_healed"].append(
                    {
                        "token": token,
                        "replacement_token": rep_token,
                        "replacement_version": rep_ver,
                        "brand": brand_id,
                        "device": row.get("device_codename"),
                    }
                )
                return True

    sibling = _find_existing_sibling(
        db,
        device_codename=row.get("device_codename"),
        region_code=row.get("region_code"),
        exclude_token=token,
    )
    if sibling:
        sib_token, sib_ver = sibling
        meta_json, content_hash = _build_unavailable_metadata(
            row,
            reason,
            superseded_by_token=sib_token,
            superseded_by_version=sib_ver,
        )
        db.execute(
            """
            INSERT INTO firmware_metadata (public_token, metadata_json, content_hash, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(public_token) DO UPDATE SET
              metadata_json = excluded.metadata_json,
              content_hash = excluded.content_hash,
              updated_at = excluded.updated_at
            """,
            (token, meta_json, content_hash, now_sec),
        )
        db.execute(
            """
            UPDATE download_health
            SET needs_review = 0, last_reviewed_at = ?, last_runner_outcome = 'superseded_healed', updated_at = ?
            WHERE public_token = ? AND line = ?
            """,
            (now_sec, now_sec, token, line),
        )
        summary["superseded_healed"].append(
            {
                "token": token,
                "replacement_token": sib_token,
                "replacement_version": sib_ver,
                "brand": brand_id,
                "device": row.get("device_codename"),
            }
        )
        return True

    return False


class _ReviewBatch:
    """Buffer one review decision. All queries precede its corresponding write."""
    def __init__(self, db, row):
        self.db = db
        self.query = db.query
        self.event = [row["public_token"], row["line"], row["review_epoch"]]
        self.slug = row["device_codename"]
        self.writes = []

    def execute(self, sql, params):
        self.writes.append((sql, params))

    def commit(self, operation, revoked=()):
        commit_catalog_batch(self.db, self.writes, [self.slug] if self.slug else [],
                             event=self.event, operation=operation, payload=self.writes,
                             revocations=revoked)
        self.writes.clear()


def run_health_review(
    db: Any,
    *,
    limit: int = 50,
    apply_schema: bool = False,
    resolve_dns: bool = True,
    client: httpx.Client | None = None,
    private_key_hex: str | None = None,
) -> dict[str, Any]:
    download_health_schema.ensure(db, apply=apply_schema)
    firmware_metadata_schema.ensure(db, apply=apply_schema)

    rows = db.query(
        """
        SELECT
          h.public_token, h.line, h.brand_id, h.target_host, h.last_probe_outcome, h.updated_at AS review_epoch,
          h.consecutive_failures, h.recent_reports, h.recent_bounces, h.review_reason,
          f.device_codename, f.model_code, f.region_code, f.version_str, f.package_type,
          f.original_official_url, f.fast_cdn_url,
          t.target_redirect_url,
          m.metadata_json
        FROM download_health h
        LEFT JOIN stock_firmwares f ON f.public_token = h.public_token
        LEFT JOIN brand_universal_tools t ON t.public_token = h.public_token
        LEFT JOIN firmware_metadata m ON m.public_token = h.public_token
        WHERE h.needs_review = 1
        ORDER BY h.consecutive_failures DESC, h.recent_reports DESC, h.updated_at ASC
        LIMIT ?
        """,
        (max(1, int(limit)),),
    )

    owns_client = client is None
    http = client or httpx.Client(timeout=httpx.Timeout(20.0), follow_redirects=False)
    now_sec = int(time.time())

    summary: dict[str, Any] = {
        "reviewed": 0,
        "healed_in_place": [],
        "superseded_healed": [],
        "marked_unavailable": [],
        "cf_waf_exempted": [],
        "verified_ok": [],
        "skipped": [],
    }

    with ExitStack() as resources:
        if owns_client:
            resources.callback(http.close)
        traffic = None
        if "FMR_TRAFFIC_DIR" in os.environ or "FMR_TRAFFIC_PIN" in os.environ:
            traffic = resources.enter_context(TrafficMeter(Path(os.environ["FMR_TRAFFIC_DIR"]), "health"))
            resources.enter_context(traffic.watch(http, "combined"))
        for row in rows:
            token = str(row["public_token"])
            line = str(row["line"] or "1")
            brand_id = str(row["brand_id"] or "other")
            res, pkg_type = _probe_row(db, http, row, resolve_dns=resolve_dns)
            if traffic:
                traffic.check()
            if res is None:
                summary["skipped"].append({"token": token, "reason": "unresolvable_or_stream"})
                db.execute(
                    "UPDATE download_health SET needs_review = 0, last_reviewed_at = ?, last_runner_outcome = 'skipped_stream_or_unresolvable', updated_at = ? WHERE public_token = ? AND line = ?",
                    (now_sec, now_sec, token, line),
                )
                continue

            summary["reviewed"] += 1
            should_heal = res.outcome in ("http_404", "soft_html", "bad_magic", "small_body") or (
                res.outcome == "http_403" and int(row.get("consecutive_failures") or 0) >= 2
            )

            if should_heal:
                batch = _ReviewBatch(db, row)
                superseded = len(summary["superseded_healed"])
                if token.startswith("fw_") and _attempt_auto_heal_firmware(
                    batch,
                    http,
                    row=row,
                    brand_id=brand_id,
                    token=token,
                    line=line,
                    pkg_type=pkg_type,
                    reason=res.reason,
                    private_key_hex=private_key_hex,
                    resolve_dns=resolve_dns,
                    now_sec=now_sec,
                    summary=summary,
                    traffic=traffic,
                ):
                    if len(summary["superseded_healed"]) > superseded:
                        batch.commit("superseded", [token])
                    else:
                        batch.commit("heal")
                    continue
                if token.startswith("fw_"):
                    meta_json, content_hash = _build_unavailable_metadata(row, res.reason)
                    batch.execute(
                        """
                        INSERT INTO firmware_metadata (public_token, metadata_json, content_hash, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(public_token) DO UPDATE SET
                          metadata_json = excluded.metadata_json,
                          content_hash = excluded.content_hash,
                          updated_at = excluded.updated_at
                        """,
                        (token, meta_json, content_hash, now_sec),
                    )
                batch.execute(
                    """
                    UPDATE download_health
                    SET needs_review = 0,
                        last_reviewed_at = ?,
                        last_runner_outcome = 'marked_unavailable',
                        updated_at = ?
                    WHERE public_token = ? AND line = ?
                    """,
                    (now_sec, now_sec, token, line),
                )
                batch.commit("unavailable", [token])
                summary["marked_unavailable"].append(
                    {
                        "token": token,
                        "brand": brand_id,
                        "device": row.get("device_codename"),
                        "version": row.get("version_str"),
                        "reason": res.reason,
                    }
                )
            elif res.outcome == "ok" and (
                row.get("last_probe_outcome") == "http_403"
                or row.get("review_reason") == "cf_403_suspect"
                or (
                    row.get("last_probe_outcome") == "timeout"
                    and int(row.get("consecutive_failures") or 0) >= 2
                )
            ):
                host = res.final_host or str(row.get("target_host") or "")
                cf_reason = str(row.get("last_probe_outcome") or "403")
                if host:
                    db.execute(
                        """
                        INSERT INTO probe_host_policies (host, brand_id, cf_blocked, note, updated_at)
                        VALUES (?, ?, 1, ?, ?)
                        ON CONFLICT(host) DO UPDATE SET
                          cf_blocked = 1,
                          note = excluded.note,
                          updated_at = excluded.updated_at
                        """,
                        (host, brand_id, f"Auto-exempted: CF {cf_reason} vs Runner 206 OK", now_sec),
                    )
                db.execute(
                    """
                    UPDATE download_health
                    SET needs_review = 0,
                        consecutive_failures = 0,
                        last_reviewed_at = ?,
                        last_runner_outcome = 'cf_waf_exempted',
                        updated_at = ?
                    WHERE public_token = ? AND line = ?
                    """,
                    (now_sec, now_sec, token, line),
                )
                summary["cf_waf_exempted"].append({"token": token, "host": host, "brand": brand_id})
            elif res.outcome == "ok":
                db.execute(
                    """
                    UPDATE download_health
                    SET needs_review = 0,
                        consecutive_failures = 0,
                        recent_reports = 0,
                        recent_bounces = 0,
                        last_reviewed_at = ?,
                        last_runner_outcome = 'verified_ok_regional_or_transient',
                        updated_at = ?
                    WHERE public_token = ? AND line = ?
                    """,
                    (now_sec, now_sec, token, line),
                )
                summary["verified_ok"].append(
                    {
                        "token": token,
                        "brand": brand_id,
                        "host": res.final_host,
                        "reports": int(row.get("recent_reports") or 0),
                    }
                )
            else:
                db.execute(
                    """
                    UPDATE download_health
                    SET last_reviewed_at = ?,
                        last_runner_outcome = ?,
                        updated_at = ?
                    WHERE public_token = ? AND line = ?
                    """,
                    (now_sec, f"deferred:{res.outcome}", now_sec, token, line),
                )
                summary["skipped"].append({"token": token, "reason": res.reason})

    return summary


def format_digest_html(summary: dict[str, Any]) -> str:
    lines = [
        "<b>FindMyROM 下载健康度复核日报</b>",
        f"• 本轮异地复核：<b>{summary['reviewed']}</b> 项",
        f"• 自动原地修复（重采/洗链重签）：<b>{len(summary.get('healed_in_place') or [])}</b> 项",
        f"• 自动版本承接（抓新替旧）：<b>{len(summary.get('superseded_healed') or [])}</b> 项",
        f"• 确认死链已下架 (410)：<b>{len(summary['marked_unavailable'])}</b> 项",
        f"• 新增 CF IP 误杀豁免域名：<b>{len(summary['cf_waf_exempted'])}</b> 个",
        f"• 源站正常 (疑似地区慢速/瞬时抖动)：<b>{len(summary['verified_ok'])}</b> 项",
    ]
    for item in (summary.get("healed_in_place") or [])[:5]:
        lines.append(
            f"  - [原地修复] <code>{html.escape(str(item['token']))}</code> "
            f"{html.escape(str(item.get('brand') or ''))} {html.escape(str(item.get('device') or ''))} ({html.escape(str(item.get('method') or ''))})"
        )
    for item in (summary.get("superseded_healed") or [])[:5]:
        lines.append(
            f"  - [版本承接] <code>{html.escape(str(item['token']))}</code> → "
            f"<code>{html.escape(str(item.get('replacement_token') or ''))}</code> ({html.escape(str(item.get('replacement_version') or ''))})"
        )
    for item in summary["marked_unavailable"][:8]:
        lines.append(
            f"  - [下架] <code>{html.escape(str(item['token']))}</code> "
            f"{html.escape(str(item.get('brand') or ''))} "
            f"{html.escape(str(item.get('device') or ''))} ({html.escape(str(item.get('reason') or ''))})"
        )
    for item in summary["cf_waf_exempted"][:5]:
        lines.append(
            f"  - [CF豁免] <code>{html.escape(str(item.get('host') or ''))}</code> ({html.escape(str(item.get('brand') or ''))})"
        )
    for item in summary["verified_ok"][:5]:
        if int(item.get("reports") or 0) > 0:
            lines.append(
                f"  - [地区慢速关注] <code>{html.escape(str(item['token']))}</code> "
                f"{html.escape(str(item.get('host') or ''))} (用户反馈 {item['reports']} 次)"
            )
    return "\n".join(lines)


def send_telegram_digest(summary: dict[str, Any]) -> bool:
    token = (os.environ.get("TG_OPS_BOT_TOKEN") or os.environ.get("TG_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("TG_OPS_CHAT_ID") or "").strip()
    if not token or not chat_id:
        return False
    text = format_digest_html(summary)
    resp = httpx.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
        timeout=15.0,
    )
    return resp.status_code == 200
