"""Exercise service startup with a fake checkout, empty vendor list, and no network."""
import hashlib
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import httpx
import pytest

from fmr_core.traffic import BUDGETS, TrafficLimit, TrafficMeter
from ops import local_collect_daemon as daemon
from ops.init_traffic_ledger import initialize
from ops.traffic_report import LEDGER, inspect, main

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def directory(tmp_path, monkeypatch):
    for key in ("FMR_TRAFFIC_PIN", "FMR_STAGING_V4_DIR", "FMR_PIPELINE_STATE_DIR", "FMR_TG_STATE_DIR"):
        monkeypatch.delenv(key, raising=False)
    for key in BUDGETS.values():
        monkeypatch.setenv(key, "64")
    monkeypatch.setenv("FMR_TRAFFIC_DIR", str(tmp_path))
    return tmp_path


def test_init_never_overwrites_existing_usage(directory, capsys):
    pin = initialize(directory)
    assert main(["preflight", "--print-pin"]) == 0
    assert capsys.readouterr().out.strip() == pin
    with TrafficMeter(directory, "vivo") as meter:
        meter._record("metadata", request=True, up=12)
    path = directory / LEDGER
    before = path.read_bytes()
    with pytest.raises(ValueError):
        initialize(directory)
    assert path.read_bytes() == before
    assert inspect("preflight")["totals"]["global"]["used_bytes"] == 12


@pytest.mark.parametrize("case", ["other", "zero", "unset", "sidecar", "symlink"])
def test_initialization_refuses_unsafe_inputs(directory, monkeypatch, case):
    if case == "other":
        other = directory / "other"
        other.mkdir()
        (other / LEDGER).touch()
        monkeypatch.setenv("FMR_TG_STATE_DIR", str(other))
    if case == "zero":
        monkeypatch.setenv("FMR_TRAFFIC_DAILY_BYTES", "0")
    if case == "unset":
        monkeypatch.delenv("FMR_STOCK_DAILY_BYTES")
    if case == "sidecar":
        (directory / (LEDGER + "-wal")).touch()
    if case == "symlink":
        (directory / LEDGER).symlink_to(directory / "missing")
    with pytest.raises((ValueError, FileExistsError)):
        initialize(directory)
    assert not (directory / LEDGER).exists()


@pytest.mark.parametrize("case", ["missing", "changed", "replaced"])
def test_pinned_meter_blocks_before_network(directory, monkeypatch, case):
    pin = initialize(directory)
    monkeypatch.setenv("FMR_TRAFFIC_PIN", pin)
    path = directory / LEDGER
    seen = []
    def reply(req):
        seen.append(req)
        return httpx.Response(200, content=b"abc")
    with TrafficMeter(directory, "vivo") as meter, httpx.Client(transport=httpx.MockTransport(reply)) as client:
        with meter.watch(client, "metadata"):
            client.get("https://example.test")
            if case == "changed":
                monkeypatch.setenv("FMR_TRAFFIC_DAILY_BYTES", "65")
            else:
                previous = path.rename(directory / "old")
                if case == "replaced":
                    shutil.copyfile(previous, path)
            with pytest.raises(TrafficLimit):
                client.get("https://example.test")
            assert meter.stopped
    assert len(seen) == 1
    with pytest.raises(TrafficLimit):
        TrafficMeter(directory, "vivo")
    if case == "missing":
        assert not path.exists()


def test_pinned_sync_skips_git(directory, monkeypatch):
    (directory / ".git").mkdir()
    monkeypatch.setenv("FMR_TRAFFIC_PIN", initialize(directory))
    monkeypatch.setattr(daemon.subprocess, "run", lambda *a, **kw: pytest.fail("no Git in managed service"))
    assert daemon._sync_git_checkout(directory) is False


