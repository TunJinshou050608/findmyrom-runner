from copy import deepcopy
import time

import pytest

from fmr_tg_scanner.attributed_extractor import (
    DeviceLookupIndex,
    materialize_publishable_items,
    normalize_stored_message,
)
from fmr_tg_scanner.device_snapshot import SNAPSHOT_FILENAME, SNAPSHOT_SCHEMA_VERSION
from fmr_tg_scanner.qwen_only.runner import QwenClient
from fmr_tg_scanner.realme_xt import COLLECTOR_ALIASES, XT, XT_EU
from fmr_tg_scanner.targets import read_catalogue

DEVICE = {"brand_id": "realme", "marketing_name": "realme XT", "model_numbers": ["RMX1921"]}
NAMES = {
    **{code: ["realme XT", "RMX1921"] for code in COLLECTOR_ALIASES},
    XT_EU: ["realme XT", "realme-xt-rmx1921eu", "RMX1921EU", "RMX1921EUEX"],
    "alioth": ["POCO F3"],
}
BASE = "RevengeOS 4.0 | Android 11\nBy @ExampleDev\nDownload https://example.test/build.zip"
RAW = dict(release=True, stock=False, paid=False, gsi=False, withdrawn=False, kind="rom",
           targets=[], writer=1, project="RevengeOS", version="4.0", android="11", donors=[], excluded=[])


def from_message(extra="", **kwargs):
    return normalize_stored_message(dict(
        raw_text=BASE + ("\n" + extra if extra else ""),
        channel_username="xtbuilds", msg_id=10, published_timestamp=1760000000, **kwargs,
    ))


def materialize(msg, *, review=True, override=None, profile=None, raw=RAW, names=NAMES):
    lookup = DeviceLookupIndex(names)
    normalized, _ = QwenClient(lookup, lambda _: None, None).resolve(msg, raw)
    if override:
        normalized.update(override)
    return materialize_publishable_items(
        msg, normalized, lookup, channel_profile_device=profile, infer_paid=False,
        reviewed_devices={XT} if review else set(),
    )


def model_targets(*terms):
    return {"target_devices": {"codenames": list(terms), "marketing_names": [], "evidence_quote": None}}


@pytest.mark.parametrize("message", [
    from_message("Device: realme XT (RMX1921)"),
    from_message("Release for rmx1921"),
    from_message("#RMX1921"),
    from_message(attachment_names=["RevengeOS_4.0_RMX1921-official.zip"]),
    from_message(link_items=[{"url": "https://example.test/r/RevengeOS-RMX1921%2ezip"}]),
    from_message(link_items=[{"url": "https://example.test/download", "label": "Download for RMX1921"}]),
])
def test_qwen_eligible_release_materializes_exact_audited_model(message):
    result = materialize(message)
    assert result["status"] == "publishable", result
    assert result["device_resolution"]["resolved_codenames"] == [XT]
    assert result["device_resolution"]["reviewed_model"] == "RMX1921"
    packages = result["publishable"]
    assert len(packages) == 1
    assert packages[0]["item"]["package"]["taxonomy"]["evidence"]["normalization"]["reviewed_model"] == "RMX1921"


