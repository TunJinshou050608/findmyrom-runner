"""Durable query frontier, evidence ledger and deduplicated products, independent of D1."""
import hashlib
import json
import time
from .storage import SQLiteDB
from .evidence_store import (
    EVIDENCE_SCHEMA_VERSION,
    EvidenceStore,
    V2_SCHEMA_SQL,
    compute_content_revision_hash,
    compute_shared_body_hash,
    evaluate_basic_hard_rules,
    is_blindspot_sample,
)

SCHEMA='''
CREATE TABLE IF NOT EXISTS tg_search_tasks(
 key TEXT PRIMARY KEY,kind TEXT NOT NULL,device TEXT NOT NULL,payload TEXT NOT NULL,
 priority INTEGER NOT NULL,next_at REAL NOT NULL DEFAULT 0,status TEXT NOT NULL DEFAULT 'ready',
 attempts INTEGER NOT NULL DEFAULT 0,last_error TEXT,updated REAL NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS tg_search_due ON tg_search_tasks(status,next_at,priority,updated);
CREATE TABLE IF NOT EXISTS tg_search_records(
 key TEXT PRIMARY KEY,device TEXT NOT NULL,channel TEXT NOT NULL,msg_id INTEGER NOT NULL,
 accepted INTEGER NOT NULL,fingerprint TEXT NOT NULL,payload TEXT NOT NULL,evidence TEXT NOT NULL,
 classification TEXT NOT NULL,reason TEXT NOT NULL,updated REAL NOT NULL);
CREATE INDEX IF NOT EXISTS tg_search_products ON tg_search_records(accepted,device,fingerprint);
CREATE TABLE IF NOT EXISTS tg_search_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
'''