def test_service_entry_no_network_bootstrap(directory):
    def script(path, code):
        path.write_text("#!/bin/sh\n"+code+"\n")
        path.chmod(0o755)
    tools = directory / "tools"
    tools.mkdir()
    for name in ("git", "pip", "pip3", "python3", "curl", "wget"):
        script(tools / name, 'touch "$BLOCKED_NETWORK"; exit 75')
    if not shutil.which("flock"):
        script(tools / "flock", "exit 0")
    if not shutil.which("sha256sum"):
        script(tools / "sha256sum", 'exec shasum -a 256 "$@"')
    marker = directory / "network"
    env = dict(os.environ, FMR_RUNNER_DIR=str(ROOT), FMR_STAGING_V4_DIR=str(directory / "state"),
               FMR_VENVS_DIR=str(directory / "venvs"), BLOCKED_NETWORK=str(marker),
               PATH=str(tools)+os.pathsep+os.environ["PATH"], PYTHONDONTWRITEBYTECODE="1")
    vendors = directory / "disabled.yaml"
    vendors.write_text("vendors: {}\n")
    def run():
        result = subprocess.run(["bash", str(ROOT/"ops/run_local_collect.sh"), "--once",
                                 "--vendors-yaml", str(vendors)], env=env, capture_output=True,
                                text=True, timeout=10)
        assert not marker.exists()
        return result
    assert "Missing prepared" in run().stderr
    digest = hashlib.sha256((ROOT / "requirements.txt").read_bytes()).hexdigest()[:16]
    python = directory / "venvs" / digest / "bin" / "python"
    python.parent.mkdir(parents=True)
    script(python, 'exec '+shlex.quote(sys.executable)+' "$@"')
    assert "ledger_missing_or_symlink" in run().stderr
    assert not (directory / LEDGER).exists()
    initialize(directory)
    result = run()
    assert "No enabled vendors" in result.stderr, result.stderr
    with TrafficMeter(directory, "vivo") as meter:
        meter._record("metadata", request=True, up=64)
    assert "exhausted:global" in run().stderr
    del env["FMR_TRAFFIC_DAILY_BYTES"]
    assert "unset:FMR_TRAFFIC_DAILY_BYTES" in run().stderr


def test_tg_and_stock_scope_exhaustion(directory, monkeypatch, capsys):
    monkeypatch.setenv('FMR_TG_WORKER_DAILY_BYTES','5')
    monkeypatch.setenv('FMR_STOCK_VENDOR_DAILY_BYTES','10')
    monkeypatch.setenv('FMR_TG_DAILY_BYTES','12')
    pin = initialize(directory)
    monkeypatch.setenv("FMR_TRAFFIC_EXPECTED_PIN",pin)
    def check(scope):
        status=main(["preflight","--print-pin","--scope",scope])
        log=capsys.readouterr()
        if status == 0:
            assert log.out.strip()==pin
        else:
            assert not log.out and 'traffic_preflight_errors' in log.err
        return status
    for owner, size in [("vivo",10),("@tg:fetch-1",5)]:
        with TrafficMeter(directory,owner) as meter:
            meter._record("metadata" if owner=="vivo" else "search",request=True,up=size)
    assert check("fetch-1")==2
    assert check("stock")==check("fetch-0")==check("clean")==0
    for owner, size in [("@tg:clean",4),("@tg:fetch-0",3)]:
        with TrafficMeter(directory,owner) as meter:
            meter._record("metadata" if owner=="vivo" else "search",request=True,up=size)
    assert check("initialize")==check("clean")==check("fetch-2")==2
    assert check("stock")==0
    monkeypatch.setenv("FMR_TRAFFIC_EXPECTED_PIN","0"*20)
    assert check("stock")==2


