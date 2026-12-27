"""Exercise the production cleaner and a real temporary queue, without network access."""
import json
from contextlib import closing

import httpx
import pytest

from fmr_tg_scanner.attributed_extractor import DeepSeekAttributedClient, TransientLLMError
from fmr_tg_scanner.evidence_store import EvidenceStore
from fmr_tg_scanner.v2_cleaner import clean_v2_once
from test_tg_v2_phase4_cleaner import _base_msg, _DummyClassifier, _make_state_dir

TEXT = "TestOS v1.3 | Android 14\n#garnet\nBy @ExampleDev"
FACTS = dict(release=True, stock=False, gsi=False, paid=False, withdrawn=False,
             kind="rom", targets=[1], writer=1, project="TestOS", version="v1.3",
             donors=[], excluded=[])


@pytest.fixture
def queue(tmp_path, monkeypatch):
    root, store = _make_state_dir(tmp_path)
    db = root / "clean" / "search-v3" / "search.sqlite"
    store.close()
    monkeypatch.setattr("fmr_tg_scanner.qwen_only.runner._resume", 0.0)
    monkeypatch.setenv("FMR_TG_PROVIDER", "qwen")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-test")
    monkeypatch.setenv("LLM_API_KEY", "sk-legacy")
    monkeypatch.setattr(DeepSeekAttributedClient, "__init__", lambda *a, **k: pytest.fail("DS called"))
    calls = []
    replies = []

    async def post(client, url, **kwargs):
        assert url == "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
        assert client.headers["Authorization"] == "Bearer sk-test"
        body = kwargs["json"]
        assert body["model"] == "qwen3.7-flash"
        assert body["enable_thinking"] is False
        calls.append(body)
        assert replies, "unexpected extra request"
        result = replies.pop(0)
        request = httpx.Request("POST", url)
        if isinstance(result, httpx.Response):
            result.request = request
            return result
        if isinstance(result, int):
            return httpx.Response(result, request=request)
        return httpx.Response(200, request=request, json={
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20},
        })

    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    def run(*messages, now=110, **kwargs):
        with closing(EvidenceStore(db)) as store:
            for msg in messages:
                store.ingest_message(msg, now=now - 1)
        return clean_v2_once(root, catalogue_names={"garnet": ["Redmi Note 13 Pro"]},
                             classifier=_DummyClassifier(), sync_workers=False, now=now, **kwargs)

    return run, db, calls, replies


@pytest.mark.parametrize("terms,model_paid,allowed", [
    ("Paid ROM", False, False),
    ("Donate to unlock", False, False),
    ("Optional donations welcome", True, True),
    ("Not a paid ROM", True, True),
])
def test_access_through_outbox(queue, terms, model_paid, allowed):
    run, db, calls, replies = queue
    replies.append(dict(FACTS, paid=model_paid))
    report = run(_base_msg("channel_a", 10, TEXT + "\n" + terms))
    assert report["outbox_new_operations"] == int(allowed)
    with closing(EvidenceStore(db)) as store:
        assert len(store.query("SELECT * FROM tg_publish_outbox")) == int(allowed)


def test_cache_and_targeted_withdrawal(queue):
    run, db, calls, replies = queue
    replies.append(FACTS)
    report = run(*[_base_msg(ch, 10, TEXT) for ch in ("channel_a", "channel_b")])
    assert report["counts"]["outbox_added"] == 2
    assert report["counts"]["extraction_cache_hits"] == 1
    assert report["token_usage"]["total_tokens"] == 70
    report = run(_base_msg("channel_c", 10, TEXT), now=120)
    assert report["counts"]["extraction_cache_hits"] == 1
    assert report["counts"]["outbox_added"] == 1
    assert len(calls) == 1

    with closing(EvidenceStore(db)) as store:
        for row in store.query("SELECT * FROM tg_publish_outbox"):
            url = json.loads(row["payload_json"])["package"]["tg_post_url"]
            store.execute("UPDATE tg_publish_outbox SET status='done' WHERE id=?", (row["id"],))
            store.execute(
                "INSERT INTO tg_publish_ledger (resource_key, public_token, device_codename, "
                "target_post_url, revision_id, payload_hash, status, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'h1', 'active', 130)",
                (row["resource_key"], row["public_token"], row["device_codename"], url, row["revision_id"]),
            )

    replies.append(dict(FACTS, release=False, withdrawn=True))
    report = run(_base_msg("channel_a", 20, "Build withdrawn due to bootloop!",
                           reply_to_post_url="https://t.me/channel_a/10", reply_to_msg_id=10), now=140)
    assert report["counts"]["outbox_withdrawn"] == 1
    with closing(EvidenceStore(db)) as store:
        rows = store.query("SELECT resource_key FROM tg_publish_outbox WHERE op_type='WITHDRAW'")
        assert [r["resource_key"] for r in rows] == ["garnet|https://t.me/channel_a/10"]


