#!/usr/bin/env bash
#
# fix_worker1_k3s.sh -- apply worker1's permanent k3s-agent fix from Sept 23,
# 2026. Run on WORKER1 after any fresh k3s-agent install or VM rebuild.
#
# Companion to fix_master_k3s.sh -- see that script's header for the full
# root-cause explanation (master's stray NAT adapter). This one fixes the
# same flannel MTU miscalculation (1500 - 50 = 1450 instead of 1350) on
# worker1's side, in case worker1 also has a default route via a non-tap0
# interface. Even if worker1's own routing is clean, running this keeps
# both nodes symmetric and is a no-op if not needed.
#
# This script is idempotent: safe to re-run, and skips anything already in
# place.
#
# Usage: sudo ~/fix_worker1_k3s.sh

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo $0" >&2
  exit 1
fi

FLANNEL_IFACE="tap0"

echo "[fix-worker1] Target flannel interface: $FLANNEL_IFACE"

if ! ip link show "$FLANNEL_IFACE" &>/dev/null; then
  echo "[fix-worker1] WARNING: $FLANNEL_IFACE does not exist right now." >&2
  echo "[fix-worker1] Fine if Mininet/GRE hasn't been started yet -- the flag" >&2
  echo "[fix-worker1] only takes effect once k3s-agent restarts AFTER tap0 exists." >&2
fi

DROPIN_DIR="/etc/systemd/system/k3s-agent.service.d"
DROPIN_FILE="$DROPIN_DIR/flannel-iface.conf"
DESIRED_EXEC="/usr/local/bin/k3s agent --flannel-iface $FLANNEL_IFACE"

mkdir -p "$DROPIN_DIR"
NEED_RESTART=false

if [[ -f "$DROPIN_FILE" ]] && grep -qF "$DESIRED_EXEC" "$DROPIN_FILE"; then
  echo "[fix-worker1] systemd drop-in already correct, skipping."
else
  echo "[fix-worker1] writing systemd drop-in for flannel-iface..."
  cat > "$DROPIN_FILE" <<EOF
[Service]
ExecStart=
ExecStart=$DESIRED_EXEC
EOF
  NEED_RESTART=true
fi

if [[ "$NEED_RESTART" == true ]]; then
  echo "[fix-worker1] Change was made -- reloading systemd and restarting k3s-agent..."
  systemctl daemon-reload
  ip link delete cni0 2>/dev/null || true
  systemctl restart k3s-agent
  echo "[fix-worker1] Waiting for k3s-agent to settle..."
  sleep 15
else
  echo "[fix-worker1] Nothing to change -- k3s-agent was not restarted."
fi

echo
echo "[fix-worker1] --- Verification ---"
ERRORS=$(journalctl -u k3s-agent -n 15 --no-pager 2>/dev/null | grep -o 'error="[^"]*"' || true)
if [[ -z "$ERRORS" ]]; then
  echo "[fix-worker1] No recent errors in k3s-agent journal -- OK"
else
  echo "[fix-worker1] Recent errors found:" >&2
  echo "$ERRORS" | sed 's/^/[fix-worker1]   /' >&2
  echo "[fix-worker1] If these mention a dial address that isn't master's" >&2
  echo "[fix-worker1] 192.168.56.107, check master's fix_master_k3s.sh ran" >&2
  echo "[fix-worker1] too (the node-ip/advertise-address half of the fix)." >&2
fi

STATUS=$(systemctl is-active k3s-agent || true)
echo "[fix-worker1] k3s-agent status: $STATUS"

echo
echo "[fix-worker1] Done. On MASTER, recreate pods in ALL namespaces so they"
echo "[fix-worker1] pick up the corrected MTU, then verify:"
echo "[fix-worker1]     kubectl delete pod --all -A"
echo "[fix-worker1]     kubectl get nodes -o wide   # both should show Ready"
echo "[fix-worker1]     ./health_check.sh            # from ~/icontinuum-research/exp"
