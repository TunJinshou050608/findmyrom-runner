"""Offline Wave 3 protocol and transaction tests, including failed outbox writes."""
import contextlib
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
import requests

from fmr_core.crypto import generate_keypair
from fmr_core.d1_client import D1Client, is_idempotent_statement
from fmr_core.schema_migrations import ensure_schema
from fmr_core import outbox
from fmr_extractor.prepared import PreparedImages
from fmr_extractor.scheduler import run_extraction_batch
from fmr_extractor.service import Handler
from fmr_ingest_stock.health_review import run_health_review
from fmr_ingest_stock.pipeline import OutboxSpool, run_publisher
from fmr_tg_scanner import explicit_publisher as explicit, quality_audit as audit
from fmr_tg_scanner.evidence_store import EvidenceStore
from test_extractor_service import Connection, SECRET, payload
from test_health_review import _seed_db
from test_sp03_extractor import setup as vault_fixture
from test_tg_quality_audit import prepare
from test_tg_v2_explicit_publisher import _make_item
from test_v4_pipeline_dark_bugs import _make_google_specs, _init_d1_sqlite

SCHEMA = (Path(__file__).parents[1] / 'schema.sql').read_text()
ORIGIN = 'https://core-ingress.example.org'
KEY = 'a' * 64


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv('FMR_CORE_PUBLISH_URL', raising=False)
    monkeypatch.delenv('CRAWLER_INGRESS_SECRET', raising=False)
    monkeypatch.setattr(requests.Session, 'post', lambda *a, **kw: pytest.fail('Unexpected wake'))


@pytest.fixture
def db(tmp_path):
    client = D1Client(local_sqlite_path=str(tmp_path/'catalog.sqlite'))
    client.execute_script(SCHEMA)
    ensure_schema(client, allow_migration=True)
    client.execute("INSERT INTO brands(id,name,bl_unlock_status) VALUES ('xiaomi','Xiaomi','easy')")
    client.execute("INSERT INTO devices(codename,brand_id,marketing_name) VALUES ('alioth','xiaomi','F3')")
    yield client
    client.close()


def block(db):
    db.execute_script('CREATE TABLE IF NOT EXISTS catalog_outbox (' + SCHEMA.split('CREATE TABLE IF NOT EXISTS catalog_outbox (')[1])
    db.execute("""CREATE TRIGGER reject_event BEFORE INSERT ON catalog_outbox
                  BEGIN SELECT RAISE(ABORT,'outbox down'); END""")


def unblock(db):
    db.execute('DROP TRIGGER reject_event')


def dirty(db):
    return db.query('SELECT * FROM catalog_outbox ORDER BY id')


def test_atomic_keys_and_revocations(db, monkeypatch):
    wakes = []
    monkeypatch.setattr(outbox, 'notify_core_publish', lambda slugs,key: wakes.append((slugs,key,len(dirty(db)))))
    def commit(event, payload):
        outbox.commit_catalog_batch(db, [('UPDATE devices SET marketing_name=?', ('changed',))],
            ['old','alioth','alioth'],event=event,operation='withdraw',payload=payload,revocations=['cr_test0000001'])
    assert all(is_idempotent_statement(sql) for sql in (outbox.REVOKE,outbox.DIRTY))
    block(db)
    with pytest.raises(sqlite3.IntegrityError):
        commit(1, {'a':1,'b':2})
    assert not wakes and not db.query('SELECT * FROM resource_revocations')
    assert db.query('SELECT marketing_name FROM devices')[0]['marketing_name']=='F3'
    unblock(db)
    commit(1, {'a':1,'b':2})
    commit(1, {'b':2,'a':1})
    assert len(dirty(db))==2
    for row in dirty(db):
        assert row['priority']==1 and row['device_slug']==row['entity_id']
        assert re.fullmatch(r'crawler:publish:[a-f0-9]{64}:'+row['device_slug'],row['enqueue_key'])
    assert wakes[0][2]==2
    assert dirty(db)[0]['enqueue_key']=='crawler:publish:'+wakes[0][1]+':alioth'
    db.execute("UPDATE resource_revocations SET revoked=0")
    commit(2, {'a':1,'b':2})
    assert len(dirty(db))==4
    assert db.query('SELECT revoked FROM resource_revocations')==[{'revoked':1}]


