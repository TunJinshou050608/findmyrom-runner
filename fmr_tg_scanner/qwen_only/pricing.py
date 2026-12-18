"""Qwen3.7-Flash mainland estimates, 2026-12-17. Charge each response separately."""
from .provider import usage_stats

MAX_INPUT_BYTES = 24_000
# Alibaba's price table lists 32K/256K. Use decimal thresholds for a
# conservative estimate at the boundaries until reconciled with invoices.
TIER_LIMITS = (32_000, 256_000)


def guard(body):
    """Bound the full text of one prompt including the system instructions."""
    messages = body.get('messages') if isinstance(body, dict) else None
    if not isinstance(messages, list) or not messages:
        raise ValueError('qwen_invalid_messages')
    size = 0
    for msg in messages:
        if not isinstance(msg, dict) or not isinstance(msg.get('content'), str):
            raise ValueError('qwen_invalid_messages')
        size += len(msg['content'].encode('utf-8'))
        if size > MAX_INPUT_BYTES:
            raise ValueError('qwen_input_too_large')


def charge(usage, mode):
    """Return additive counters. Cost is an integer in billionths of one yuan."""
    if mode not in ('realtime', 'batch'):
        raise ValueError('qwen_invalid_mode')
    try:
        counts = usage_stats(usage)
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError('qwen_invalid_usage') from None
    inputs = usage['prompt_tokens']
    output = counts['completion_tokens']
    tier = 1 + sum(inputs > threshold for threshold in TIER_LIMITS)
    # Full prompt determines the price of all input and output tokens.
    # Batch gets half price and no implicit cache discount.
    if mode == 'batch':
        base = 100 * inputs + 400 * output
    else:
        base = (200 * counts['prompt_cache_miss_tokens']
                + 40 * counts['prompt_cache_hit_tokens'] + 800 * output)
    return {
        'input_tokens': inputs,
        'estimated_nano_cny': base * (1, 3, 6)[tier - 1],
        f'tier_{tier}_requests': 1,
        f'{mode}_requests': 1,
    }
