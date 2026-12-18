"""Tests for explicit ADD/UPDATE/WITHDRAW D1 publisher (v2 Section 3.6)."""
import hashlib
from pathlib import Path

from fmr_core.crypto import generate_keypair
from fmr_core.d1_client import D1Client
from fmr_core.schema_migrations import ensure_schema
from fmr_tg_scanner.evidence_store import EvidenceStore
from fmr_tg_scanner.explicit_publisher import (
    compute_resource_key,
    enqueue_publish_operation,
    publish_explicit_outbox,
)
from fmr_tg_scanner.search_policy import analyse


def _make_item(msg_id: int, version: str = "v22.1"):
    text = f"#STABLE #ROM #ALIOTH\nLineageOS {version} Unofficial | Android 15\nBy @alice_dev"
    msg = {
        "text": text,
        "channel_username": "testupdates",
        "msg_id": msg_id,
        "tg_post_url": f"https://t.me/testupdates/{msg_id}",
        "published_timestamp": 1793610000,
        "links": [],
        "link_items": [],
    }
    res, _ = analyse(msg, "alioth", ["POCO F3"], {"alioth": ["POCO F3"]})
    assert res is not None
    res["package"]["build_version_tag"] = version
    res["package"]["taxonomy"]["versions"]["project_version"] = version.lstrip("v")
    return {"package": res["package"], "evidence": res["evidence"]}


def test_explicit_add_update_withdraw_preserves_unrelated_rows(tmp_path):
    db = D1Client(local_sqlite_path=str(tmp_path / "d1.sqlite"))
    db.execute_script((Path(__file__).parents[1] / "schema.sql").read_text())
    ensure_schema(db, allow_migration=True)
    db.execute("INSERT INTO brands(id, name, bl_unlock_status) VALUES ('xiaomi', 'Xiaomi', 'easy')")
    db.execute("INSERT INTO devices(codename, brand_id, marketing_name) VALUES ('alioth', 'xiaomi', 'POCO F3')")
    # Pre-existing unrelated custom resource that MUST NEVER be deleted by diffing
    db.execute(
        "INSERT INTO custom_resources(public_token, device_codename, zone_type, category_tag, project_name, target_post_url, ed25519_signature, metadata_json) "
        "VALUES ('cr_legacykeep1', 'alioth', 'free_rom', 'ROM', 'LegacyKeep', 'https://t.me/other/99', 'sig', '{\"audit_version\":\"tg-full-evidence-audit-v1\"}')"
    )

    priv, _ = generate_keypair()
    store = EvidenceStore(tmp_path / "ev.sqlite")
    try:
        item1 = _make_item(10, "v22.1")
        rkey = compute_resource_key("alioth", item1["package"]["tg_post_url"])
        enq1 = enqueue_publish_operation(
            store,
            op_type="ADD",
            resource_key=rkey,
            revision_id="rev-1",
            device_codename="alioth",
            tg_post_url=item1["package"]["tg_post_url"],
            item=item1,
        )
        assert enq1["enqueued"] is True and enq1["op_type"] == "ADD"

        res1 = publish_explicit_outbox(store, db, priv)
        assert res1["added"] == 1 and res1["withdrawn"] == 0
        assert db.query("SELECT COUNT(*) n FROM custom_resources")[0]["n"] == 2

        # UPDATE with new revision_id
        item2 = _make_item(10, "v22.2")
        enq2 = enqueue_publish_operation(
            store,
            op_type="UPDATE",
            resource_key=rkey,
            revision_id="rev-2",
            device_codename="alioth",
            tg_post_url=item2["package"]["tg_post_url"],
            item=item2,
        )
        assert enq2["enqueued"] is True and enq2["op_type"] == "UPDATE"
        res2 = publish_explicit_outbox(store, db, priv)
        assert res2["updated"] == 1
        assert db.query("SELECT build_version_tag FROM custom_resources WHERE public_token=?", (enq1["public_token"],))[0]["build_version_tag"] == "v22.2"

        # Explicit WITHDRAW only deletes the targeted resource_key, leaving cr_legacykeep1 intact
        enq3 = enqueue_publish_operation(
            store,
            op_type="WITHDRAW",
            resource_key=rkey,
            revision_id="rev-3",
            device_codename="alioth",
            tg_post_url=item2["package"]["tg_post_url"],
            withdraw_reason="author_withdrew_build",
        )
        assert enq3["enqueued"] is True
        res3 = publish_explicit_outbox(store, db, priv)
        assert res3["withdrawn"] == 1
        remaining = [r["public_token"] for r in db.query("SELECT public_token FROM custom_resources")]
        assert remaining == ["cr_legacykeep1"]
    finally:
        store.close()
        db.close()


