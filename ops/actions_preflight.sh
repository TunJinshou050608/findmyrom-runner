#!/usr/bin/env bash
# Installed alongside the approved stock release, available before checkout.
set -euo pipefail
cd "$(dirname "$0")/.."
role="${1:?expected stock, fetch-N, clean, or initialize}"
case "$role" in
  stock|fetch-[0-3]|initialize)
    digest="$(sha256sum requirements.txt | cut -c1-16)"
    bin="${FMR_VENVS_DIR:-/opt/fmr-venvs}/$digest/bin"
    ;;
  clean) bin="${FMR_TG_CLEAN_VENV:-/opt/fmr-tg-v2-venv}/bin" ;;
  *) exit 2 ;;
esac
[[ "$bin" == /* && "$bin" != *$'\n'* && "$bin" != *$'\r'* && -x "$bin/python" ]] || exit 2
pin="$("$bin/python" -m ops.traffic_report preflight --print-pin --scope "$role")"
[[ "$pin" =~ ^[0-9a-f]{20}$ ]] || exit 2
if [[ -n "${FMR_TRAFFIC_PIN:-}" && "$pin" != "$FMR_TRAFFIC_PIN" ]]; then
  printf '%s\n' 'Ledger changed during task' >&2
  exit 2
fi
printf 'FMR_TRAFFIC_PIN=%s\n' "$pin" >> "${GITHUB_ENV:?}"
printf '%s\n' "$bin" >> "${GITHUB_PATH:?}"