@pytest.mark.parametrize("status", [401, 429, 503])
def test_failure_retries_without_cache_or_fallback(queue, status):
    run, db, calls, replies = queue
    replies.append(status)
    with pytest.raises(TransientLLMError):
        run(_base_msg("channel_a", 10, TEXT), _base_msg("channel_b", 10, TEXT))
    assert len(calls) == 1
    with closing(EvidenceStore(db)) as store:
        rows = store.query("SELECT status FROM tg_cleaning_queue")
        assert [r["status"] for r in rows] == ["retry_wait", "retry_wait"]
        assert not store.query("SELECT * FROM tg_extraction_ledger")
        assert not store.query("SELECT * FROM tg_publish_outbox")


def test_second_pass_counts_toward_budget(queue):
    run, db, calls, replies = queue
    replies.extend([dict(FACTS, withdrawn=None), FACTS])
    report = run(_base_msg("channel_a", 10, TEXT), max_llm_calls=2)
    assert report["counts"]["qwen_requests"] == len(calls) == 2
    assert report["token_usage"]["total_tokens"] == 140
    assert report["outbox_new_operations"] == 1


def test_dry_run_does_not_consume_queue_or_prime_cache(queue):
    run, db, calls, replies = queue
    replies.extend([FACTS, FACTS])
    preview = run(_base_msg("channel_a", 10, TEXT), dry_run=True)
    assert preview["counts"]["outbox_would_enqueue"] == 1
    with closing(EvidenceStore(db)) as store:
        assert store.query("SELECT status FROM tg_cleaning_queue")[0]["status"] == "pending"
        assert not store.query("SELECT * FROM tg_extraction_ledger")
        assert not store.query("SELECT * FROM tg_publish_outbox")
    assert run(now=120)["outbox_new_operations"] == 1
    assert len(calls) == 2


def test_missing_key_never_uses_legacy_credentials(queue, monkeypatch):
    run, db, calls, replies = queue
    monkeypatch.delenv("DASHSCOPE_API_KEY")
    with pytest.raises(TransientLLMError):
        run(_base_msg("channel_a", 10, TEXT))
    assert not calls
    with closing(EvidenceStore(db)) as store:
        assert not store.query("SELECT * FROM tg_extraction_ledger")
        assert not store.query("SELECT * FROM tg_publish_outbox")


def test_verification_cannot_overrun_one_request(queue):
    run, db, calls, replies = queue
    replies.extend([dict(FACTS, withdrawn=None), FACTS])
    with pytest.raises(TransientLLMError):
        run(_base_msg("channel_a", 10, TEXT), max_llm_calls=1)
    assert len(calls) == 1
    with closing(EvidenceStore(db)) as store:
        assert store.query("SELECT status FROM tg_cleaning_queue")[0]["status"] == "retry_wait"
        assert not store.query("SELECT * FROM tg_extraction_ledger")
        assert not store.query("SELECT * FROM tg_publish_outbox")


def test_unstarted_posts_remain_due(queue):
    run, db, calls, replies = queue
    replies.extend([dict(FACTS, withdrawn=None), FACTS])
    report = run(_base_msg("channel_a", 10, TEXT),
                 _base_msg("channel_b", 10, TEXT + "\nAdditional notes"), max_llm_calls=2)
    assert len(calls) == report["counts"]["qwen_requests"] == 2
    with closing(EvidenceStore(db)) as store:
        rows = store.query("SELECT status FROM tg_cleaning_queue ORDER BY status")
        assert [r["status"] for r in rows] == ["done", "pending"]


def test_partial_throttle_keeps_paid_for_work(queue):
    run, db, calls, replies = queue
    replies.extend([FACTS, 429])
    with pytest.raises(TransientLLMError, match="rate_limited"):
        run(_base_msg("channel_a", 10, TEXT), _base_msg("channel_b", 11, TEXT + "\nNotes"))
    with closing(EvidenceStore(db)) as store:
        assert len(store.query("SELECT * FROM tg_extraction_ledger")) == 1
        assert len(store.query("SELECT * FROM tg_publish_outbox")) == 1
        assert len(store.query("SELECT * FROM tg_cleaning_queue WHERE status='retry_wait'")) == 1


