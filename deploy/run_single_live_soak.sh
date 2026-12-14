#!/usr/bin/env bash
# Run one bounded real-Hummingbot MM session on one net cross-margin account.
#
# This is an explicitly gated mainnet write. It uses a disposable HB runtime,
# imports only the target account (default e2_mm1) into that runtime, quotes
# around target_inventory=0.0, monitors account margin read-only, then cancels
# and flattens the scoped market state before returning.
set -euo pipefail

DURATION="${1:-1800}"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
if [[ -z "${HB_SOURCE:-}" ]]; then
  if [[ -d "$REPO/hummingbot/hummingbot" ]]; then
    HB_SOURCE="$REPO/hummingbot"
  else
    HB_SOURCE="/home/christian/sources/hummingbot"
  fi
fi
if [[ -z "${PY:-}" ]]; then
  if [[ -x "$REPO/hb-enhanced-opms/.venv/bin/python" ]]; then
    PY="$REPO/hb-enhanced-opms/.venv/bin/python"
  else
    PY="/home/christian/miniforge3/envs/hummingbot/bin/python"
  fi
fi
ENV_FILE="${OPMS_ENV_FILE:-$REPO/.env}"
ACCOUNT_ID="${ACCOUNT_ID:-e2_mm1}"
read -r -a COINS <<< "${SOAK_COINS:-ETH SOL}"
SCRIPT_CONFIG="${SOAK_SCRIPT_CONFIG:-opms_perp_mm_${ACCOUNT_ID}_soak.yml}"
SOAK_LEVERAGE="${SOAK_LEVERAGE:-6}"
SOAK_RISK_GATES="${SOAK_RISK_GATES:-disabled}"
SOAK_FLAT_TARGETS="${SOAK_FLAT_TARGETS:-1}"
CONFIG_DIR="${SOAK_CONFIG_DIR:-$REPO/hb-enhanced-opms/deploy/hummingbot/conf}"
SOAK_UPDATE_INTERVAL="${SOAK_UPDATE_INTERVAL:-5}"
MIN_COLLATERAL="${MIN_COLLATERAL:-300}"
MAX_DRAWDOWN_PCT="${MAX_DRAWDOWN_PCT:-1.0}"
STAMP="$(date +%Y%m%dT%H%M%S)"
ARTIFACT_DIR="${ARTIFACT_DIR:-$REPO/hb-enhanced-opms/logs/live_soak_${STAMP}}"
LOG_DIR="$REPO/hb-enhanced-opms/logs/hb_soak"
COMMON_PYTHONPATH="$REPO/hb-enhanced-opms/src:$REPO/perp-bot/src:$REPO/mm-core/src"

[[ "$DURATION" =~ ^[0-9]+$ && "$DURATION" -gt 0 && "$DURATION" -le 3600 ]] || {
  echo "duration must be 1..3600 seconds" >&2; exit 2;
}
[[ "${#COINS[@]}" -gt 0 ]] || { echo "at least one soak coin is required" >&2; exit 2; }
[[ "${OPMS_HB_MAINNET:-}" == "confirm" ]] || {
  echo "refusing mainnet connectors: set OPMS_HB_MAINNET=confirm" >&2; exit 2;
}
[[ "${OPMS_HB_PLACE_ORDERS:-}" == "confirm" ]] || {
  echo "refusing live orders: set OPMS_HB_PLACE_ORDERS=confirm" >&2; exit 2;
}
[[ -x "$PY" ]] || { echo "Hummingbot Python not found: $PY" >&2; exit 2; }
if [[ -n "${SOAK_CONFIG_DIR:-}" ]]; then
  PYTHONPATH="$COMMON_PYTHONPATH" "$PY" "$REPO/hb-enhanced-opms/scripts/validate_calibrated_soak.py" \
    "$CONFIG_DIR" --account "$ACCOUNT_ID" --coins "${COINS[@]}"
fi
[[ -d "$HB_SOURCE/hummingbot" && -x "$HB_SOURCE/bin/hummingbot_quickstart.py" ]] || {
  echo "Hummingbot checkout not found at $HB_SOURCE" >&2; exit 2;
}
[[ -f "$ENV_FILE" ]] || { echo "environment file not found: $ENV_FILE" >&2; exit 2; }

