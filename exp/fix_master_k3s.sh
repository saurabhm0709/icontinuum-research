#!/usr/bin/env bash
#
# fix_master_k3s.sh -- apply the three permanent k3s fixes found on Sept 23,
# 2026. Run on MASTER after any fresh k3s install or VM rebuild (a normal
# reboot does NOT need this -- these are one-time systemd/config changes
# that persist on disk once applied; restore_onos.sh's daily steps are still
# needed separately for the network layer).
#
# Background: master has a VirtualBox NAT adapter (enp0s3, typically
# 10.0.2.x) alongside the intended host-only adapter (enp0s8, 192.168.56.x).
# That NAT adapter silently caused two separate bugs:
#
#   1. k3s.yaml (the kubeconfig) is written root-only-readable by default,
#      so `kubectl` needs sudo and ~/.kube/config goes stale on every
#      restart. Fixed with --write-kubeconfig-mode 644.
#
#   2. k3s auto-advertises ALL of a node's addresses to agents for its
#      internal tunnel. worker1's k3s-agent would intermittently pick up
#      10.0.2.x (unreachable from the host-only network) instead of
#      192.168.56.107, getting stuck permanently `activating (start)` with
#      "connection refused". Fixed by pinning node-ip/advertise-address.
#
#   3. flannel's vxlan backend derives its MTU from whatever interface the
#      node's DEFAULT ROUTE uses -- NOT from tap0. Since the default route
#      goes via the NAT adapter (1500 MTU), flannel always computed
#      1500 - 50 (vxlan overhead) = 1450, regardless of tap0's actual MTU
#      or restart timing. This is why the "delete cni0 + restart k3s" fix
#      from Sept 21 stopped working reliably on Sept 23 -- it was fixing
#      the wrong interface. Fixed with --flannel-iface tap0.
#
# Root-cause note: both #2 and #3 stem from the same stray NAT adapter.
# Removing that adapter entirely (if the VMs don't need NAT internet
# access for anything still in use) would prevent this whole class of bug
# at once -- flagged as a future simplification, not done here.
#
# This script is idempotent: safe to re-run, and skips anything already in
# place.
#
# Usage: sudo ~/fix_master_k3s.sh

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo $0" >&2
  exit 1
fi

HOST_ONLY_IP="192.168.56.107"   # master's own host-only address -- check
                                 # `ip addr show enp0s8` if this ever changes
FLANNEL_IFACE="tap0"

echo "[fix-master] Target host-only IP: $HOST_ONLY_IP"
echo "[fix-master] Target flannel interface: $FLANNEL_IFACE"

# ---------------------------------------------------------------- sanity
if ! ip link show "$FLANNEL_IFACE" &>/dev/null; then
  echo "[fix-master] WARNING: $FLANNEL_IFACE does not exist right now." >&2
  echo "[fix-master] This is fine if Mininet/GRE hasn't been started yet" >&2
  echo "[fix-master] (restore_onos.sh + the tap0 steps create it) -- the" >&2
  echo "[fix-master] flag below only takes effect once k3s restarts AFTER" >&2
  echo "[fix-master] tap0 exists, so continuing is safe." >&2
fi

# ------------------------------------------------- 1 & 3: systemd drop-in
# Both --write-kubeconfig-mode and --flannel-iface go in the SAME drop-in
# (a service can only have one ExecStart override cleanly).
DROPIN_DIR="/etc/systemd/system/k3s.service.d"
DROPIN_FILE="$DROPIN_DIR/kubeconfig-mode.conf"
DESIRED_EXEC="/usr/local/bin/k3s server --write-kubeconfig-mode 644 --flannel-iface $FLANNEL_IFACE"

mkdir -p "$DROPIN_DIR"
NEED_RESTART=false

if [[ -f "$DROPIN_FILE" ]] && grep -qF "$DESIRED_EXEC" "$DROPIN_FILE"; then
  echo "[fix-master] (1,3) systemd drop-in already correct, skipping."
else
  echo "[fix-master] (1,3) writing systemd drop-in for kubeconfig mode + flannel-iface..."
  cat > "$DROPIN_FILE" <<EOF
[Service]
ExecStart=
ExecStart=$DESIRED_EXEC
EOF
  NEED_RESTART=true
fi

# ------------------------------------------------------- 2: advertise addr
CONFIG_DIR="/etc/rancher/k3s"
CONFIG_FILE="$CONFIG_DIR/config.yaml"
mkdir -p "$CONFIG_DIR"

if [[ -f "$CONFIG_FILE" ]] && grep -q "^node-ip: $HOST_ONLY_IP$" "$CONFIG_FILE" \
   && grep -q "^advertise-address: $HOST_ONLY_IP$" "$CONFIG_FILE"; then
  echo "[fix-master] (2) node-ip/advertise-address already correct, skipping."
else
  echo "[fix-master] (2) writing $CONFIG_FILE..."
  cat > "$CONFIG_FILE" <<EOF
node-ip: $HOST_ONLY_IP
advertise-address: $HOST_ONLY_IP
EOF
  NEED_RESTART=true
fi

# ------------------------------------------------------------- apply
if [[ "$NEED_RESTART" == true ]]; then
  echo "[fix-master] Changes were made -- reloading systemd and restarting k3s..."
  systemctl daemon-reload
  # cni0 must go too, or the old bridge (built under the old MTU) lingers
  # and the flannel-iface fix has no effect until pods are recreated on it.
  ip link delete cni0 2>/dev/null || true
  systemctl restart k3s
  echo "[fix-master] Waiting for k3s to settle..."
  sleep 15
else
  echo "[fix-master] Nothing to change -- k3s was not restarted."
fi

# ------------------------------------------------------------- verify
echo
echo "[fix-master] --- Verification ---"
if [[ -r /etc/rancher/k3s/k3s.yaml ]]; then
  echo "[fix-master] (1) kubeconfig readable without sudo: OK"
else
  echo "[fix-master] (1) kubeconfig NOT readable -- check the drop-in took effect" >&2
fi

if [[ -f /run/flannel/subnet.env ]]; then
  MTU=$(grep -oP 'FLANNEL_MTU=\K[0-9]+' /run/flannel/subnet.env || echo "?")
  if [[ "$MTU" == "1350" ]]; then
    echo "[fix-master] (3) FLANNEL_MTU: $MTU -- OK"
  else
    echo "[fix-master] (3) FLANNEL_MTU: $MTU -- want 1350. If tap0 didn't exist" >&2
    echo "[fix-master]     yet when k3s restarted, bring it up then re-run this script." >&2
  fi
else
  echo "[fix-master] (3) /run/flannel/subnet.env not present yet (k3s still starting?)"
fi

echo
echo "[fix-master] Done. If k3s was restarted, remember to also recreate pods"
echo "[fix-master] in ALL namespaces so they pick up the corrected MTU:"
echo "[fix-master]     kubectl delete pod --all -A"
echo "[fix-master] And run worker1's matching script if not done already:"
echo "[fix-master]     sudo ~/fix_worker1_k3s.sh   (on worker1)"