def test_unconfirmed_withdrawal_cannot_publish_or_remove(queue):
    run, db, calls, replies = queue
    replies.append(dict(FACTS, withdrawn=True))
    report = run(_base_msg("channel_a", 10, TEXT + "\nShould this build be withdrawn?"))
    assert report["counts"]["layer3_withdrawal_review"] == 1
    assert report["outbox_new_operations"] == 0


def test_profile_change_isolates_cache(queue):
    run, db, calls, replies = queue
    replies.extend([FACTS, FACTS])
    run(_base_msg("channel_a", 10, TEXT))
    run(_base_msg("channel_b", 10, TEXT), now=120, channel_profiles={"channel_b": "garnet"})
    assert len(calls) == 2


def test_invalid_response_stops_per_revision_for_duplicate_posts(queue):
    run, db, calls, replies = queue
    messages = [_base_msg(ch, 10, TEXT) for ch in ("channel_a", "channel_b")]
    for now in (110, 1110, 2110):
        replies.extend([{}, {}])
        with pytest.raises(TransientLLMError, match="invalid_response"):
            run(*messages, now=now)
    assert len(calls) == 6

    with closing(EvidenceStore(db)) as store:
        assert store.query("SELECT status,attempts FROM tg_cleaning_queue") == [
            {"status": "qwen_response_review", "attempts": 3},
            {"status": "qwen_response_review", "attempts": 3},
        ]
        assert store.query("SELECT DISTINCT process_status FROM tg_raw_messages") == [
            {"process_status": "qwen_response_review"},
        ]
        assert not store.fetch_due_cleaning_batch(now=4000)
        assert not store.fetch_backlog_batch()
        assert not store.query("SELECT * FROM tg_extraction_ledger")
        assert not store.query("SELECT * FROM tg_publish_outbox")
        # The production workflow only self-dispatches if pending rows remain.
        assert store.query("SELECT count(*) AS n FROM tg_cleaning_queue WHERE status='pending'") == [{"n": 0}]

    replies.append(dict(FACTS, version="v1.4"))
    edited = _base_msg("channel_a", 10, TEXT.replace("v1.3", "v1.4"))
    assert run(edited, messages[1], now=4100)["counts"]["posts_publishable"] == 1
    assert len(calls) == 7
    with closing(EvidenceStore(db)) as store:
        assert [r["status"] for r in store.query("SELECT status FROM tg_cleaning_queue ORDER BY post_key")] == [
            "done", "qwen_response_review",
        ]


def test_transport_failure_interrupts_invalid_streak(queue):
    run, db, calls, replies = queue
    msg = _base_msg("channel_a", 10, TEXT)
    for step, reply in enumerate(({}, {}, 503, {}, {})):
        replies.extend([reply, reply] if isinstance(reply, dict) else [reply])
        with pytest.raises(TransientLLMError):
            run(msg, now=110 + step * 1000)
    with closing(EvidenceStore(db)) as store:
        assert store.query("SELECT status,attempts FROM tg_cleaning_queue") == [
            {"status": "retry_wait", "attempts": 5},
        ]
        assert store.query("SELECT streak FROM tg_qwen_invalid_response") == [{"streak": 2}]


def test_snapshot_replay_preserves_review_until_new_revision(tmp_path):
    shard_path = tmp_path / "old-worker.sqlite"
    with closing(EvidenceStore(shard_path)) as worker, closing(EvidenceStore(tmp_path / "clean.sqlite")) as clean:
        # Older shards have the same queue and raw schema without the new streak table.
        worker.execute("DROP TABLE tg_qwen_invalid_response")
        msg = _base_msg("channel_a", 10, TEXT)
        first = worker.ingest_message(msg, now=10)
        clean.sync_raw_and_queue_from_snapshot(shard_path)
        args = (first["post_key"], first["content_revision_hash"], first["content_revision_no"])
        for now, expected in ((11, "retry_wait"), (12, "retry_wait"), (13, "qwen_response_review")):
            assert clean.mark_qwen_invalid_response(*args, cooldown_seconds=0, now=now) == expected
        worker.ingest_message(msg, now=14)
        clean.sync_raw_and_queue_from_snapshot(shard_path)
        assert not clean.fetch_due_cleaning_batch(now=15)
        assert clean.mark_qwen_invalid_response(*args, cooldown_seconds=0, now=16) == "stale_response"

        worker.ingest_message(dict(msg, text=TEXT.replace("v1.3", "v1.4")), now=17)
        clean.sync_raw_and_queue_from_snapshot(shard_path)
        assert clean.mark_qwen_invalid_response(*args, cooldown_seconds=0, now=18) == "stale_response"
        row, = clean.fetch_due_cleaning_batch(now=18)
        assert clean.mark_qwen_invalid_response(
            row["post_key"], row["content_revision_hash"], row["content_revision_no"],
            cooldown_seconds=0, now=19,
        ) == "retry_wait"
        assert clean.query("SELECT streak FROM tg_qwen_invalid_response") == [{"streak": 1}]


