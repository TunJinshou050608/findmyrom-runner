"""One durable provider job at a time. Production local_runtime owns the clean lock."""
import json
import uuid
from collections import Counter

from ..attributed_extractor import TransientLLMError
from . import decode_reply, payload, required
from .batch_api import BatchAPI
from .pricing import guard, charge
from .provider import usage_stats

_SCHEMA = """
CREATE TABLE IF NOT EXISTS qwen_notice_targets(
 notice TEXT NOT NULL, revision TEXT NOT NULL, expected TEXT NOT NULL, PRIMARY KEY(notice,revision));
CREATE TABLE IF NOT EXISTS qwen_withdrawn(
 post_key TEXT PRIMARY KEY, revision TEXT NOT NULL, notice TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS qwen_jobs(
 tag TEXT PRIMARY KEY, input_id TEXT UNIQUE NOT NULL, job_id TEXT,
 submitted REAL NOT NULL, manifest TEXT NOT NULL, state TEXT NOT NULL,
 cleanup TEXT NOT NULL DEFAULT '[]', billing TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS qwen_single_active ON qwen_jobs(state) WHERE state='active';
CREATE TABLE IF NOT EXISTS qwen_results(
 key TEXT PRIMARY KEY, second INTEGER NOT NULL, raw TEXT, failures INTEGER NOT NULL, updated REAL NOT NULL);
"""


