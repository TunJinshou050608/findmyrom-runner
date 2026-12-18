import json
import sqlite3
from contextlib import closing

import httpx
import pytest

from test_qwen_batch_api import wire
from test_qwen_queue import queue, TEXT, FACTS, _base_msg, TransientLLMError


def msg(i=1, suffix=''):
    return _base_msg("channel_a", i, TEXT+suffix)


def output(key, facts=FACTS):
    return dict(custom_id=key, response=dict(status_code=200, body=dict(
        choices=[dict(finish_reason='stop', message=dict(content=json.dumps(facts)))],
        usage=dict(prompt_tokens=500, completion_tokens=100))))


def finish(rows, state='completed'):
    return [dict(id='job',input_file_id='file',status=state,output_file_id='result'),
            httpx.Response(200,content='\n'.join(json.dumps(row) for row in rows).encode()),
            {'deleted':True}, {'deleted':True}]


def uploaded(request):
    return [json.loads(line) for line in request.content.splitlines() if line.startswith(b'{')]


@pytest.fixture
def batch(queue, wire, monkeypatch):
    monkeypatch.setenv('FMR_QWEN_MODE','batch')
    replies, calls = wire
    replies.extend([{'id':'file'},{'id':'job'}])
    return queue[0], replies, calls


def test_reverse_order_repeated_poll_and_realtime_drain(batch, queue, monkeypatch):
    run, replies, calls = batch
    report = run(msg(),msg(2,'\nPaid ROM'), _base_msg('channel_b', 10, TEXT))
    assert report['counts']['batch_submitted']==2
    assert report['outbox_new_operations']==0
    lines=uploaded(calls[0])
    assert len(lines)==2 and all(line['body']['enable_thinking'] is False for line in lines)
    assert all(line['url']=='/v1/chat/completions' and line['method']=='POST' for line in lines)
    keys=[line['custom_id'] for line in lines]
    assert len(set(keys))==2
    replies.append(dict(id='job',input_file_id='file',status='in_progress'))
    monkeypatch.setenv('FMR_QWEN_MODE','realtime')
    queue[3].append(FACTS)
    report=run(msg(3,'\nNew'),now=120)
    assert report['counts']['batch_waiting']==3
    assert report['counts']['outbox_added']==1
    assert len(queue[2])==1
    replies.extend(finish([output(k) for k in reversed(keys)]))
    report=run(now=130)
    assert report['counts']['outbox_added']==2
    assert report['counts']['layer3_excluded_paid_resource']==1
    assert report['billing']['estimated_nano_cny']==180000
    assert report['billing']['max_input_tokens']==500
    assert report['token_usage']['total_tokens']==1200
    assert not replies and len(queue[2])==1
    assert run(now=140)['status']=='idle_no_due_items'


def test_edit_ignores_stale_result(batch):
    run, replies, calls=batch
    run(msg())
    key=uploaded(calls[0])[0]['custom_id']
    replies.extend(finish([output(key)])+[{'id':'next'},{'id':'nextjob'}])
    report=run(msg(1,'\nPaid ROM'),now=120)
    assert report['outbox_new_operations']==0
    assert report['counts']['batch_submitted']==1
    assert uploaded(calls[-2])[0]['custom_id']!=key


@pytest.mark.parametrize('next_mode',['batch','realtime'])
def test_verification_only_once(batch, queue, monkeypatch, next_mode):
    run,replies,calls=batch
    run(msg())
    line=uploaded(calls[0])[0]
    key=line['custom_id']
    replies.extend(finish([output(key,dict(FACTS,withdrawn=None))]))
    monkeypatch.setenv('FMR_QWEN_MODE',next_mode)
    if next_mode=='batch':
        replies.extend([{'id':'next'},{'id':'nextjob'}])
        report=run(now=120)
        assert report['counts']['batch_verifications']==1
        second=uploaded(calls[-2])[0]['body']
        replies.extend(finish([output(key)]))
        replies[0].update(id='nextjob',input_file_id='next')
        assert run(now=130)['outbox_new_operations']==1
    else:
        queue[3].append(FACTS)
        assert run(now=120)['outbox_new_operations']==1
        second,=queue[2]
    assert second['messages'][0]['content'].startswith(line['body']['messages'][0]['content'])
    assert len(second['messages'][0]['content'])>len(line['body']['messages'][0]['content'])


def test_unknown_creation_reconciles_without_new_post(batch):
    run,replies,calls=batch
    replies[-1]=httpx.ReadTimeout('test')
    with pytest.raises(TransientLLMError):
        run(msg())
    tag=json.loads(calls[1].content)['metadata']['fmr']
    key=uploaded(calls[0])[0]['custom_id']
    replies.extend([dict(data=[dict(id='job',input_file_id='file',metadata=dict(fmr=tag))])]+finish([output(key)]))
    assert run(now=120)['outbox_new_operations']==1
    assert sum(c.method=='POST' for c in calls)==2