mkdir -p "$ARTIFACT_DIR"
PREflight="$ARTIFACT_DIR/preflight.json"
"$PY" "$REPO/hb-enhanced-opms/scripts/check_hl_account_state.py" \
  --account-id "$ACCOUNT_ID" --coins "${COINS[@]}" --require-clean \
  --min-equity "$MIN_COLLATERAL" --output "$PREflight"

for coin in "${COINS[@]}"; do
  log="$REPO/hb-enhanced-opms/logs/hb_soak/perp_mm_${ACCOUNT_ID}_${coin,,}_soak.decisions.jsonl"
  [[ -f "$log" ]] && mv "$log" "${log%.jsonl}.${STAMP}.jsonl"
done

REMOVE_BASE=0
if [[ -z "${RUNTIME_BASE:-}" ]]; then
  RUNTIME_BASE="$(mktemp -d /tmp/hb-live-soak.XXXXXX)"
  REMOVE_BASE=1
else
  mkdir -p "$RUNTIME_BASE"
fi
RUNTIME="$RUNTIME_BASE/runtime"
[[ ! -e "$RUNTIME" ]] || { echo "refusing to reuse runtime: $RUNTIME" >&2; exit 2; }
mkdir -p "$RUNTIME"

cleanup_runtime() {
  rm -rf "$RUNTIME"
  if [[ "$REMOVE_BASE" -eq 1 ]]; then
    rmdir "$RUNTIME_BASE" 2>/dev/null || true
  fi
}
trap cleanup_runtime EXIT

# Code can be hard-linked; conf is copied because HB credential-store writes
# must never mutate the source checkout or another runtime's store.
cp -al "$HB_SOURCE/bin" "$RUNTIME/bin"
cp -al "$HB_SOURCE/hummingbot" "$RUNTIME/hummingbot"
cp -al "$HB_SOURCE/scripts" "$RUNTIME/scripts"
cp -al "$HB_SOURCE/controllers" "$RUNTIME/controllers"
cp -a "$HB_SOURCE/conf" "$RUNTIME/conf"
mkdir -p "$RUNTIME/data" "$RUNTIME/logs"
cp --remove-destination "$CONFIG_DIR/scripts/$SCRIPT_CONFIG" \
   "$RUNTIME/conf/scripts/"
mkdir -p "$LOG_DIR"
for coin in "${COINS[@]}"; do
  dest="$RUNTIME/conf/controllers/perp_mm_${ACCOUNT_ID}_${coin,,}_soak.yml"
  cp --remove-destination "$CONFIG_DIR/controllers/perp_mm_${ACCOUNT_ID}_${coin,,}_soak.yml" "$dest"
  "$PY" -c '
import sys, yaml
from pathlib import Path
p = Path(sys.argv[1])
data = yaml.safe_load(p.read_text())
data["decision_log_path"] = sys.argv[2]
p.write_text(yaml.safe_dump(data, sort_keys=False))
' "$dest" "$LOG_DIR/perp_mm_${ACCOUNT_ID}_${coin,,}_soak.decisions.jsonl"
done
cp --remove-destination "$REPO/hb-enhanced-opms/deploy/hummingbot/scripts/validate_hb_soak_config.py" \
   "$RUNTIME/scripts/"

PASSWORD="${HB_PASSWORD:-}"
if [[ -z "$PASSWORD" ]]; then
  PASSWORD="$($PY -c 'import secrets; print(secrets.token_urlsafe(32))')"
fi

(
  cd "$RUNTIME"
  OPMS_ENV_FILE="$ENV_FILE" HB_PASSWORD="$PASSWORD" \
    PYTHONPATH="$RUNTIME:$COMMON_PYTHONPATH" \
    "$PY" "$REPO/hb-enhanced-opms/scripts/import_hl_mainnet_credentials.py" \
      --account-id "$ACCOUNT_ID"
)
(
  cd "$RUNTIME"
  VALIDATE_ARGS=(--account-id "$ACCOUNT_ID" --script-config "$SCRIPT_CONFIG"
    --coins "${COINS[@]}" --leverage "$SOAK_LEVERAGE" --risk-gates "$SOAK_RISK_GATES"
    --update-interval "$SOAK_UPDATE_INTERVAL")
  [[ "${SOAK_FLAT_TARGETS:-}" == 1 ]] && VALIDATE_ARGS+=(--flat-targets)
  OPMS_ENV_FILE="$ENV_FILE" PYTHONPATH="$RUNTIME:$COMMON_PYTHONPATH" \
    "$PY" "$RUNTIME/scripts/validate_hb_soak_config.py" "${VALIDATE_ARGS[@]}"
)

