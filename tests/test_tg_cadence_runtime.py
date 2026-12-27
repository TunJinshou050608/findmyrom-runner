import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
import httpx
import pytest
from fmr_tg_scanner import cadence as c
from fmr_tg_scanner.local_runtime import lock
from fmr_tg_scanner.runtime_status import record_business_success, record_business_failure
from fmr_tg_scanner.search_http import SearchHTTP, SearchTransportError, retry_seconds
from fmr_tg_scanner.search_store import SearchStore


@pytest.fixture
def ready(tmp_path,monkeypatch):
    monkeypatch.setattr(c,'POLICY',tmp_path/'policy')
    monkeypatch.setenv('GITHUB_SHA','a'*40)
    monkeypatch.setenv('GH_WORKFLOW_TOKEN','fake')
    monkeypatch.setenv('GITHUB_REPOSITORY','test/example')
    c.POLICY.write_text(json.dumps(dict(sha='a'*40,mode='pilot')))
    (tmp_path/'initialized.json').write_text('{}')
    record_business_success(tmp_path,'clean',has_new_items=False,now=1000)
    (tmp_path/'v2-clean-latest.json').write_text(json.dumps(dict(
        status='idle_no_due_items',qwen_mode='realtime',dry_run=False,counts={},
        completed_at=datetime.fromtimestamp(1000,timezone.utc).isoformat())))
    monkeypatch.setattr(c,'measure',lambda *_: dict(conflicting_ties=0,distinct_due_or_unsynced=2))
    return tmp_path


def test_one_pilot_then_no_replay_even_if_reply_lost(ready):
    calls=[]
    def lost(*args):
        calls.append(args)
        raise TimeoutError()
    assert c.wake(ready,2799,'pilot',lost)=='recent'
    with pytest.raises(TimeoutError):c.wake(ready,2800,'pilot',lost)
    assert c.wake(ready,10000,'pilot',lost)=='reserved'
    assert calls==[('telegram_clean.yml',dict(max_calls='5',duration='1',queue_limit='5',
                                              backlog_limit='0',self_continue='false'))]


def test_concurrent_busy_stale_sha_and_gate(ready,monkeypatch):
    def fail(*a):pytest.fail('unexpected dispatch')
    with lock(ready,'cadence-wake'):
        c.tick(ready,0,0,fail)
    for worker,cycle in [(0,1),(1,0),(2,3),(3,6)]:
        c.tick(ready,worker,cycle,fail)
    monkeypatch.setenv('GITHUB_SHA','b'*40)
    assert c.rollout()=='off'
    assert c.wake(ready,3000,'pilot',fail)=='changed'
    c.POLICY.unlink()
    assert c.rollout()=='off'
    record_business_failure(ready,'clean','test')
    assert c.wake(ready,3000,'pilot',fail)=='paused'


def test_observe_conflict_and_idle(ready,monkeypatch):
    def fail(*a):pytest.fail('unexpected dispatch')
    assert c.wake(ready,3000,'observe',fail)=='would_dispatch'
    for ties,expected in [(0,'idle'),(1,'conflict')]:
        monkeypatch.setattr(c,'measure',lambda *_:dict(conflicting_ties=ties,distinct_due_or_unsynced=0))
        assert c.wake(ready,3000,'pilot',fail)==expected
    assert not (ready/'cadence-wake.json').exists()


@pytest.mark.parametrize('field,value',[('qwen_mode','batch'),('dry_run',True),
    ('status','qwen_paused'),('counts',{'batch_waiting':1}),('completed_at','2025-01-01T00:00:00+00:00')])
def test_do_not_resume_paused_or_ambiguous_report(ready,field,value):
    p=ready/'v2-clean-latest.json'
    p.write_text(json.dumps({**json.loads(p.read_text()),field:value}))
    assert not c.ready(ready,3000)


@pytest.mark.parametrize('worker,stage,expected', [('0','pilot',1),('3','pilot',3),('1','full',1),('0','observe',3)])
@pytest.mark.parametrize('code',[429,503])
def test_retry_after_same_endpoint(ready,monkeypatch,worker,stage,expected,code):
    monkeypatch.setenv('WORKER',worker)
    monkeypatch.setenv('FMR_TEST_NO_SLEEP','1')
    monkeypatch.setattr(c,'rollout',lambda:stage)
    db=SearchStore(ready/'test.sqlite')
    with closing(db),httpx.Client(transport=httpx.MockTransport(
            lambda r:httpx.Response(code,headers={'Retry-After':'4200'}))) as client:
        with closing(SearchHTTP(db,lambda _:None,client=client)) as http:
            with pytest.raises(SearchTransportError) as err:http.get('https://t.me/s/testchannel')
            assert err.value.category=='http_'+str(code)
            assert http.requests==expected
            assert err.value.retry_after==(4200 if expected==1 else 0)


def test_headers_and_bounded_categories(monkeypatch):
    monkeypatch.setattr(c.time,'time',lambda:0)
    assert retry_seconds('Thu, 01 Jan 1970 00:01:00 GMT')==61
    assert retry_seconds('bad')==0
    assert SearchTransportError('sensitive example').category=='transport'
    assert SearchTransportError('Non-metadata response').category=='content_type'


