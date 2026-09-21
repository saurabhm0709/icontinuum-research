#!/usr/bin/env bash
#
# run.sh -- execute one scenario run and capture everything needed to
#           reproduce, validate, or discard it later.
#
# Every run gets its own directory containing requests.csv, metrics.csv,
# meta.json, and before/after cluster snapshots. The metadata is not
# bureaucracy: in eight weeks, when one scenario's numbers look wrong, the
# only way to tell "real effect" from "that was the run where worker1 was
# swapping" is a snapshot taken at the time.
#
# Usage:
#   ./run.sh <scenario> <breach_users> <entry_url>
#
# Examples:
#   ./run.sh calibrate 0  http://10.0.0.101:30001
#   ./run.sh fast_ramp 22 http://10.0.0.101:30001

set -euo pipefail

SCENARIO="${1:?usage: ./run.sh <scenario> <breach_users> <entry_url>}"
BREACH_USERS="${2:?missing breach_users (use 0 for calibrate)}"
ENTRY_URL="${3:?missing entry_url, e.g. http://10.0.0.101:30001}"

# ---- edit these once ----
IMAGE_PATH="${IMAGE_PATH:-$HOME/iContinuum-exp/test_image.jpg}"
ENTRY_PATH="${ENTRY_PATH:-/}"
FIELD_NAME="${FIELD_NAME:-file}"
RUNS_DIR="${RUNS_DIR:-$HOME/iContinuum-exp/runs}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# -------------------------

STAMP="$(date +%Y%m%d_%H%M%S)"
RUN_DIR="$RUNS_DIR/${SCENARIO}_${STAMP}"
mkdir -p "$RUN_DIR"

echo "=============================================================="
echo " scenario : $SCENARIO"
echo " run dir  : $RUN_DIR"
echo " target   : $ENTRY_URL$ENTRY_PATH"
echo "=============================================================="

# --- pre-flight: fail fast rather than 40 minutes in ---
if [[ ! -f "$IMAGE_PATH" ]]; then
  echo "FATAL: image not found at $IMAGE_PATH" >&2; exit 1
fi
if ! curl -s -o /dev/null -m 10 -w '%{http_code}' -X POST \
        -F "${FIELD_NAME}=@${IMAGE_PATH}" "${ENTRY_URL}${ENTRY_PATH}" \
        | grep -qE '^(200|201|202)$'; then
  echo "FATAL: pre-flight POST to the app did not return 2xx." >&2
  echo "       Check ENTRY_URL, ENTRY_PATH and FIELD_NAME before running." >&2
  echo "       Run manually to see the response:" >&2
  echo "       curl -v -X POST -F '${FIELD_NAME}=@${IMAGE_PATH}' '${ENTRY_URL}${ENTRY_PATH}'" >&2
  exit 1
fi
echo "pre-flight OK: app accepted a test image."

# --- metadata ---
{
  echo "{"
  echo "  \"scenario\": \"$SCENARIO\","
  echo "  \"breach_users\": $BREACH_USERS,"
  echo "  \"entry_url\": \"$ENTRY_URL$ENTRY_PATH\","
  echo "  \"image_path\": \"$IMAGE_PATH\","
  echo "  \"image_bytes\": $(stat -c%s "$IMAGE_PATH"),"
  echo "  \"started_at\": \"$(date -Is)\","
  echo "  \"started_epoch\": $(date +%s),"
  echo "  \"host\": \"$(hostname)\","
  echo "  \"git_commit\": \"$(cd "$SCRIPT_DIR" && git rev-parse --short HEAD 2>/dev/null || echo unknown)\","
  echo "  \"git_dirty\": \"$(cd "$SCRIPT_DIR" && git status --porcelain 2>/dev/null | head -c 200 || echo unknown)\","
  echo "  \"notes\": \"\""
  echo "}"
} > "$RUN_DIR/meta.json"

kubectl get nodes,pods,deploy -o wide > "$RUN_DIR/cluster_before.txt" 2>&1 || true
free -m > "$RUN_DIR/mem_before.txt" 2>&1 || true
command -v chronyc >/dev/null && chronyc tracking > "$RUN_DIR/chrony_before.txt" 2>&1 || true

# --- collector ---
echo "starting collector..."
python3 "$SCRIPT_DIR/collector.py" \
  --config "$SCRIPT_DIR/metrics_config.py" \
  --out "$RUN_DIR/metrics.csv" \
  > "$RUN_DIR/collector.log" 2>&1 &
COLLECTOR_PID=$!

cleanup() {
  echo "stopping collector (pid $COLLECTOR_PID)..."
  kill -TERM "$COLLECTOR_PID" 2>/dev/null || true
  wait "$COLLECTOR_PID" 2>/dev/null || true
  kubectl get nodes,pods,deploy -o wide > "$RUN_DIR/cluster_after.txt" 2>&1 || true
  free -m > "$RUN_DIR/mem_after.txt" 2>&1 || true
}
trap cleanup EXIT

sleep 8   # let the collector lock its header before load starts

# --- load ---
echo "starting locust..."
SCENARIO="$SCENARIO" \
BREACH_USERS="$BREACH_USERS" \
IMAGE_PATH="$IMAGE_PATH" \
ENTRY_PATH="$ENTRY_PATH" \
FIELD_NAME="$FIELD_NAME" \
REQUESTS_CSV="$RUN_DIR/requests.csv" \
locust -f "$SCRIPT_DIR/locustfile.py" \
  --headless \
  -H "$ENTRY_URL" \
  --csv "$RUN_DIR/locust" \
  --only-summary \
  2>&1 | tee "$RUN_DIR/locust.log"

echo
echo "=============================================================="
echo " run complete: $RUN_DIR"
echo "=============================================================="
ls -la "$RUN_DIR"
echo
echo "NEXT: python3 $SCRIPT_DIR/analyze.py --run \"$RUN_DIR\""
echo "Then add a one-line note to meta.json about anything odd you saw."