def test_invalid_response_moves_backlog_to_bounded_queue(tmp_path):
    with closing(EvidenceStore(tmp_path / "clean.sqlite")) as store:
        row = store.ingest_message(_base_msg("channel_a", 10, TEXT), now=10,
                                   enqueue_for_cleaning=False, initial_status="uncleaned_backlog")
        assert store.fetch_backlog_batch()
        assert not store.fetch_due_cleaning_batch(now=11)
        assert store.mark_qwen_invalid_response(
            row["post_key"], row["content_revision_hash"], row["content_revision_no"],
            cooldown_seconds=900, now=11,
        ) == "retry_wait"
        assert not store.fetch_backlog_batch()
        assert not store.fetch_due_cleaning_batch(now=910)
        assert len(store.fetch_due_cleaning_batch(now=911)) == 1


@pytest.mark.parametrize("reason,reply,expected_calls,metered", [
    ("provider_json", httpx.Response(200, text="test-private-body"), 1, 0),
    ("provider_envelope", httpx.Response(200, json={"provider": "test-private-body"}), 1, 0),
    ("provider_usage", httpx.Response(200, json={"usage": {"prompt_tokens": "test-private-body"}}), 1, 0),
    ("provider_envelope", httpx.Response(200, json={
        "usage": {"prompt_tokens": 50, "completion_tokens": 20}, "choices": [],
    }), 1, 1),
    ("finish_length", "length", 1, 1),
    ("finish_other", "test-private-body", 1, 1),
    ("unexpected_reasoning", None, 1, 1),
    ("model_json", httpx.Response(200, json={
        "usage": {"prompt_tokens": 50, "completion_tokens": 20},
        "choices": [{"finish_reason": "stop", "message": {"content": "test-private-body"}}],
    }), 1, 1),
    ("model_schema", {"private": "test-private-body"}, 2, 2),
    ("model_selection", dict(FACTS, targets="test-private-body"), 1, 1),
])
def test_invalid_response_reason_is_aggregate_and_preserves_retry(
    queue, reason, reply, expected_calls, metered,
):
    run, db, calls, replies = queue
    if reply is None or isinstance(reply, str):
        message = {"content": json.dumps(FACTS)}
        if reply is None:
            message["reasoning_content"] = "test-private-body"
        reply = httpx.Response(200, json={
            "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            "choices": [{"finish_reason": reply or "stop", "message": message}],
        })
    replies.extend([reply] * expected_calls)
    with pytest.raises(TransientLLMError, match="invalid_response"):
        run(_base_msg("channel_a", 10, TEXT))
    assert len(calls) == expected_calls
    serialized = (db.parents[2] / "v2-clean-latest.json").read_text()
    assert "test-private-body" not in serialized
    report = json.loads(serialized)
    assert {key: value for key, value in report["counts"].items()
            if key.startswith("qwen_invalid_response_")} == {f"qwen_invalid_response_{reason}": 1}
    assert report["billing"].get("realtime_requests", 0) == metered
    assert report["token_usage"].get("total_tokens", 0) == 70 * metered
    with closing(EvidenceStore(db)) as store:
        assert store.query("SELECT status, attempts, last_error FROM tg_cleaning_queue") == [
            {"status": "retry_wait", "attempts": 1, "last_error": "invalid_response"},
        ]
        assert not store.query("SELECT * FROM tg_extraction_ledger")
        assert not store.query("SELECT * FROM tg_publish_outbox")


