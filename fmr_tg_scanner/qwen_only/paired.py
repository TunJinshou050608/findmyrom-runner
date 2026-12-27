"""Bounded read-only model comparison. Never enter the cleaner or write its state."""
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from ..attributed_extractor import ChannelProfileMatcher, DeviceLookupIndex, normalize_stored_message
from ..device_snapshot import SNAPSHOT_FILENAME, snapshot_to_catalogue_names
from ..official_registry import load_official_registry
from ..traffic import cycle
from .realtime import payload
from .runner import QwenClient, _SHAPE

LIMIT = 30
MAX_BYTES = 12000
CONTROLS = {
    'paid': 'Paid ROM. You must pay to download this build.',
    'withdrawn': 'Build withdrawn. Do not install.',
    'gsi': 'Generic System Image GSI only, all devices.',
    'stock': 'Original stock factory firmware from Xiaomi. Unmodified official MIUI.',
    'free': 'Free download. Optional donations welcome.',
    'release': 'Stable new release.',
}


def sample(root, offset):
    if offset not in (0, 1):
        raise ValueError('invalid fold')
    names, _ = snapshot_to_catalogue_names(json.loads((root.parent / SNAPSHOT_FILENAME).read_text()))
    lookup = DeviceLookupIndex(names)
    matcher = ChannelProfileMatcher(lookup)
    path = root / 'clean/search-v3/search.sqlite'
    profiles, selected, seen = {}, [], set()
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        for key, value in db.execute("SELECT key,value FROM tg_search_meta WHERE key LIKE 'profile:%'"):
            try:
                value = json.loads(value)
            except ValueError:
                pass
            if isinstance(value, str) and value.strip():
                profiles[key[8:].strip().lower().lstrip('@')] = value
        def profile(msg):
            return matcher.resolve_single_device(profiles.get(msg['channel_username']))
        for group, state, count in [('review','qwen_response_review',16),('control','published_outbox',8)]:
            accepted = 0
            for row in db.execute("""
                SELECT m.* FROM tg_cleaning_queue q JOIN tg_raw_messages m
                USING(post_key,content_revision_hash,shared_body_hash)
                WHERE m.process_status=? AND q.status=?
                  AND (q.last_error='invalid_response' OR q.status='done')
                ORDER BY q.updated_at DESC,q.post_key LIMIT 200""",
                (state, 'done' if group == 'control' else state)):
                msg = normalize_stored_message(dict(row))
                if not re.fullmatch(r'[a-z][a-z0-9_]{3,31}',msg['channel_username']):
                    continue
                if row['shared_body_hash'] in seen:
                    continue
                if not within_limit(msg,lookup,profile(msg)):
                    continue
                seen.add(row['shared_body_hash'])
                accepted += 1
                if accepted > offset*count:
                    selected.append((group,msg))
                if accepted == (offset+1)*count:
                    break
            if accepted < (offset+1)*count:
                raise RuntimeError('insufficient sample')
    for i, (label, note) in enumerate(CONTROLS.items()):
        msg = normalize_stored_message(dict(channel_username='exampledev',msg_id=100+i,
            published_timestamp=1720000000,
            text='TestOS v1.3 | Android 14\n#garnet\nNew ROM release\nBy @ExampleDev\n'
                 'Download https://example.org/test.zip\n'+note))
        selected.append((label,msg))
    return lookup,profile,selected


def within_limit(msg, lookup, profile):
    for second in (False,True):
        body = payload(msg, lookup, profile, second=second)
        size = sum(len(m['content'].encode()) for m in body['messages'])
        if not second:
            size += len(_SHAPE.encode())
        if size > MAX_BYTES or body['max_tokens'] != 1000:
            return False
    return True


def emit(counts, client, result, start, offset, index, group, variant, action):
    counts['requests'] += client.requests
    counts['nano_cny'] += client.billing['estimated_nano_cny']
    if (result['error'] not in (None,'','invalid_response')
            or not 1 <= client.requests <= 2
            or client.requests != client.billing['realtime_requests']
            or client.billing['max_input_tokens'] > 16000
            or counts['requests'] > 124 or counts['nano_cny'] > 420000000):
        raise RuntimeError('comparison stopped')
    print(json.dumps(dict(event='paired_model',fold=offset,i=index,group=group,
        arm=variant,action=action,errors={k.value:v for k,v in client.invalid_responses.items()},
        detail=client.schema_details,ms=round((time.monotonic()-start)*1000),
        billing=client.billing)),flush=True)


def compare(root, offset):
    lookup, profile, selected = sample(root,offset)
    if len(selected) != LIMIT or not all(within_limit(m,lookup,profile(m)) for _,m in selected):
        raise ValueError('invalid sample size')
    registry = load_official_registry()
    counts = Counter()
    with cycle(root,'clean',None) as meter:
        for index,(group,msg) in enumerate(selected):
            if counts['requests'] > 118 or counts['nano_cny'] > 390000000:
                raise RuntimeError('comparison reserve')
            client = QwenClient(lookup,profile,registry)
            if client.mode != 'realtime':
                raise ValueError('realtime only')
            client.ensure_configured()
            client.shape_posts.add(msg['post_key'])
            start = time.monotonic()
            result, = client.extract_batch([msg],2)
            checked = client.schema_details['checks']
            if checked:
                if result.get('confirmation') is None or result['raw_model'] is not None:
                    raise RuntimeError('unexpected supplemental outcome')
                action = result['confirmation']
            elif result['ok']:
                action = client.resolve(msg,result['raw_model'])[0]['decision']
            else:
                action = 'invalid'
            emit(counts,client,result,start,offset,index,group,'guard',action)
            # Both paths share the exact initial response. Only when the old
            # path failed do we measure up to two independent base retries.
            if checked or action == 'invalid':
                for attempt in (1,2):
                    baseline = QwenClient(lookup,profile,registry)
                    start = time.monotonic()
                    old, = baseline.extract_batch([msg],2)
                    prior = baseline.resolve(msg,old['raw_model'])[0]['decision'] if old['ok'] else 'invalid'
                    emit(counts,baseline,old,start,offset,index,group,'retry'+str(attempt),prior)
                    if old['ok']:
                        break
                if prior == 'invalid' and action not in ('review','invalid'):
                    counts['previously_unresolved_exclusions'] += 1
                if prior in ('eligible','withdraw') and checked:
                    counts['baseline_late_'+prior] += 1
        recorded = meter.counters['clean_llm']
        if recorded['requests'] != counts['requests'] or not recorded['download_bytes']:
            raise RuntimeError('comparison meter mismatch')
        print(json.dumps(dict(event='paired_total',counts=counts)),flush=True)


if __name__ == '__main__':
    compare(Path(os.environ['FMR_TG_STATE_DIR']), int(os.environ['FMR_PAIRED_FOLD']))