if [[ "${OPMS_HB_DRY_RUN:-}" == "1" ]]; then
  echo "live soak dry-run passed: runtime prepared and config validated; no Hummingbot process started"
  exit 0
fi

echo "starting $ACCOUNT_ID live soak: duration=${DURATION}s coins=${COINS[*]} artifact_dir=$ARTIFACT_DIR"
(
  cd "$RUNTIME"
  exec env OPMS_ENV_FILE="$ENV_FILE" CONFIG_PASSWORD="$PASSWORD" \
    SCRIPT_CONFIG="$SCRIPT_CONFIG" \
    PYTHONPATH="$RUNTIME/bin:$RUNTIME:$COMMON_PYTHONPATH" \
    timeout --signal=INT --kill-after=60 "$DURATION" \
      "$PY" "$REPO/hb-enhanced-opms/deploy/hummingbot/scripts/run_hummingbot_isolated.py"
) >"$ARTIFACT_DIR/launcher.log" 2>&1 &
HB_PID=$!

set +e
MONITOR_ARGS=(
  --account-id "$ACCOUNT_ID" --pid "$HB_PID" --duration "$DURATION" \
  --coins "${COINS[@]}" --leverage "$SOAK_LEVERAGE"
  --max-drawdown-pct "$MAX_DRAWDOWN_PCT"
  --output "$ARTIFACT_DIR/monitor.jsonl"
)
for coin in "${COINS[@]}"; do
  MONITOR_ARGS+=(--decision-log "$ACCOUNT_ID:$coin=$LOG_DIR/perp_mm_${ACCOUNT_ID}_${coin,,}_soak.decisions.jsonl")
done
"$PY" "$REPO/hb-enhanced-opms/scripts/monitor_hl_soak.py" \
  "${MONITOR_ARGS[@]}" >"$ARTIFACT_DIR/monitor.log" 2>&1 &
MON_PID=$!
wait "$HB_PID"
HB_STATUS=$?
wait "$MON_PID"
MON_STATUS=$?
set -e

if ! grep -q "Strategy opms_perp_mm started successfully" "$ARTIFACT_DIR/launcher.log"; then
  echo "Hummingbot strategy did not report successful startup" >&2
  HB_STATUS=1
fi

set +e
"$PY" "$REPO/hb-enhanced-opms/scripts/cleanup_hl_soak.py" \
  --account-id "$ACCOUNT_ID" --coins "${COINS[@]}" --allow-cleanup \
  --output "$ARTIFACT_DIR/cleanup.json"
CLEAN_STATUS=$?
"$PY" "$REPO/hb-enhanced-opms/scripts/check_hl_account_state.py" \
  --account-id "$ACCOUNT_ID" --coins "${COINS[@]}" --require-clean \
  --output "$ARTIFACT_DIR/postflight.json"
POST_STATUS=$?
set -e

for coin in "${COINS[@]}"; do
  [[ -s "$LOG_DIR/perp_mm_${ACCOUNT_ID}_${coin,,}_soak.decisions.jsonl" ]] || {
    echo "live soak did not produce the $coin decision log" >&2
    HB_STATUS=1
  }
done

is_expected_stop() {
  [[ "$1" -eq 0 || "$1" -eq 124 || "$1" -eq 130 || "$1" -eq 143 ]]
}
if ! is_expected_stop "$HB_STATUS" || [[ "$MON_STATUS" -ne 0 || "$CLEAN_STATUS" -ne 0 || "$POST_STATUS" -ne 0 ]]; then
  echo "live soak failed: hb=$HB_STATUS monitor=$MON_STATUS cleanup=$CLEAN_STATUS postflight=$POST_STATUS" >&2
  echo "artifacts: $ARTIFACT_DIR" >&2
  exit 1
fi

echo "$ACCOUNT_ID live soak passed: ${DURATION}s, ${COINS[*]}, ${SOAK_LEVERAGE}x, clean teardown"
echo "artifacts: $ARTIFACT_DIR"
