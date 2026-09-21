#!/bin/bash
# restore_onos.sh — run on the ONOS VM (192.168.56.106) after every reboot.
# Rebuilds the ONOS + sFlow-RT + Mininet + GRE runtime layer that does not
# survive a VM shutdown/restart.
#
# Usage: sudo ./restore_onos.sh
#
# After this script finishes, run the companion keepalive pings from
# master and worker1 (see bottom of this file for the commands) before
# re-running the Ansible playbook.

set -uo pipefail

MASTER_IP="192.168.56.107"
WORKER1_IP="192.168.56.108"
ONOS_IP="192.168.56.106"
SFLOW_TARGET="192.168.56.106\:6343"
LOG_PREFIX="[restore]"

log() { echo "$LOG_PREFIX $1"; }
fail() { echo "$LOG_PREFIX ERROR: $1" >&2; exit 1; }

if [[ $EUID -ne 0 ]]; then
  fail "run with sudo: sudo $0"
fi

REAL_USER="${SUDO_USER:-saurabh}"
REAL_HOME=$(getent passwd "$REAL_USER" | cut -d: -f6)

# ---------------------------------------------------------------------------
log "Step 1/6 — Restarting ONOS Docker container"
# ---------------------------------------------------------------------------
if docker ps --format '{{.Names}}' | grep -q '^onos1$'; then
  log "onos1 container already running, restarting it anyway for a clean state"
fi
docker restart onos1 >/dev/null 2>&1 || fail "docker restart onos1 failed — check 'docker ps -a' for the container name"
log "Waiting 15s for ONOS to come up..."
sleep 15

# ---------------------------------------------------------------------------
log "Step 2/6 — Killing any stale Mininet/sFlow-RT state"
# ---------------------------------------------------------------------------
mn -c >/dev/null 2>&1
# Kill the actual sFlow-RT java process, not just the start.sh wrapper script
# — pkill -f sflow-rt/start.sh alone leaves the spawned 'java -jar sflowrt.jar'
# process running and holding UDP 6343, causing the next start to fail with
# "Cannot open sFlow port 6343" (confirmed bug, Sept 18).
pkill -9 -f 'sflow-rt/start.sh' 2>/dev/null
pkill -9 -f 'lib/sflowrt.jar' 2>/dev/null
sleep 2

# ---------------------------------------------------------------------------
log "Step 3/6 — Starting sFlow-RT (Java 17 + G1GC)"
# ---------------------------------------------------------------------------
JAVA17_BIN="/usr/lib/jvm/java-17-openjdk-amd64/bin/java"
if [[ ! -x "$JAVA17_BIN" ]]; then
  fail "Java 17 not found at $JAVA17_BIN — run: apt-get install -y openjdk-17-jre-headless"
fi
SFLOW_DIR="$REAL_HOME/sflow-rt"
[[ -d "$SFLOW_DIR" ]] || fail "sflow-rt dir not found at $SFLOW_DIR"

# The sflow-rt tree can end up root-owned (e.g. after being touched by a
# previous sudo-run instance of this script or manual testing), which
# silently breaks every app's "store/" directory creation and crashes the
# topology app that Mininet's example.py posts to on startup (confirmed
# bug, Sept 18). Re-assert saurabh ownership every run, cheap and safe.
chown -R "$REAL_USER:$REAL_USER" "$SFLOW_DIR"
mkdir -p "$SFLOW_DIR/store"
chown -R "$REAL_USER:$REAL_USER" "$SFLOW_DIR/store"

sudo -u "$REAL_USER" bash -c "
  cd '$SFLOW_DIR' &&
  export JAVA_HOME=/usr/lib/jvm/java-17-openjdk-amd64 &&
  export PATH=\$JAVA_HOME/bin:\$PATH &&
  export RTGC='-XX:+UseG1GC -XX:+ExitOnOutOfMemoryError' &&
  nohup ./start.sh > /tmp/sflow-rt.log 2>&1 &
  disown
"
log "Waiting for sFlow-RT to accept connections on :8008..."
# Cold-boot starts can take ~20s just for the version-check phase before the
# HTTP port opens (confirmed Sept 18) — give this more headroom than a warm
# restart needs.
for i in $(seq 1 90); do
  if curl -sf http://localhost:8008/version >/dev/null 2>&1; then
    log "sFlow-RT is up ($(curl -s http://localhost:8008/version))"
    break
  fi
  sleep 1
  [[ $i -eq 90 ]] && fail "sFlow-RT did not come up after 90s — check /tmp/sflow-rt.log"
done

if grep -q "topology.js stopped" /tmp/sflow-rt.log 2>/dev/null; then
  fail "sFlow-RT's topology app crashed on startup — check /tmp/sflow-rt.log for 'cannot access store directory'"
fi

