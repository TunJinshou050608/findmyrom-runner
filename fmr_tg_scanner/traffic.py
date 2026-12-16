"""Limit metering to active local-runtime TG jobs, leaving standalone utilities unchanged."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import json

from fmr_core.traffic import TrafficMeter

_current: ContextVar[TrafficMeter | None] = ContextVar("tg_traffic", default=None)


@contextmanager
def cycle(root, role, worker):
    name = f"@tg:fetch-{worker}" if role == "fetch" else "@tg:clean"
    with TrafficMeter(root, name) as meter:
        token = _current.set(meter)
        try:
            yield meter
            meter.check()
        finally:
            _current.reset(token)
            print(json.dumps({"event": "tg_traffic", "worker": name, "traffic": meter.counters,
                              "stopped": meter.stopped}), flush=True)


def watch(client, task):
    meter = _current.get()
    return meter.watch(client, task) if meter is not None else nullcontext()