def test_failed_wake_never_replays_commit(db, monkeypatch, caplog):
    def broken(*args):
        raise requests.ConnectionError(SECRET)
    monkeypatch.setattr(outbox,'notify_core_publish',broken)
    db.execute('CREATE TABLE counter(n INTEGER)')
    outbox.commit_catalog_batch(db, [('INSERT INTO counter VALUES(1)',())],['alioth'],
                                event='one',operation='test',payload=1)
    assert len(dirty(db))==1 and db.query('SELECT n FROM counter')==[{'n':1}]
    assert SECRET not in caplog.text
    assert outbox._retry_seconds('Tue, 15 Nov 2095 08:12:31 GMT')==30


def test_wake_disabled_and_strict_origin():
    send=outbox.notify_core_publish
    assert send(['alioth'],KEY)=={'sent':0,'skipped':'unconfigured'}
    for url in ['http://example.org', ORIGIN+'/', ORIGIN+'?x', ORIGIN+'#', ORIGIN+':443',
                'https://user@example.org', 'https://a.invalid\n', ORIGIN+'/../other']:
        assert send(['alioth'],KEY,publish_url=url,secret=SECRET)['skipped']=='invalid'


@pytest.mark.parametrize('code',[301,302,307,308,401,403,404])
def test_no_redirect_or_retry(code,caplog):
    calls=[]
    def post(url,**kw):
        calls.append(url)
        assert kw['allow_redirects'] is False and kw['timeout']==(3,5)
        assert kw['headers']['Authorization']=='Bearer '+SECRET
        assert kw['json']=={'device':'a','key':KEY}
        return SimpleNamespace(status_code=code)
    result=outbox.notify_core_publish(['a','b'],KEY,publish_url=ORIGIN,secret=SECRET,
        session=SimpleNamespace(post=post),sleeper=lambda _:pytest.fail('retry'))
    assert calls==[ORIGIN+'/internal/crawler/publish'] and not result['sent']
    assert SECRET not in caplog.text and str(code) in caplog.text


@pytest.mark.parametrize('first,wait',[(429,30),(500,30),(0,2)])
def test_wake_retry_bound(first,wait,caplog):
    replies=iter([first,503,202])
    def post(*args,**kwargs):
        code=next(replies)
        if not code: raise requests.Timeout(SECRET)
        return SimpleNamespace(status_code=code,headers={'Retry-After':'999' if code==first else '0'})
    waits=[]
    assert outbox.notify_core_publish(['a'],KEY,publish_url=ORIGIN,secret=SECRET,
        session=SimpleNamespace(post=post),sleeper=waits.append)=={'sent':1}
    assert waits==[wait,10] and SECRET not in caplog.text


def test_stock_transaction_rollback_and_clean_replay(tmp_path):
    db=_init_d1_sqlite(tmp_path/'stock.sqlite')
    spool=OutboxSpool(tmp_path)
    specs=_make_google_specs(2)
    spool.enqueue_specs('google',specs)
    def push():
        return run_publisher(state_dir=tmp_path,db=db,private_key_hex=generate_keypair()[0],
                             now_fn=lambda:1763510400,utc_day_fn=lambda:'2026-11-19')
    try:
        block(db)
        with pytest.raises(sqlite3.IntegrityError):
            push()
        assert not db.query('SELECT 1 FROM stock_firmwares')
        unblock(db)
        push()
        assert [r['device_slug'] for r in dirty(db)]==['husky']
        spool.enqueue_specs('google',specs)
        push()
        assert len(dirty(db))==1
    finally:db.close()