# ---------------------------------------------------------------------------
log "Step 4/6 — Launching Mininet topology (detached tmux session)"
# ---------------------------------------------------------------------------
# Mininet's CLI must stay alive for the topology to exist. Launching it with
# stdin redirected to /dev/null makes it hit EOF instantly and self-destruct
# within ~1s (confirmed bug, Sept 18). A detached tmux session gives it a
# real pty that never EOFs. This whole script already runs as root (checked
# above), so the session is created under root's tmux socket consistently —
# always inspect it with 'sudo tmux ...', not a plain 'tmux ...' as $REAL_USER.
MN_LOG="/tmp/mininet.log"
MN_SESSION="mininet_topo"
tmux kill-session -t "$MN_SESSION" 2>/dev/null || true
tmux new-session -d -s "$MN_SESSION" -c "$REAL_HOME" \
  "mn --custom example.py,sflow-rt/extras/sflow.py --topo mytopo --mac --switch=ovs,protocols=OpenFlow13 --controller=remote,ip=$ONOS_IP 2>&1 | tee '$MN_LOG'"
log "Waiting for switches s1/s2 to register with OVS..."
for i in $(seq 1 30); do
  if ovs-vsctl list-br 2>/dev/null | grep -q '^s1$' && ovs-vsctl list-br 2>/dev/null | grep -q '^s2$'; then
    log "s1 and s2 are up"
    break
  fi
  sleep 1
  [[ $i -eq 30 ]] && fail "s1/s2 did not appear after 30s — check $MN_LOG"
done
sleep 3  # let OVS finish registering with the ONOS controller

# ---------------------------------------------------------------------------
log "Step 5/6 — Re-adding GRE tunnels + sFlow bridge config"
# ---------------------------------------------------------------------------
ovs-vsctl --may-exist add-port s1 int1 -- set Interface int1 type=gre options:remote_ip="$MASTER_IP" \
  || fail "failed to add GRE port int1 on s1"
ovs-vsctl --may-exist add-port s2 int2 -- set Interface int2 type=gre options:remote_ip="$WORKER1_IP" \
  || fail "failed to add GRE port int2 on s2"

ovs-vsctl -- --id=@sflow create sflow agent=eno1 target="$SFLOW_TARGET" header=128 sampling=64 polling=10 \
  -- set bridge s1 sflow=@sflow >/dev/null 2>&1
ovs-vsctl -- --id=@sflow create sflow agent=eno1 target="$SFLOW_TARGET" header=128 sampling=64 polling=10 \
  -- set bridge s2 sflow=@sflow >/dev/null 2>&1

log "OVS state after GRE setup:"
ovs-vsctl show

# ---------------------------------------------------------------------------
log "Step 6/6 — Reminder: run these on master and worker1 next"
# ---------------------------------------------------------------------------
cat <<EOF

$LOG_PREFIX onos VM restoration complete.

Next, on WORKER1 ($WORKER1_IP):
  ip addr show tap0         # if state DOWN / no inet addr (seen on cold boot):
                             #   sudo ip link set tap0 up
                             #   sudo ip addr add 10.0.0.101/8 dev tap0
  sudo ip link set dev tap0 mtu 1400   # REQUIRED — GRE overhead silently drops
                             #   full-size 1500B packets otherwise; small ICMP
                             #   pings look fine even when this is broken, but
                             #   k3s API traffic (larger HTTP2 packets) fails
                             #   with "connection lost" and the node sticks in
                             #   NotReady / k3s-agent hangs "activating" forever.
  sudo ip route add 10.0.0.0/8 dev tap0   # harmless if "File exists"
  nohup ping -i 1 10.0.0.100 > /dev/null 2>&1 &
  disown

Next, on MASTER ($MASTER_IP):
  ip addr show tap0         # if state DOWN / no inet addr (seen on cold boot):
                             #   sudo ip link set tap0 up
                             #   sudo ip addr add 10.0.0.100/8 dev tap0
  sudo ip link set dev tap0 mtu 1400   # REQUIRED — see note above
  sudo ip route add 10.0.0.0/8 dev tap0   # harmless if "File exists"
  nohup ping -i 1 10.0.0.101 > /dev/null 2>&1 &
  disown

Then verify both directions from each VM:
  ping -c 5 10.0.0.100   # from worker1, should reach master
  ping -c 5 10.0.0.101   # from master, should reach worker1

Once both succeed, k3s-agent self-heals within seconds if it was retrying.
Confirm with: sudo kubectl get nodes   (on master)

If s1/s2 ever vanish while Mininet is still alive (seen once, cause unconfirmed):
  sudo mn -c
  ps aux | grep -E 'ovs-vswitchd|ovsdb-server'   # confirm both daemons alive
  sudo systemctl restart openvswitch-switch      # only if either is missing
  then re-run this script from Step 4.
EOF