def test_tg_entry_shares_pin_and_fails_before_checkout(directory):
    pin = initialize(directory)
    env = dict(os.environ, FMR_VENVS_DIR=str(directory / "venvs"),
               FMR_TG_CLEAN_VENV=str(directory / "clean-env"), PYTHONDONTWRITEBYTECODE='1',
               GITHUB_ENV=str(directory / "ghenv"), GITHUB_PATH=str(directory / "ghpath"))
    digest=hashlib.sha256((ROOT/"requirements.txt").read_bytes()).hexdigest()[:16]
    for root in [directory/"clean-env",directory/"venvs"/digest]:
        path=root/"bin"/"python"
        path.parent.mkdir(parents=True)
        path.write_text('#!/bin/sh\nexec '+shlex.quote(sys.executable)+' "$@"\n')
        path.chmod(0o755)
    def run(role):
        return subprocess.run(['bash',str(ROOT/'ops/actions_preflight.sh'),role],env=env,
                              capture_output=True,text=True,timeout=10,cwd=directory)
    for role in ('initialize','clean','fetch-2','stock'):
        result=run(role)
        assert result.returncode==0,result.stderr
    pins=Path(env['GITHUB_ENV']).read_text()
    assert pins.splitlines()==['FMR_TRAFFIC_PIN='+pin]*4
    assert run("fetch-4").returncode==2
    env['FMR_TRAFFIC_PIN']='0'*20
    assert run("clean").returncode==2
    del env['FMR_TRAFFIC_PIN']
    with TrafficMeter(directory,'vivo') as meter:
        meter._record("metadata",request=True,up=64)
    blocked=run("fetch-2")
    assert blocked.returncode==2 and "exhausted:global" in blocked.stderr
    assert Path(env['GITHUB_ENV']).read_text()==pins


def test_bounded_hourly_summary(tmp_path):
    import json
    from ops.local_collect_daemon import _record_pass
    path = tmp_path / 'summary.json'
    path.write_text('corrupt')
    for hour in range(26):
        now = hour * 3600
        _record_pass(path, now)
        _record_pass(path, now, finished=now+2, rc=3, result={
            "devices_checked": 12, "device_fetch_errors": 3, "status": "traffic_stopped",
            "spooled_specs": "secret", "url": "secret",
        })
    _record_pass(path, now+3)
    assert "secret" not in path.read_text()
    report = json.loads(path.read_text())
    assert report["latest"] == {"start": now+3}
    assert len(report["hours"]) == 24 and "1" not in report["hours"]
    assert report["hours"]["25"] == dict(started=2, finished=1, nonzero=1, missing_report=0,
        traffic_stopped=1, devices_checked=12, device_fetch_errors=3)


def test_managed_workflows_require_propagated_pin():
    for name in ("telegram_fetch", "telegram_clean", "_collect_vendor", "catalogue_schedule"):
        source = (ROOT / ".github/workflows" / (name + ".yml")).read_text()
        assert source.count('[[ "${FMR_TRAFFIC_PIN:-}" =~ ^[0-9a-f]{20}$ ]] || exit 2') == source.count("cmp -s requirements.txt") > 0
        if name in ("_collect_vendor", "catalogue_schedule"):
            assert source.count("runner.environment != 'github-hosted'") == 2


def test_ledger_io_failure_cannot_be_swallowed(directory):
    initialize(directory)
    with TrafficMeter(directory, "health") as meter:
        meter.db.execute("PRAGMA query_only=ON")
        with pytest.raises(TrafficLimit):
            meter._record("combined", request=True)
        with pytest.raises(TrafficLimit):
            meter.check()