@pytest.mark.parametrize("message", [
    from_message("Device: realme XT"),
    from_message("Device: realme XT (RMX1921EX)"),
    from_message("Device: realme XT (RMX1921EU)"),
    from_message("Device: realme XT (RMX1921EUEX)"),
    from_message("Device: realme XT (RMX1921 / RMX1921EU)"),
    from_message("Device: realme XT (RMX1921, RMX1971)"),
    from_message("Device: realme XT (RMX1921, CPH2465)"),
    from_message("Device: RMX1921 EU"),
    from_message("Device: RMX1921 Europe\nEuropean variant"),
    from_message("Device: RMX1921\nAlso for alioth"),
    from_message("Device: realme XT (RMX1921)", attachment_names=["test-alioth.zip"]),
    from_message("Device: realme XT (RMX1921)", attachment_names=["test_RMX1921_EU.zip"]),
    from_message("Not for realme XT (RMX1921)"),
    from_message("Credits for realme XT (RMX1921)"),
    from_message("Device: realme XT (RMX19210)"),
    from_message("Device: realme XT (not RMX1921)", link_items=[{"url": "https://example.test/RMX1921.zip"}]),
    from_message(link_items=[{"url": "https://example.test/download?note=RMX1921"}]),
    from_message(link_items=[{"url": "https://rmx1921.example.test/download"}]),
    from_message(link_items=[{"url": "https://example.test/guide", "label": "Guide for RMX1921"}]),
    from_message(link_items=[{"url": "https://example.test/RMX1921.zip", "label": "Download not for RMX1921"}]),
    from_message(sender_author_signature="Realme XT (RMX1921)"),
])
def test_unproven_or_competing_targets_are_held(message):
    result = materialize(message, override=model_targets("realme-rmx1921"), profile="realme-rmx1921")
    assert result["status"] == "device_unresolved", result
    assert result["publishable"] == []


def test_no_global_without_catalogue_proof_even_if_selected_explicitly():
    result = materialize(from_message("Device: RMX1921"), review=False, override=model_targets(XT))
    assert result["status"] == "device_unresolved"


def test_no_cross_market_from_profile_or_name():
    realme = from_message("Device: realme XT (RMX1921)")
    europe = from_message("Device: realme XT (RMX1921EU)")
    generic = from_message("Device: realme XT")
    assert materialize(realme, profile=XT_EU)["status"] == "device_unresolved"
    assert materialize(europe, profile=XT, override=model_targets(XT))["status"] == "device_unresolved"
    assert materialize(generic, profile=XT_EU)["status"] == "device_unresolved"
    result = materialize(europe, override=model_targets("RMX1921EU"))
    assert result["status"] == "publishable", result
    assert result["device_resolution"]["resolved_codenames"] == [XT_EU]


def test_paid_and_excluded_posts_remain_blocked():
    msg = from_message("Device: realme XT (RMX1921)")
    assert materialize(msg, raw=dict(RAW, paid=True))["publishable"] == []
    assert materialize(from_message("Device: RMX1921\nBuy access: $10"), raw=dict(RAW, paid=True))["status"] == "excluded_paid_resource"
    assert materialize(msg, override={"excluded_devices": ["RMX1921"]})["status"] == "device_unresolved"


@pytest.mark.parametrize("variant", ["same", "other_brand", "other_model", "missing", "new_competitor", "changed_target"])
def test_publication_reader_requires_current_reviewed_collector_identities(tmp_path, variant):
    import json
    devices = {code: deepcopy(DEVICE) for code in COLLECTOR_ALIASES}
    if variant == "other_brand":
        devices["realme-rmx1921l1"]["brand_id"] = "oppo"
    elif variant == "other_model":
        devices["realme-rmx1921l1"]["model_numbers"].append("RMX1921EU")
    elif variant == "missing":
        del devices["realme-rmx1921l1"]
    elif variant == "new_competitor":
        devices["third-rmx1921"] = deepcopy(DEVICE)
    elif variant == "changed_target":
        devices[XT] = dict(DEVICE, model_numbers=["RMX1921EU"])
    (tmp_path / SNAPSHOT_FILENAME).write_text(json.dumps(dict(
        schema_version=SNAPSHOT_SCHEMA_VERSION, generated_at=time.time(), ordered_devices=list(devices),
        devices=devices, sources=[],
    )))
    reviewed = set()
    search, _ = read_catalogue(tmp_path, reviewed_devices=reviewed)
    assert reviewed == set()
    publication, _ = read_catalogue(tmp_path, for_publication=True, reviewed_devices=reviewed)
    assert search == publication
    assert reviewed == ({XT} if variant == "same" else set())
