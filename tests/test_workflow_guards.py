"""Guard production workflow topology and trust boundaries."""
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import yaml

from fmr_ingest_stock.pipeline import cli as pipeline_cli

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github/workflows'
ACTIVE_WORKFLOWS = {
    '_collect_vendor.yml',
    'catalogue_schedule.yml',
    'catalogue_publish.yml',
    'deploy_schema.yml',
    'telegram_fetch.yml',
    'telegram_clean.yml',
    'tg_cache_probe.yml',
    'tg_reprocess.yml',
    'tg_dedup.yml',
    'ci.yml',
    'services.yml',
}


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding='utf-8'))


def test_only_supported_entry_points_are_active():
    assert {p.name for p in WORKFLOWS.glob('*.yml')} == ACTIVE_WORKFLOWS
    names = [load(name)['name'] for name in ACTIVE_WORKFLOWS]
    assert len(names) == len(set(names))


def test_production_jobs_require_main_and_never_use_untrusted_pr_target():
    for path in WORKFLOWS.glob('*.yml'):
        workflow = load(path.name)
        assert 'pull_request_target' not in workflow['on']
        for name, job in workflow['jobs'].items():
            for step in job.get('steps', []):
                if step.get('uses') == 'actions/checkout@v4' and 'repository' not in step.get('with', {}):
                    assert step.get('with', {}).get('persist-credentials') is False, (path.name, name)
            if job.get('environment') != 'production':
                continue
            assert "github.ref == 'refs/heads/main'" in job.get('if', ''), (path.name, name)


def test_tg_has_four_local_collectors_one_cleaner_and_persistent_local_state():
    w = load('telegram_fetch.yml')
    job = w['jobs']['fetch']
    assert job['strategy'] == {'fail-fast': False, 'max-parallel': 4, 'matrix': {'worker': [0, 1, 2, 3]}}
    assert 'schedule' in w['on']
    stages = [job, load('telegram_clean.yml')['jobs']['clean'], load('catalogue_publish.yml')['jobs']['telegram']]
    for stage in stages:
        assert stage['runs-on'] == ['self-hosted', 'findmyrom-metadata']
        assert 'FMR_TG_STATE_DIR' in stage['env']
        assert not any(step.get('uses', '').startswith('actions/setup-python') for step in stage['steps'])
        assert 'findmyrom-tg01-test' not in str(stage['steps'])
        assert 'publish_private' not in str(stage['steps'])
    assert job['concurrency']['group'] == 'tg-local-worker-${{ matrix.worker }}'
    assert load('telegram_clean.yml')['jobs']['clean']['concurrency']['group'] == 'tg-local-cleaner'
    initial = w['jobs']['initialize']['steps']
    checkout = next(step for step in initial if step.get('with', {}).get('repository') == 'TunJinshou050608/findmyrom-tg01-test')
    assert checkout['if'] == "steps.local.outputs.needed == 'true'"
    assert checkout['with']['persist-credentials'] is False


def test_cleaning_cannot_access_d1_and_only_unified_publication_imports_resources():
    for name in ['telegram_fetch.yml', 'telegram_clean.yml']:
        text = (WORKFLOWS / name).read_text(encoding='utf-8')
        assert 'CF_API_TOKEN' not in text
        assert 'local_runtime publish' not in text
    pub = load('catalogue_publish.yml')
    assert 'local_runtime publish' in str(pub['jobs']['telegram']['steps'])
    assert 'scope' in pub['on']['workflow_dispatch']['inputs']
    assert 'FMR_TG_D1_WRITES_PAUSED' in pub['jobs']['telegram']['if']
    assert "inputs.scope != 'stock'" in pub['jobs']['telegram']['if']
    for path in WORKFLOWS.glob('*.yml'):
        assert 'fmr_ingest_stock.catalogue_publish_monitor' not in path.read_text(encoding='utf-8')


def test_ci_has_no_production_repair_or_deployment_side_effects():
    assert set(load('ci.yml')['jobs']) == {'verify'}
    assert 'secrets.' not in (WORKFLOWS / 'ci.yml').read_text(encoding='utf-8')


def test_operational_service_cadences_and_locks_are_preserved():
    w = load('services.yml')
    assert {s['cron'] for s in w['on']['schedule']} == {'43 */6 * * *'}
    assert set(w['jobs']) == {'public_index', 'check', 'download_health'}
    assert 'sony_bundle' not in str(w['jobs'])