def test_explicit_add_withdraw(db,tmp_path):
    store=EvidenceStore(tmp_path/'local.sqlite')
    priv=generate_keypair()[0]
    item=_make_item(31)
    url=item['package']['tg_post_url']
    try:
        for index,op in enumerate(['ADD','WITHDRAW']):
            explicit.enqueue_publish_operation(store,op_type=op,resource_key=explicit.compute_resource_key('alioth',url),
                revision_id='revision-'+str(index),device_codename='alioth',tg_post_url=url,
                **({'item':item} if not index else {'withdraw_reason':'withdrawn'}))
            block(db)
            with pytest.raises(sqlite3.IntegrityError):
                explicit.publish_explicit_outbox(store,db,priv)
            assert len(db.query('SELECT * FROM custom_resources'))==index
            assert not db.query('SELECT * FROM resource_revocations')
            unblock(db)
            explicit.publish_explicit_outbox(store,db,priv)
            assert len(dirty(db))==index+1 and dirty(db)[-1]['priority']==index
        assert db.query('SELECT revoked FROM resource_revocations')==[{'revoked':1}]
        assert not db.query('SELECT 1 FROM custom_resources')
    finally:store.close()


def admin_revoke(db, token, reason):
    # Mirror Core ingress: the reason is free text, the admin event identifies the action.
    db.execute_batch([
        ("""INSERT INTO resource_revocations(resource,revoked,reason) VALUES(?,1,?)
            ON CONFLICT(resource) DO UPDATE SET revoked=1,reason=excluded.reason,updated_at=unixepoch()""",
         (token, reason)),
        ("""INSERT INTO catalog_outbox(enqueue_key,entity_type,entity_id,device_slug,reason,priority)
            VALUES(?, 'device', 'alioth', 'alioth', 'admin', 1)""",
         ('admin:revoke:review:alioth:' + token,)),
    ])


@pytest.mark.parametrize('admin_when,reason', [
    (None, None),
    ('before', 'legal hold'),
    ('after', 'manual block'),
    ('before', 'withdraw'),
    ('after', 'withdraw'),
    ('after', 'tg:withdraw'),
])
def test_explicit_reinstatement(db, tmp_path, admin_when, reason):
    store = EvidenceStore(tmp_path/'local.sqlite')
    priv = generate_keypair()[0]
    item = _make_item(31, 'v22.1')
    newer = _make_item(31, 'v22.2')
    url = item['package']['tg_post_url']
    token = audit.resource_token(item['package'])
    key = explicit.compute_resource_key('alioth', url)

    def enqueue(op, revision, product=None):
        result = explicit.enqueue_publish_operation(
            store, op_type=op, resource_key=key, revision_id=revision,
            device_codename='alioth', tg_post_url=url, item=product)
        assert result['enqueued'] and result['public_token'] == token
        return result['op_type']

    def revocation():
        return db.query('SELECT * FROM resource_revocations WHERE resource=?', (token,))[0]

    try:
        enqueue('ADD', 'r1', item)
        assert explicit.publish_explicit_outbox(store, db, priv)['added'] == 1
        enqueue('UPDATE', 'r2', newer)
        assert explicit.publish_explicit_outbox(store, db, priv)['updated'] == 1
        assert db.query('SELECT build_version_tag FROM custom_resources') == [{'build_version_tag': 'v22.2'}]
        assert not db.query('SELECT * FROM resource_revocations')
        if admin_when == 'before':
            admin_revoke(db, token, reason)
            admin = revocation()
        enqueue('WITHDRAW', 'r3')
        assert explicit.publish_explicit_outbox(store, db, priv)['withdrawn'] == 1
        assert not db.query('SELECT 1 FROM custom_resources')
        assert revocation()['revoked'] == 1
        if admin_when != 'before':
            assert revocation()['reason'] == 'tg:withdraw'
        if admin_when == 'after':
            admin_revoke(db, token, reason)
            admin = revocation()
        if admin_when:
            assert revocation() == admin
        # Acknowledging an admin event must not make the block reversible.
        db.execute("UPDATE catalog_outbox SET published_rev='published' WHERE reason='admin'")
        other = audit.resource_token(_make_item(32)['package'])
        admin_revoke(db, other, 'withdraw')
        unrelated = audit.resource_token(_make_item(33)['package'])
        db.execute(outbox.REVOKE, (unrelated, 'tg:withdraw'))
        previous = revocation()
        count = len(dirty(db))
        # A withdrawn ledger entry normalizes the requested ADD to UPDATE.
        assert enqueue('ADD', 'r4', newer) == 'UPDATE'
        block(db)
        with pytest.raises(sqlite3.IntegrityError):
            explicit.publish_explicit_outbox(store, db, priv)
        assert not db.query('SELECT 1 FROM custom_resources')
        assert revocation() == previous and len(dirty(db)) == count
        assert store.query('SELECT status FROM tg_publish_ledger') == [{'status': 'withdrawn'}]
        unblock(db)
        assert explicit.publish_explicit_outbox(store, db, priv)['added'] == 1
        assert db.query('SELECT public_token, build_version_tag FROM custom_resources') == [
            {'public_token': token, 'build_version_tag': 'v22.2'}]
        assert store.query('SELECT status FROM tg_publish_ledger') == [{'status': 'active'}]
        assert revocation()['revoked'] == int(bool(admin_when))
        if admin_when:
            assert revocation() == admin
        assert db.query('SELECT revoked FROM resource_revocations WHERE resource=?', (other,)) == [{'revoked': 1}]
        assert db.query('SELECT revoked FROM resource_revocations WHERE resource=?', (unrelated,)) == [{'revoked': 1}]
        assert explicit.publish_explicit_outbox(store, db, priv)['operations_processed'] == 0
        assert len(dirty(db)) == count + 1
    finally:
        store.close()