@pytest.mark.parametrize('flag',['stock','paid','withdrawn','gsi'])
def test_schema_retry_never_reverses_protected_flag(queue,monkeypatch,flag):
    monkeypatch.setattr('fmr_tg_scanner.qwen_only.shape.quota',lambda:3)
    run, db, calls, replies=queue
    reply=dict(FACTS,release=None,**{flag:True})
    replies.extend([reply,reply])
    for ts in (110,1011):
        with pytest.raises(TransientLLMError,match='invalid_response'):
            run(_base_msg('channel_a',10,TEXT),now=ts)
    assert len(calls)==2
    assert '无论主包类别' not in calls[0]['messages'][0]['content']
    assert '无论主包类别' not in calls[1]['messages'][0]['content']
    report=json.loads((db.parents[2]/'v2-clean-latest.json').read_text())
    assert report['counts']['qwen_schema_release_null']==1
    assert report['counts']['qwen_schema_protected_signal']==1
    assert not report['outbox_new_operations']
    with closing(EvidenceStore(db)) as store:
        assert not store.query('select * from tg_publish_outbox')
        assert store.query('select attempts from tg_cleaning_queue')[0]['attempts']==2


def test_fixed_schema_detail_names_no_raw_values():
    from fmr_tg_scanner.qwen_only.runner import schema_details
    assert schema_details(['private'])==['not_object']
    row=dict(FACTS,release='private',withdrawn=None)
    del row['gsi']
    assert schema_details(row)==['release_type','withdrawn_null','gsi_missing']


def test_shape_per_cycle_and_sha(queue,monkeypatch,tmp_path):
    from fmr_tg_scanner.qwen_only import shape
    path=tmp_path/'shape.json'
    monkeypatch.setattr(shape,'POLICY',path)
    monkeypatch.setenv('GITHUB_SHA','a'*40)
    for policy,want in [(None,0),({},0),({'mode':'full','sha':'b'*40},0),
                        ({'sha':'a'*40,'mode':'full'},None),({'sha':'a'*40,'mode':'pilot'},3)]:
        path.write_text(json.dumps(policy))
        assert shape.quota()==want
    run, db, calls, replies=queue
    replies.extend([FACTS]*4)
    report=run(*[_base_msg('channel_a',i,TEXT+f'\nChange {i}') for i in range(10,14)])
    assert report['counts']['qwen_shape_selected']==3
    assert len(calls)==4
    assert sum('无论主包类别' in body['messages'][0]['content'] for body in calls)==0


def test_paired_limits_and_no_raw_output(queue,monkeypatch,capsys):
    from fmr_tg_scanner.qwen_only import paired
    from fmr_tg_scanner.attributed_extractor import normalize_stored_message
    from contextlib import nullcontext
    from types import SimpleNamespace
    run,db,calls,replies=queue
    lookup=paired.DeviceLookupIndex({'garnet':['Redmi Note 13 Pro']})
    msg=normalize_stored_message(dict(channel_username='exampledev',msg_id=1,text=TEXT+'\nprivate-text'))
    original_sample=paired.sample
    monkeypatch.setattr(paired,'sample',lambda root,offset:(lookup,lambda m:None,[('control',msg)]*2))
    monkeypatch.setattr(paired,'LIMIT',2)
    monkeypatch.setattr(paired,'cycle',lambda *args:nullcontext(SimpleNamespace(
        counters={'clean_llm':{'requests':2,'download_bytes':300}})))
    replies.extend([FACTS]*4)
    paired.compare(db.parents[2],0)
    assert ['无论主包类别' in body['messages'][0]['content'] for body in calls]==[False,False]
    output=capsys.readouterr().out
    assert 'paired_total' in output and 'private-text' not in output and 'exampledev' not in output
    assert not paired.within_limit(dict(msg,raw_text='字'*14000),lookup,None)
    with pytest.raises(ValueError):
        original_sample(db,2)


@pytest.mark.parametrize('second,expected',[
    (dict(FACTS,gsi=True),'done'),
    (dict(FACTS,gsi=True,withdrawn=None),'qwen_response_review'),
    (dict(FACTS,gsi=True,withdrawn=True),'qwen_response_review'),
    (dict(FACTS,gsi=True,release=False),'qwen_response_review'),
    (dict(FACTS,gsi=True,paid=True),'qwen_response_review'),
    (dict(FACTS),'qwen_response_review'),
])
def test_confirmation_no_ledger_or_outbox(queue,monkeypatch,second,expected):
    monkeypatch.setattr('fmr_tg_scanner.qwen_only.shape.quota',lambda:3)
    run,db,calls,replies=queue
    replies.extend([dict(FACTS,gsi=True,withdrawn=None),second])
    if expected=='done':
        run(_base_msg('channel_a',10,TEXT))
    else:
        with pytest.raises(TransientLLMError,match='invalid_response'):
            run(_base_msg('channel_a',10,TEXT))
    report=json.loads((db.parents[2]/'v2-clean-latest.json').read_text())
    assert report['counts']['qwen_confirmation_'+expected]==1
    assert report['counts']['qwen_schema_checks']==1
    assert report['billing']['realtime_requests']==2
    assert report['token_usage']['total_tokens']==140
    assert len(calls)==2 and '无论主包类别' in calls[1]['messages'][0]['content']
    with closing(EvidenceStore(db)) as store:
        assert not store.query('select * from tg_publish_outbox')
        assert not store.query('select * from tg_extraction_ledger')
        assert store.query('select status from tg_cleaning_queue')[0]['status']==expected
        assert store.query('select process_status from tg_raw_messages')[0]['process_status']==(
            'excluded_non_core_resource' if expected=='done' else expected)