def test_stock_collector_workflows_have_zero_d1_secrets_and_zero_self_handoffs():
    for name in ('_collect_vendor.yml', 'catalogue_schedule.yml'):
        text = (WORKFLOWS / name).read_text(encoding='utf-8')
        workflow = load(name)
        assert workflow['permissions'] == {'contents': 'read'}
        for secret_name in ('CF_API_TOKEN', 'CF_ACCOUNT_ID', 'CF_D1_DATABASE_ID', 'SIGN_PRIVATE_KEY_HEX'):
            assert secret_name not in text, (name, secret_name)
        assert 'gh workflow run' not in text
        assert 'staged_catalogue' not in text
        assert 'catalogue-code' not in text

    collector = load('_collect_vendor.yml')
    assert set(collector['on']) == {'workflow_call'}
    collect_job = collector['jobs']['collect']
    assert collect_job['if'] == "github.ref == 'refs/heads/main'"
    assert collect_job['timeout-minutes'] == 20
    assert collect_job['concurrency'] == {
        'group': 'stock-collect-${{ inputs.vendor }}',
        'cancel-in-progress': False,
    }
    assert 'fmr_ingest_stock.pipeline.cli collect' in str(collect_job['steps'])

    schedule = load('catalogue_schedule.yml')
    assert {s['cron'] for s in schedule['on']['schedule']} == {'12,42 * * * *'}
    assert set(schedule['jobs']) == {'plan', 'collect'}
    assert schedule['jobs']['plan']['if'] == "github.ref == 'refs/heads/main'"
    assert 'config/vendors.yaml' in str(schedule['jobs']['plan']['steps'])
    matrix_job = schedule['jobs']['collect']
    assert matrix_job['uses'] == './.github/workflows/_collect_vendor.yml'
    assert matrix_job['if'] == "needs.plan.outputs.has_vendors == 'true'"
    assert matrix_job['strategy']['fail-fast'] is False
    assert matrix_job['strategy']['max-parallel'] == 8


def test_publisher_and_schema_workflows_are_decoupled_and_serialized():
    pub_text = (WORKFLOWS / 'catalogue_publish.yml').read_text(encoding='utf-8')
    pub = load('catalogue_publish.yml')
    assert pub['permissions'] == {'contents': 'read'}
    assert set(pub['on']) == {'schedule', 'workflow_dispatch'}
    assert pub['on']['schedule'] == [{'cron': '17 22 * * *'}]  # UTC
    inputs = pub['on']['workflow_dispatch']['inputs']
    assert inputs['scope']['options'] == ['all', 'stock', 'tg']
    assert inputs['scope']['default'] == 'all'
    assert inputs['batch_size']['default'] == '40'
    assert inputs['stock_vendor']['default'] == inputs['stock_max_batches']['default'] == ''
    assert 'concurrency' not in pub
    assert pub['jobs']['telegram']['concurrency'] == {
        'group': 'tg-local-d1-publication',
        'cancel-in-progress': False,
    }
    assert pub['jobs']['telegram']['if'] == (
        "github.ref == 'refs/heads/main' && inputs.scope != 'stock' && vars.FMR_TG_D1_WRITES_PAUSED != 'true'"
    )
    assert set(pub['jobs']) == {'publish', 'telegram'}
    for forbidden in (
        'catalogue_publish_monitor',
        'schema_migrations',
        'staged_catalogue',
        'gh workflow run',
        'publisher-code',
        'samsung-publisher-code',
    ):
        assert forbidden not in pub_text

    publish_job = pub['jobs']['publish']
    assert publish_job['environment'] == 'production'
    assert publish_job['if'] == (
        "github.ref == 'refs/heads/main' && inputs.scope != 'tg' && vars.FMR_D1_WRITES_PAUSED != 'true'"
    )
    assert publish_job['timeout-minutes'] == 360
    assert publish_job['concurrency'] == {
        'group': 'catalogue-d1-publisher',
        'cancel-in-progress': False,
    }
    assert 'fmr_ingest_stock.pipeline.cli publish' in str(publish_job['steps'])

    schema_text = (WORKFLOWS / 'deploy_schema.yml').read_text(encoding='utf-8')
    schema = load('deploy_schema.yml')
    assert schema['permissions'] == {'contents': 'read'}
    assert set(schema['on']) == {'push', 'workflow_dispatch'}
    assert schema['on']['push']['branches'] == ['main']
    assert set(schema['jobs']) == {'migrate'}
    assert 'gh workflow run' not in schema_text
    migrate_job = schema['jobs']['migrate']
    assert migrate_job['environment'] == 'production'
    assert migrate_job['if'] == "github.ref == 'refs/heads/main'"
    assert migrate_job['concurrency'] == publish_job['concurrency']
    assert 'fmr_core.schema_migrations --apply' in str(migrate_job['steps'])
    assert 'fmr_core.firmware_metadata_schema --apply' in str(migrate_job['steps'])

    # All v4 stock/schema jobs check out directly into isolated $GITHUB_WORKSPACE
    # Collectors require the prepared environment. Only migration can bootstrap on the host.
    v4_jobs = [
        load('_collect_vendor.yml')['jobs']['collect'],
        load('catalogue_schedule.yml')['jobs']['plan'],
        publish_job,
        migrate_job,
    ]
    for job in v4_jobs:
        assert 'defaults' not in job
        checkout = next(s for s in job['steps'] if s.get('uses') == 'actions/checkout@v4')
        assert checkout['with'] == {'persist-credentials': False}
        steps_blob = str(job['steps'])
        if job == migrate_job:
            assert '/opt/fmr-venvs' in steps_blob
            assert 'flock' in steps_blob
        else:
            assert 'actions_preflight.sh stock' in job['steps'][0]['run']
            assert '/opt/fmr-venvs' in (ROOT/'ops/actions_preflight.sh').read_text()


