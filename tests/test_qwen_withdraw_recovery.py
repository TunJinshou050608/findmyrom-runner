"""Regression tests for withdrawal recovery at the local publisher boundary."""
from contextlib import closing
import sqlite3

import pytest

from fmr_tg_scanner.evidence_store import EvidenceStore
from fmr_tg_scanner.explicit_publisher import publish_explicit_outbox
from test_qwen_modes import msg, withdrawal
from test_qwen_queue import FACTS, queue


def seed_pending(store, code):
    url = "https://t.me/channel_a/1"
    key = f"{code}|{url}"
    store.execute(
        """INSERT INTO tg_publish_outbox
           (resource_key, revision_id, op_type, public_token, device_codename, payload_json, created_at)
           VALUES (?, 'old', 'ADD', ?, ?, '{}', 100)""",
        (key, f"cr_{code}", code),
    )
    return url, key


def test_publisher_holds_pending_reply_before_first_qwen_clean(queue):
    _, path, _, _ = queue
    with closing(EvidenceStore(path)) as store:
        seed_pending(store, "garnet")
        store.ingest_message(withdrawal(), now=105)
        assert not store.query("SELECT 1 FROM sqlite_master WHERE name='qwen_jobs'")

        # A held publication never reaches the signing key or D1.
        assert publish_explicit_outbox(store, None, "")["operations_processed"] == 0
        assert store.query("SELECT status FROM tg_publish_outbox") == [{"status": "pending"}]


def test_confirmation_and_all_outbox_writes_rollback_together(queue):
    run, path, _, replies = queue
    codes = ["garnet", "other"]
    with closing(EvidenceStore(path)) as store:
        # Queue only the reply for cleaning, with two existing active releases.
        store.ingest_message(msg(), now=100)
        store.mark_cleaning_result("channel_a|1", process_status="done", process_reason="fixture")
        for code in codes:
            url, key = seed_pending(store, code)
            store.execute(
                """INSERT INTO tg_publish_ledger
                   (resource_key, public_token, device_codename, target_post_url,
                    revision_id, payload_hash, status, updated_at)
                   VALUES (?, ?, ?, ?, 'active', 'hash', 'active', 100)""",
                (key, f"cr_{code}", code, url),
            )
        store.execute_script("""
            CREATE TRIGGER fail_second_withdraw BEFORE INSERT ON tg_publish_outbox
            WHEN NEW.op_type='WITHDRAW'
              AND EXISTS (SELECT 1 FROM tg_publish_outbox WHERE op_type='WITHDRAW')
            BEGIN SELECT RAISE(ABORT,'interrupted withdrawal'); END;
        """)

    facts = dict(FACTS, release=False, withdrawn=True)
    replies.append(facts)
    with pytest.raises(sqlite3.IntegrityError, match="interrupted withdrawal"):
        run(withdrawal(), now=110)

    with closing(EvidenceStore(path)) as store:
        assert not store.query("SELECT post_key FROM qwen_withdrawn")
        assert store.query("SELECT op_type,status FROM tg_publish_outbox ORDER BY id") == [
            {"op_type": "ADD", "status": "pending"},
            {"op_type": "ADD", "status": "pending"},
        ]
        assert publish_explicit_outbox(store, None, "")["operations_processed"] == 0
        store.execute("DROP TRIGGER fail_second_withdraw")

    replies.append(facts)
    assert run(now=120)["counts"]["outbox_withdrawn"] == 2
    with closing(EvidenceStore(path)) as store:
        assert store.query("SELECT op_type,status FROM tg_publish_outbox ORDER BY id") == [
            {"op_type": "ADD", "status": "superseded"},
            {"op_type": "ADD", "status": "superseded"},
            {"op_type": "WITHDRAW", "status": "pending"},
            {"op_type": "WITHDRAW", "status": "pending"},
        ]
        assert len(store.query("SELECT post_key FROM qwen_withdrawn")) == 2
