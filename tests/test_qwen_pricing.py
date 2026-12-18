from collections import Counter

import pytest

from fmr_tg_scanner.qwen_only.pricing import charge, guard


def test_guard_counts_system_and_utf8_content():
    body = {'messages': [{'content': 'abc'}, {'content': '帖' * 7999}]}
    guard(body)
    body['messages'][0]['content'] += '!'
    with pytest.raises(ValueError, match='qwen_input_too_large'):
        guard(body)


@pytest.mark.parametrize('body', [None, {}, {'messages': []}, {'messages': [{'content': []}]}])
def test_invalid_body(body):
    with pytest.raises(ValueError):
        guard(body)


@pytest.mark.parametrize('inputs,tier,factor', [(32000, 1, 1), (32001, 2, 3),
                                               (256000, 2, 3), (256001, 3, 6)])
def test_entire_request_uses_one_tier(inputs, tier, factor):
    usage = dict(prompt_tokens=inputs, completion_tokens=37,
                 prompt_tokens_details={'cached_tokens': 1000})
    for mode, cost in [('batch', inputs * 100 + 37 * 400),
                       ('realtime', (inputs - 1000) * 200 + 40000 + 37 * 800)]:
        result = charge(usage, mode)
        assert result[f'tier_{tier}_requests'] == 1
        assert result['estimated_nano_cny'] == cost * factor
        assert result['input_tokens'] == inputs
        assert result[f'{mode}_requests'] == 1
        assert all(type(v) is int for v in result.values())


def test_retries_or_jsonl_lines_are_charged_individually():
    aggregate = Counter()
    for _ in range(2):
        aggregate.update(charge(dict(prompt_tokens=30000, completion_tokens=10), 'batch'))
    assert aggregate['tier_1_requests'] == 2
    assert aggregate['estimated_nano_cny'] == 6_008_000


@pytest.mark.parametrize('usage', [None, {}, dict(prompt_tokens=True, completion_tokens=2),
                                   dict(prompt_tokens=1, completion_tokens=-1),
                                   dict(prompt_tokens=1, completion_tokens=0,
                                        prompt_tokens_details={'cached_tokens': 2})])
def test_invalid_usage(usage):
    with pytest.raises(ValueError):
        charge(usage, 'batch')


def test_unknown_mode():
    with pytest.raises(ValueError):
        charge(dict(prompt_tokens=5, completion_tokens=0), 'unknown')
