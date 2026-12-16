"""Offline checks for TG collector/cleaner and the shared stock budget."""
import asyncio
from concurrent.futures import ProcessPoolExecutor
import gzip
import json
import multiprocessing
from pathlib import Path
import sqlite3

import httpx
import pytest

from fmr_core.traffic import TrafficMeter, TrafficLimit
from fmr_tg_scanner import attributed_extractor, search_watch
from fmr_tg_scanner.local_runtime import loop
from fmr_tg_scanner.search_http import SearchHTTP
from fmr_tg_scanner.search_store import SearchStore
from fmr_tg_scanner.traffic import cycle, watch


@pytest.fixture(autouse=True)
def clear_env(monkeypatch):
    for key in ("TRAFFIC_DIR", "TRAFFIC_DAILY_BYTES", "TG_DAILY_BYTES", "TG_WORKER_DAILY_BYTES",
                "STOCK_DAILY_BYTES", "STOCK_VENDOR_DAILY_BYTES"):
        monkeypatch.delenv("FMR_" + key, raising=False)


def _process_upload(args):
    root, name = args
    with TrafficMeter(Path(root), name) as meter:
        try:
            meter._record("metadata", request=True, up=10)
            return 1
        except TrafficLimit:
            return 0


def test_multiprocess_shared_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("FMR_TRAFFIC_DAILY_BYTES", "30")
    monkeypatch.setenv("FMR_TRAFFIC_DIR", str(tmp_path))
    names = ["vivo", "@tg:fetch-0", "@tg:fetch-1", "@tg:clean"] * 3
    with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context("spawn")) as pool:
        accepted = list(pool.map(_process_upload, [(tmp_path / k, k) for k in names]))
    assert sum(accepted) == 3
    with TrafficMeter(tmp_path, "google") as m:
        assert m.db.execute("SELECT SUM(upload_bytes),SUM(requests) FROM traffic").fetchone() == (30,3)


def test_global_limit_requires_shared_path(tmp_path, monkeypatch):
    monkeypatch.setenv("FMR_TRAFFIC_DAILY_BYTES", "10")
    with pytest.raises(ValueError, match='shared'):
        TrafficMeter(tmp_path, "google")
    monkeypatch.setenv("FMR_TRAFFIC_DIR", "relative")
    with pytest.raises(ValueError, match='absolute'):
        TrafficMeter(tmp_path, "google")


def test_daily_rollover_and_family_isolation(tmp_path,monkeypatch):
    monkeypatch.setenv("FMR_TG_DAILY_BYTES", "12")
    monkeypatch.setenv("FMR_TG_WORKER_DAILY_BYTES", "8")
    monkeypatch.setenv("FMR_STOCK_DAILY_BYTES", "12")
    now = 86399
    def upload(name, size):
        with TrafficMeter(tmp_path, name, lambda: now) as m:
            m._record("metadata", request=True, up=size)
    upload("@tg:fetch-0", 8)
    with pytest.raises(TrafficLimit):
        upload("@tg:fetch-0", 1)
    upload("@tg:clean", 4)
    with pytest.raises(TrafficLimit):
        upload("@tg:fetch-1", 1)
    upload("google", 12)
    now += 1
    upload("@tg:fetch-0", 8)
    upload("google", 12)


def test_search_http_counts_redirect_and_excludes_cached_body(tmp_path):
    store = SearchStore(tmp_path / "search.sqlite")
    def serve(req):
        if req.url.path.startswith("/s/"):
            return httpx.Response(302, headers={"location":"https://t.me/example"})
        return httpx.Response(200, text="example text")
    try:
        with httpx.Client(transport=httpx.MockTransport(serve)) as client, cycle(tmp_path, "fetch", 2) as m:
            http = SearchHTTP(store, lambda event: None, client=client)
            try:
                assert http.get('https://t.me/s/example') == 'example text'
                assert http.get('https://t.me/example') == 'example text'
                assert http.cache_hits == 1
                assert m.counters['search']['requests'] == 2
                assert m.counters['search']['download_bytes'] == 12
            finally:
                http.close()
            assert not client.event_hooks['response']
    finally:
        store.close()


def test_async_clean_decoder_preserves_raw_body_count(tmp_path):
    packed = gzip.compress(b"x"*4000)
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield packed
    async def send():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, headers={"content-encoding":"gzip"},stream=Body())
        )) as client:
            with watch(client, "clean_llm"):
                assert (await client.post("https://example.test/", content=b"abc")).content == b"x"*4000
            assert not client.event_hooks['request']
    with cycle(tmp_path, "clean", 0) as m:
        asyncio.run(send())
        assert m.counters["clean_llm"] == dict(requests=1, upload_bytes=3,
                                               download_bytes=len(packed), not_modified=0)


def test_clean_batch_stops_before_network(tmp_path,monkeypatch):
    monkeypatch.setenv('FMR_TG_DAILY_BYTES','0')
    monkeypatch.setattr(attributed_extractor, 'build_llm_user_payload', lambda msg: {})
    async def deny(*args, **kwargs):
        pytest.fail("unexpected transport")
    monkeypatch.setattr(httpx.AsyncHTTPTransport,'handle_async_request',deny)
    client = attributed_extractor.DeepSeekAttributedClient(api_key='unitkey',base_url='https://api.deepseek.com/v1')
    with pytest.raises(TrafficLimit), cycle(tmp_path, 'clean', 0):
        client.extract_batch([{'post_key':str(i)} for i in range(3)])


def test_fetch_cycle_zero_budget_exits_without_success(tmp_path,monkeypatch):
    monkeypatch.setenv('FMR_TG_DAILY_BYTES','0')
    (tmp_path/'initialized.json').write_text('{}')
    def run(*args, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(lambda r:pytest.fail("unexpected"))) as c:
            with watch(c,'directory'):
                c.get('https://example.test/')
    monkeypatch.setattr(search_watch, 'produce', run)
    with pytest.raises(SystemExit) as exc:
        loop(tmp_path, 'fetch', worker=3, duration=1)
    assert exc.value.code == 3
    assert json.loads((tmp_path/'fetch-3-error.json').read_text())['error'] == 'TrafficLimit'
    assert not (tmp_path/'fetch-3-latest.json').exists()


def test_inflight_overrun_is_charged_and_stops_next_request(tmp_path,monkeypatch):
    monkeypatch.setenv('FMR_TRAFFIC_DIR',str(tmp_path))
    monkeypatch.setenv('FMR_TRAFFIC_DAILY_BYTES','10')
    with TrafficMeter(tmp_path,'google') as stock, TrafficMeter(tmp_path,'@tg:clean') as tg:
        stock._record('range',request=True)
        tg._record('clean_llm',request=True)
        stock._record('range',down=9)
        with pytest.raises(TrafficLimit):
            tg._record('clean_llm',down=4)
        with pytest.raises(TrafficLimit):
            stock._record('range',down=2)
        assert stock.db.execute('SELECT sum(download_bytes) FROM traffic').fetchone() == (15,)
        with pytest.raises(TrafficLimit):
            stock._record('range',request=True)
