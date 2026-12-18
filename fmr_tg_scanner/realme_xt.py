"""Resolve the audited realme XT collision from explicit release evidence."""

import re
from urllib.parse import unquote, urlsplit

XT = "realme-realme-xt"
XT_EU = "realme-realme-xt-rmx1921eu"
COLLECTOR_ALIASES = {"realme-rmx1921", "realme-rmx1921l1"}
# Production devices.model_numbers_json was checked for both listings.
PUBLISHED_MODELS = {
    XT: {"RMX1921", "RMX1921EX"},
    XT_EU: {"RMX1921EU", "RMX1921EUEX"},
}
_REALME_MODELS = re.compile(r"(?<![a-z0-9])RMX[0-9]{4}[a-z0-9]*(?![a-z0-9])", re.I)
_OTHER_MODELS = re.compile(r"(?<![a-z0-9])(?:CPH[0-9]{4}|SM-[a-z][0-9]{3}|XT[0-9]{4}|M[0-9]{4,}[a-z]{1,3})(?![a-z0-9])", re.I)
_OTHER_BRAND = re.compile(r"\b(?:samsung|galaxy|redmi|poco|pixel|google|motorola|vivo|oppo|oneplus|xiaomi)\b", re.I)
_XT_NAME = re.compile(r"(?<![a-z0-9])realme[ _-]*xt(?![a-z0-9])", re.I)
_EXPLICIT = re.compile(r"(?:\b(?:for|devices?|targets?|codename|supports?)\b|#RMX[0-9]{4})", re.I)
_DOWNLOAD = re.compile(r"\b(?:download|build|package|zip|img|tar|tgz)\b", re.I)
_NON_TARGET = re.compile(
    r"\b(?:not\s+(?:for|compatible|supported|RMX[0-9]{4})|unsupported|incompatible|exclude[ds]?|except|"
    r"donors?|credits?|thanks|maintainer|tested|based on|from|changelog|notes?|source|firmware|vendor)\b",
    re.I,
)
_EU_CONTEXT = re.compile(r"\b(?:EU|Europe|European)\b", re.I)
_BODY_URL = re.compile(r"https?://[^\s<>]+", re.I)
_ARCHIVE = re.compile(r"[^\s/>]+\.(?:zip|img|tar|tgz|gz)$", re.I)
_XT_TERMS = {
    XT, *COLLECTOR_ALIASES, "realme xt", "realmext", "realme-xt",
    "rmx1921", "rmx1921ex", "rmx1921l1",
}


def reviewed_collector_pair(snapshot):
    devices = snapshot.get("devices", {})
    for code in COLLECTOR_ALIASES:
        info = devices.get(code, {})
        if (info.get("brand_id"), info.get("marketing_name"), info.get("model_numbers")) != (
            "realme", "realme XT", ["RMX1921"]
        ):
            return False
    for code, info in devices.items():
        models = {str(model).upper() for model in info.get("model_numbers") or ()}
        if code in PUBLISHED_MODELS:
            if (info.get("brand_id"), info.get("marketing_name")) != ("realme", "realme XT"):
                return False
            if models != PUBLISHED_MODELS[code]:
                return False
        elif code not in COLLECTOR_ALIASES and models & PUBLISHED_MODELS[XT]:
            return False
    return True


def _archive_path(url):
    try:
        path = unquote(urlsplit(url).path)
    except ValueError:
        return ""
    return path.rsplit("/", 1)[-1].rstrip(").,]")


def _models(text):
    # An EU suffix separated by punctuation or whitespace is still a qualifier.
    text = re.sub(r"(?i)(?<![a-z0-9])(RMX1921)[ \t_-]+(EUEX|EU|EX|L1)(?![a-z0-9])", r"\1\2", text)
    return {m.upper() for m in _REALME_MODELS.findall(text)}


def _source_model(message, lookup, *, european=False):
    body = message["raw_text"]
    links = message["link_items"]
    urls = [str(item.get("url") or "") for item in links if isinstance(item, dict)]
    urls += [match[0] for match in _BODY_URL.finditer(body)]
    labels = [str(item.get("label") or "") for item in links if isinstance(item, dict)]
    files = message["attachment_names"]
    all_text = "\n".join([body, *files, *(unquote(url) for url in urls), *labels])
    if _OTHER_MODELS.search(all_text) or (not european and _EU_CONTEXT.search(all_text)):
        return False
    allowed = PUBLISHED_MODELS[XT_EU] if european else {"RMX1921"}
    found = _models(all_text)
    if not found or not found <= allowed:
        return False
    plain = _BODY_URL.sub("", body)
    lines = [line.strip() for line in plain.splitlines() if line.strip()]
    if any(_NON_TARGET.search(line) and _models(line) for line in [*lines, *labels]):
        return False
    target_lines = [line for line in lines[:8] if _XT_NAME.search(line) or _EXPLICIT.search(line)]
    from .qwen_only.devices import _matches

    allowed_devices = {XT_EU} if european else {XT, *COLLECTOR_ALIASES}
    if any(_OTHER_BRAND.search(line) or any(
        code not in allowed_devices for _, code, _, _ in _matches(line, lookup, "body")
    ) for line in target_lines):
        return False
    archives = [name for name in [*files, *(_archive_path(url) for url in urls)] if _ARCHIVE.fullmatch(name)]
    for archive in archives:
        for token in re.split(r"[-_.]", archive):
            if any(code and code not in allowed_devices for code in (
                lookup.resolve_codename(token), lookup.resolve_marketing(token)
            )):
                return False
    return (
        any(_models(line) for line in target_lines)
        or any(_models(filename) for filename in archives)
        or any(_models(label) and _DOWNLOAD.search(label) for label in labels)
    )


def reviewed_target(message, normalized, lookup, resolved_codes, profile):
    """Prove a single non-EU identity; keep model/provider facts and other devices unchanged."""
    if normalized["donor_devices"] or normalized["excluded_devices"] or profile not in (None, XT, *COLLECTOR_ALIASES):
        return False
    if set(resolved_codes) - {XT, *COLLECTOR_ALIASES}:
        return False
    target = normalized["target_devices"]
    if any(term.strip().casefold().lstrip("#@") not in _XT_TERMS
           for term in (*target["codenames"], *target["marketing_names"])):
        return False
    if normalized.get("package_form") == "gsi":
        return False
    return _source_model(message, lookup)


def can_keep_target(code, message, lookup):
    if code == XT or code in COLLECTOR_ALIASES:
        return False  # Mandatory non-EU proof runs separately.
    return code != XT_EU or _source_model(message, lookup, european=True)
