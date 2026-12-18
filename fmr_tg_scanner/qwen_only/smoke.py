"""One synthetic release, at most two metered calls. No production queue access."""
from collections import Counter
from contextlib import closing
import time
import json
import os
from pathlib import Path

from ..attributed_extractor import DeviceLookupIndex, normalize_stored_message, materialize_publishable_items
from ..official_registry import load_official_registry
from ..traffic import cycle
from .runner import QwenClient


def batch_check(root, client, msg):
    from .batches import Batches
    from ..storage import SQLiteDB
    from ..local_runtime import lock
    usage, counts = Counter(), Counter()
    key = client.cache_key(msg, "synthetic-v1")
    with lock(root, "qwen-smoke"), closing(SQLiteDB(root / "qwen-smoke.sqlite")) as db:
        jobs = Batches(db, client, time.time(), counts, usage)
        jobs.poll()
        state, raw = jobs.lookup(key, msg)
        if state == "new":
            jobs.submit([(msg, key, False)])
        elif state == "ready":
            db.execute("DELETE FROM qwen_results WHERE key=?", (key,))
            return raw, usage
        elif state != "waiting":
            raise RuntimeError(state)
        print(json.dumps(dict(synthetic="pending", mode="batch", counts=counts)))
        return None, usage


def smoke(root):
    lookup = DeviceLookupIndex({'garnet': ['Redmi Note 13 Pro']})
    msg = normalize_stored_message(dict(
        channel_username='exampledev', msg_id=121, published_timestamp=1720000000,
        text='TestOS v1.3 | Android 14\n#garnet\nNew ROM release\nKernel 5.10.218\n'
             'By @ExampleDev\nDownload https://example.org/test.zip\nOptional donations welcome',
    ))
    client = QwenClient(lookup, lambda _: None, load_official_registry())
    client.ensure_configured()
    with cycle(root, 'clean', None) as meter:
        if client.mode == 'batch':
            raw, usage = batch_check(root, client, msg)
            if raw is None:
                return
        else:
            result, = client.extract_batch([msg], 2)
            if not result['ok']:
                raise RuntimeError(result['error'])
            raw, usage = result['raw_model'], result['usage']
        facts, profile = client.resolve(msg, raw)
        output = materialize_publishable_items(msg, facts, lookup, channel_profile_device=profile, infer_paid=False)
        if ([item['device_codename'] for item in output['publishable']] != ['garnet']
                or str(facts['project_version']['value']).lstrip('v') != '1.3'):
            raise RuntimeError('Qwen synthetic release mismatch')
        counters = meter.counters['clean_llm']
        if not counters['download_bytes'] or (client.mode == 'realtime' and counters['requests'] != client.requests):
            raise RuntimeError('incomplete Qwen traffic counters')
        print(json.dumps(dict(model=client.model_name, mode=client.mode, billing=dict(client.billing),
                              tokens=usage, synthetic='passed')))


if __name__ == '__main__':
    smoke(Path(os.environ['FMR_TG_STATE_DIR']))
