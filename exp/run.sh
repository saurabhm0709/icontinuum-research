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
#   ./run.sh smoke     0  http://10.0.0.101:30001     # always first
#   ./run.sh calibrate 0  http://10.0.0.101:30001
#   ./run.sh fast_ramp 22 http://10.0.0.101:30001

set -euo pipefail

SCENARIO="${1:?usage: ./run.sh <scenario> <breach_users> <entry_url>}"
BREACH_USERS="${2:?missing breach_users (use 0 for calibrate)}"
ENTRY_URL="${3:?missing entry_url, e.g. http://10.0.0.101:30001}"

# ---- edit these once ----
IMAGE_PATH="${IMAGE_PATH:-$HOME/iContinuum-exp/test_image.jpg}"
ENTRY_PATH="${ENTRY_PATH:-/resize}"
FIELD_NAME="${FIELD_NAME:-image}"
RUNS_DIR="${RUNS_DIR:-$HOME/iContinuum-exp/runs}"
# Chain routing -- must match the Services in app-deployment.yaml
WEBHOOKS="${WEBHOOKS:-http://m2-svc:5002/bw,http://m3-svc:80/,http://m4-svc:5004/notify}"
DB_URL="${DB_URL:-http://db-svc:5005/track_time}"
LOGS_URL="${LOGS_URL:-http://db-svc:5005/log}"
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
# Sends ONE request with the full routing headers. Without X-Webhooks the real
# m1 crashes (None.split) and returns 500, so a bare POST would always fail.
# Checks the BODY as well as the status: the app returns {"error": ...} with
# HTTP 200 when something breaks downstream.
if [[ ! -f "$IMAGE_PATH" ]]; then
  echo "FATAL: image not found at $IMAGE_PATH" >&2; exit 1
fi
PF_BODY="$(mktemp)"
PF_CODE="$(curl -s -o "$PF_BODY" -m 60 -w '%{http_code}' -X POST \
  -H "X-Request-ID: preflight-$STAMP" \
  -H "X-Webhooks: $WEBHOOKS" \
  -H "X-Central-DB-URL: $DB_URL" \
  -H "X-Logs-URL: $LOGS_URL" \
  -H "X-Special-Object: person" \
  -F "${FIELD_NAME}=@${IMAGE_PATH}" \
  "${ENTRY_URL}${ENTRY_PATH}" || echo 000)"
if [[ "$PF_CODE" != "200" ]] || grep -q '"error"' "$PF_BODY"; then
  echo "FATAL: pre-flight request failed (HTTP $PF_CODE)." >&2
  echo "       Response body:" >&2
  sed 's/^/         /' "$PF_BODY" >&2
  echo "       Check: sudo kubectl get pods -o wide   and   sudo kubectl logs deploy/m1" >&2
  rm -f "$PF_BODY"; exit 1
fi
echo "pre-flight response: $(head -c 200 "$PF_BODY")"
rm -f "$PF_BODY"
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
  # `|| true` matters: outside a git repo, git fails and -o pipefail + -e would
  # otherwise kill the script silently halfway through writing meta.json.
  DIRTY_COUNT="$(cd "$SCRIPT_DIR" && git status --porcelain 2>/dev/null | wc -l || true)"
  echo "  \"git_dirty_file_count\": ${DIRTY_COUNT:-0},"
  echo "  \"low_frac\": \"${LOW_FRAC:-}\","
  echo "  \"high_frac\": \"${HIGH_FRAC:-}\","
  echo "  \"controller\": \"${CONTROLLER:-none}\","
  echo "  \"ctrl_model\": \"${CTRL_MODEL:-}\","
  echo "  \"ctrl_horizon_s\": \"${CTRL_H:-}\","
  echo "  \"cycle_ramps\": \"${CYCLE_RAMPS:-}\","
  echo "  \"cycle_quiet_s\": \"${CYCLE_QUIET:-}\","
  echo "  \"cycle_hold_s\": \"${CYCLE_HOLD:-}\","
  echo "  \"hold_s\": \"${HOLD_S:-}\","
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

# --- controller (Phase 2 only) ---
# CONTROLLER=reactive|proactive enables it; unset or "none" = Phase 1 shadow
# mode (no scaling at all). CTRL_MODEL and CTRL_H choose the forecaster and
# horizon for proactive mode. It watches $RUN_DIR/requests.csv, which Locust
# creates once the load starts.
CONTROLLER_PID=""
if [[ -n "${CONTROLLER:-}" && "${CONTROLLER}" != "none" ]]; then
  echo "starting controller: mode=$CONTROLLER model=${CTRL_MODEL:-linear} H=${CTRL_H:-45}s"
  python3 "$SCRIPT_DIR/controller.py" \
    --run-dir "$RUN_DIR" \
    --mode "$CONTROLLER" \
    --model "${CTRL_MODEL:-linear}" \
    --horizon "${CTRL_H:-45}" \
    > "$RUN_DIR/controller.log" 2>&1 &
  CONTROLLER_PID=$!
fi

cleanup() {
  if [[ -n "$CONTROLLER_PID" ]]; then
    echo "stopping controller (pid $CONTROLLER_PID)..."
    kill -TERM "$CONTROLLER_PID" 2>/dev/null || true
    wait "$CONTROLLER_PID" 2>/dev/null || true
    grep -E ",fire,|scale_" "$RUN_DIR/controller_events.csv" 2>/dev/null | sed 's/^/  controller: /' || true
  fi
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
WEBHOOKS="$WEBHOOKS" \
DB_URL="$DB_URL" \
LOGS_URL="$LOGS_URL" \
REQUESTS_CSV="$RUN_DIR/requests.csv" \
locust -f "$SCRIPT_DIR/locustfile.py" \
  --headless \
  -H "$ENTRY_URL" \
  --csv "$RUN_DIR/locust" \
  --only-summary \
  2>&1 | tee "$RUN_DIR/locust.log" || LOCUST_RC=$?
# Locust exits 1 whenever ANY request fails. Under breach conditions some
# always will, so that is expected, not fatal. analyze.py reports the real
# failure rate and decides whether the run is usable.
echo "locust exit code: ${LOCUST_RC:-0} (1 just means some requests failed)"

echo
echo "=============================================================="
echo " run complete: $RUN_DIR"
echo "=============================================================="
ls -la "$RUN_DIR"
echo
echo "NEXT: python3 $SCRIPT_DIR/analyze.py --run \"$RUN_DIR\""
echo "Then add a one-line note to meta.json about anything odd you saw."