@pytest.mark.parametrize('cause', ['rx','tx','namespace','device','reset','expired','missing','malformed'])
def test_interface_stops_next_request(directory, monkeypatch, cause):
    import fmr_core.traffic as traffic
    counters=[10,5,300,400]
    monkeypatch.setattr(traffic, 'interface_snapshot', lambda: tuple(counters))
    now = int(traffic.time.time())
    monkeypatch.setattr(traffic.time,'time',lambda: now)
    monkeypatch.setenv('FMR_ETH0_WINDOW',traffic.interface_window(100,300))
    pin=initialize(directory)
    monkeypatch.setenv('FMR_TRAFFIC_PIN',pin)
    calls=[]
    def handler(req):
        calls.append(1)
        return httpx.Response(200,content=b"ok")
    with TrafficMeter(directory,'health') as meter, httpx.Client(transport=httpx.MockTransport(handler)) as client, meter.watch(client,'combined'):
        client.get('https://example.invalid/')
        if cause=='rx': counters[2]+=100
        if cause=='tx': counters[3]+=100
        if cause=='namespace': counters[0]+=1
        if cause=='device': counters[1]+=1
        if cause=='reset': counters[2]-=1
        if cause=='expired': now+=300
        if cause=='missing': monkeypatch.delenv('FMR_ETH0_WINDOW')
        if cause=='malformed': monkeypatch.setenv('FMR_ETH0_WINDOW','bad')
        if cause!='missing':
            assert inspect('preflight')['errors']
        with pytest.raises(TrafficLimit):
            client.get('https://example.invalid/')
        assert calls==[1] and meter.stopped


@pytest.mark.parametrize('asynchronous', [False, True])
@pytest.mark.parametrize('cause', ['rx', 'tx', 'reset', 'removed', 'expired', 'read_error'])
def test_interface_stops_active_stream(directory, monkeypatch, asynchronous, cause):
    import asyncio
    import fmr_core.traffic as traffic
    counters = [10, 5, 300, 400]
    now = int(traffic.time.time())
    monkeypatch.setattr(traffic, 'interface_snapshot', lambda: tuple(counters))
    monkeypatch.setattr(traffic.time, 'time', lambda: now)
    monkeypatch.setenv('FMR_ETH0_WINDOW', traffic.interface_window(100, 300))
    monkeypatch.setenv('FMR_TRAFFIC_PIN', initialize(directory))
    delivered, closed = [], []

    def chunks():
        nonlocal now
        yield b'good'
        if cause == 'rx':
            counters[2] += 100
        elif cause == 'tx':
            counters[3] += 100
        elif cause == 'reset':
            counters[2] -= 1
        elif cause == 'removed':
            monkeypatch.delenv('FMR_ETH0_WINDOW')
        elif cause == 'expired':
            now += 300
        else:
            def failed():
                raise OSError('unavailable')
            monkeypatch.setattr(traffic, 'interface_snapshot', failed)
        yield b'stop'
        pytest.fail('read beyond the crossing chunk')

    class Sync(httpx.SyncByteStream):
        def __iter__(self):
            yield from chunks()

        def close(self):
            closed.append(True)

    class Async(httpx.AsyncByteStream):
        async def __aiter__(self):
            for piece in chunks():
                yield piece

        async def aclose(self):
            closed.append(True)

    def handle(req):
        return httpx.Response(200, stream=Async() if asynchronous else Sync())

    async def read_async():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with meter.watch(client, 'search'):
                async with client.stream('GET', 'https://example.invalid/') as response:
                    async for chunk in response.aiter_raw():
                        delivered.append(chunk)

    with TrafficMeter(directory, '@tg:fetch-0' if asynchronous else 'vivo') as meter:
        with pytest.raises(TrafficLimit, match='interface'):
            if asynchronous:
                asyncio.run(read_async())
            else:
                with httpx.Client(transport=httpx.MockTransport(handle)) as client, meter.watch(client, 'metadata'):
                    with client.stream('GET', 'https://example.invalid/') as response:
                        delivered.extend(response.iter_raw())
        assert delivered == [b'good'] and closed == [True]
        assert meter.db.execute('SELECT requests,download_bytes FROM traffic').fetchall() == [(1, 8)]
        with pytest.raises(TrafficLimit):
            meter.check()