def _extract_cli_tokens_from_workflow_run(run_script: str, replacements: dict[str, str]) -> list[str]:
    joined = run_script.replace('\\\n', ' ')
    for key, val in replacements.items():
        joined = joined.replace(key, val)
    match = re.search(r'python\s+-m\s+fmr_ingest_stock\.pipeline\.cli\s+(.+)', joined)
    assert match is not None, f'Could not locate pipeline CLI invocation in:\n{run_script}'
    return shlex.split(match.group(1).splitlines()[0])


def _publish_cli_tokens(script: str, vendor: str, batches: str) -> list[str]:
    """Model this exact argument array without evaluating shell or workflow commands."""
    prefix, marker, command = script.partition('python -m fmr_ingest_stock.pipeline.cli publish')
    assert marker and marker not in command
    lines = [line.strip() for line in prefix.splitlines() if line.strip()]
    assert lines == [
        'EXTRA_ARGS=()',
        'if [ -n "${{ inputs.stock_vendor }}" ]; then',
        'EXTRA_ARGS+=(--vendor "${{ inputs.stock_vendor }}")',
        'fi',
        'if [ -n "${{ inputs.stock_max_batches }}" ]; then',
        'EXTRA_ARGS+=(--max-batches "${{ inputs.stock_max_batches }}")',
        'fi',
    ]
    assert command.rstrip().endswith('"${EXTRA_ARGS[@]}"')
    tokens = _extract_cli_tokens_from_workflow_run(
        marker + command,
        {'$FMR_STAGING_V4_DIR': '/tmp/s', "${{ inputs.batch_size || '40' }}": '40'},
    )
    assert tokens.pop() == '${EXTRA_ARGS[@]}'
    for value, line in [(vendor, lines[2]), (batches, lines[5])]:
        flag, _ = shlex.split(line.removeprefix('EXTRA_ARGS+=(').removesuffix(')'))
        if value:
            tokens.extend((flag, value))
    return tokens


