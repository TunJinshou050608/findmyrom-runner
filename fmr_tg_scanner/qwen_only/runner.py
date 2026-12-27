"""Adapter for the 103 cleaner. Keep Qwen facts in a separate ledger namespace."""
import asyncio
from collections import Counter
from .pricing import guard, charge
from functools import partial
import hashlib
import json
import os
import re
import time

from ..attributed_extractor import TransientLLMError, normalize_and_verify_extraction
from ..traffic import watch
from . import DashScope, fetch, MODEL, payload, InvalidResponseReason, _Paused
from .structured import extract, payment_text
from .paid import access

SPEC = 'qwen-selection-v1'
_WITHDRAW = re.compile(
    r'(?im)^\W*(?:(?:this|the|previous|last) )?(?:build|rom|release|update) '
    r'(?:(?:is|was|has been) )?(?:withdrawn|pulled|retracted|recalled)\b'
    r'|^\W*(?:本次|该|此|本)?(?:版本|构建|刷机包|包)(?:已被|已)?(?:撤回|下架|召回)'
)
# Persist cooldown across cycles within a single local_runtime process.
_resume = 0.0


_BOOL_KEYS = ('release','withdrawn','stock','gsi','paid')
_SHAPE = ('\n返回单个 JSON 对象。无论主包类别如何，都要逐项判断 release、withdrawn、'
                'stock、gsi、paid。五个键各出现一次，取值仅限 JSON 布尔 true 或 false。'
                '即使其中一个条件成立也要完成所有字段。禁止用数字、字符串或 null 代替布尔值。')


def schema_details(raw):
    if not isinstance(raw, dict):
        return ['not_object']
    result = []
    for k in _BOOL_KEYS:
        if type(raw.get(k)) is not bool:
            label = 'missing' if k not in raw else 'null' if raw[k] is None else 'type'
            result.append(k+'_'+label)
    if any(raw.get(k) is not None and raw[k] is not False for k in _BOOL_KEYS[1:]):
        result.append('protected_signal')
    return result


def needs_confirmation(msg,raw):
    # Only the observed malformed exclusion class. All other cases retain
    # the existing retry policy, especially ambiguous withdrawals.
    return (isinstance(raw,dict) and 'withdrawn' in raw and raw['withdrawn'] is None
            and not _WITHDRAW.search(msg['raw_text'])
            and any(raw.get(k) is True for k in ('stock','gsi','paid'))
            and all(raw.get(k) is None or type(raw[k]) is bool for k in _BOOL_KEYS))


