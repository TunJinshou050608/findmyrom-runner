import gzip
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from fmr_ingest_stock.pipeline import cli
from fmr_ingest_stock.pipeline.traffic import StockTraffic, TrafficLimit


@pytest.fixture(autouse=True)
def clear_limits(monkeypatch):
    for key in ("FMR_STOCK_DAILY_BYTES", "FMR_STOCK_VENDOR_DAILY_BYTES"):
        monkeypatch.delenv(key, raising=False)


class Parts(httpx.SyncByteStream):
    def __init__(self,*parts):
        self.parts=parts
        self.closed=False

    def __iter__(self):
        yield from self.parts

    def close(self):
        self.closed=True


def test_count_raw_compressed_body_304_and_upload(tmp_path):
    data = b"payload" * 1000
    packed = gzip.compress(data)
    def serve(req):
        if req.method == "GET":
            return httpx.Response(304)
        return httpx.Response(200,headers={"content-encoding":"gzip"},stream=Parts(packed))

    with httpx.Client(transport=httpx.MockTransport(serve)) as client, StockTraffic(tmp_path, "vivo") as meter:
        with meter.watch(client, "metadata"):
            assert client.post("https://example.test/?secret=abc",content=b"test").content == data
            assert client.get("https://example.test/").status_code == 304
        client.get("https://example.test/")
        assert meter.counters["metadata"] == dict(requests=2, upload_bytes=4,
                                                   download_bytes=len(packed), not_modified=1)
        assert not client.event_hooks["request"] and not client.event_hooks["response"]
    assert b"secret=abc" not in (tmp_path/"stock_traffic.sqlite").read_bytes()


def test_midstream_stop_and_restart_with_new_day(tmp_path,monkeypatch,capsys):
    monkeypatch.setenv("FMR_STOCK_DAILY_BYTES","10")
    sent=[]
    def serve(req):
        stream=Parts(b"abcdefgh",b"ijk",b"never")
        sent.append(stream)
        return httpx.Response(200,stream=stream)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        for vendor in ["vivo","samsung"]:
            with StockTraffic(tmp_path,vendor,lambda: 10) as m, m.watch(client,"range"):
                with pytest.raises(TrafficLimit):
                    client.get("https://example.test/")
        assert len(sent)==1 and sent[0].closed
        with StockTraffic(tmp_path,"vivo",lambda: 86401) as m, m.watch(client,"range"):
            with client.stream("GET","https://example.test/") as response:
                assert next(response.iter_bytes())==b"abcdefgh"
            assert m.db.execute("SELECT day,requests,download_bytes FROM traffic ORDER BY day").fetchall()==[(0,1,11),(1,1,8)]
    messages=capsys.readouterr().err
    assert 'stock_traffic_warning' in messages and 'stock_traffic_stop' in messages
    assert "example.test" not in messages


def test_vendor_limit_and_atomic_concurrent_preflight(tmp_path,monkeypatch):
    monkeypatch.setenv("FMR_STOCK_VENDOR_DAILY_BYTES","5")
    monkeypatch.setenv("FMR_STOCK_DAILY_BYTES","8")
    def post(vendor):
        with httpx.Client(transport=httpx.MockTransport(lambda _:httpx.Response(204))) as client:
            with StockTraffic(tmp_path,vendor) as meter, meter.watch(client,"metadata"):
                try:
                    client.post("https://example.test/",content=b"test")
                except TrafficLimit:
                    return 0
                return 1
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(post,["vivo"]*4)) == 1
        assert sum(pool.map(post,["google","samsung","tecno","oppo"])) == 1
    db=sqlite3.connect(tmp_path/"stock_traffic.sqlite")
    try:
        assert db.execute("SELECT SUM(upload_bytes), SUM(requests) FROM traffic").fetchone()==(8,2)
    finally:
        db.close()


def test_bad_setting_does_not_silently_disable_limit(tmp_path,monkeypatch):
    monkeypatch.setenv("FMR_STOCK_DAILY_BYTES","-2")
    with pytest.raises(ValueError):
        StockTraffic(tmp_path,"oppo")


def test_cli_denies_before_network_without_retry(tmp_path,monkeypatch,capsys):
    monkeypatch.setenv("FMR_STOCK_DAILY_BYTES","0")
    def deny(*args, **kwargs):
        pytest.fail("transport must not be reached")
    monkeypatch.setattr(httpx.HTTPTransport,"handle_request",deny)
    assert cli.main(["collect","--vendor","google","--state-dir",str(tmp_path)])==3
    out=capsys.readouterr()
    assert 'traffic_stopped' in out.out and 'stock_traffic_stop' in out.err


def test_concurrent_short_chunks_are_all_charged(tmp_path):
    def download(i):
        with StockTraffic(tmp_path, f"shard{i}", lambda: 1) as meter:
            for _ in range(30):
                meter._record("metadata", down=17)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(download, range(8)))
    with sqlite3.connect(tmp_path / "stock_traffic.sqlite") as db:
        assert db.execute("SELECT SUM(download_bytes) FROM traffic").fetchone() == (8*30*17,)