def test_partial_expiry_retries_only_missing(batch):
    run,replies,calls=batch
    run(msg(),msg(2,'\nnew'))
    a,b=uploaded(calls[0])
    replies.extend(finish([output(a['custom_id'])],state='expired'))
    report=run(now=120)
    assert report['counts']['batch_failed_rows']==1
    assert report['outbox_new_operations']==1
    replies.extend([{'id':'next'},{'id':'nextjob'}])
    assert run(now=1100)['counts']['batch_submitted']==1
    assert uploaded(calls[-2])==[b]


def test_no_ambiguous_mapping(batch):
    run,replies,calls=batch
    run(msg())
    record=output(uploaded(calls[0])[0]['custom_id'])
    replies.extend(finish([record,record]))
    with pytest.raises(TransientLLMError,match='duplicate'):
        run(now=120)
    assert len(calls)==4


def test_preview_and_oversize(batch, queue):
    run,replies,calls=batch
    assert run(msg(),dry_run=True)['counts']['batch_would_submit']==1
    assert not calls
    report=run(msg(2,'\n'+'字'*8500),now=120)
    assert report['counts']['qwen_input_review']==1
    assert len(uploaded(calls[0]))==1
    with closing(sqlite3.connect(queue[1])) as db:
        assert db.execute('SELECT count(*) FROM tg_publish_outbox').fetchone()[0]==0


def test_synthetic_batch_is_separate(wire, tmp_path, monkeypatch, capsys):
    from fmr_tg_scanner.qwen_only.smoke import smoke
    monkeypatch.setenv("DASHSCOPE_API_KEY","sk-test")
    monkeypatch.setenv("FMR_QWEN_MODE","batch")
    monkeypatch.setenv("FMR_TRAFFIC_DIR",str(tmp_path))
    monkeypatch.delenv("FMR_TRAFFIC_PIN",raising=False)
    replies, calls=wire
    replies.extend([{'id':'file'},{'id':'job'}])
    smoke(tmp_path)
    assert '"synthetic": "pending"' in capsys.readouterr().out
    replies.extend(finish([output(uploaded(calls[0])[0]['custom_id'])]))
    smoke(tmp_path)
    assert '"synthetic": "passed"' in capsys.readouterr().out
    assert not (tmp_path/'clean').exists()


def test_realtime_result_reused_when_switching_to_batch(queue, wire, monkeypatch):
    run, _, calls, replies=queue
    replies.append(FACTS)
    assert run(msg())['billing']['realtime_requests']==1
    monkeypatch.setenv("FMR_QWEN_MODE","batch")
    report=run(_base_msg('channel_b', 2, TEXT),now=120)
    assert report['counts']['extraction_cache_hits']==1
    assert not wire[1] and len(calls)==1
    monkeypatch.setenv("FMR_QWEN_MODE","unexpected")
    with pytest.raises(ValueError,match='FMR_QWEN_MODE'):
        run(msg(3))


def test_create_rejected_releases_slot(batch, queue, monkeypatch):
    run, replies, calls = batch
    replies[1:] = [httpx.Response(403), {'deleted':True}]
    with pytest.raises(TransientLLMError,match='batch_http_403'):
        run(msg())
    monkeypatch.setenv("FMR_QWEN_MODE","realtime")
    queue[3].append(FACTS)
    assert run(now=120)['outbox_new_operations']==1
    assert calls[-1].method=='DELETE'


def test_uncertain_job_blocks_only_its_own_messages(batch, queue, monkeypatch):
    run, replies, calls = batch
    replies[-1]=httpx.ReadTimeout('test')
    with pytest.raises(TransientLLMError):
        run(msg())
    replies.append(dict(data=[]))
    monkeypatch.setenv("FMR_QWEN_MODE","realtime")
    queue[3].append(FACTS)
    report=run(msg(2,'\nfresh'),now=120)
    assert report['counts']['batch_reconcile_pending']==1
    assert report['counts']['batch_waiting']==1
    assert report['outbox_new_operations']==1
    assert len(queue[2])==1


def test_forwarded_messages_do_not_block_new_work_or_charge_preview(batch, queue, monkeypatch):
    run,replies,calls=batch
    run(*[_base_msg('channel_a',i,TEXT) for i in range(1,9)])
    monkeypatch.setenv('FMR_QWEN_MODE','realtime')
    preview=run(now=115,queue_limit=2,dry_run=True)
    assert preview['counts']['batch_waiting']==8
    assert not queue[2] and len(calls)==2
    replies.append(dict(id='job',input_file_id='file',status='in_progress'))
    queue[3].append(FACTS)
    report=run(msg(9,'\nfresh'),now=120,queue_limit=2)
    assert report['counts']['batch_waiting']==8
    assert report['outbox_new_operations']==1