@pytest.mark.parametrize('legacy,prior_admin,opting_out,blocked', [
    (True, False, False, False),  # original Wave 3 withdrawal
    (True, True, False, True),    # original runner could overwrite a hold
    (False, True, False, False),  # older admin decision already lifted
    (False, False, True, True),   # opt-out at publication time
])
def test_reinstatement_guards(db, legacy, prior_admin, opting_out, blocked):
    token = audit.resource_token(_make_item(31)['package'])
    if prior_admin:
        admin_revoke(db, token, 'review')
        db.execute("UPDATE catalog_outbox SET created_at=1, published_rev='old'")
        if legacy:
            db.execute("UPDATE resource_revocations SET reason='withdraw'")
        else:
            db.execute("UPDATE resource_revocations SET revoked=0,reason='reviewed'")
    db.execute(outbox.REVOKE, (token, 'withdraw' if legacy else 'tg:withdraw'))
    db.execute(outbox.REINSTATE_TG, (token,))
    assert db.query('SELECT revoked FROM resource_revocations') == [{'revoked': 1}]
    db.execute("""INSERT INTO custom_resources(public_token,device_codename,zone_type,category_tag,
                  project_name,target_post_url,ed25519_signature,maintainer_opted_out)
                  VALUES(?,'alioth','free_rom','ROM','Test','https://t.me/testupdates/31','sig',?)""",
               (token, int(opting_out)))
    db.execute(outbox.REINSTATE_TG, (token,))
    assert db.query('SELECT revoked FROM resource_revocations') == [{'revoked': int(blocked)}]


