#!/usr/bin/env bash
#
# p2.sh -- one Phase 2 run, set up identically every time.
#
#   ./p2.sh <onset> <controller>
#       onset       0 | 90 | 300        (ramp seconds; 0 = instant step)
#       controller  R | P               (reactive | proactive)
#
#   e.g.  ./p2.sh 300 R      then     ./p2.sh 300 P
#
# What it does, in order:
#   1. resets the chain to 1 replica each and rollout-restarts it, because the
#      previous run's controller left it at 2 and scale-down leaves pods on
#      the wrong nodes;
#   2. REFUSES to run unless the layout is canonical (m1, m3 on worker1;
#      m2 on master; exactly one ready pod each);
#   3. passes every setting explicitly, so nothing leaks from the shell
#      (a stale CONTROLLER=... export would silently change the condition);
#   4. runs the scenario and appends one line to ~/iContinuum-exp/phase2_log.csv.
#
# Fixed Phase 2 design (selected Sept 23 by the pre-declared rule):
#   proactive = arima36d @ 150 s; scenario = one cycle, 240 s quiet,
#   300 s hold at peak; load band 5 -> 10 users.

set -uo pipefail

ONSET="${1:-}"; CTRL="${2:-}"
case "$ONSET" in 0|90|300) ;; *) echo "usage: $0 <0|90|300> <R|P>" >&2; exit 1 ;; esac
case "$CTRL" in
  R) MODE=reactive ;;
  P) MODE=proactive ;;
  *) echo "usage: $0 <0|90|300> <R|P>" >&2; exit 1 ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENTRY="http://10.0.0.101:30001"
LOG="$HOME/iContinuum-exp/phase2_log.csv"

echo "=============================================================="
echo " Phase 2 run: onset=${ONSET}s  controller=${MODE}"
echo "=============================================================="

# ---- 1. reset placement
echo "[p2] resetting chain to 1 replica each + rollout restart..."
kubectl scale deployment m1 m2 m3 --replicas=1 >/dev/null
kubectl rollout restart deployment m1 m2 m3 >/dev/null
for d in m1 m2 m3; do
  if ! kubectl rollout status deployment "$d" --timeout=180s >/dev/null; then
    echo "[p2] FATAL: $d did not roll out within 180s" >&2; exit 1
  fi
done
sleep 5   # let terminating pods from the old ReplicaSet disappear

# ---- 2. verify canonical layout
bad=0
check() {  # deployment, expected node
  local nodes ready
  nodes=$(kubectl get pods -l app="$1" --field-selector=status.phase=Running \
          -o jsonpath='{range .items[*]}{.spec.nodeName}{" "}{end}')
  ready=$(kubectl get deploy "$1" -o jsonpath='{.status.readyReplicas}')
  if [[ "$(echo $nodes)" != "$2" || "$ready" != "1" ]]; then
    echo "[p2]   $1: running on '$(echo $nodes)', ready=$ready -- expected exactly one on $2"
    bad=1
  else
    echo "[p2]   $1 on $2 -- ok"
  fi
}
check m1 worker1
check m2 master
check m3 worker1
if [[ $bad -ne 0 ]]; then
  echo "[p2] FATAL: layout is not canonical. Not running. Try again in a few" >&2
  echo "[p2]        seconds (old pods may still be terminating)." >&2
  exit 1
fi

# ---- 3. run with every setting explicit
unset CONTROLLER CTRL_MODEL CTRL_H CYCLE_RAMPS CYCLE_QUIET CYCLE_HOLD HOLD_S
export LOW_FRAC=0.5 HIGH_FRAC=1.0
export CYCLE_RAMPS="$ONSET" CYCLE_QUIET=240 CYCLE_HOLD=300
export CONTROLLER="$MODE"
if [[ "$MODE" == "proactive" ]]; then
  export CTRL_MODEL=arima36d CTRL_H=150
fi

before=$(ls -d "$HOME"/iContinuum-exp/runs/cycles_* 2>/dev/null | sort | tail -1)
"$SCRIPT_DIR/run.sh" cycles 10 "$ENTRY"
rc=$?
after=$(ls -d "$HOME"/iContinuum-exp/runs/cycles_* 2>/dev/null | sort | tail -1)

# ---- 4. log
[[ -f "$LOG" ]] || echo "when,run_dir,onset_s,controller,run_sh_exit" > "$LOG"
run_name="(none)"
[[ -n "$after" && "$after" != "$before" ]] && run_name="$(basename "$after")"
echo "$(date -Is),$run_name,$ONSET,$MODE,$rc" >> "$LOG"

echo
echo "[p2] logged -> $LOG"
echo "[p2] run: $run_name"
echo "[p2] next: python3 $SCRIPT_DIR/analyze.py --run ~/iContinuum-exp/runs/$run_name"
