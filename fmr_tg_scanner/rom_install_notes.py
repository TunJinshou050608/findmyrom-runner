"""Strict author-provided installation notes for single-device community ROMs."""

import hashlib
import json
import re


_LABEL = re.compile(
    r"^(?:\*{0,2})?(required firmware|firmware required|firmware requirement|known issues|known bugs)"
    r"(?:\*{0,2})?\s*[:：]\s*(.*)$", re.IGNORECASE,
)
_FIRMWARE = re.compile(
    r"(?:(?:MIUI|HyperOS) )?(?:V|OS)?\d{1,2}\.\d{1,3}\.\d{1,3}\.\d{1,4}"
    r"\.[A-Z]{5}XM", re.IGNORECASE,
)
_FEATURE = (
    r"(?:camera|front camera|rear camera|Bluetooth|Wi-Fi|WiFi|NFC|VoLTE|"
    r"VoWiFi|GPS|fingerprint(?: sensor)?|face unlock|mobile data|USB tethering|"
    r"hotspot|screen recording|screen casting|audio recording|microphone)"
)
_ISSUE = re.compile(
    rf"{_FEATURE} (?:does not work|not working|is broken|is unavailable|"
    r"crashes|fails|disconnects|flickers|stutters)\.?", re.IGNORECASE,
)


def extract_rom_install_notes(text: str) -> dict[str, str | list[str]]:
    """Extract complete plain-text fields with an unambiguous version or symptom."""
    candidates: dict[str, list[str]] = {"firmware": [], "issues": []}
    for line in text.splitlines():
        match = _LABEL.fullmatch(line.strip())
        if match:
            kind = "issues" if match[1].lower().startswith("known ") else "firmware"
            candidates[kind].append(match[2].strip())
    notes: dict[str, str | list[str]] = {}
    firmware = candidates["firmware"]
    if len(firmware) == 1 and _FIRMWARE.fullmatch(firmware[0]):
        notes["firmware"] = firmware[0]
    issues = candidates["issues"]
    if len(issues) == 1 and 1 <= len(issues[0]) <= 140:
        clauses = [value.strip() for value in issues[0].split(";")]
        if 1 <= len(clauses) <= 3 and all(_ISSUE.fullmatch(value) for value in clauses):
            notes["issues"] = clauses
    return notes


def verified_rom_install_notes(package: dict, evidence: dict) -> dict | None:
    """Recheck the frozen input against its content hash without reprocessing old snapshots."""
    declared = package.get("rom_install_notes")
    raw = evidence.get("observed_text")
    taxonomy = package.get("taxonomy", {})
    if (
        not isinstance(declared, dict)
        or taxonomy.get("resource_type") != "rom"
        or taxonomy.get("package_form") == "gsi"
        or not isinstance(raw, str)
        or hashlib.sha256(raw.encode("utf-8")).hexdigest() != package.get("raw_text_hash")
    ):
        return None
    return declared if declared == extract_rom_install_notes(raw) else None


def resource_conflict_updates(columns: str) -> str:
    """Preserve manual values and update or retire fields previously added by this importer."""
    # Record provenance as the actual SQLite text selected by the update. The
    # value-specific check preserves any manual edit even when metadata remains.
    manifest = "$.rom_install_note_import"
    existing_meta = "CASE WHEN json_valid(custom_resources.metadata_json) THEN custom_resources.metadata_json ELSE '{}' END"
    incoming_aware = f"json_type(excluded.metadata_json, '{manifest}') = 'object'"
    fields = (
        ("firmware_req_note", "firmware", ""),
        ("known_bugs_json", "issues", "[]"),
    )
    assignments = {}
    provenance = []
    for column, field, empty in fields:
        existing = f"custom_resources.{column}"
        path = f"{manifest}.{field}"
        previous = f"json_extract({existing_meta}, '{path}')"
        incoming = f"json_extract(excluded.metadata_json, '{path}')"
        can_replace = (
            f"{existing} IS NULL OR trim({existing}) IN ('', '{empty}') "
            f"OR ({previous} = {existing} AND {incoming_aware})"
        )
        assignments[column] = f"CASE WHEN {can_replace} THEN excluded.{column} ELSE {existing} END"
        provenance.append(
            f"'{field}', CASE WHEN {can_replace} THEN {incoming} "
            f"WHEN {previous} = {existing} THEN {previous} END"
        )
    previous_aware = f"json_type({existing_meta}, '{manifest}') = 'object'"
    assignments["metadata_json"] = (
        f"CASE WHEN {incoming_aware} OR {previous_aware} THEN "
        f"json_set(excluded.metadata_json, '{manifest}', json_object({', '.join(provenance)})) "
        "ELSE excluded.metadata_json END"
    )
    return ",".join(
        f"{column}={assignments.get(column, 'excluded.' + column)}"
        for column in columns.split(",") if column != "public_token"
    )