@pytest.mark.parametrize('admin_block', [False, True])
def test_quality_audit_publish_delete(db,tmp_path,monkeypatch,admin_block):
    out=prepare(tmp_path/'state',monkeypatch)
    qualified=(out/'qualified.json').read_text()
    priv=generate_keypair()[0]
    for before in [0,1]:
        block(db)
        with pytest.raises(sqlite3.IntegrityError):audit.publish(out,db,priv)
        assert len(db.query('SELECT 1 FROM custom_resources'))==before
        assert not db.query('SELECT * FROM resource_revocations')
        unblock(db)
        audit.publish(out,db,priv)
        if not before:
            token=db.query('SELECT public_token FROM custom_resources')[0]['public_token']
            (out/'qualified.json').write_text(json.dumps({'products':[]}))
            (out/'explicit_withdrawals.json').write_text(json.dumps({'withdrawals':[
                {'public_token':token,'resource_key':'key','revision_id':'r'}]}))
    assert dirty(db)[-1]['priority']==1 and not db.query('SELECT 1 FROM custom_resources')
    assert db.query('SELECT resource FROM resource_revocations')==[{'resource':token}]
    count=len(dirty(db))
    retry=audit.publish(out,db,priv)
    assert any(token in items for tabs in retry['withdrawn_by_device'].values() for items in tabs.values())
    assert len(dirty(db))==count
    # Re-qualifying and withdrawing in the same audit must never lift the block.
    (out/'qualified.json').write_text(qualified)
    db.execute("""CREATE TRIGGER reject_unblock BEFORE UPDATE OF revoked ON resource_revocations
                  WHEN NEW.revoked=0 BEGIN SELECT RAISE(ABORT,'transient reinstatement'); END""")
    assert audit.publish(out, db, priv)['published_and_verified'] == 0
    db.execute('DROP TRIGGER reject_unblock')
    if admin_block:
        admin_revoke(db, token, 'independent')
    (out/'explicit_withdrawals.json').write_text('{"withdrawals":[]}')
    (out/'report.json').write_text(json.dumps({'audit_run_id': 'reapproved'}))
    assert audit.publish(out, db, priv)['published_and_verified'] == 1
    assert db.query('SELECT public_token FROM custom_resources') == [{'public_token': token}]
    assert db.query('SELECT revoked FROM resource_revocations') == [{'revoked': int(admin_block)}]


def test_health_unavailable_atomic(tmp_path):
    db=_seed_db(tmp_path)
    db.execute("UPDATE download_health SET needs_review=0 WHERE public_token!='fw_dead0000001'")
    try:
        with httpx.Client(transport=httpx.MockTransport(lambda _:httpx.Response(404))) as client:
            block(db)
            with pytest.raises(sqlite3.IntegrityError):
                run_health_review(db,resolve_dns=False,client=client)
            assert not db.query('SELECT * FROM firmware_metadata') and not db.query('SELECT * FROM resource_revocations')
            unblock(db)
            run_health_review(db,resolve_dns=False,client=client)
            assert dirty(db)[0]['priority']==1
            assert db.query('SELECT resource FROM resource_revocations')==[{'resource':'fw_dead0000001'}]
    finally:db.close()


def test_archive_transaction(vault_fixture):
    db,_,vault,extractor,_=vault_fixture
    block(db)
    run_extraction_batch(db,vault,extractor)
    assert not db.query('SELECT 1 FROM extracted_boot_images') and not dirty(db)
    assert not db.query("SELECT 1 FROM stock_firmwares WHERE extract_status='done'")
    unblock(db)
    assert run_extraction_batch(db,vault,extractor)['succeeded']==1
    assert [r['device_slug'] for r in dirty(db)]==['sample']

def verification(tmp_path, pages, *, negative=False, cap=4):
    a,b='cr_aaaaaaaaaa','cr_bbbbbbbbbb'
    data={'enabled_devices':['alioth'],'resources_by_device':{'alioth':{'roms':[a] if negative else [a,b]}}}
    if negative:
        data['withdrawn_by_device']={'alioth':{'roms':[b]}}
    (tmp_path/'publication_result.json').write_text(json.dumps(data))
    (tmp_path/'qualified.json').write_text('{"products":[]}')
    seen=[]
    def response(req):
        assert req.url.host=='findmyrom.com'
        if req.url.path.startswith('/verify/'):
            return httpx.Response(200)
        assert req.url.path=='/devices/alioth' and req.url.params['tab']=='roms'
        page=int(req.url.params.get('rpage',1))
        seen.append(page)
        return httpx.Response(200,text=pages[page])
    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        audit.verify_site(tmp_path,client,sleeper=lambda _:None,max_pages=cap)
    return seen


