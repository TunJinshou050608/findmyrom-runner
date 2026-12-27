"""Freeze the exclusion confirmation rollout for the lifetime of a cleaner cycle."""
from pathlib import Path
import json
import os

POLICY = Path('/etc/fmr-meter/tg-confirm.json')


def quota():
    try:
        data = json.loads(POLICY.read_text())
        sha = os.environ.get('GITHUB_SHA')
        if sha and data['sha'] == sha:
            return {'pilot': 3, 'expand': 20, 'full': None}.get(data['mode'], 0)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return 0
