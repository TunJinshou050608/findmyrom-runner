"""Exercise the daemon's real SQLite scheduler with no network."""
import sqlite3

import httpx

from fmr_ingest_stock.adapters.base import AdapterDevice
from fmr_ingest_stock.pipeline.collector import run_collector
from ops.local_collect_daemon import _due_delay


class Devices:
    def __init__(self, count):
        self.count = count
        self.calls = []
        self.failing = set()

    def discover_devices(self, http):
        return [AdapterDevice(codename=f'dev{i:03}', brand_id='google',
                              marketing_name=f'Phone {i}', boot_partition_type='boot')
                for i in range(self.count)]

    def fetch_releases(self, device, http):
        self.calls.append(device.codename)
        if device.codename in self.failing:
            raise httpx.ConnectError('offline')
        return []


def collect(tmp_path, adapter, now, limit=60, freshness=1800):
    return run_collector('google', state_dir=tmp_path, adapter=adapter, max_devices=limit,
                         now_fn=lambda: now, freshness_seconds=freshness)


def test_daemon_only_scans_due_devices(tmp_path):
    adapter = Devices(132)
    batches = [collect(tmp_path, adapter, now) for now in [10000, 10030, 10060, 10090]]
    assert [r['devices_checked'] for r in batches] == [60, 60, 12, 0]
    assert [r['devices_discovered'] for r in batches] == [132] * 4
    assert len(set(adapter.calls)) == len(adapter.calls) == 132
    # Both the daemon and scheduled collector apply the configured vendor floor.
    assert _due_delay(tmp_path/'collectors/google.sqlite', 10090, 21600) == 21510
    assert collect(tmp_path, adapter, 11800)['devices_checked'] == 0
    assert collect(tmp_path, adapter, 31599)['devices_checked'] == 0
    assert collect(tmp_path, adapter, 31600)['devices_checked'] == 60
    assert collect(tmp_path, adapter, 31601)['devices_checked'] == 0
    assert collect(tmp_path, adapter, 31602, freshness=None)['devices_checked'] == 60


def test_failed_device_cannot_starve_unseen_peers_and_recovers(tmp_path):
    adapter = Devices(3)
    adapter.failing.add('dev000')
    db = tmp_path/'collectors/google.sqlite'
    assert collect(tmp_path, adapter, 10000, 1)['device_fetch_errors'] == 1
    assert _due_delay(db, 10001, 1800) == 0
    collect(tmp_path, adapter, 10100, 1)
    collect(tmp_path, adapter, 10200, 1)
    assert adapter.calls == ['dev000', 'dev001', 'dev002']
    assert collect(tmp_path, adapter, 10300, 1)['device_fetch_errors'] == 1
    assert _due_delay(db, 10330, 1800) == 90
    assert collect(tmp_path, adapter, 10330, 1)['devices_checked'] == 0
    adapter.failing.clear()
    assert collect(tmp_path, adapter, 10420, 1)['devices_checked'] == 1
    assert _due_delay(db, 10420, 1800) == 1480


def test_due_probe_wakes_only_affected_device_and_not_forever(tmp_path):
    adapter = Devices(3)
    collect(tmp_path, adapter, 10000)
    db = tmp_path/'collectors/google.sqlite'
    conn = sqlite3.connect(db)
    try:
        conn.execute("""INSERT INTO collector_releases (identity_key,device_codename,model_code,
                       region_code,version_str,package_type,conflict_sig,input_sha256,
                       verify_state,next_retry_at,updated_at)
                       VALUES ('key','dev002','model','global','1','zip','sig','input',
                               'DEFERRED_VERIFY',10100,10000)""")
        conn.commit()
    finally:
        conn.close()
    assert _due_delay(db, 10090, 1800) == 10
    assert collect(tmp_path, adapter, 10100)['devices_checked'] == 1
    assert adapter.calls[-1] == 'dev002'
    assert _due_delay(db, 10100, 1800) == 1700
    assert collect(tmp_path, adapter, 10101)['devices_checked'] == 0


def test_continuous_command_passes_freshness_only_when_configured(tmp_path, monkeypatch):
    import threading
    from ops import local_collect_daemon as daemon
    from fmr_ingest_stock.pipeline import cli

    calls = []

    class Process:
        returncode = 0

        def __init__(self, cmd, **kwargs):
            calls.append(cmd)

        def communicate(self):
            return '{"results":[{"status":"ok"}]}', ''

    monkeypatch.setattr(daemon.subprocess, 'Popen', Process)
    for seconds in (None, 1800):
        daemon._run_vendor_once(vendor='google', python_bin='python', runner_dir=tmp_path,
                                state_dir=tmp_path, vendors_yaml_path=tmp_path/'vendors.yaml',
                                active_procs={}, proc_lock=threading.Lock(), freshness_seconds=seconds)
        parsed = cli.build_parser().parse_args(calls[-1][3:])
        assert parsed.freshness_seconds == seconds
