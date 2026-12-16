"""Offline ledger verification. No external requests or live state."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3

import pytest

from fmr_core.traffic import TrafficMeter
from ops import traffic_report as tr


@pytest.fixture()
def ledger(tmp_path,monkeypatch):
    monkeypatch.setenv("FMR_TRAFFIC_DIR",str(tmp_path))
    monkeypatch.setenv("CF_API_TOKEN","DO_NOT_LOG")
    for key in tr.BUDGETS.values():
        monkeypatch.setenv(key,"100")
    for key in ("FMR_STAGING_V4_DIR","FMR_PIPELINE_STATE_DIR","FMR_TG_STATE_DIR"):
        monkeypatch.delenv(key,raising=False)
    with TrafficMeter(tmp_path,"vivo") as m:
        m._record("metadata",request=True,up=10)
        m._record("metadata",down=20)
        m._record("range",request=True,down=10)
    with TrafficMeter(tmp_path,"@tg:fetch-2") as m:
        m._record("search",request=True,up=5)
        m._record("search",down=40)
    return tmp_path / tr.LEDGER


def test_cli_preflight_and_report_are_read_only(ledger,capsys):
    def snapshot():
        return {p.name:(p.stat().st_mtime_ns,p.read_bytes()) for p in ledger.parent.iterdir()}
    before = snapshot()
    for mode in ("report","preflight"):
        assert tr.main([mode]) == 0
        out=capsys.readouterr().out
        assert "DO_NOT_LOG" not in out and str(ledger) not in out
        data=json.loads(out)
        assert data["ok"]
        assert len(data["tasks"]) == 3
        assert data["totals"]["global"]["upload_bytes"] == 15
        assert data["totals"]["global"]["download_bytes"] == 70
        assert data["owners"]["vivo"]["remaining_bytes"] == 60
        assert data["owners"]["@tg:fetch-2"]["effective_remaining_bytes"] == 15
        assert "at_least_80_percent:global" in data["warnings"]
    assert snapshot() == before


def test_missing_budgets_paths_and_bad_values(ledger,monkeypatch):
    monkeypatch.delenv("FMR_TRAFFIC_DIR")
    monkeypatch.delenv("FMR_TG_DAILY_BYTES")
    monkeypatch.setenv("FMR_STOCK_DAILY_BYTES","not_a_budget")
    monkeypatch.setenv("FMR_TRAFFIC_DAILY_BYTES","0")
    errors=tr.inspect("preflight")["errors"]
    assert "missing_shared_directory" in errors and "unset:FMR_TG_DAILY_BYTES" in errors
    assert "invalid:FMR_STOCK_DAILY_BYTES" in errors
    assert "zero_budget:FMR_TRAFFIC_DAILY_BYTES" in errors
    assert "absolute_directory_required" in tr.inspect("report",Path("relative"))["errors"]
    missing=ledger.parent/"not_created"
    assert "directory_unavailable" in tr.inspect("report",missing)["errors"]
    assert not missing.exists()


def test_unwritable_preflight_and_separate_ledger(ledger,monkeypatch):
    second=ledger.parent/"other"
    second.mkdir()
    (second/tr.LEDGER).write_bytes(ledger.read_bytes())
    monkeypatch.setenv("FMR_TG_STATE_DIR",str(second))
    assert "separate_ledger:FMR_TG_STATE_DIR" in tr.inspect("preflight")["errors"]
    assert "shared_directory_mismatch" in tr.inspect("preflight",second)["errors"]
    monkeypatch.setattr(os,"access",lambda p,mode:not mode & os.W_OK)
    assert "runtime_write_permission_missing" in tr.inspect("preflight")["errors"]
    monkeypatch.setattr(os,"access",lambda p,mode:p != ledger)
    assert "ledger_not_readable" in tr.inspect("preflight")["errors"]


def test_historical_rows_and_limit_exhaustion(ledger,monkeypatch,capsys):
    now=datetime.now(timezone.utc)
    yesterday=now-timedelta(days=1)
    with TrafficMeter(ledger.parent,"tecno",yesterday.timestamp) as m:
        m._record("metadata",request=True,up=7)
    d=tr.inspect("report",day=yesterday.date())
    assert d["totals"]["global"]["used_bytes"] == 7
    assert d["next_reset_utc"]==str(now.date())+'T00:00:00Z'
    monkeypatch.setenv("FMR_TRAFFIC_DAILY_BYTES","80")
    monkeypatch.setenv("FMR_STOCK_VENDOR_DAILY_BYTES","40")
    assert tr.main(["preflight"]) == 2
    r=json.loads(capsys.readouterr().out)
    assert r["totals"]["global"]["overrun_bytes"] == 5
    assert r["owners"]["vivo"]["effective_remaining_bytes"] == 0
    assert sorted(r["errors"]) == ['exhausted:global','exhausted:vivo']
    assert "invalid_day" in tr.inspect("preflight",day=yesterday.date())["errors"]


def test_incorrect_ledger_is_not_created_or_repaired(tmp_path,monkeypatch):
    monkeypatch.setenv("FMR_TRAFFIC_DIR",str(tmp_path))
    assert "ledger_missing_or_symlink" in tr.inspect("report")["errors"]
    assert not list(tmp_path.iterdir())
    path=tmp_path/tr.LEDGER
    db=sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE other(id INTEGER)")
    finally:
        db.close()
    assert "invalid_schema" in tr.inspect("report")["errors"]
    Path(str(path)+"-wal").touch()
    assert "wal_not_supported" in tr.inspect("report")["errors"]
    assert not Path(str(path)+"-shm").exists()


def test_detect_future_and_invalid_counters(ledger):
    db=sqlite3.connect(ledger)
    try:
        db.execute("UPDATE traffic SET day=999999")
        db.commit()
        assert "unexpected_ledger_day" in tr.inspect("preflight")["errors"]
        db.execute("UPDATE traffic SET day=?,requests=-1",(int(datetime.now(timezone.utc).timestamp()//86400),))
        db.commit()
        assert "invalid_traffic_row" in tr.inspect("preflight")["errors"]
    finally:
        db.close()


def test_readers_wait_out_writer_before_opening_sqlite(ledger, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from fmr_core.traffic import ledger_turn
    pin = tr.inspect('preflight')['configuration_fingerprint']
    monkeypatch.setenv('FMR_TRAFFIC_PIN', pin)
    started = [Event(), Event()]
    def init():
        started[0].set()
        with TrafficMeter(ledger.parent, '@tg:fetch-1'):
            return True
    def report():
        started[1].set()
        return tr.inspect('preflight')['configuration_fingerprint']
    with ThreadPoolExecutor(max_workers=2) as pool:
        with ledger_turn(ledger.parent):
            opened = pool.submit(init)
            inspected = pool.submit(report)
            assert all(e.wait(2) for e in started)
            assert not opened.done() and not inspected.done()
        assert opened.result(timeout=5)
        assert inspected.result(timeout=5) == pin


@pytest.mark.parametrize('owner',['@tg:fetch-4','@tg:unknown','UpperCase','bad name','x'*33,''])
def test_invalid_owner_never_touches_ledger(ledger,owner):
    before=ledger.read_bytes()
    with pytest.raises(ValueError,match='owner'):
        with TrafficMeter(ledger.parent,owner) as m:
            m._record('metadata',request=True)
    assert ledger.read_bytes()==before
    assert tr.inspect('preflight')['errors']==[]


def test_unrecognized_watch_fails_before_request_or_ledger_change(ledger):
    import httpx
    sent=[]
    before=ledger.read_bytes()
    def reply(request):
        sent.append(True)
        return httpx.Response(200,content=b'ok')
    with TrafficMeter(ledger.parent,'samsung') as meter, httpx.Client(transport=httpx.MockTransport(reply)) as client:
        with pytest.raises(ValueError,match='task'):
            with meter.watch(client,'rotation-test'):
                client.get('https://example.test')
        assert not sent and not meter.counters
        assert ledger.read_bytes()==before
        with meter.watch(client,'metadata'):
            client.get('https://example.test')
        assert sent==[True]
    assert tr.inspect('preflight')['errors']==[]


@pytest.mark.parametrize('fields',[dict(task='test'),dict(task='metadata',up=-1),dict(task='metadata',down=1.5)])
def test_invalid_direct_charge_cannot_break_other_jobs(ledger,fields):
    before=ledger.read_bytes()
    with TrafficMeter(ledger.parent,'samsung') as meter:
        with pytest.raises(ValueError):
            meter._record(**fields)
    assert ledger.read_bytes()==before
    assert tr.inspect('preflight')['errors']==[]