class _InvalidModel(TransientLLMError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__('qwen_invalid_' + reason.value.removeprefix('model_'))


class QwenClient:
    model_name = MODEL

    def __init__(self, lookup, profile_for, registry):
        self.lookup = lookup
        self.profile_for = profile_for
        self.normalize = partial(normalize_and_verify_extraction, registry=registry, infer_paid=False)
        self.key = os.getenv('DASHSCOPE_API_KEY', '')
        self.mode = os.getenv('FMR_QWEN_MODE', 'realtime')
        if self.mode not in ('realtime','batch'):
            raise ValueError('invalid FMR_QWEN_MODE')
        self.billing = Counter()
        self.invalid_responses = Counter()
        self.verifications = set()
        self.schema_details = Counter()
        self.shape_posts = set()
        self.requests = 0
        self.retry_after = 0

    def meter(self, amount):
        self.billing.update(amount)
        self.billing['max_input_tokens'] = max(self.billing['max_input_tokens'], amount['input_tokens'])

    def check_size(self, msg):
        # Reserve room for the stricter second prompt before spending on a first pass.
        guard(payload(msg, self.lookup, self.profile_for(msg), second=True))

    def ensure_configured(self):
        if not re.fullmatch(r'sk-[!-~]+', self.key):
            raise TransientLLMError('DASHSCOPE_API_KEY missing or invalid')
        if time.monotonic() < _resume:
            raise TransientLLMError('qwen_rate_limited')

    def cache_key(self, msg, base):
        profile = self.profile_for(msg)
        data = [SPEC, base, profile, payload(msg, self.lookup, profile)]
        return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()

    def resolve(self, msg, raw):
        if not isinstance(raw, dict) or not all(
            type(raw.get(k)) is bool for k in ('release','withdrawn','stock','paid','gsi')
        ):
            raise _InvalidModel(InvalidResponseReason.MODEL_SCHEMA)
        if raw['withdrawn']:
            confirmed = bool(msg.get('channel_username') and _WITHDRAW.search(msg['raw_text']))
            n = self.normalize(dict(is_release=False, is_withdrawal=confirmed), msg)
            if not confirmed:
                n.update(decision='withdrawal_review', decision_reason='unconfirmed_withdrawal')
            return n, None
        if access(payment_text(msg), raw['paid']) == 'block':
            n = self.normalize(dict(is_release=True, resource_kind='rom', is_paid_access=True), msg)
            n.update(decision='excluded_paid_resource', decision_reason='explicit_payment_gate')
            return n, None
        if raw['gsi']:
            n = self.normalize(dict(is_release=False), msg)
            n.update(decision='excluded_non_core_resource', decision_reason='gsi')
            return n, None
        n, holds, channel = extract(raw, msg, self.lookup, self.profile_for(msg), self.normalize)
        if n is None:
            if not holds or 'schema' in holds:
                raise _InvalidModel(InvalidResponseReason.MODEL_SELECTION)
            n = self.normalize(dict(is_release=False), msg)
        if holds:
            n.update(decision='evidence_review', decision_reason=holds[0])
        elif not n['is_release']:
            n['decision_reason'] = 'qwen_not_release'
        return n, channel

    def confirm_exclusion(self, msg, first, other):
        if (not needs_confirmation(msg, first) or not isinstance(other,dict)
                or not all(type(other.get(k)) is bool for k in _BOOL_KEYS)
                or other['withdrawn'] or any(first.get(k) is not None and first[k] is not other[k]
                                            for k in _BOOL_KEYS)):
            return 'review'
        try:
            facts,_ = self.resolve(msg,other)
        except (TransientLLMError, TypeError, KeyError, ValueError, AttributeError, IndexError, RecursionError):
            return 'review'
        decision = facts['decision']
        if decision in ('excluded_non_core_resource','excluded_paid_resource',
                        'excluded_stock_firmware','excluded_not_release'):
            return decision
        return 'review'

    def extract_batch(self, messages, budget):
        return asyncio.run(self._batch(messages, budget))

    async def _batch(self, messages, budget):
        global _resume
        async with DashScope(self.key) as api:
            self.invalid_responses.clear()
            self.schema_details.clear()

            async def one(msg):
                used = 0
                first_cost = 0
                response_reason = InvalidResponseReason.UNCLASSIFIED

                def diagnose(reason):
                    nonlocal response_reason
                    response_reason = reason

                async def request(body):
                    nonlocal used, first_cost
                    if api.requests >= budget or used >= 2:
                        raise _Paused('verification_budget_exhausted')
                    diagnose(InvalidResponseReason.UNCLASSIFIED)
                    used += 1
                    raw, usage = await api(body, diagnose=diagnose)
                    try:
                        amount = charge(usage, 'realtime')
                    except ValueError:
                        diagnose(InvalidResponseReason.USAGE)
                        raise
                    if used == 1:
                        first_cost = amount["estimated_nano_cny"]
                    self.meter(amount)
                    return raw, usage

                error, raw, usage = await fetch(msg, self.lookup, self.profile_for(msg), request,
                                                verification=msg["post_key"] in self.verifications)
                if not error:
                    try:
                        self.resolve(msg, raw)
                    except _InvalidModel as exc:
                        if response_reason is InvalidResponseReason.UNCLASSIFIED:
                            diagnose(exc.reason)
                        error = 'invalid_response'
                    except (TransientLLMError, TypeError, KeyError, ValueError, AttributeError,
                            IndexError, RecursionError):
                        diagnose(InvalidResponseReason.MODEL_VALIDATION)
                        error = 'invalid_response'
                confirmation = None
                if (error == 'invalid_response' and response_reason is InvalidResponseReason.MODEL_SCHEMA
                        and msg['post_key'] in self.shape_posts and used == 1 and budget >= 2
                        and msg['post_key'] not in self.verifications and needs_confirmation(msg,raw)):
                    # No recursive verification. Reuse the existing two-call allowance.
                    self.schema_details.update(schema_details(raw))
                    self.schema_details['checks'] += 1
                    self.schema_details['shared_first_nano_cny'] += first_cost

                    async def confirm_request(_):
                        body = payload(msg,self.lookup,self.profile_for(msg))
                        body['messages'][0]['content'] += _SHAPE
                        return await request(body)

                    problem, other, extra = await fetch(msg,self.lookup,self.profile_for(msg),
                                                        confirm_request,verification=True)
                    usage = dict(Counter(usage)+Counter(extra))
                    if problem:
                        error = problem
                    else:
                        confirmation = self.confirm_exclusion(msg,raw,other)
                        if confirmation == 'review':
                            diagnose(InvalidResponseReason.MODEL_SCHEMA)
                        else:
                            error = None
                        raw = None
                if error == 'invalid_response':
                    self.invalid_responses[response_reason] += 1
                    if response_reason is InvalidResponseReason.MODEL_SCHEMA and not confirmation:
                        self.schema_details.update(schema_details(raw))
                return dict(post_key=msg['post_key'], ok=not error, error=error,
                            raw_model=None if error else raw, usage=usage, confirmation=confirmation)

            with watch(api._client, 'clean_llm'):
                # Reserve one possible verification per message. Reuse unused slots
                # in the next wave. Unstarted messages remain in the original queue.
                results = []
                while len(results) < len(messages) and budget - api.requests >= 2:
                    start = len(results)
                    wave = messages[start:start + (budget - api.requests) // 2]
                    results.extend(await asyncio.gather(*(one(m) for m in wave)))
                    if api.retry_after or api._auth_failed:
                        break
                if budget == 1:
                    results.append(await one(messages[0]))
            self.requests = api.requests
            self.retry_after = int(api.retry_after + 0.999)
            if self.retry_after:
                _resume = time.monotonic() + self.retry_after
            return results
