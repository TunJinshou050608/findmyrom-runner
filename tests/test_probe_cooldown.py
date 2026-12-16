"""Offline verification of per-vendor host throttling, including restart."""
from contextlib import closing
import sqlite3
import httpx
from fmr_ingest_stock.adapters.base import AdapterDevice,AdapterRelease
from fmr_ingest_stock.pipeline.collector import run_collector


class Releases:
    count=8

    def discover_devices(self,http):
        return [AdapterDevice(codename='marble',brand_id='google',marketing_name='Fixture',boot_partition_type='boot')]

    def fetch_releases(self,device,http):
        for n in range(self.count):
            host="dl.google.com" if n!=1 else "dl.googleusercontent.com"
            url=f'https://{host}/fixture/{n}.zip'
            yield AdapterRelease(device.codename,"marble","global",f"build{n}","14",
                                 "recovery_zip",url,url)

    def resolve_delivery(self,rel,http):
        return rel


def test_429_pauses_one_origin_across_chunks_and_restarts(tmp_path):
    adapter=Releases()
    requests=[]
    def handle(req):
        requests.append(req.url.host)
        if len(requests)==1:
            return httpx.Response(429,headers={"Retry-After":"1800"})
        return httpx.Response(206,headers={"Content-Range":"bytes 0-63/99999999"},
                              content=b"PK\x03\x04"+bytes(60))
    def collect(now):
        with httpx.Client(transport=httpx.MockTransport(handle)) as http:
            return run_collector("google",adapter=adapter,state_dir=tmp_path,range_client=http,
                                 metadata_client=http,now_fn=lambda:now,resolve_dns=False,verify_workers=1)
    first=collect(10000)
    assert requests==["dl.google.com","dl.googleusercontent.com"]
    assert first["probed_verified"]==1 and first["probed_deferred"]==1
    assert first["skipped_host_cooldown"]==6
    adapter.count=9
    second=collect(11799)
    assert len(requests)==2 and second["skipped_host_cooldown"]==1
    with closing(sqlite3.connect(tmp_path/"collectors/google.sqlite")) as db:
        assert db.execute("SELECT count(*),sum(failure_count),min(next_retry_at),max(next_retry_at) FROM collector_releases WHERE verify_state='DEFERRED_VERIFY'").fetchone()==(8,1,11800,11800)
    third=collect(11800)
    assert len(requests)==10 and third["probed_verified"]==8
    assert third["skipped_host_cooldown"]==0


def test_metadata_429_blocks_get_post_and_survives_swallowed_error(tmp_path):
    from email.utils import formatdate
    from ops.local_collect_daemon import _due_delay
    class Metadata(Releases):
        def fetch_releases(self,device,http):
            try:
                http.get("https://developers.google.com/first")
            except httpx.HTTPError:
                pass
            try:
                http.post("https://developers.google.com/second",content=b"check")
            except httpx.HTTPError:
                pass
            http.get("https://storage.googleapis.com/other")
            return []
    requests=[]
    def handle(req):
        requests.append(req.url.host)
        if len(requests)==1:
            return httpx.Response(429,headers={"Retry-After":formatdate(13600,usegmt=True)})
        return httpx.Response(200,content=b"ok")
    def collect(now):
        with httpx.Client(transport=httpx.MockTransport(handle)) as http:
            return run_collector("google",adapter=Metadata(),state_dir=tmp_path,range_client=http,
                            metadata_client=http,now_fn=lambda:now,resolve_dns=False,
                            freshness_seconds=1800)
    assert collect(10000)["device_fetch_errors"]==1
    assert requests==["developers.google.com","storage.googleapis.com"]
    path=tmp_path/"collectors/google.sqlite"
    assert _due_delay(path,10001,1800)==3599
    assert collect(13599)["devices_checked"]==0
    assert collect(13600)["device_fetch_errors"]==0
    assert requests[2:]==["developers.google.com","developers.google.com","storage.googleapis.com"]


def test_metadata_discovery_abort_persists_429(tmp_path):
    import pytest
    class Discovery(Releases):
        def discover_devices(self,http):
            http.get("https://developers.google.com/catalogue")
            return []
    calls=[]
    def handle(req):
        calls.append(req.url.host)
        return httpx.Response(429)
    for now in (10000,10001,10900):
        with httpx.Client(transport=httpx.MockTransport(handle)) as http, pytest.raises(httpx.HTTPError):
            run_collector("google",adapter=Discovery(),state_dir=tmp_path,range_client=http,
                          metadata_client=http,now_fn=lambda:now,resolve_dns=False)
    assert len(calls)==2


def test_ambiguous_package_headers_cannot_publish_or_retire():
    from fmr_ingest_stock.pipeline.verifier import RangeProbeVerifier
    adapter=Releases()
    rel=next(adapter.fetch_releases(adapter.discover_devices(None)[0],None))
    head=b"PK\x03\x04"+bytes(60)
    cases=[
        (206,{"Content-Range":"bytes 64-127/99999999"},head),
        (206,{"Content-Range":"bytes 0-63/99999999"},head[:4]),
        (206,{"Content-Range":"bytes 0-63/99999999","Content-Length":"64"},head[:4]),
        (206,{"Content-Range":"bytes 0-63/99999999","Content-Encoding":"br"},head),
        (206,{"Content-Range":"bytes 0-63/5"},head),
        (206,{"Content-Range":"bytes 0-63/*"},head),
        (206,{"Content-Range":"bytes 0-63/"+'9'*5000},head),
        (200,{"Content-Length":"99999999"},b"P"),
        (200,{"Content-Length":"99999999","Content-Range":"bytes 1-64/99999999"},head)]
    for status,headers,body in cases:
        def handle(req):
            return httpx.Response(status,headers=headers,stream=httpx.ByteStream(body))
        with httpx.Client(transport=httpx.MockTransport(handle)) as http:
            with RangeProbeVerifier(client=http,resolve_dns=False) as verifier:
                result=verifier.verify_one("google",rel)
                assert result.status=="DEFERRED_VERIFY",result.reason
                assert result.retry_after_seconds==900
