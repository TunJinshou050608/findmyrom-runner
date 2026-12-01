"""Off-Cloudflare secondary verification and self-healing for flagged downloads."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import html
import json
import os
import re
import time
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from fmr_core import download_health_schema, firmware_metadata_schema
from fmr_ingest_stock.cdn_rewriter import validate_official_download_url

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
_RE_CONTENT_RANGE = re.compile(r"^bytes\s+\d+-\d+/(\d+|\*)$", re.IGNORECASE)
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


def _parse_total_size(status_code: int, headers: httpx.Headers) -> int | None:
    if status_code == 206:
        cr = headers.get("content-range", "").strip()
        m = _RE_CONTENT_RANGE.match(cr)
        if m and m.group(1) != "*":
            return int(m.group(1))
        return None
    if status_code == 200:
        cl = headers.get("content-length", "").strip()
        if cl.isdigit():
            return int(cl)
    return None


def _valid_magic(head: bytes, package_type: str, pathname: str) -> bool:
    if len(head) < 4:
        return True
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
                headers={
                    "Range": "bytes=0-65535",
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

                total_size = _parse_total_size(status, resp.headers)
                min_bytes = 1024 if token.startswith("tl_") else 1048576
                if total_size is not None and total_size < min_bytes:
                    return RunnerProbeResult("small_body", status, f"small_body:{total_size}", host)

                buf = bytearray()
                for chunk in resp.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) >= 65536:
                        break
                head = bytes(buf[:16])
                if not head:
                    return RunnerProbeResult("small_body", status, "empty_body", host)
                if token.startswith("fw_") and not _valid_magic(head, package_type, urlsplit(current).path):
                    return RunnerProbeResult("bad_magic", status, "bad_magic", host)
                return RunnerProbeResult("ok", status, "ok", host)
        except httpx.TimeoutException:
            return RunnerProbeResult("timeout", 0, "timeout", (urlsplit(current).hostname or "").lower())
        except Exception as exc:
            return RunnerProbeResult("http_error", 0, str(exc)[:120], (urlsplit(current).hostname or "").lower())

    return RunnerProbeResult("http_error", 0, "redirect_exhausted", (urlsplit(current).hostname or "").lower())


def _resolve_target_url(db: Any, client: httpx.Client, row: dict[str, Any]) -> tuple[str | None, str]:
    token = str(row["public_token"])
    line = str(row.get("line") or "1")
    if token.startswith("tl_"):
        return row.get("target_redirect_url"), ""
    raw = row.get("original_official_url") if line == "2" else row.get("fast_cdn_url")
    if not raw:
        return None, ""
    m = _RE_REFRESH_URL.match(str(raw))
    if not m:
        return str(raw), str(row.get("package_type") or "")

    spec = db.query(
        "SELECT resolver_json FROM firmware_delivery_specs WHERE content_hash = ? LIMIT 1",
        (m.group(1),),
    )
    if not spec:
        return None, str(row.get("package_type") or "")
    try:
        parsed = json.loads(spec[0]["resolver_json"])
        source = parsed.get("source") if isinstance(parsed, dict) and "source" in parsed else parsed
    except Exception:
        return None, str(row.get("package_type") or "")
    if not isinstance(source, dict):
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
            return resolved, "recovery_zip"
    return None, str(row.get("package_type") or "")


def _build_unavailable_metadata(row: dict[str, Any], reason: str) -> tuple[str, str]:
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
    serialized = json.dumps(merged, separators=(",", ":"), sort_keys=True)
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return serialized, digest


def run_health_review(
    db: Any,
    *,
    limit: int = 50,
    apply_schema: bool = False,
    resolve_dns: bool = True,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    download_health_schema.ensure(db, apply=apply_schema)
    firmware_metadata_schema.ensure(db, apply=apply_schema)

    rows = db.query(
        """
        SELECT
          h.public_token, h.line, h.brand_id, h.target_host, h.last_probe_outcome,
          h.consecutive_failures, h.recent_reports, h.recent_bounces, h.review_reason,
          f.device_codename, f.region_code, f.version_str, f.package_type,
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
        "marked_unavailable": [],
        "cf_waf_exempted": [],
        "verified_ok": [],
        "skipped": [],
    }

    try:
        for row in rows:
            token = str(row["public_token"])
            line = str(row["line"] or "1")
            brand_id = str(row["brand_id"] or "other")
            target_url, pkg_type = _resolve_target_url(db, http, row)
            if not target_url:
                summary["skipped"].append({"token": token, "reason": "unresolvable_or_stream"})
                db.execute(
                    "UPDATE download_health SET needs_review = 0, last_reviewed_at = ?, last_runner_outcome = 'skipped_stream_or_unresolvable', updated_at = ? WHERE public_token = ? AND line = ?",
                    (now_sec, now_sec, token, line),
                )
                continue

            res = probe_url_off_cf(
                http,
                url=target_url,
                brand=brand_id,
                token=token,
                package_type=pkg_type,
                resolve_dns=resolve_dns,
            )
            summary["reviewed"] += 1

            if res.outcome in ("http_404", "soft_html", "bad_magic", "small_body"):
                if token.startswith("fw_"):
                    meta_json, content_hash = _build_unavailable_metadata(row, res.reason)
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
                    SET needs_review = 0,
                        last_reviewed_at = ?,
                        last_runner_outcome = 'marked_unavailable',
                        updated_at = ?
                    WHERE public_token = ? AND line = ?
                    """,
                    (now_sec, now_sec, token, line),
                )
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
    finally:
        if owns_client:
            http.close()

    return summary


def format_digest_html(summary: dict[str, Any]) -> str:
    lines = [
        "<b>FindMyROM 下载健康度复核日报</b>",
        f"• 本轮异地复核：<b>{summary['reviewed']}</b> 项",
        f"• 确认死链已下架 (410)：<b>{len(summary['marked_unavailable'])}</b> 项",
        f"• 新增 CF IP 误杀豁免域名：<b>{len(summary['cf_waf_exempted'])}</b> 个",
        f"• 源站正常 (疑似地区慢速/瞬时抖动)：<b>{len(summary['verified_ok'])}</b> 项",
    ]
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
