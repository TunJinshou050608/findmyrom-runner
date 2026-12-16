#!/usr/bin/env bash
set -euo pipefail

FMR_RUNNER_DIR="${FMR_RUNNER_DIR:-/opt/findmyrom-stock-runner}"
FMR_STAGING_V4_DIR="${FMR_STAGING_V4_DIR:-/var/lib/findmyrom/staging-v4}"
FMR_VENVS_DIR="${FMR_VENVS_DIR:-/opt/fmr-venvs}"
mkdir -p "$FMR_STAGING_V4_DIR/locks"
LOCK_FILE="$FMR_STAGING_V4_DIR/locks/local-collect-daemon.lock"

exec 8>"$LOCK_FILE"
if ! flock -n 8; then
  printf '{"status":"skipped_locked","lock_file":"%s"}\n' "$LOCK_FILE"
  exit 0
fi

# This service runs a prepared local release. Never clone, reset or install
# packages from a restart loop, including when the HTTP budget is exhausted.
export FMR_RUNNER_DIR FMR_STAGING_V4_DIR FMR_VENVS_DIR
export FMR_DAEMON_LOCK_HELD=1
cd "$FMR_RUNNER_DIR"
REQ_HASH="$(sha256sum requirements.txt | cut -c1-16)"
PYTHON_BIN="$FMR_VENVS_DIR/$REQ_HASH/bin/python"
if [[ ! -x "$PYTHON_BIN" || ! -f ops/traffic_report.py || ! -f fmr_core/traffic.py ]]; then
  printf '%s\n' 'Missing prepared collector or environment. No network bootstrap attempted.' >&2
  exit 2
fi

# Use the same interpreter for validation and collection. Pin the validated
# ledger and limits for every child. Never accept an empty guard.
FMR_TRAFFIC_PIN="$("$PYTHON_BIN" -m ops.traffic_report preflight --print-pin --scope stock)"
[[ "$FMR_TRAFFIC_PIN" =~ ^[0-9a-f]{20}$ ]] || exit 2
export FMR_TRAFFIC_PIN
exec "$PYTHON_BIN" "$FMR_RUNNER_DIR/ops/local_collect_daemon.py" "$@" \
  --runner-dir "$FMR_RUNNER_DIR" --state-dir "$FMR_STAGING_V4_DIR" --git-pull-interval-seconds 0