@pytest.mark.parametrize('vendor', ['tecno', 'infinix', 'itel'])
def test_checkin_vendor_refresh_and_deferred_work(tmp_path, vendor):
    import sqlite3
    from fmr_ingest_stock.adapters import load_vendor_configs
    from fmr_ingest_stock.adapters.base import AdapterDevice
    from fmr_ingest_stock.pipeline.collector import run_collector
    class Local:
        n=2
        def discover_devices(self, http):
            return [AdapterDevice(codename=f'dev{i}', brand_id=vendor,
                marketing_name=f'Phone {i}', boot_partition_type='boot') for i in range(self.n)]
        def fetch_releases(self, device, http):
            return []
    adapter=Local()
    def check(at, freshness=1800):
        return run_collector(vendor, state_dir=tmp_path, adapter=adapter, now_fn=lambda:at,
                             freshness_seconds=freshness)['devices_checked']
    settings=daemon.load_enabled_vendors(ROOT/'config/vendors.yaml')
    assert daemon._vendor_refresh(settings[vendor],1800)==load_vendor_configs()[vendor].min_refresh_seconds==86400
    assert daemon._vendor_refresh(settings['vivo'],1800)==21600
    assert check(100000)==2
    db=tmp_path/'collectors'/(vendor+'.sqlite')
    assert daemon._due_delay(db,101800,86400)==84600
    assert check(101800)==0
    adapter.n=3
    assert check(101810)==1
    with sqlite3.connect(db) as conn:
        conn.execute("""INSERT INTO collector_releases (identity_key,device_codename,model_code,
          region_code,version_str,package_type,conflict_sig,input_sha256,verify_state,next_retry_at,updated_at)
          VALUES ('k','dev2','model','global','1','zip','sig','input','DEFERRED_VERIFY',102000,101810)""")
    conn.close()
    assert daemon._due_delay(db,101900,86400)==100
    assert check(102000)==1
    assert check(186399)==0
    assert check(186400,172800)==0
    assert check(186400)==2
    assert check(186401,None)==3


@pytest.mark.parametrize('value', [True, -1, 604801, '1000'])
def test_bad_vendor_interval_rejected_by_both_paths(tmp_path,value):
    from fmr_ingest_stock.adapters import load_vendor_configs
    with pytest.raises(ValueError):
        daemon._vendor_refresh({'min_refresh_seconds':value},1800)
    cfg=tmp_path/'invalid.yaml'
    cfg.write_text('vendors:\n  itel:\n    min_refresh_seconds: '+repr(value)+'\n')
    with pytest.raises(ValueError):
        load_vendor_configs(cfg)


def test_automatic_revisits_follow_publish_cadence(tmp_path):
    from fmr_ingest_stock.adapters import load_vendor_configs
    from fmr_ingest_stock.adapters.base import AdapterDevice
    from fmr_ingest_stock.pipeline.collector import run_collector

    enabled = daemon.load_enabled_vendors(ROOT/'config/vendors.yaml')
    parsed = load_vendor_configs()
    for name, entry in enabled.items():
        interval = 86400 if name in {'itel','infinix','tecno'} else 21600
        assert daemon._vendor_refresh(entry,1800) == parsed[name].min_refresh_seconds == interval
        assert daemon._vendor_refresh(entry,172800) == 172800

    class Local:
        size = 1
        def discover_devices(self,http):
            return [AdapterDevice(codename=f'dev{i}',brand_id='xiaomi',marketing_name='Sample',
                                  boot_partition_type='boot') for i in range(self.size)]
        def fetch_releases(self,device,http):
            return []
    adapter = Local()
    def run(at, freshness=1800):
        return run_collector('xiaomi', state_dir=tmp_path, adapter=adapter, now_fn=lambda:at,
                             freshness_seconds=freshness)['devices_checked']
    assert run(100000) == 1
    assert run(101800) == 0
    adapter.size = 2
    assert run(101801) == 1
    assert run(121599) == 0
    assert run(121600) == 1
    assert run(121601,None) == 2
