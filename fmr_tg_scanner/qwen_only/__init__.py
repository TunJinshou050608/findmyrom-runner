"""Read-only extraction. Caller owns the device catalogue and scheduling."""
import asyncio
import json
import time
from collections import Counter
from email.utils import parsedate_to_datetime
from enum import Enum

import httpx

from .realtime import payload, required, MODEL
from .provider import assess, usage_stats


class InvalidResponseReason(Enum):
    PROVIDER_JSON = 'provider_json'
    PROVIDER_ENVELOPE = 'provider_envelope'
    USAGE = 'provider_usage'
    FINISH_LENGTH = 'finish_length'
    FINISH_OTHER = 'finish_other'
    REASONING = 'unexpected_reasoning'
    MODEL_JSON = 'model_json'
    MODEL_SCHEMA = 'model_schema'
    MODEL_SELECTION = 'model_selection'
    MODEL_VALIDATION = 'model_validation'
    UNCLASSIFIED = 'unclassified'


_RESPONSE_ERRORS = (KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError)


class _Paused(Exception):
    """Local signal. Never include an HTTP body, key or message in it."""


async def evaluate(msg, lookup, profile, request):
    from fmr_tg_scanner.attributed_extractor import (
        normalize_and_verify_extraction, materialize_publishable_items,
    )
    from fmr_tg_scanner.quality_audit import quality_errors

    from functools import partial
    error, raw, usage = await fetch(msg, lookup, profile, request)
    if error:
        return error, [], usage
    action, items = assess(msg, raw, lookup, profile,
                           partial(normalize_and_verify_extraction, infer_paid=False),
                           partial(materialize_publishable_items, infer_paid=False), quality_errors)
    return action, items, usage


async def fetch(msg, lookup, profile, request, *, verification=False):
    usage = Counter()
    for attempt in range(int(verification), 2):
        try:
            body = payload(msg, lookup, profile, second=bool(attempt))
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            return 'input_review', None, dict(usage)
        try:
            raw, counts = await request(body)
            usage.update(usage_stats(counts))
        except _Paused as exc:
            return exc.args[0], None, dict(usage)
        except (httpx.HTTPError, TimeoutError, asyncio.TimeoutError):
            return 'transport_review', None, dict(usage)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError):
            return 'invalid_response', None, dict(usage)
        try:
            if attempt or not required(raw, msg):
                return None, raw, dict(usage)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError):
            return 'input_review', None, dict(usage)


def _cooldown(header):
    try:
        seconds = int(header)
    except (TypeError, ValueError):
        try:
            seconds = parsedate_to_datetime(header).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError, OSError):
            return 60
    return max(1, min(seconds, 86400))


class DashScope:
    """Share one client per worker. No automatic HTTP retries or redirects."""

    def __init__(self, key, *, concurrency=4):
        if not isinstance(key, str) or not key.startswith('sk-') or len(key) <= 3 or not key.isascii() or not key.isprintable() or ' ' in key:
            raise ValueError('API credential required')
        if type(concurrency) is not int or concurrency < 1:
            raise ValueError('positive concurrency required')
        self._slots = asyncio.Semaphore(concurrency)
        self.requests = 0
        self._auth_failed = False
        self._resume_at = 0.0
        self._client = httpx.AsyncClient(
            timeout=45, trust_env=False, follow_redirects=False,
            headers={'Authorization': 'Bearer ' + key},
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self._client.aclose()

    @property
    def retry_after(self):
        return max(0.0, self._resume_at - time.monotonic())

    async def __call__(self, body, *, diagnose=None):
        if body.get('model') != MODEL or body.get('enable_thinking') is not False:
            raise ValueError('unexpected request')
        from .pricing import guard
        guard(body)
        async with self._slots:
            if self._auth_failed:
                raise _Paused('auth_review')
            if self.retry_after:
                raise _Paused('rate_limited')
            self.requests += 1
            result = await asyncio.wait_for(self._client.post(
                'https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions',
                json=body,
            ), timeout=45)
            if result.status_code in (401, 403):
                self._auth_failed = True
                raise _Paused('auth_review')
            if result.status_code == 429:
                delay = _cooldown(result.headers.get('Retry-After'))
                self._resume_at = max(self._resume_at, time.monotonic() + delay)
                raise _Paused('rate_limited')
            result.raise_for_status()
            try:
                data = result.json()
            except (ValueError, RecursionError):
                if diagnose is not None:
                    diagnose(InvalidResponseReason.PROVIDER_JSON)
                raise
            return decode_reply(data, diagnose=diagnose)


def decode_reply(data, *, diagnose=None):
    def failed(reason, counts):
        if diagnose is not None:
            diagnose(reason)
        return None, counts

    try:
        counts = data['usage']
    except _RESPONSE_ERRORS:
        if diagnose is not None:
            diagnose(InvalidResponseReason.PROVIDER_ENVELOPE)
        raise

    try:
        choice = data['choices'][0]
        finish = choice['finish_reason']
        if finish == 'length':
            return failed(InvalidResponseReason.FINISH_LENGTH, counts)
        if finish != 'stop':
            return failed(InvalidResponseReason.FINISH_OTHER, counts)
        message = choice['message']
        if message.get('reasoning_content'):
            return failed(InvalidResponseReason.REASONING, counts)
        content = message['content']
    except _RESPONSE_ERRORS:
        return failed(InvalidResponseReason.PROVIDER_ENVELOPE, counts)

    try:
        return json.loads(content), counts
    except _RESPONSE_ERRORS:
        return failed(InvalidResponseReason.MODEL_JSON, counts)