def test_confirmation_rejects_stale_and_bad_outcome(queue):
    _,db,_,_=queue
    with closing(EvidenceStore(db)) as store:
        store.ingest_message(_base_msg('channel_a',10,TEXT))
        row=store.query('select * from tg_raw_messages')[0]
        args=row['post_key'],row['content_revision_hash'],row['content_revision_no']
        with pytest.raises(ValueError):
            store.finish_qwen_confirmation(*args,'eligible',now=1)
        store.ingest_message(_base_msg('channel_a',10,TEXT+' edited'))
        assert store.finish_qwen_confirmation(*args,'excluded_paid_resource',now=2)=='stale_response'
        assert store.query('select status,attempts from tg_cleaning_queue')==[dict(status='pending',attempts=0)]


def test_confirmation_rate_limit_and_usage(queue,monkeypatch):
    monkeypatch.setattr('fmr_tg_scanner.qwen_only.shape.quota',lambda:3)
    run,db,calls,replies=queue
    replies.extend([dict(FACTS,gsi=True,withdrawn=None),429])
    with pytest.raises(TransientLLMError,match='rate_limited'):
        run(_base_msg('channel_a',10,TEXT))
    assert len(calls)==2
    report=json.loads((db.parents[2]/'v2-clean-latest.json').read_text())
    assert report['billing']['realtime_requests']==1
    assert report['token_usage']['total_tokens']==70
    assert report['counts']['qwen_requests']==2
    with closing(EvidenceStore(db)) as store:
        assert store.query('select status from tg_cleaning_queue')[0]['status']=='retry_wait'


def test_confirmation_preserves_single_request_budget(queue,monkeypatch):
    monkeypatch.setattr('fmr_tg_scanner.qwen_only.shape.quota',lambda:3)
    run,db,calls,replies=queue
    replies.extend([dict(FACTS,gsi=True,withdrawn=None)])
    with pytest.raises(TransientLLMError,match='invalid_response'):
        run(_base_msg('channel_a',10,TEXT),max_llm_calls=1)
    assert len(calls)==1
    with closing(EvidenceStore(db)) as store:
        assert store.query('select status from tg_cleaning_queue')[0]['status']=='retry_wait'


def test_duplicate_cache_key_cannot_confirm_for_two_posts(queue,monkeypatch):
    from fmr_tg_scanner.qwen_only.runner import QwenClient
    monkeypatch.setattr('fmr_tg_scanner.qwen_only.shape.quota',lambda:3)
    monkeypatch.setattr(QwenClient,'cache_key',lambda *args:'duplicate')
    run,db,calls,replies=queue
    replies.extend([dict(FACTS,gsi=True,withdrawn=None)])
    with pytest.raises(TransientLLMError,match='invalid_response'):
        run(*[_base_msg(ch,10,TEXT) for ch in ('channel_a','channel_b')])
    assert len(calls)==1
    with closing(EvidenceStore(db)) as store:
        assert store.query('select status from tg_cleaning_queue')==[{'status':'retry_wait'}]*2


@pytest.mark.parametrize('flag',['stock','paid','gsi'])
def test_protected_signal_changing_to_open_never_publishes(queue,monkeypatch,flag):
    monkeypatch.setattr('fmr_tg_scanner.qwen_only.shape.quota',lambda:3)
    run,db,calls,replies=queue
    replies.extend([dict(FACTS,withdrawn=None,**{flag:True}),FACTS])
    with pytest.raises(TransientLLMError,match='invalid_response'):
        run(_base_msg('channel_a',10,TEXT))
    assert len(calls)==2
    with closing(EvidenceStore(db)) as store:
        assert store.query('select status from tg_cleaning_queue')==[{'status':'qwen_response_review'}]
        assert not store.query('select * from tg_publish_outbox')