def test_duplicate_receipt_is_not_reported_as_new(tmp_path):
    store=EvidenceStore(tmp_path/'ev.sqlite')
    item=_make_item(22)
    url=item['package']['tg_post_url']
    args=dict(resource_key=compute_resource_key('alioth',url),revision_id='rev-1',
              device_codename='alioth',tg_post_url=url,item=item,op_type='ADD')
    assert enqueue_publish_operation(store,**args)['enqueued']
    duplicate=enqueue_publish_operation(store,**args)
    assert not duplicate['enqueued'] and duplicate['reason']=='duplicate_operation'
    assert len(store.query('SELECT id FROM tg_publish_outbox'))==1
    store.close()


def test_changed_source_cannot_publish_stale_queued_package(tmp_path):
    db=D1Client(local_sqlite_path=str(tmp_path/'d1.sqlite'))
    db.execute_script((Path(__file__).parents[1]/'schema.sql').read_text())
    ensure_schema(db,allow_migration=True)
    db.execute("INSERT INTO brands(id,name,bl_unlock_status) VALUES ('xiaomi','Xiaomi','easy')")
    db.execute("INSERT INTO devices(codename,brand_id,marketing_name) VALUES ('alioth','xiaomi','POCO F3')")
    key,_=generate_keypair()
    store=EvidenceStore(tmp_path/'ev.sqlite')
    item=_make_item(23)
    url=item['package']['tg_post_url']
    msg=dict(channel_username='testupdates',msg_id=23,text='LineageOS Unofficial ROM Android 15')
    rev=store.ingest_message(msg,now=100)['content_revision_hash'][:16]+'-alioth'
    args=dict(resource_key=compute_resource_key('alioth',url),revision_id=rev,
              device_codename='alioth',tg_post_url=url,item=item,op_type='ADD')
    assert enqueue_publish_operation(store,**args)['enqueued']
    store.ingest_message(dict(msg,text='new edition Android 16 ROM'),now=101)
    assert publish_explicit_outbox(store,db,key)['skipped']==1
    assert not db.query('SELECT public_token FROM custom_resources')
    store.ingest_message(msg,now=102)
    assert enqueue_publish_operation(store,**args)['enqueued']
    assert publish_explicit_outbox(store,db,key)['added']==1
    store.close()


def test_missing_device_is_reported_separately_from_quality_rejection(tmp_path):
    db=D1Client(local_sqlite_path=str(tmp_path/'d1.sqlite'))
    db.execute_script((Path(__file__).parents[1]/'schema.sql').read_text())
    ensure_schema(db,allow_migration=True)
    key,_=generate_keypair()
    store=EvidenceStore(tmp_path/'ev.sqlite')
    item=_make_item(24)
    url=item['package']['tg_post_url']
    enqueue_publish_operation(store,resource_key=compute_resource_key('alioth',url),revision_id='rev-1',
                              device_codename='alioth',tg_post_url=url,item=item,op_type='ADD')
    assert publish_explicit_outbox(store,db,key)['skipped']==1
    assert store.query('SELECT status FROM tg_publish_outbox')==[{'status':'skipped_unknown_device'}]
    assert not db.query('SELECT public_token FROM custom_resources')
    store.close()