def test_workflow_pipeline_cli_args_never_drift(monkeypatch, tmp_path: Path):
    parser = pipeline_cli.build_parser()

    # Exact flag orders used in _collect_vendor.yml, catalogue_publish.yml, and top-level order
    args_collect_sub = parser.parse_args(
        ['collect', '--vendor', 'google', '--state-dir', '/tmp/s', '--max-seconds', '600']
    )
    assert args_collect_sub.command == 'collect'
    assert args_collect_sub.vendor == 'google'
    assert args_collect_sub.state_dir == '/tmp/s'
    assert args_collect_sub.max_seconds == 600

    args_publish_sub = parser.parse_args(
        ['publish', '--state-dir', '/tmp/s', '--batch-size', '40']
    )
    assert args_publish_sub.command == 'publish'
    assert args_publish_sub.state_dir == '/tmp/s'
    assert args_publish_sub.batch_size == 40

    args_collect_top = parser.parse_args(
        ['--state-dir', '/tmp/s', '--vendors-yaml', '/tmp/v.yaml', 'collect', '--vendor', 'google']
    )
    assert args_collect_top.command == 'collect'
    assert args_collect_top.vendor == 'google'
    assert args_collect_top.state_dir == '/tmp/s'
    assert args_collect_top.vendors_yaml == '/tmp/v.yaml'
    assert args_collect_top.max_seconds is None

    # Subcommand flags may override top-level flags, while omitted subcommand flags must not clobber them
    args_override = parser.parse_args(
        ['--state-dir', '/tmp/top', '--vendors-yaml', '/tmp/v.yaml', 'collect', '--vendor', 'google', '--state-dir', '/tmp/sub']
    )
    assert args_override.state_dir == '/tmp/sub'
    assert args_override.vendors_yaml == '/tmp/v.yaml'

    # Parse actual commands embedded in the workflow YAML files so future workflow edits cannot drift
    collect_wf = load('_collect_vendor.yml')
    collect_step = next(
        s for s in collect_wf['jobs']['collect']['steps']
        if 'fmr_ingest_stock.pipeline.cli collect' in s.get('run', '')
    )
    assert collect_step['env']=={'VENDOR':'${{ inputs.vendor }}','MAX_SECONDS':'${{ inputs.max_seconds }}'}
    collect_tokens = _extract_cli_tokens_from_workflow_run(
        collect_step['run'],
        {
            '$VENDOR': 'google',
            '${FMR_STAGING_V4_DIR:-/var/lib/findmyrom/staging-v4}': '/tmp/s',
            '$MAX_SECONDS': '600',
            '"$@"': '--freshness-seconds 1800',
        },
    )
    parsed_wf_collect = parser.parse_args(collect_tokens)
    assert parsed_wf_collect.command == 'collect'
    assert parsed_wf_collect.vendor == 'google'
    assert parsed_wf_collect.state_dir == '/tmp/s'
    assert parsed_wf_collect.max_seconds == 600
    assert parsed_wf_collect.freshness_seconds == 1800

    publish_wf = load('catalogue_publish.yml')
    publish_step = next(
        s for s in publish_wf['jobs']['publish']['steps']
        if 'fmr_ingest_stock.pipeline.cli publish' in s.get('run', '')
    )
    assert publish_step['shell'] == 'bash'
    for vendor, batches in [('', ''), ('google', ''), ('', '2'), ('google,xiaomi', '3')]:
        tokens = _publish_cli_tokens(publish_step['run'], vendor, batches)
        expected = ['publish', '--state-dir', '/tmp/s', '--batch-size', '40',
                    '--stop-before-utc-midnight', '60']
        if vendor:
            expected.extend(['--vendor', vendor])
        if batches:
            expected.extend(['--max-batches', batches])
        assert tokens == expected
        parsed_wf_publish = parser.parse_args(tokens)
        assert parsed_wf_publish.command == 'publish'
        assert parsed_wf_publish.state_dir == '/tmp/s'
        assert parsed_wf_publish.batch_size == 40
        assert parsed_wf_publish.stop_before_utc_midnight == 60
        assert parsed_wf_publish.vendor == vendor
        assert parsed_wf_publish.max_batches == (int(batches) if batches else None)

    # End-to-end main() dispatch passes max_collect_seconds=600 and state_dir into run_collector
    captured_collect: list[dict] = []

    def fake_run_collector(vendor_id: str, **kwargs):
        captured_collect.append({'vendor_id': vendor_id, **kwargs})
        return {'vendor': vendor_id, 'status': 'ok'}

    monkeypatch.setattr(pipeline_cli, 'run_collector', fake_run_collector)
    rc = pipeline_cli.main(
        ['collect', '--vendor', 'google', '--state-dir', str(tmp_path), '--max-seconds', '600']
    )
    assert rc == 0
    assert len(captured_collect) == 1
    assert captured_collect[0]['vendor_id'] == 'google'
    assert captured_collect[0]['state_dir'] == tmp_path
    assert captured_collect[0]['max_collect_seconds'] == 600

    # End-to-end main() dispatch for publish accepts SIGN_PRIVATE_KEY_HEX from catalogue_publish.yml
    assert 'SIGN_PRIVATE_KEY_HEX' in publish_wf['jobs']['publish']['env']
    monkeypatch.delenv('ED25519_PRIVATE_KEY_HEX', raising=False)
    monkeypatch.delenv('FMR_ED25519_PRIVATE_KEY', raising=False)
    monkeypatch.setenv('SIGN_PRIVATE_KEY_HEX', '11' * 32)
    captured_publish: list[dict] = []

    class DummyD1:
        def __init__(self, local_sqlite_path=None):
            self.local_sqlite_path = local_sqlite_path
            self.closed = False

        def close(self):
            self.closed = True

    def fake_run_publisher(**kwargs):
        captured_publish.append(kwargs)
        return {'status': 'ok', 'published': 0}

    monkeypatch.setattr(pipeline_cli, 'D1Client', DummyD1)
    monkeypatch.setattr(pipeline_cli, 'run_publisher', fake_run_publisher)
    rc_pub = pipeline_cli.main(
        [
            'publish',
            '--state-dir',
            str(tmp_path),
            '--batch-size',
            '40',
            '--stop-before-utc-midnight',
            '60',
        ]
    )
    assert rc_pub == 0
    assert len(captured_publish) == 1
    assert captured_publish[0]['state_dir'] == tmp_path
    assert captured_publish[0]['batch_size'] == 40
    assert captured_publish[0]['stop_before_utc_midnight_seconds'] == 60
    assert captured_publish[0]['private_key_hex'] == '11' * 32
    assert captured_publish[0]['db'].closed is True


def _safe_checkout_executable(mode: int) -> bool:
    # A private checkout may mask group/other access. Require owner read and
    # execute, and reject special bits, non-regular files and outside writers.
    return (stat.S_ISREG(mode) and mode & 0o500 == 0o500
            and not (stat.S_IMODE(mode) & ~0o755))


def test_collect_script_checkout_permissions():
    # A sandbox may strip set-id bits on chmod, so test the policy directly.
    for mode in (0o755, 0o750, 0o700, 0o500):
        assert _safe_checkout_executable(stat.S_IFREG | mode), oct(mode)
    assert not _safe_checkout_executable(stat.S_IFLNK | 0o755)
    for mode in (0o644, 0o100, 0o775, 0o757, 0o4755, 0o2755, 0o1755):
        assert not _safe_checkout_executable(stat.S_IFREG | mode), oct(mode)