def test_full_cadence_and_continuation(ready,monkeypatch):
    monkeypatch.setattr(c,'rollout',lambda:'full')
    calls=[]
    def submit(*args):calls.append(args)
    assert c.continuation(ready,3000)==2
    assert c.wake(ready,3000,'full',submit)=='submitted'
    assert c.wake(ready,4799,'full',submit)=='reserved'
    assert c.wake(ready,4800,'full',submit)=='submitted'
    assert len(calls)==2 and calls[0][1]['self_continue']=='false'
    assert calls[0][1]['backlog_limit']=='0'


def test_inline_rollback_during_measure(ready,monkeypatch):
    def stop(*args):
        c.POLICY.unlink()
        return dict(conflicting_ties=0,distinct_due_or_unsynced=3)
    monkeypatch.setattr(c,'measure',stop)
    assert c.wake(ready,3000,'pilot',lambda *_:pytest.fail())=='changed'
    assert not (ready/'cadence-wake.json').exists()


def observe(store,url,modern,reply=None):
    msg=dict(channel_username='exampleupdates',msg_id=123,
             text='LineageOS 23 Android ROM release for alioth',reply_to_msg_id=reply,
             link_items=[dict(label='Download',url=url)] if url else [])
    store.ingest_message(msg,compare_snapshot=modern)
    package=dict(device_codename='alioth',delivery_type='telegram_message',
                 channel_username=msg['channel_username'],msg_id=msg['msg_id'])
    store.save(package,{'observed_text':msg['text']},'unknown','accepted',True,record_only=modern)
    return store.query('select * from tg_raw_messages')[0]


@pytest.mark.parametrize('modern',[False,True])
def test_link_only_change_across_real_clean_snapshots(tmp_path,modern):
    from fmr_tg_scanner.v2_cleaner import sync_workers_to_clean
    path=tmp_path/'workers/0/search-v3/search.sqlite'
    path.parent.mkdir(parents=True)
    with closing(SearchStore(path)) as store:
        first=observe(store,'https://example.org/a.zip',modern)
        sync_workers_to_clean(tmp_path,workers=1)
        same=observe(store,'https://example.org/a.zip',modern)
        assert (same['content_revision_no']==first['content_revision_no']) is modern
        edited=observe(store,'https://example.org/b.zip',modern)
        assert (edited['content_revision_hash']!=first['content_revision_hash']) is modern
        sync_workers_to_clean(tmp_path,workers=1)
        with closing(sqlite3.connect(tmp_path/'clean/search-v3/search.sqlite')) as db:
            links,rev=db.execute('select link_items_json,content_revision_hash from tg_raw_messages').fetchone()
            assert ('/b.zip' in links) is modern
            assert rev==db.execute('select content_revision_hash from tg_cleaning_queue').fetchone()[0]


@pytest.mark.parametrize('new_url,reply',[('https://example.org/b.zip',None),('',None),
                                       ('https://example.org/a.zip',7)])
def test_transition_no_review_replay_and_real_edit(tmp_path,new_url,reply):
    with closing(SearchStore(tmp_path/'s.sqlite')) as store:
        old=observe(store,'https://example.org/a.zip',False)
        store.execute("update tg_cleaning_queue set status='qwen_response_review',attempts=3")
        seen=observe(store,'https://example.org/a.zip',True)
        assert old['content_revision_no']==seen['content_revision_no']
        assert store.query('select status from tg_cleaning_queue')[0]['status']=='qwen_response_review'
        changed=observe(store,new_url,True,reply)
        again=observe(store,new_url,True,reply)
        assert changed['content_revision_hash']!=old['content_revision_hash']
        assert changed['content_revision_no']==again['content_revision_no']==old['content_revision_no']+1
        assert store.query('select status from tg_cleaning_queue')[0]['status']=='pending'


def test_only_same_project_and_failure_class_get_long_pause(tmp_path):
    from fmr_tg_scanner.search_engine import failure_schedule
    missing=SearchTransportError('HTTP 404')
    with closing(SearchStore(tmp_path/'queue.sqlite')) as store:
        store.enqueue('readme','abc',{'repository':'one/project'},6)
        for attempt,delay in enumerate([900,1800,43200]):
            task=store.due(['abc'])
            error,wait=failure_schedule(task,missing,True)
            assert wait==delay
            store.finish(task,delay=wait,error=error)
            store.enqueue('readme','abc',{'repository':'one/project'},5-attempt)
            assert not store.due(['abc'])
            store.execute("UPDATE tg_search_tasks SET next_at=0")
        task=store.due(['abc'])
        assert failure_schedule(task,SearchTransportError('HTTP 301'),True)[1]==7200
        assert failure_schedule(dict(task,kind='query'),missing,True)[1]==7200
        assert failure_schedule(task,missing,False)==('SearchTransportError',7200)
        assert failure_schedule(task,SearchTransportError('HTTP 429',90000),True)[1]==90000
        store.finish(task)
        fresh=store.due(['abc'])
        assert fresh['attempts']==0 and not fresh['last_error']
        assert failure_schedule(fresh,missing,True)[1]==900