class SearchStore(EvidenceStore):
    def __init__(self,path):
        super().__init__(path);self.execute_script(SCHEMA)
        # Private-repo workflow concurrency guarantees one writer. A working
        # task in a restored snapshot therefore belongs to an interrupted run.
        self.execute("UPDATE tg_search_tasks SET status='ready' WHERE status='working'")
    def meta(self,key,default=None):
        rows=self.query('SELECT value FROM tg_search_meta WHERE key=?',(key,))
        return json.loads(rows[0]['value']) if rows else default
    def set_meta(self,key,value):
        self.execute('INSERT INTO tg_search_meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,json.dumps(value,sort_keys=True)))
    def enqueue(self,kind,device,payload,priority=50):
        # Pagination lives in payload.state and must not enter the task identity.
        identity={k:v for k,v in payload.items() if k not in ('state','reason','depth')}
        key=hashlib.sha256(json.dumps([kind,device,identity],sort_keys=True).encode()).hexdigest()
        existing=self.query('SELECT priority FROM tg_search_tasks WHERE key=?',(key,))
        if existing:
            if priority<existing[0]['priority']:
                self.execute("""UPDATE tg_search_tasks SET priority=?,next_at=CASE
                    WHEN last_error LIKE 'SearchTransportError:%' THEN next_at
                    ELSE MIN(next_at,?) END WHERE key=?""",(priority,time.time(),key))
            return key
        if self.query('SELECT COUNT(*) AS n FROM tg_search_tasks WHERE device=?',(device,))[0]['n']>=1500:
            self.set_meta('frontier_limit_observed',True)
            return None
        self.execute('INSERT OR IGNORE INTO tg_search_tasks(key,kind,device,payload,priority) VALUES (?,?,?,?,?)',
                     (key,kind,device,json.dumps(payload,sort_keys=True),priority))
        return key
    def due(self,devices):
        ordered=list(devices);last=self.meta('last_scheduled_device')
        if last in ordered:
            index=ordered.index(last)+1;ordered=ordered[index:]+ordered[:index]
        rows=[]
        for device in ordered:
            turn=self.meta('scheduler_turn:'+device,0)
            preferred='updated>0' if turn%3==2 else 'updated=0'
            rows=self.query("SELECT * FROM tg_search_tasks WHERE status='ready' AND next_at<=? AND device=? AND "+preferred+" ORDER BY priority,updated,key LIMIT 1",(time.time(),device))
            if not rows:rows=self.query("SELECT * FROM tg_search_tasks WHERE status='ready' AND next_at<=? AND device=? ORDER BY priority,updated,key LIMIT 1",(time.time(),device))
            if rows:break
        if not rows:return None
        task=rows[0];task['payload']=json.loads(task['payload'])
        self.set_meta('last_scheduled_device',task['device'])
        self.set_meta('scheduler_turn:'+task['device'],turn+1)
        self.execute("UPDATE tg_search_tasks SET status='working' WHERE key=?",(task['key'],))
        return task
    def finish(self,task,*,delay=0,error=None,payload=None):
        self.execute("UPDATE tg_search_tasks SET status='ready',next_at=?,last_error=?,attempts=?,payload=?,updated=? WHERE key=?",
                     (time.time()+delay,error,task['attempts']+1 if error else 0,json.dumps(payload if payload is not None else task['payload'],sort_keys=True),time.time(),task['key']))
    def fingerprint(self,package):
        if package.get('delivery_type')=='telegram_message':
            return hashlib.sha256(json.dumps([package['device_codename'],package['channel_username'].lower(),package['msg_id']],sort_keys=True).encode()).hexdigest()
        links=json.loads(package['download_links_json'])
        version=package.get('build_version_tag') or package.get('file_attachment_name') or package.get('package_name') or package['tg_post_url']
        return hashlib.sha256(json.dumps([package['device_codename'],package['resource_kind'],package['project_name'].lower(),version,sorted(links)],sort_keys=True).encode()).hexdigest()
    def migrate_message_delivery(self):
        if self.meta('delivery_contract')=='telegram_message_v2':return
        self.execute('BEGIN IMMEDIATE')
        try:
            for row in self.query('SELECT * FROM tg_search_records'):
                p=json.loads(row['payload']);p.update(delivery_type='telegram_message',target_post_url=p['tg_post_url'],download_links_json='[]')
                self.execute('UPDATE tg_search_records SET payload=?,fingerprint=? WHERE key=?',(json.dumps(p,sort_keys=True,ensure_ascii=False),self.fingerprint(p),row['key']))
                if row['reason'] in ('unresolved_download_reference','ambiguous_multi_device_downloads'):
                    key=self.enqueue('post',p['device_codename'],{'channel':p['channel_username'],'msg_id':p['msg_id'],'depth':0},2)
                    self.execute("UPDATE tg_search_tasks SET next_at=0,status='ready' WHERE key=?",(key,))
            self.set_meta('delivery_contract','telegram_message_v2');self.execute('COMMIT')
        except BaseException:self.execute('ROLLBACK');raise
    def save(self,package,evidence,classification,reason,accepted,*,record_only=False):
        now=time.time()
        key=f"{package['device_codename']}|{package['channel_username']}|{package['msg_id']}"
        fingerprint=self.fingerprint(package)
        old=self.query('SELECT payload,accepted,evidence FROM tg_search_records WHERE key=?',(key,))
        payload=json.dumps(package,sort_keys=True,ensure_ascii=False);proof=json.dumps(evidence,sort_keys=True,ensure_ascii=False)
        changed=not old or old[0]['payload']!=payload or old[0]['accepted']!=int(accepted)

        statements=[
            ('''INSERT INTO tg_search_records VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET
             accepted=excluded.accepted,fingerprint=excluded.fingerprint,payload=excluded.payload,evidence=excluded.evidence,
             classification=excluded.classification,reason=excluded.reason,updated=excluded.updated
             WHERE tg_search_records.payload!=excluded.payload OR tg_search_records.accepted!=excluded.accepted''',
             (key,package['device_codename'],package['channel_username'],package['msg_id'],int(accepted),fingerprint,payload,proof,classification,reason,now))
        ]
        if record_only:
            # Derived device records, cached reclassification and retags
            # cannot supersede the observation owned by ingest_message.
            self.execute_batch(statements)
            return changed

        channel=str(package['channel_username']).strip().lower().lstrip('@')
        msg_id=int(package['msg_id'])
        post_key=f"{channel}|{msg_id}"
        post_url=package.get('tg_post_url') or f"https://t.me/{channel}/{msg_id}"
        text=evidence.get('observed_text') or ''
        msg_obj={
            'channel_username':channel,
            'msg_id':msg_id,
            'tg_post_url':post_url,
            'text':text,
            'file_attachment_name':package.get('file_attachment_name'),
            'has_tg_attachment':bool(package.get('has_tg_attachment')),
            'published_timestamp':package.get('published_timestamp'),
            'sender_author_signature':package.get('sender_author_signature'),
            'has_forward_header':package.get('origin_type')=='native_forward',
            'forwarded_from_url':package.get('original_post_url') if package.get('origin_type')=='native_forward' else None,
        }
        rev_hash=compute_content_revision_hash(msg_obj)
        body_hash=compute_shared_body_hash(msg_obj)
        existing_raw=self.query('SELECT content_revision_hash,content_revision_no,first_observed_at FROM tg_raw_messages WHERE post_key=?',(post_key,))

        if not existing_raw or existing_raw[0]['content_revision_hash']!=rev_hash:
            passed_hard,hard_reason=evaluate_basic_hard_rules(msg_obj)
            blindspot=0 if passed_hard else int(is_blindspot_sample(post_key))
            status='pending' if passed_hard else ('blindspot_retained' if blindspot else 'hard_filtered')
            rev_no=(int(existing_raw[0]['content_revision_no'])+1) if existing_raw else 1
            first_obs=float(existing_raw[0]['first_observed_at']) if existing_raw else now
            attachments=json.dumps([package['file_attachment_name']] if package.get('file_attachment_name') else [],ensure_ascii=False)
            statements.append((
                '''INSERT INTO tg_raw_messages (
                    post_key,channel_id,channel_username,msg_id,tg_post_url,published_timestamp,
                    first_observed_at,last_observed_at,raw_text,attachment_names_json,link_items_json,
                    reply_context_json,forward_context_json,media_group_context_json,sender_context_json,
                    content_revision_hash,shared_body_hash,content_revision_no,process_status,
                    process_version,process_reason,is_blindspot_sample
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(post_key) DO UPDATE SET
                    last_observed_at=excluded.last_observed_at,raw_text=excluded.raw_text,
                    attachment_names_json=excluded.attachment_names_json,
                    content_revision_hash=excluded.content_revision_hash,
                    shared_body_hash=excluded.shared_body_hash,
                    content_revision_no=excluded.content_revision_no,
                    process_status=excluded.process_status,
                    process_version=excluded.process_version,
                    process_reason=excluded.process_reason,
                    is_blindspot_sample=excluded.is_blindspot_sample''',
                (post_key,f"@{channel}",channel,msg_id,post_url,package.get('published_timestamp'),
                 first_obs,now,text,attachments,'[]','{}','{}','{}','{}',
                 rev_hash,body_hash,rev_no,status,EVIDENCE_SCHEMA_VERSION,hard_reason,blindspot)
            ))
            if passed_hard:
                statements.append((
                    '''INSERT INTO tg_cleaning_queue (
                        post_key,content_revision_hash,shared_body_hash,status,attempts,next_retry_at,last_error,enqueued_at,updated_at
                    ) VALUES (?,?,?,'pending',0,0,NULL,?,?)
                    ON CONFLICT(post_key) DO UPDATE SET
                        content_revision_hash=excluded.content_revision_hash,
                        shared_body_hash=excluded.shared_body_hash,
                        status='pending',attempts=0,next_retry_at=0,last_error=NULL,updated_at=excluded.updated_at''',
                    (post_key,rev_hash,body_hash,now,now)
                ))
        self.execute_batch(statements)
        return changed