def test_local_collect_script_and_vendors_yaml_contract():
    script = ROOT / 'ops' / 'run_local_collect.sh'
    permissions = script.lstat().st_mode
    assert _safe_checkout_executable(permissions), f'Unsafe checkout mode: {stat.filemode(permissions)}'
    # A Git checkout has an independent executable flag. Offline source
    # copies lack an index and still get the filesystem and syntax checks.
    if (ROOT / '.git').exists():
        entry = subprocess.check_output(
            ['git', '--no-optional-locks', 'ls-files', '--stage', '--error-unmatch', '--', script.relative_to(ROOT)],
            cwd=ROOT, text=True,
        )
        mode, _, stage, _ = entry.split()
        assert (mode, stage) == ('100755', '0'), entry

    syntax = subprocess.run(['bash', '-n', str(script)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr

    text = script.read_text(encoding='utf-8')
    assert 'flock' in text
    assert 'local-collect-daemon.lock' in text
    assert 'local_collect_daemon.py' in text
    assert 'FMR_STAGING_V4_DIR' in text

    daemon_script = ROOT / 'ops' / 'local_collect_daemon.py'
    assert daemon_script.is_file(), 'ops/local_collect_daemon.py must exist'
    from ops import local_collect_daemon

    daemon_parser = local_collect_daemon.build_parser()
    once_args = daemon_parser.parse_args(['--once', '--state-dir', '/tmp/s'])
    assert once_args.once is True
    assert once_args.daemon is False
    default_args = daemon_parser.parse_args(['--state-dir', '/tmp/s'])
    assert default_args.once is False

    vendors_data = yaml.safe_load((ROOT / 'config' / 'vendors.yaml').read_text(encoding='utf-8'))
    vendors = vendors_data['vendors']
    assert vendors['google']['verify_workers'] == 1
    assert vendors['google']['max_devices'] == 25
    enabled = {vid for vid, cfg in vendors.items() if cfg.get('enabled') is True}
    assert enabled == {
        'google', 'samsung', 'xiaomi', 'oneplus', 'oppo', 'realme', 'asus', 'vivo',
        'tecno', 'infinix', 'itel', 'sony',
    }


def test_local_collect_daemon_adaptive_sleep_and_next_due(tmp_path: Path):
    import sqlite3
    from fmr_ingest_stock.pipeline.collector import _open_collector_db
    from ops import local_collect_daemon

    db_path = tmp_path / 'collectors' / 'google.sqlite'
    conn = _open_collector_db(db_path)
    now_ts = 10_000

    try:
        # 1. Any device with last_checked_at == 0 -> minimum pause
        conn.execute(
            """
            INSERT INTO collector_devices (
                codename, brand_id, marketing_name, model_numbers_json,
                boot_partition_type, device_sha256, updated_at, last_checked_at
            ) VALUES
                ('dev_fresh', 'google', 'Fresh', '[]', 'init_boot', 'h1', ?, ?),
                ('dev_unseen', 'google', 'Unseen', '[]', 'init_boot', 'h2', ?, 0)
            """,
            (now_ts, now_ts - 100, now_ts),
        )
        conn.commit()
        assert local_collect_daemon.compute_vendor_sleep_seconds(db_path, now_ts=now_ts) == 30

        # 2. Any device older than freshness window (now - 1800) -> minimum pause
        conn.execute(
            "UPDATE collector_devices SET last_checked_at = ? WHERE codename = 'dev_unseen'",
            (now_ts - 1801,),
        )
        conn.commit()
        assert local_collect_daemon.compute_vendor_sleep_seconds(db_path, now_ts=now_ts) == 30

        # 3. 100% of devices fresh: oldest checked 1680s ago -> next due in 120s -> sleep 120s
        conn.execute(
            "UPDATE collector_devices SET last_checked_at = ? WHERE codename = 'dev_unseen'",
            (now_ts - 1680,),
        )
        conn.commit()
        assert local_collect_daemon.compute_vendor_sleep_seconds(db_path, now_ts=now_ts) == 120

        # 4. 100% of devices checked just now (10s ago -> 1790s remaining) -> clamped to max 300s
        conn.execute(
            "UPDATE collector_devices SET last_checked_at = ?",
            (now_ts - 10,),
        )
        conn.commit()
        assert local_collect_daemon.compute_vendor_sleep_seconds(db_path, now_ts=now_ts) == 300

        # 5. Oldest device ages in 5s -> clamped to min 30s
        conn.execute(
            "UPDATE collector_devices SET last_checked_at = ? WHERE codename = 'dev_unseen'",
            (now_ts - 1795,),
        )
        conn.commit()
        assert local_collect_daemon.compute_vendor_sleep_seconds(db_path, now_ts=now_ts) == 30

        # 6. DEFERRED_VERIFY next_retry_at due in 90s wakes sooner than device freshness (1790s)
        conn.execute(
            "UPDATE collector_devices SET last_checked_at = ?",
            (now_ts - 10,),
        )
        conn.execute(
            """
            INSERT INTO collector_releases (
                identity_key, device_codename, model_code, region_code, version_str,
                package_type, conflict_sig, input_sha256, verify_state,
                failure_count, next_retry_at, updated_at
            ) VALUES ('k1', 'dev_fresh', 'dev_fresh', 'GLOBAL', '1.0', 'factory_zip', 'c', 'i', 'DEFERRED_VERIFY', 1, ?, ?)
            """,
            (now_ts + 90, now_ts),
        )
        conn.commit()
        assert local_collect_daemon.compute_vendor_sleep_seconds(db_path, now_ts=now_ts) == 90

        # 7. Batch hit max_devices / max_collect_seconds -> retain the earlier deferred retry when fresh
        assert (
            local_collect_daemon.compute_vendor_sleep_seconds(
                db_path,
                now_ts=now_ts,
                last_result={'devices_discovered': 100, 'devices_checked': 25},
                vendor_cfg={'max_devices': 25, 'max_collect_seconds': 600},
                elapsed_seconds=12.0,
            )
            == 90
        )
        assert (
            local_collect_daemon.compute_vendor_sleep_seconds(
                db_path,
                now_ts=now_ts,
                last_result={'devices_discovered': 25, 'devices_checked': 25},
                vendor_cfg={'max_devices': 25, 'max_collect_seconds': 600},
                elapsed_seconds=601.0,
            )
            == 90
        )

        # 8. Non-zero exit code -> min_sleep_seconds backoff
        assert local_collect_daemon.compute_vendor_sleep_seconds(db_path, now_ts=now_ts, last_rc=1) == 30
    finally:
        conn.close()


def test_local_collect_daemon_restarts_when_vendors_yaml_changes(tmp_path: Path, monkeypatch):
    from ops import local_collect_daemon

    repo = tmp_path / 'runner'
    (repo / '.git').mkdir(parents=True)
    (repo / 'config').mkdir(parents=True)
    (repo / 'ops').mkdir(parents=True)
    (repo / 'requirements.txt').write_text('httpx\n', encoding='utf-8')
    (repo / 'config' / 'vendors.yaml').write_text('vendors:\n  google:\n    enabled: true\n', encoding='utf-8')
    (repo / 'ops' / 'local_collect_daemon.py').write_text('# daemon\n', encoding='utf-8')
    (repo / 'ops' / 'run_local_collect.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')

    def fake_run(cmd, **_kwargs):
        if 'reset' in cmd:
            (repo / 'config' / 'vendors.yaml').write_text(
                'vendors:\n  google:\n    enabled: true\n  tecno:\n    enabled: true\n',
                encoding='utf-8',
            )
        return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

    monkeypatch.setattr(local_collect_daemon.subprocess, 'run', fake_run)
    assert local_collect_daemon._sync_git_checkout(repo) is True


def test_local_collect_daemon_backoff_and_restart(tmp_path: Path):
    from ops import local_collect_daemon as daemon

    db = tmp_path / 'absent.sqlite'
    state = tmp_path / 'locks' / 'vendor.cooldown.json'
    assert daemon.compute_vendor_sleep_seconds(db, now_ts=500, min_sleep_seconds=0) == 1
    assert not daemon._made_progress(db, {'status': 'skipped_locked'}, 500)
    assert not daemon._made_progress(db, None, 500)
    delays = [daemon.compute_vendor_sleep_seconds(db, now_ts=500, stalled_passes=n)
              for n in (1, 2, 3, 4, 5, 50)]
    assert delays == [30, 60, 120, 240, 300, 300]
    daemon._save_cooldown(state, 620, 3)
    assert daemon._read_cooldown(state, 535, 300) == (85, 3)
    assert daemon._read_cooldown(state, 650, 300) == (0, 3)
    state.write_text('invalid')
    assert daemon._read_cooldown(state, 550, 300) == (0, 0)


def test_local_collect_daemon_capped_rotation_with_virtual_clock(tmp_path: Path, monkeypatch):
    """Never contact a network; drive a single worker synchronously through restarts."""
    from types import SimpleNamespace
    import threading
    from fmr_ingest_stock.pipeline.collector import _open_collector_db
    from ops import local_collect_daemon as daemon

    vendors = tmp_path / 'vendors.yaml'
    vendors.write_text('vendors:\n  google:\n    enabled: true\n    max_devices: 1\n')
    db = tmp_path / 'collectors' / 'google.sqlite'
    conn = _open_collector_db(db)
    conn.executemany(
        """INSERT INTO collector_devices (
        codename,brand_id,marketing_name,model_numbers_json,boot_partition_type,
        device_sha256,updated_at,last_checked_at)
        VALUES (?, 'google','abc','[]','boot','hash',1,0)""",
        [('dev1',), ('dev2',)],
    )
    conn.commit()
    now = 10_000
    until = now + 31
    calls = []
    failures = False

    class ClockEvent:
        def is_set(self):
            return now >= until

        def wait(self, timeout):
            nonlocal now
            assert 0 < timeout <= 300
            now = min(until, now + timeout)
            return self.is_set()

    def worker(*, target, args, **kwargs):
        return SimpleNamespace(start=lambda: target(*args), join=lambda **kw: None)

    def collect(**kwargs):
        calls.append(now)
        if failures:
            return 0, {'status': 'ok', 'devices_checked': 1, 'device_fetch_errors': 1}, 0
        conn.execute('UPDATE collector_devices SET last_checked_at=? WHERE codename IN '
                     '(SELECT codename FROM collector_devices ORDER BY last_checked_at LIMIT 1)', (now,))
        conn.commit()
        return 0, {'status': 'ok', 'devices_discovered': 2, 'devices_checked': 1}, 0

    monkeypatch.setattr(daemon, '_run_vendor_once', collect)
    monkeypatch.setattr(daemon, 'threading', SimpleNamespace(Event=ClockEvent, Lock=threading.Lock, Thread=worker))

    def run():
        assert daemon.run_daemon(runner_dir=tmp_path, state_dir=tmp_path,
                                 vendors_yaml_path=vendors, now_fn=lambda: now) == 0

    try:
        run()
        assert calls == [10_000, 10_030]
        failures = True
        until = 11_831
        run()
        assert calls[2:] == [11_800, 11_830]
        until = 11_891
        run()
        assert calls[-1] == 11_890
        failures = False
        until = 12_041
        run()
        assert calls[4:] == [11_890, 12_010, 12_040]
    finally:
        conn.close()


def test_tg_initialized_skips_checkout_and_install(tmp_path):
    jobs = load('telegram_fetch.yml')['jobs']
    assert jobs['fetch']['needs'] == 'initialize'
    check, *setup = jobs['initialize']['steps']
    assert check['id'] == 'local'
    assert check['working-directory'] == '${{ github.workspace }}'
    assert any('local_runtime initialize' in step.get('run', '') for step in setup)
    assert all(step['if'] == "steps.local.outputs.needed == 'true'" for step in setup)
    for initialized in (False, True):
        if initialized:
            (tmp_path / 'initialized.json').write_text('{}')
        out = tmp_path / str(initialized)
        subprocess.run(['bash', '-e', '-c', check['run']], cwd=tmp_path, check=True,
                       env=dict(os.environ, FMR_TG_STATE_DIR=str(tmp_path), GITHUB_OUTPUT=str(out)))
        assert out.read_text().strip() == ('needed=false' if initialized else 'needed=true')


def test_tg_uses_prepared_runtime_and_checks_before_checkout_or_dispatch():
    fetch = load("telegram_fetch.yml")["jobs"]
    clean = load("telegram_clean.yml")["jobs"]["clean"]
    for name,job in [("initialize",fetch["initialize"]),("fetch",fetch["fetch"]),("clean",clean)]:
        steps = job["steps"]
        checkout = next(i for i,s in enumerate(steps) if s.get("uses")=="actions/checkout@v4")
        check = steps[checkout-1]
        assert check["working-directory"] == "${{ github.workspace }}"
        assert "actions_preflight.sh " in check["run"]
        assert "cmp -s fmr_core/traffic.py" in steps[checkout+1]["run"]
        assert steps[checkout]["with"]["path"] == job["defaults"]["run"]["working-directory"]
        assert "github.run_id" not in steps[checkout]["with"]["path"]
        assert "pip install" not in str(steps)
    for job in (clean,fetch["handoff"]):
        script=next(step["run"] for step in job["steps"] if "gh workflow run" in step.get("run",""))
        assert script.index("actions_preflight.sh") < script.index("gh workflow run")
        subprocess.run(["bash","-n"],input=script,text=True,check=True)
    upload=next(step for step in clean["steps"] if step.get("uses")=="actions/upload-artifact@v4")
    assert "steps.clean.outcome == 'success'" in upload["if"]
    assert "full-quality-*" not in upload["with"]["path"]


def test_scheduled_stock_preflight_and_freshness(tmp_path):
    for name,job in [('catalogue_schedule.yml','plan'),('_collect_vendor.yml','collect')]:
        steps=load(name)['jobs'][job]['steps']
        assert steps[0]['if']=="runner.environment != 'github-hosted'"
        assert steps[2]['if']==steps[0]['if']
        for pin,rc in [('',2), ('bad',2), ('a'*20,0)]:
            check="cmp(){ return 0; }\n"+steps[2]['run']
            assert subprocess.run(['bash','-c',check],cwd=tmp_path,
                                  env=dict(os.environ,FMR_TRAFFIC_PIN=pin)).returncode==rc
        assert steps[0]['run'].endswith('actions_preflight.sh stock')
        assert steps[1]['uses']=='actions/checkout@v4'
        assert 'cmp -s fmr_core/traffic.py' in steps[2]['run']
        for step in steps:
            if 'pip install' in step.get('run',''):
                assert step['if']=="runner.environment == 'github-hosted'"
    script=next(s['run'] for s in steps if 'cli collect' in s.get('run',''))
    for event in ['schedule','workflow_dispatch']:
        cmd='python(){ printf "%s\\n" "$@"; }\n'+script
        output=subprocess.run(['bash','-c',cmd],cwd=tmp_path,check=True,text=True,capture_output=True,
                              env=dict(os.environ,GITHUB_EVENT_NAME=event,VENDOR='vivo',MAX_SECONDS='600'))
        args=output.stdout.splitlines()
        assert ('--freshness-seconds' in args)==(event=='schedule')
        if event=='schedule':
            assert args[-2:]==['--freshness-seconds','1800']
        assert args[args.index('--vendor')+1]=='vivo'


def test_recurring_publish_and_review_require_prepared_host():
    for workflow,job in [('catalogue_publish.yml','publish'),('catalogue_publish.yml','telegram'),('services.yml','download_health')]:
        steps=load(workflow)['jobs'][job]['steps']
        assert 'actions_preflight.sh' in steps[0]['run']
        assert steps[1]['uses']=='actions/checkout@v4'
        assert 'FMR_TRAFFIC_PIN' in steps[2]['run'] and 'cmp -s requirements.txt' in steps[2]['run']
        if job=='telegram':
            assert steps[0]['working-directory']=='${{ github.workspace }}'
            assert steps[1]['with']['path']=='tg-code-publish'
        for step in steps:
            if 'pip install' in step.get('run',''):
                assert job=='publish' and step['if']=="runner.environment == 'github-hosted'"


def test_manual_maintenance_uses_prepared_runtime_on_103(tmp_path):
    for workflow,job,role,entry in [
        ('tg_dedup','dedup','initialize','fmr_ingest_stock.dedup_tg_links'),
        ('tg_reprocess','reprocess','initialize','fmr_tg_scanner.reprocess'),
        ('tg_cache_probe','probe','initialize','fmr_tg_scanner.cache_probe'),
        ('services','check','stock','pytest'),
    ]:
        steps=load(workflow+'.yml')['jobs'][job]['steps']
        guard,checkout,validate=steps[:3]
        assert guard['working-directory']=='${{ github.workspace }}'
        assert guard['run'].endswith('actions_preflight.sh '+role)
        assert checkout['uses']=='actions/checkout@v4' and checkout['with']['persist-credentials'] is False
        assert 'cmp -s requirements.txt' in validate['run'] and 'cmp -s fmr_core/traffic.py' in validate['run']
        assert any(' -m '+entry in s.get('run','') for s in steps[3:])
        for step in steps:
            if any(command in step.get('run','') for command in ['pip install','-m venv']):
                assert workflow=='tg_dedup' and step['if']=="runner.environment == 'github-hosted'"
            if 'run' in step:
                subprocess.run(['bash','-n','-c',step['run']],check=True)
        if workflow=='tg_dedup':
            assert guard['if']==validate['if']=="runner.environment != 'github-hosted'"
        else:
            assert 'if' not in guard and 'if' not in validate
        for pin,cmp_result,expected in [('',0,2),('a'*20,1,1),('a'*20,0,0)]:
            command='cmp(){ return '+str(cmp_result)+'; }\n'+validate['run']
            assert subprocess.run(['bash','-c',command],cwd=tmp_path,env=dict(os.environ,FMR_TRAFFIC_PIN=pin)).returncode==expected


def test_local_workflow_python_modules_exist():
    for path in WORKFLOWS.glob('*.yml'):
        for module in re.findall(r' -m (fmr[.\w]+)',path.read_text()):
            base=ROOT.joinpath(*module.split('.'))
            assert base.with_suffix('.py').is_file() or (base/'__main__.py').is_file(), (path.name,module)
    dedup=load('tg_dedup.yml')
    assert 'apply' not in dedup['on']['workflow_dispatch']['inputs']
    assert dedup['permissions']=={'contents':'read'}
    steps=dedup['jobs']['dedup']['steps']
    assert 'if' not in steps[-1] and steps[-1]['with']['if-no-files-found']=='error'


def test_paired_qwen_comparison_never_publishes_or_continues():
    job=load('telegram_clean.yml')['jobs']['clean']
    steps=job['steps']
    paired=next(x for x in steps if 'qwen_only.paired' in x.get('run',''))
    assert 'inputs.smoke == true' in paired['if'] and 'inputs.comparison' in paired['if']
    assert set(paired['env'])=={'FMR_QWEN_MODE','FMR_PAIRED_FOLD','DASHSCOPE_API_KEY'}
    assert paired['env']['FMR_QWEN_MODE']=='realtime'
    assert 'inputs.smoke != true' in next(x for x in steps if x.get('id')=='clean')['if']
    assert all("steps.clean.outcome == 'success'" in step['if'] for step in steps[steps.index(paired)+2:])
