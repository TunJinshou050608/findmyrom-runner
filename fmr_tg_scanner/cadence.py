"""Read-only estimate of new work at next v2 sync. Never emit post keys."""
from pathlib import Path
from contextlib import closing
import sqlite3
import time
import json
import os
from datetime import datetime
from .runtime_status import read_role_status, _atomic_write


def measure(root, now):
    def path(part):
        return root / part / 'search-v3/search.sqlite'

    with closing(sqlite3.connect(path('clean').as_uri()+'?mode=ro', uri=True, timeout=4)) as db:
        db.execute('PRAGMA temp_store=MEMORY')
        db.execute('PRAGMA query_only=ON')
        sources = ['workers/'+str(i) for i in range(4)]
        if path('legacy').exists():
            sources.insert(0,'legacy')
        for i, part in enumerate(sources):
            db.execute(f'ATTACH DATABASE ? AS s{i}', (path(part).as_uri()+'?mode=ro',))
        db.execute('BEGIN')
        def has(i, table):
            return db.execute(f"SELECT 1 FROM s{i}.sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        raw = [i for i in range(len(sources)) if has(i,'tg_raw_messages')]
        queues = [i for i in raw if has(i,'tg_cleaning_queue')]
        if any(part.startswith('workers/') and i not in queues for i,part in enumerate(sources)):
            raise RuntimeError('incomplete shard schema')
        # Most source queues retain already processed revisions. Compare the
        # narrow queue records first, before looking up any message body row.
        picks = ' UNION ALL '.join(f"""
            SELECT '{part}' AS src,q.post_key AS k,q.content_revision_hash AS rev,
                   q.shared_body_hash AS body,m.last_observed_at AS seen,q.updated_at AS queued
            FROM s{i}.tg_cleaning_queue q
            CROSS JOIN s{i}.tg_raw_messages m ON m.post_key=q.post_key
            LEFT JOIN main.tg_raw_messages c ON c.post_key=q.post_key
            WHERE q.status='pending' AND NOT EXISTS (
                SELECT 1 FROM main.tg_cleaning_queue r WHERE r.post_key=q.post_key
                AND r.status<>'superseded' AND r.content_revision_hash=q.content_revision_hash
                AND r.shared_body_hash=q.shared_body_hash)
              AND m.process_status='pending'
              AND q.content_revision_hash=m.content_revision_hash
              AND q.shared_body_hash=m.shared_body_hash
              AND (c.post_key IS NULL OR (c.content_revision_hash<>q.content_revision_hash
                                           AND m.last_observed_at>c.last_observed_at)
                   OR (c.content_revision_hash=q.content_revision_hash AND c.shared_body_hash=q.shared_body_hash
                       AND c.process_status='pending'))""" for i,part in enumerate(sources) if i in queues)
        latest = ' AND '.join(f"""NOT EXISTS (SELECT 1 FROM s{i}.tg_raw_messages newer
                WHERE newer.post_key=p.k AND newer.last_observed_at>p.seen)""" for i in raw)
        candidates = f"""
        WITH p AS MATERIALIZED ({picks})
        SELECT k,min(src),min(queued),count(distinct rev),count(distinct body)
        FROM p WHERE {latest} GROUP BY k"""
        counts = dict.fromkeys(sources,0)
        oldest, ties = now, 0
        # Match the cleaner's revision and due-time predicates. Keep identifiers
        # in memory only. An edit to a queued post replaces work, not a new post.
        due = {key for (key,) in db.execute("""
            SELECT q.post_key FROM main.tg_cleaning_queue q
            JOIN main.tg_raw_messages m USING(post_key)
            WHERE q.status IN ('pending','retry_wait') AND q.next_retry_at<=?
              AND q.content_revision_hash=m.content_revision_hash
              AND q.shared_body_hash=m.shared_body_hash""", (now,))}
        overlap = 0
        for key, src, queued, versions, bodies in db.execute(candidates):
            if versions>1 or bodies>1:
                ties += 1
                continue
            overlap += key in due
            counts[src] += 1
            oldest = min(oldest,queued)
        active = dict(db.execute("""SELECT status,count(*) FROM main.tg_cleaning_queue
                           WHERE status IN ('pending','retry_wait') GROUP BY status"""))
        unsynced = sum(counts.values())
        return dict(unsynced=unsynced,by_source=counts,oldest_seconds=int(now-oldest),
                    due_now=len(due),due_replaced=overlap,distinct_due_or_unsynced=len(due)+unsynced-overlap,
                    conflicting_ties=ties,clean=active)



# A fetch worker is already running on 103. Give only worker zero a bounded
# opportunity to wake the existing Actions cleaner. Never handle model secrets.
POLICY = Path('/etc/fmr-meter/tg-cadence.json')


def rollout():
    try:
        data = json.loads(POLICY.read_text())
        if data['sha'] == os.environ.get('GITHUB_SHA') and data['sha'] and data['mode'] in ('observe','pilot','full'):
            return data['mode']
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return 'off'


def ready(root, now):
    status = read_role_status(root, 'clean')
    if status.get('last_status') not in ('ok_with_changes','ok_no_changes'):
        return False
    report = json.loads((root/'v2-clean-latest.json').read_text())
    completed = datetime.fromisoformat(report['completed_at'])
    return (completed.tzinfo is not None
            and abs(completed.timestamp() - status['last_business_success_at']) <= 60
            and 0 <= now - status['last_business_success_at']
            and report.get('status') in ('idle_no_due_items','outbox_enqueued','cleaned_no_new_outbox')
            and report.get('qwen_mode') == 'realtime' and report.get('dry_run') is False
            and not report['counts'].get('batch_waiting'))


def wake(root, now, mode, submit):
    from .local_runtime import lock
    if mode not in ('observe','pilot','full') or not (root/'initialized.json').exists():
        return 'disabled'
    marker = root/'cadence-wake.json'
    with lock(root,'cadence-wake'):
        # No model call or original post in this process. The cleaner rereads
        # fresh snapshots and enforces revision, retry time and queue limits.
        # Recheck receipt before dispatch without taking the clean lock. GitHub serializes
        # clean jobs, and the existing cleaner lock protects the queue.
        if not ready(root,now):
            return 'paused'
        status_before = read_role_status(root,'clean')
        previous = status_before['last_business_success_at']
        if now - previous < 1800:
            return 'recent'
        if marker.exists():
            receipt = json.loads(marker.read_text())
            if now - receipt['at'] < 1800 or (mode == 'pilot' and receipt['sha']==os.getenv('GITHUB_SHA')):
                return 'reserved'
        work = measure(root,now)
        if work['conflicting_ties']:
            return 'conflict'
        if not work['distinct_due_or_unsynced']:
            return 'idle'
        if mode == 'observe':
            return 'would_dispatch'
        if rollout() != mode or read_role_status(root,'clean') != status_before:
            return 'changed'
        # Reserve before POST, including on lost acknowledgements.
        _atomic_write(marker, {'at':now,'sha':os.getenv('GITHUB_SHA')})
        submit('telegram_clean.yml',dict(max_calls='5' if mode=='pilot' else '150',
               duration='1',queue_limit='5' if mode=='pilot' else '200',
               backlog_limit='0',self_continue='false'))
        return 'submitted'


def tick(root, worker, cycle, submit):
    if worker != 0 or cycle % 3 or not os.getenv('GH_WORKFLOW_TOKEN') or not os.getenv('GITHUB_REPOSITORY'):
        return
    mode = rollout()
    if mode == 'off':
        return
    from fmr_core.traffic import TrafficLimit
    try:
        outcome = wake(root,time.time(),mode,submit)
    except TrafficLimit:
        raise
    except BlockingIOError:
        outcome = 'busy'
    except Exception as exc:
        # A scheduler failure cannot terminate a healthy fetch shard.
        outcome = 'failed_'+type(exc).__name__
    print(json.dumps(dict(event='cleaner_wake',outcome=outcome)),flush=True)


def continuation(root, now):
    """Return old pending count or bounded current work. Never dispatch here."""
    report = json.loads((root/'v2-clean-latest.json').read_text())
    if report.get('counts',{}).get('batch_waiting'):
        return 0
    if rollout() == 'full':
        if not ready(root,now):
            return 0
        work = measure(root,now)
        return 0 if work['conflicting_ties'] else work['distinct_due_or_unsynced']
    path = root/'clean/search-v3/search.sqlite'
    if not path.is_file():
        return 0
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10)) as db:
        return db.execute("SELECT COUNT(*) FROM tg_cleaning_queue WHERE status='pending'").fetchone()[0]


if __name__ == '__main__':
    print(continuation(Path(os.environ['FMR_TG_STATE_DIR']), time.time()))