@pytest.mark.parametrize('next_link',[
    'More projects →',
    '<a href="?tab=roms&amp;rpage=2">Next</a>',
    '<a href="/devices/alioth?rpage=2&amp;tab=roms">→</a>',
    '<link rel="next" href="?rpage=2">',
    '<a rel="next" href="?tab=roms&amp;page=2">→</a>',
    '<a rel="next" href="https://findmyrom.com/devices/alioth?tab=roms&amp;rpage=2">更多</a>',
])
def test_site_pagination(tmp_path,next_link):
    pages={1:'/verify/cr_aaaaaaaaaa '+next_link,2:'/verify/cr_bbbbbbbbbb'}
    assert verification(tmp_path,pages)==[1,2]
    with pytest.raises(RuntimeError,match='token set mismatch'):
        verification(tmp_path,pages,negative=True)
    pages[2]='empty'
    assert verification(tmp_path,pages,negative=True)==[1,2]


def test_pagination_safety(tmp_path):
    base='/verify/cr_aaaaaaaaaa '
    pages={1:base+'<a href="?tab=roms&amp;rpage=2">Next</a>',2:'<a rel="next" href="?rpage=1">Back</a>'}
    with pytest.raises(RuntimeError,match='Incomplete'):verification(tmp_path,pages,negative=True,cap=1)
    with pytest.raises(RuntimeError,match='Cyclic'):verification(tmp_path,pages,negative=True)
    pages[1]=base+('<a href="https://evil.invalid/devices/alioth?tab=roms&amp;rpage=2">Next</a>'
                  '<a href="?tab=recoveries&amp;rpage=2">Next</a><a href="/devices/x?tab=roms&amp;rpage=2">Next</a>')
    assert verification(tmp_path,pages,negative=True)==[1]


def post(server,path,**fields):
    body,sig=payload(**fields)
    wire=(f'POST {path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}\r\n'
          f'X-FMR-Signature: {sig}\r\nConnection: close\r\n\r\n').encode()+body
    connection=Connection(wire)
    Handler(connection,('127.0.0.1',1),server)
    head,data=connection.output.getvalue().split(b'\r\n\r\n',1)
    return int(head.split()[1]),head,json.loads(data) if data.startswith(b'{') else None


@pytest.fixture
def relay():
    server=SimpleNamespace(secret=SECRET,slot=threading.BoundedSemaphore(1),lock=threading.Lock(),replays={})
    server.prepared=PreparedImages(server)
    yield server
    server.prepared.close()


def test_cancel_unwinds_busy_and_retention(relay):
    entered,leave=threading.Event(),threading.Event()
    @contextlib.contextmanager
    def slow(_):
        entered.set()
        assert leave.wait(4)
        yield [bytes(65536)],{'output_size':65536},None
    relay.opener=slow
    assert post(relay,'/v1/job',op='cancel')[0]==404
    assert post(relay,'/v1/status',op='status')[0]==404
    assert post(relay,'/v1/status',op='cancel')[0]==403
    assert post(relay,'/v1/prepare')[0]==202
    assert entered.wait(2)
    worker=relay.prepared.job['worker']
    other='00000000-0000-0000-0000-000000000002'
    try:
        for path,op in [('/v1/job','cancel'),('/v1/cancel','cancel'),('/v1/status','status')]:
            code,_,data=post(relay,path,op=op)
            assert code==200 and data['status']==data['state']=='cancelling'
            assert worker.is_alive() and not relay.slot.acquire(False)
        code,head,data=post(relay,'/v1/prepare',id=other)
        assert code==429 and b'Retry-After: 20' in head and b'application/json' in head
        assert data=={'error':'busy','status':'busy'} and other not in relay.replays
    finally:
        leave.set()
        worker.join(2)
    assert not worker.is_alive()
    for path,op in [('/v1/job','status'),('/v1/job','cancel'),('/v1/cancel','cancel')]:
        code,_,data=post(relay,path,op=op)
        assert code==200 and data['status']==data['state']=='cancelled'
    assert relay.slot.acquire(False)
    relay.slot.release()
    jid=next(iter(relay.prepared.receipts))
    expiry,receipt=relay.prepared.receipts[jid]
    assert expiry-time.monotonic()>1790
    relay.prepared.MAX_TRACKED=1
    assert post(relay,'/v1/prepare',id=other)[0]==429
    assert post(relay,'/v1/job',op='status')[2]['state']=='cancelled'
    relay.prepared.receipts[jid]=(0,receipt)
    assert post(relay,'/v1/job',op='cancel')[0]==404
    assert post(relay,'/v1/prepare',id=other)[0]==202