def withdrawal():
    return _base_msg('channel_a', 20, 'Build withdrawn due to bootloop!',
                     reply_to_post_url='https://t.me/channel_a/1', reply_to_msg_id=1)


def test_withdrawal_before_delayed_batch_completion(batch,queue,monkeypatch):
    run, replies, calls = batch
    run(msg(),_base_msg('channel_b', 1, TEXT))
    key = uploaded(calls[0])[0]['custom_id']
    monkeypatch.setenv('FMR_QWEN_MODE','realtime')
    replies.append(dict(id='job',input_file_id='file',status='in_progress'))
    queue[3].append(dict(FACTS,release=False,withdrawn=True))
    run(withdrawal(),now=120)
    replies.extend(finish([output(key)]))
    run(now=130)
    with closing(sqlite3.connect(queue[1])) as db:
        rows = db.execute("SELECT resource_key FROM tg_publish_outbox WHERE status='pending'").fetchall()
        assert rows == [('garnet|https://t.me/channel_b/1',)]


def test_withdrawal_after_batch_before_publication(batch, queue, monkeypatch):
    run, replies, calls = batch
    run(msg())
    replies.extend(finish([output(uploaded(calls[0])[0]['custom_id'])]))
    assert run(now=120)['outbox_new_operations']==1
    monkeypatch.setenv('FMR_QWEN_MODE','realtime')
    queue[3].append(dict(FACTS,release=False,withdrawn=True))
    run(withdrawal(),now=130)
    with closing(sqlite3.connect(queue[1])) as db:
        assert not db.execute("SELECT * FROM tg_publish_outbox WHERE status='pending'").fetchall()


def test_pending_withdrawal_reply_defers_publisher_until_confirmation(batch, queue):
    from fmr_tg_scanner.explicit_publisher import publish_explicit_outbox
    from fmr_tg_scanner.evidence_store import EvidenceStore
    run, replies, calls = batch
    run(msg())
    replies.extend(finish([output(uploaded(calls[0])[0]['custom_id'])]))
    replies.extend([{'id':'next'},{'id':'nextjob'}])
    assert run(withdrawal(),now=120)['outbox_new_operations']==1
    with closing(EvidenceStore(queue[1])) as store:
        assert publish_explicit_outbox(store,None,'')['operations_processed']==0
        assert store.query("SELECT status FROM tg_publish_outbox")[0]['status']=='pending'
    key = uploaded(calls[-2])[0]['custom_id']
    replies.extend(finish([output(key, dict(FACTS,release=False,withdrawn=True))]))
    replies[0].update(id='nextjob',input_file_id='next')
    run(now=130)
    with closing(EvidenceStore(queue[1])) as store:
        assert store.query("SELECT status FROM tg_publish_outbox")[0]['status']=='superseded'


def test_same_batch_withdrawal_precedes_add_and_allows_new_revision(batch,queue,monkeypatch):
    run, replies, calls = batch
    run(msg(),withdrawal())
    lines=uploaded(calls[0])
    replies.extend(finish([output(line['custom_id'],dict(FACTS,release=False,withdrawn=True)
                                  if 'bootloop' in str(line['body']) else FACTS) for line in lines]))
    assert run(now=120)['outbox_new_operations']==0
    monkeypatch.setenv('FMR_QWEN_MODE','realtime')
    queue[3].append(FACTS)
    assert run(msg(1,'\nReissued new build'),now=130)['outbox_new_operations']==1


def test_new_submission_failure_does_not_block_old_receipts(batch,queue):
    run,replies,calls=batch
    run(msg())
    replies.extend(finish([output(uploaded(calls[0])[0]['custom_id'])]))
    replies.append(httpx.Response(503))
    with pytest.raises(TransientLLMError,match='batch_http_503'):
        run(msg(2,'\nNew'),now=120)
    with closing(sqlite3.connect(queue[1])) as db:
        assert db.execute("SELECT resource_key FROM tg_publish_outbox WHERE status='pending'").fetchall()==[
            ('garnet|https://t.me/channel_a/1',)]


def test_late_withdrawal_does_not_cancel_reissued_revision(batch,queue,monkeypatch):
    run, replies, calls = batch
    run(msg(),withdrawal())
    lines=uploaded(calls[0])
    replies.extend(finish([output(line['custom_id'],dict(FACTS,release=False,withdrawn=True)
                                  if 'bootloop' in str(line['body']) else FACTS) for line in lines]))
    monkeypatch.setenv('FMR_QWEN_MODE','realtime')
    queue[3].append(FACTS)
    report=run(msg(1,'\nReissued fixed build'),now=120)
    assert report['counts']['withdrawal_target_changed']==1
    assert report['outbox_new_operations']==1