class Batches:
    def __init__(self, store, client, now, counts, usage, *, preview=False):
        self.store, self.client, self.now = store, client, now
        self.counts, self.usage = counts, usage
        self.busy = set()
        self.seconds = set()
        if preview:
            for row in store.query("SELECT manifest FROM qwen_jobs WHERE state='active'"):
                self.busy.update(json.loads(row['manifest']))
            return
        self.store.execute_script(_SCHEMA)
        self.store.execute("DELETE FROM qwen_jobs WHERE state!='active' AND cleanup='[]' AND submitted < ?",
                           (now - 30*86400,))
        self.store.execute("DELETE FROM qwen_results WHERE updated < ?", (now - 7*86400,))

    def poll(self):
        for row in self.store.query("SELECT * FROM qwen_jobs WHERE state='active' OR cleanup!='[]'"):
            with BatchAPI(self.client.key) as api:
                if row['state'] == 'active':
                    try:
                        self._poll(api, row)
                    except TransientLLMError:
                        if self.client.mode != 'realtime':
                            raise
                        # A provider outage on the Batch endpoint must not hold unrelated new posts.
                        self.busy.update(json.loads(row['manifest']))
                        self.counts['batch_reconcile_pending'] += 1
                else:
                    self._cleanup(api, row['tag'], json.loads(row['cleanup']))
        self.counts['batch_inflight'] = len(self.busy)

    def _cleanup(self, api, tag, files):
        remaining = []
        for fid in files:
            try:
                api.delete(fid)
            except TransientLLMError:
                remaining.append(fid)
                self.counts['batch_cleanup_pending'] += 1
        self.store.execute("UPDATE qwen_jobs SET cleanup=? WHERE tag=?", (json.dumps(remaining), tag))

    def _poll(self, api, row):
        tag, fid = row['tag'], row['input_id']
        job = row['job_id']
        if not job:
            # A POST timeout can mean the remote job already exists. Never replay blindly.
            job = api.find(fid, tag)
            if not job:
                raise TransientLLMError('batch_create_unconfirmed; reconcile qwen_jobs before resubmitting')
            self.store.execute("UPDATE qwen_jobs SET job_id=? WHERE tag=?", (job, tag))
        status = api.status(job)
        if status.get('id') != job or status.get('input_file_id') != fid:
            raise TransientLLMError('batch_identity_mismatch')
        manifest = json.loads(row['manifest'])
        state = status.get('status')
        if state in ('validating','in_progress','finalizing','cancelling'):
            self.busy.update(manifest)
            return
        if state not in ('completed','expired','cancelled','failed'):
            raise TransientLLMError('batch_unknown_state')
        files = [fid]
        rows = {}
        for field in ('output_file_id','error_file_id'):
            output = status.get(field)
            if not output or output in files:
                continue
            files.append(output)
            for line in api.content(output).splitlines():
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    key = record['custom_id']
                    if key not in manifest or key in rows:
                        raise ValueError
                    rows[key] = record
                except (TypeError, KeyError, ValueError, RecursionError):
                    raise TransientLLMError('batch_invalid_or_duplicate_id') from None
        statements = []
        billing = Counter()
        success = 0
        for key, second in manifest.items():
            record = rows.get(key, {})
            raw = None
            try:
                response = record['response']
                if record.get('error') or response.get('status_code') != 200:
                    raise ValueError
                body = response['body']
                usage = body['usage']
                stats = usage_stats(usage)
                amount = charge(usage, 'batch')
                self.usage.update(stats)
                billing.update(amount)
                self.client.meter(amount)
                raw, _ = decode_reply(body)
            except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
                pass
            ok = isinstance(raw, dict)
            success += int(ok)
            statements.append(("""
                INSERT INTO qwen_results(key,second,raw,failures,updated) VALUES(?,?,?,?,?)
                ON CONFLICT(key) DO UPDATE SET second=excluded.second,raw=excluded.raw,
                failures=qwen_results.failures+excluded.failures,updated=excluded.updated
            """, (key, second, json.dumps(raw) if ok else None, int(not ok), self.now)))
        statements.append(("UPDATE qwen_jobs SET state=?,cleanup=?,billing=? WHERE tag=?",
                           (state, json.dumps(files), json.dumps(billing), tag)))
        self.store.execute_batch(statements)
        self.counts['batch_received'] += success
        self.counts['batch_failed_rows'] += len(manifest) - success
        self._cleanup(api, tag, files)
        if not success:
            raise TransientLLMError('batch_no_usable_results')

    def lookup(self, key, msg):
        """Return a raw result or control status. Re-evaluate current evidence before publication."""
        if key in self.busy:
            return 'waiting', None
        rows = self.store.query("SELECT * FROM qwen_results WHERE key=?", (key,))
        if not rows:
            return 'new', None
        row = rows[0]
        if row['raw'] is None:
            if row['failures'] >= 3:
                return 'batch_failure_review', None
            if self.now < row['updated'] + 900:
                return 'waiting', None
            if row['second']:
                self.seconds.add(key)
            return 'new', None
        raw = json.loads(row['raw'])
        try:
            if not row['second'] and required(raw, msg):
                self.seconds.add(key)
                return 'new', None
            self.client.resolve(msg, raw)
        except (TransientLLMError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError):
            return 'batch_schema_review', None
        return 'ready', raw

    def submit(self, pending):
        if self.busy or not pending:
            return
        lines, manifest = [], {}
        for msg, key, _ in pending:
            second = key in self.seconds
            body = payload(msg, self.client.lookup, self.client.profile_for(msg), second=second)
            guard(body)
            lines.append(json.dumps(dict(custom_id=key, method='POST', url='/v1/chat/completions',
                                         body=body), ensure_ascii=False).encode())
            manifest[key] = second
        data = b'\n'.join(lines) + b'\n'
        if len(lines) > 50000 or len(data) > 16_000_000:
            raise TransientLLMError('batch_local_limit')
        tag = uuid.uuid4().hex
        with BatchAPI(self.client.key) as api:
            fid = api.upload(data)
            self.store.execute("""INSERT INTO qwen_jobs(tag,input_id,submitted,manifest,state)
                               VALUES(?,?,?,?,'active')""", (tag, fid, self.now, json.dumps(manifest)))
            try:
                job = api.create(fid, tag)
            except TransientLLMError as exc:
                if str(exc) in {f'batch_http_{code}' for code in (400,401,403,404,413,422,429)}:
                    # Definite rejection. Leave queue rows untouched and release the job slot.
                    self.store.execute("UPDATE qwen_jobs SET state='rejected',cleanup=? WHERE tag=?",
                                       (json.dumps([fid]), tag))
                    self._cleanup(api, tag, [fid])
                raise
            self.store.execute("UPDATE qwen_jobs SET job_id=? WHERE tag=?", (job, tag))
        self.counts['batch_submitted'] = self.counts['batch_inflight'] = len(lines)
        self.counts['batch_verifications'] = sum(manifest.values())