@pytest.mark.parametrize('state,size',[('ready',65536),('failed',3)])
def test_terminal_cancel_keeps_receipt_without_image(relay,state,size):
    @contextlib.contextmanager
    def opener(_):
        yield [bytes(size)],{'output_size':65536},None
    relay.opener=opener
    assert post(relay,'/v1/prepare')[0]==202
    relay.prepared.job['worker'].join(2)
    for op in ('status','cancel','cancel','status'):
        code,_,data=post(relay,'/v1/job',op=op)
        assert code==200 and data['state']==data['status']==state
    assert relay.prepared.job is None and relay.slot.acquire(False)
    assert post(relay,'/v1/job',op='download')[0]==409


def test_delayed_authenticated_prepare_cannot_register_after_negative_status(relay, monkeypatch):
    # Hold the authenticated HTTP handler just before it enters the registry.
    from fmr_extractor import prepared, service
    clock = SimpleNamespace(now=100, monotonic=time.monotonic)
    clock.time = lambda: clock.now
    monkeypatch.setattr(service, 'time', clock)
    monkeypatch.setattr(prepared, 'time', clock)
    entered, resume, launched = threading.Event(), threading.Event(), threading.Event()
    original = relay.prepared.start

    def paused(job):
        entered.set()
        assert resume.wait(5)
        return original(job)

    def unexpected(_):
        launched.set()
        raise AssertionError('producer launched after negative status')

    relay.opener = unexpected
    monkeypatch.setattr(relay.prepared, 'start', paused)
    code, _, probe = post(relay, '/v1/job', op='registry', expires=190)
    assert code == 200 and probe['schema'] == 2
    registry = probe['registry']
    reply = []
    thread = threading.Thread(target=lambda: reply.append(post(
        relay, '/v1/prepare', schema=2, registry=registry, expires=190)))
    thread.start()
    try:
        assert entered.wait(2)
        clock.now = 311
        code, headers, _ = post(relay, '/v1/job', op='status', registry=registry,
                                prepareExpires=190, expires=401)
        assert code == 404 and ('X-FMR-Registry: ' + registry).encode() in headers
    finally:
        resume.set()
        thread.join(timeout=2)
    assert reply[0][0] == 403
    assert not launched.is_set() and not relay.prepared.known(probe['id'])
    assert relay.slot.acquire(False)


def test_registry_binding_rejects_other_instance_and_early_negative(relay):
    registry = relay.prepared.registry
    other = 'f'*32 if registry != 'f'*32 else '0'*32
    assert post(relay, '/v1/prepare', schema=2, registry=other)[0] == 403
    assert post(relay, '/v1/job', op='status', registry=other)[0] == 409
    code, headers, _ = post(relay, '/v1/job', op='status', registry=registry,
                            prepareExpires=int(time.time())+60)
    assert code == 404 and b'X-FMR-Registry' not in headers
    assert relay.slot.acquire(False)
