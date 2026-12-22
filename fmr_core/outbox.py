"""Commit catalogue invalidations with their D1 mutations. HTTP only wakes Core."""
from email.utils import parsedate_to_datetime
from functools import lru_cache
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import time

import requests

LOG = logging.getLogger(__name__)
DIRTY = """INSERT INTO catalog_outbox(enqueue_key,entity_type,entity_id,device_slug,reason,priority)
VALUES(?, 'device', ?, ?, 'crawler', ?) ON CONFLICT(enqueue_key) DO NOTHING"""
REVOKE = """INSERT INTO resource_revocations(resource,revoked,reason,updated_at)
VALUES(?,1,?,unixepoch()) ON CONFLICT(resource) DO UPDATE SET
revoked=1,reason=excluded.reason,updated_at=unixepoch()
WHERE resource_revocations.revoked=0"""
# Core accepts arbitrary admin reasons, including "withdraw". Its atomic
# admin:revoke:<key>:<device>:<resource> receipt distinguishes those decisions.
# Older runners could overwrite an active admin reason with "withdraw". Keep
# those ambiguous rows blocked even if the admin receipt predates the overwrite.
# New withdrawals only replace inactive rows, so a prior, lifted hold is safe.
REINSTATE_TG = """UPDATE resource_revocations SET revoked=0,updated_at=unixepoch()
WHERE resource=? AND revoked=1 AND reason IN ('tg:withdraw','withdraw')
AND EXISTS (SELECT 1 FROM custom_resources
            WHERE public_token=resource_revocations.resource AND maintainer_opted_out=0)
AND NOT EXISTS (SELECT 1 FROM catalog_outbox
                WHERE enqueue_key GLOB 'admin:revoke:*'
                  AND substr(enqueue_key,-length(resource_revocations.resource)-1)=':'||resource_revocations.resource
                  AND (resource_revocations.reason='withdraw' OR created_at>=resource_revocations.updated_at))"""
LABEL = r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?'
ORIGIN = re.compile(r'https://' + LABEL + r'(?:\.' + LABEL + r')*')
SLUG = re.compile(r'[a-zA-Z0-9_-]{1,96}')


def _digest(obj):
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _retry_seconds(value):
    if not value:
        return 0
    try:
        if re.fullmatch(r'[0-9]+', value):
            return min(30, int(value[:10]))
        return max(0, min(30, math.ceil(parsedate_to_datetime(value).timestamp() - time.time())))
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def notify_core_publish(slugs, key, *, publish_url=None, secret=None, session=None, sleeper=time.sleep):
    origin = os.getenv('FMR_CORE_PUBLISH_URL') if publish_url is None else publish_url
    bearer = os.getenv('CRAWLER_INGRESS_SECRET') if secret is None else secret
    if not origin or not bearer:
        return {'sent': 0, 'skipped': 'unconfigured'}
    if (len(origin) > 261 or not ORIGIN.fullmatch(origin) or not re.fullmatch(r'[!-~]+', bearer)
            or not re.fullmatch(r'[a-f0-9]{64}', key)):
        return {'sent': 0, 'skipped': 'invalid'}
    sent = 0
    own = session is None
    if own:
        session = requests.Session()
        session.trust_env = False  # no .netrc or ambient proxies for the ingress credential
    try:
        for slug in sorted(set(slugs)):
            if not SLUG.fullmatch(slug):
                continue
            for backoff in (2, 10, None):
                status = 'timeout'
                try:
                    res = session.post(origin + '/internal/crawler/publish',
                        headers={'Authorization': 'Bearer ' + bearer},
                        json={'device': slug, 'key': key}, timeout=(3, 5), allow_redirects=False)
                    status = res.status_code
                    if 200 <= status < 300:
                        sent += 1
                        break
                    if status != 429 and not 500 <= status < 600:
                        LOG.warning('Core wake status=%s slug=%s', status, slug)
                        return {'sent': sent}
                    if backoff:
                        backoff = max(backoff, _retry_seconds(res.headers.get('Retry-After')))
                except (requests.Timeout, TimeoutError):
                    pass
                except Exception:
                    LOG.warning('Core wake status=transport slug=%s', slug)
                    return {'sent': sent}
                if backoff is None:
                    LOG.warning('Core wake status=%s slug=%s', status, slug)
                    return {'sent': sent}
                sleeper(backoff)
        return {'sent': sent}
    finally:
        if own:
            session.close()


@lru_cache(maxsize=1)
def _local_schema():
    # Only migration 0014, even if later revisions extend the schema.
    from .d1_client import split_sql_statements
    script = Path(__file__).with_name('schema.sql').read_text(encoding='utf-8')
    start = script.index('CREATE TABLE IF NOT EXISTS catalog_outbox (')
    return tuple((sql, ()) for sql in split_sql_statements(script[start:])[:3])


def commit_catalog_batch(db, statements, slugs, *, event, operation, payload, revocations=(),
                         revocation_reason=None):
    """One physical transaction. Callers chunk business items BEFORE calling this."""
    if not statements:
        return
    devices = sorted(set(slugs))
    revoked = sorted(set(revocations))
    if not devices and not revoked:
        raise ValueError('Missing catalogue identity')
    batch = list(statements)
    if getattr(db, 'mode', None) == 'sqlite':
        # Support pre-migration local replicas. Never issue DDL to production.
        batch[:0] = _local_schema()
    # Keep the original operation in the event key for replay compatibility.
    reason = revocation_reason or operation
    batch.extend((REVOKE, (token, reason)) for token in revoked)
    digest = _digest([payload, revoked])
    keys = {}
    for slug in devices:
        if not SLUG.fullmatch(slug):
            raise ValueError('Invalid device slug')
        key = keys[slug] = _digest([event, operation, slug, digest])
        batch.append((DIRTY, (f'crawler:publish:{key}:{slug}', slug, slug, int(bool(revoked)))))
    db.execute_batch(batch)
    # Any single wake drains the durable queue. Bound downtime impact to one
    # retry sequence per batch and never replay a committed transaction.
    if keys:
        slug = devices[0]
        try:
            notify_core_publish([slug], keys[slug])
        except Exception:
            LOG.warning('Core wake status=unavailable slug=%s', slug)