def test_rom_install_notes_publish_only_from_frozen_source_and_preserve_manual_values(tmp_path):
    import json
    from fmr_core.crypto import build_custom_resource_payload, verify_signature
    from fmr_tg_scanner.rom_install_notes import extract_rom_install_notes

    db = D1Client(local_sqlite_path=str(tmp_path / "d1.sqlite"))
    db.execute_script((Path(__file__).parents[1] / "schema.sql").read_text())
    ensure_schema(db, allow_migration=True)
    db.execute("INSERT INTO brands(id, name, bl_unlock_status) VALUES ('xiaomi', 'Xiaomi', 'easy')")
    db.execute("INSERT INTO devices(codename, brand_id, marketing_name) VALUES ('alioth', 'xiaomi', 'POCO F3')")
    key, public_key = generate_keypair()
    store = EvidenceStore(tmp_path / "ev.sqlite")
    url = "https://t.me/testupdates/25"
    resource_key = compute_resource_key("alioth", url)

    def stage(version, text, *, legacy=False, forged=False):
        item = _make_item(25, version)
        item["package"]["raw_text_hash"] = hashlib.sha256(text.encode()).hexdigest()
        if not legacy:
            item["package"]["rom_install_notes"] = extract_rom_install_notes(text)
        if forged:
            item["package"]["rom_install_notes"] = {"firmware": "OS9.9.9.9.UMCMIXM"}
        item["evidence"]["observed_text"] = text
        raw_msg = dict(channel_username="testupdates", msg_id=25, text=text)
        revision_id = store.ingest_message(raw_msg)["content_revision_hash"][:16] + "-alioth"
        result = enqueue_publish_operation(
            store, op_type="ADD", resource_key=resource_key, revision_id=revision_id,
            device_codename="alioth", tg_post_url=url, item=item,
        )
        assert result["enqueued"]
        return result

    def publish():
        return publish_explicit_outbox(store, db, key)

    def row():
        return db.query("SELECT * FROM custom_resources")[0]

    notes = "Required firmware: OS1.0.3.0.UMCMIXM\nKnown issues: Camera crashes; NFC does not work"
    try:
        stage("v22.1", notes, legacy=True)
        assert publish()["added"] == 1
        assert row()["firmware_req_note"] is None
        assert json.loads(row()["known_bugs_json"]) == []

        stage("v22.2", notes + "\nNew build")
        assert publish()["updated"] == 1
        initial = row()
        assert initial["firmware_req_note"] == "OS1.0.3.0.UMCMIXM"
        assert json.loads(initial["known_bugs_json"]) == ["Camera crashes", "NFC does not work"]
        assert verify_signature(
            build_custom_resource_payload(initial["public_token"], initial["zone_type"], initial["target_post_url"]),
            initial["ed25519_signature"], public_key,
        )

        db.execute("UPDATE custom_resources SET firmware_req_note=?",
                   ("Staff checked EU modem firmware",))
        stage("v22.3", notes + "\nLegacy writer", legacy=True)
        publish()
        assert row()["firmware_req_note"] == "Staff checked EU modem firmware"
        assert json.loads(row()["known_bugs_json"]) == ["Camera crashes", "NFC does not work"]

        stage("v22.4", "Known issues: None\nRequired firmware: Latest")
        publish()
        assert row()["firmware_req_note"] == "Staff checked EU modem firmware"
        assert json.loads(row()["known_bugs_json"]) == []

        stage("v22.5", notes + "\nSnapshot data mismatch", forged=True)
        publish()
        assert row()["firmware_req_note"] == "Staff checked EU modem firmware"
        assert json.loads(row()["known_bugs_json"]) == []
    finally:
        store.close()
        db.close()


def test_explicit_notes_decline_ambiguous_markdown_contacts_and_duplicates():
    from fmr_tg_scanner.rom_install_notes import extract_rom_install_notes

    for text in (
        "Known issues: No known issues",
        "Known bugs: NFC",
        "Known issues: Camera crashes; contact j@example.com",
        "Known issues: [NFC does not work](https://example.com)",
        "Firmware requirement: latest",
        "Required firmware: Android 14",
        "Required firmware: OS1.0.3.0.UMCMIXM\nFirmware required: V14.0.1.0.TKHMIXM",
        "Known issues: Bluetooth fails\nKnown bugs: None",
        "Known issues: Camera crashes; same as upstream",
    ):
        assert extract_rom_install_notes(text) == {}, text
