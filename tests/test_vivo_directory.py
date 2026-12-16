import sqlite3

import httpx
import pytest

from fmr_ingest_stock.adapters.vivo import VivoAdapter
from fmr_ingest_stock.pipeline.collector import run_collector


def portal(count):
    return "".join(f'<a href="upgradePackageData?id={i}">vivo X{i}</a>' for i in range(count))


def collect(root, handler, now, ttl=1800, regions=("in",)):
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return run_collector(
            "vivo", state_dir=root, adapter=VivoAdapter(regions=regions),
            metadata_client=client, range_client=client, now_fn=lambda: now,
            freshness_seconds=ttl, max_devices=60, resolve_dns=False,
        )


def test_three_batches(tmp_path):
    homes, details = [], []

    def handler(req):
        if req.url.path.endswith("Home"):
            homes.append(req.url.path)
            return httpx.Response(200, text=portal(132))
        details.append((req.url.path, req.url.params["id"]))
        return httpx.Response(200, text="<html></html>")

    runs = [collect(tmp_path, handler, 10000+i, regions=("in", "en")) for i in range(3)]
    assert [r["devices_checked"] for r in runs] == [60, 60, 12]
    assert len(homes) == 2
    assert len(set(details)) == len(details) == 264


@pytest.mark.parametrize("headers", [
    {"Cache-Control": "private"}, {"Cache-Control": "no-store"}, {"Cache-Control": "no-cache"},
    {"Vary": "Cookie"}, {"Set-Cookie": "test=yes"}, {"Cache-Control": "max-age=10", "Age": "9"},
])
def test_uncacheable(tmp_path, headers):
    def handler(req):
        return httpx.Response(200, headers=headers, text=portal(size) if req.url.path.endswith("Home") else "")
    size = 1
    assert collect(tmp_path, handler, 10000)["devices_discovered"] == 1
    size = 2
    assert collect(tmp_path, handler, 10001)["devices_discovered"] == 2


def test_refresh(tmp_path):
    def handler(req):
        return httpx.Response(200, text=portal(size) if req.url.path.endswith("Home") else "")
    size = 0
    assert collect(tmp_path, handler, 10000)["devices_discovered"] == 0
    size = 1
    assert collect(tmp_path, handler, 10001)["devices_discovered"] == 1
    size = 2
    assert collect(tmp_path, handler, 11800)["devices_discovered"] == 1
    assert collect(tmp_path, handler, 11801)["devices_discovered"] == 2
    size = 3
    assert collect(tmp_path, handler, 11800)["devices_discovered"] == 3
    with sqlite3.connect(tmp_path / "collectors/vivo.sqlite") as db:
        db.execute("UPDATE vivo_directory_v1 SET payload='broken'")
    size = 4
    assert collect(tmp_path, handler, 11801)["devices_discovered"] == 4
    size = 5
    assert collect(tmp_path, handler, 11802, None)["devices_discovered"] == 5
    size = 6
    assert collect(tmp_path, handler, 11803)["devices_discovered"] == 6
