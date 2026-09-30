#!/usr/bin/env bash
#
# node_up.sh -- bring a K3s node's side of the GRE network up after boot.
# Run on MASTER and on WORKER1 (it works out which one it is from the
# hostname), after restore_onos.sh has finished on onos.
#
#   sudo ./node_up.sh
#
# Replaces the manual block restore_onos.sh prints at its end. Order matters:
# the MTU is set BEFORE the interface comes up, so if k3s starts (or
# restarts) while this runs, flannel -- pinned to tap0 via --flannel-iface --
# sees 1400 and computes 1350, never 1450. Idempotent: safe to re-run.

set -uo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo $0" >&2; exit 1
fi

case "$(hostname)" in
  master)  MY_IP=10.0.0.100; PEER_IP=10.0.0.101; SVC=k3s ;;
  worker1) MY_IP=10.0.0.101; PEER_IP=10.0.0.100; SVC=k3s-agent ;;
  *) echo "Unknown host '$(hostname)' -- run this on master or worker1." >&2; exit 1 ;;
esac

say() { echo "[node-up] $*"; }
say "host=$(hostname)  tap0=$MY_IP/8  peer=$PEER_IP  service=$SVC"

if ! ip link show tap0 >/dev/null 2>&1; then
  echo "[node-up] FATAL: tap0 does not exist. Is Open vSwitch running?" >&2
  echo "          systemctl status openvswitch-switch" >&2
  exit 1
fi

# 1. MTU first (see header), then link up, then address and route
ip link set dev tap0 mtu 1400
ip link set tap0 up
if ! ip -4 addr show dev tap0 | grep -q "inet $MY_IP/"; then
  ip addr add "$MY_IP/8" dev tap0 && say "added $MY_IP/8"
else
  say "address already present"
fi
ip route add 10.0.0.0/8 dev tap0 2>/dev/null && say "route added" || say "route already present"

# 2. keepalive ping (keeps the ONOS/GRE path warm, as restore_onos.sh advises)
if pgrep -f "ping -i 1 $PEER_IP" >/dev/null; then
  say "keepalive ping already running"
else
  nohup ping -i 1 "$PEER_IP" >/dev/null 2>&1 &
  disown
  say "keepalive ping started"
fi

# 3. verify the path, including a full-size packet (the GRE MTU trap)
ok=false
for i in $(seq 1 15); do
  if ping -c1 -W1 -s 1372 -M do "$PEER_IP" >/dev/null 2>&1; then ok=true; break; fi
  sleep 2
done
if $ok; then
  say "peer $PEER_IP reachable with full-size packets -- OK"
else
  say "WARNING: peer $PEER_IP not reachable after ~30s."
  say "  If this is the FIRST node you ran this on, that's expected: run it on"
  say "  the other node too, then re-run here. If both are done and it still"
  say "  fails, check ONOS on onos: curl -s -u onos:rocks localhost:8181/onos/v1/devices"
  say "  (a 503 means ONOS needs recreating -- see testbed notes)."
fi

# 4. k3s: it may have failed at boot while tap0 had no address yet
state=$(systemctl is-active "$SVC" || true)
if [[ "$state" == "active" ]]; then
  say "$SVC is active"
elif $ok; then
  say "$SVC is '$state' -- restarting now that tap0 is up"
  systemctl restart "$SVC"
  sleep 10
  say "$SVC is now: $(systemctl is-active "$SVC" || true)"
else
  say "$SVC is '$state' -- will be retried once the peer is reachable (re-run this script)"
fi

echo
say "Done. Next: on master, cd ~/icontinuum-research/exp && ./health_check.sh"
