#!/usr/bin/env bash
#
# health_check.sh -- run on MASTER after every boot, before any experiment.
#
# Every check here corresponds to something that actually broke on Sept 21.
# Each FAIL prints the fix that worked that day, so a bad boot costs minutes
# instead of an afternoon of re-debugging.
#
#   ./health_check.sh
#
# Exit code 0 = everything passed, safe to run experiments.

PROM="${PROM:-http://192.168.56.106:9090}"
SFLOW="${SFLOW:-http://192.168.56.106:8008}"
ENTRY="${ENTRY:-http://10.0.0.101:30001/resize}"
IMAGE="${IMAGE:-$HOME/iContinuum-exp/test_image.jpg}"
WEBHOOKS="http://m2-svc:5002/bw,http://m3-svc:80/,http://m4-svc:5004/notify"

PASS=0; FAIL=0; WARN=0
ok()   { echo "  [PASS] $1"; PASS=$((PASS+1)); }
bad()  { echo "  [FAIL] $1"; echo "         fix: $2"; FAIL=$((FAIL+1)); }
warn() { echo "  [WARN] $1"; echo "         note: $2"; WARN=$((WARN+1)); }

echo "=============================================================="
echo " iContinuum health check   $(date '+%Y-%m-%d %H:%M:%S')   host: $(hostname)"
echo "=============================================================="

if [[ "$(hostname)" != "master" ]]; then
  echo "  This must run on MASTER (you are on $(hostname))."; exit 2
fi

# ------------------------------------------------------------------ cluster
echo; echo "--- cluster ---"

if kubectl get nodes >/dev/null 2>&1; then
  ok "kubectl works without sudo"
else
  bad "kubectl needs sudo / cannot read kubeconfig" \
      "sudo cp /etc/rancher/k3s/k3s.yaml ~/.kube/config && sudo chown \$(id -u):\$(id -g) ~/.kube/config"
  echo; echo "  Cannot continue without kubectl."; exit 1
fi

NOTREADY=$(kubectl get nodes --no-headers 2>/dev/null | awk '$2!="Ready"{print $1}')
if [[ -z "$NOTREADY" ]]; then
  ok "both nodes Ready"
else
  bad "node(s) not Ready: $NOTREADY" \
      "usually the GRE MTU: 'sudo ip link set dev tap0 mtu 1400' on master AND worker1"
fi

# ------------------------------------------------------------------ MTU chain
# The Sept 21 trap: flannel reads tap0's MTU only when k3s starts. If k3s came
# up while tap0 was still 1500, pods get 1450 while the overlay carries 1350 --
# pings pass, image payloads stall.
echo; echo "--- MTU chain (the Sept 21 trap) ---"

TAP=$(cat /sys/class/net/tap0/mtu 2>/dev/null)
[[ "$TAP" == "1400" ]] && ok "tap0 MTU 1400" || \
  bad "tap0 MTU is '${TAP:-missing}', want 1400" \
      "sudo ip link set dev tap0 mtu 1400   (persistent: sudo ovs-vsctl set Interface tap0 mtu_request=1400)"

FMTU=$(grep -oP 'FLANNEL_MTU=\K[0-9]+' /run/flannel/subnet.env 2>/dev/null)
if [[ "$FMTU" == "1350" ]]; then
  ok "flannel MTU 1350"
else
  bad "FLANNEL_MTU is '${FMTU:-missing}', want 1350 -- k3s started before tap0 was lowered" \
      "with tap0 at 1400: sudo ip link delete cni0; sudo systemctl restart k3s (and k3s-agent on worker1); then kubectl delete pod --all -A   <-- ALL namespaces"
fi

CNI=$(cat /sys/class/net/cni0/mtu 2>/dev/null)
[[ "$CNI" == "1350" ]] && ok "cni0 MTU 1350" || \
  bad "cni0 MTU is '${CNI:-missing}', want 1350" "same fix as the flannel line above"

for pair in "m1:worker1" "m2:master"; do
  d=${pair%%:*}; n=${pair##*:}
  PMTU=$(kubectl exec deploy/$d -- cat /sys/class/net/eth0/mtu 2>/dev/null)
  [[ "$PMTU" == "1350" ]] && ok "pod MTU 1350 on $n (via $d)" || \
    bad "pod MTU on $n is '${PMTU:-unreachable}', want 1350" \
        "recreate pods after fixing flannel: kubectl delete pod --all -A"
done

# ------------------------------------------------------------------ system pods
echo; echo "--- kube-system ---"
for app in coredns metrics-server; do
  LINE=$(kubectl get pods -n kube-system --no-headers 2>/dev/null | grep "^$app")
  if echo "$LINE" | grep -q "1/1.*Running"; then
    ok "$app Running"
  else
    bad "$app not healthy: $(echo $LINE | awk '{print $2, $3}')" \
        "kubectl delete pod -n kube-system --all   (pods left on a dead cni0 bridge crash-loop forever)"
  fi
done

# ------------------------------------------------------------------ application
echo; echo "--- application ---"
for d in db m1 m2 m3 m4; do
  R=$(kubectl get deploy $d -o jsonpath='{.status.readyReplicas}/{.spec.replicas}' 2>/dev/null)
  if [[ -n "$R" && "${R%%/*}" == "${R##*/}" ]]; then
    ok "$d ready ($R)"
  else
    bad "$d not ready (${R:-missing})" \
        "kubectl get pods -o wide; kubectl logs deploy/$d --tail=30  (m3 needs ~15s for its model after start)"
  fi
done

for d in m1 m3; do
  CPU=$(kubectl get deploy $d -o jsonpath='{.spec.template.spec.containers[0].resources.limits.cpu}' 2>/dev/null)
  if [[ "$CPU" == "1" || "$CPU" == "1000m" ]]; then
    ok "$d CPU limit 1 core (throttling fix in place)"
  else
    bad "$d CPU limit is '$CPU' -- reverted to throttling values" \
        "kubectl set resources deploy/$d --requests=cpu=1 --limits=cpu=1"
  fi
done

DNS=$(kubectl exec deploy/m1 -- python -c "import socket; print(socket.gethostbyname('m2-svc'))" 2>/dev/null)
[[ "$DNS" =~ ^10\. ]] && ok "DNS works from worker1 (m2-svc -> $DNS)" || \
  bad "DNS fails from worker1" "check coredns above; kubectl delete pod -n kube-system --all"

# ------------------------------------------------------------------ monitoring
echo; echo "--- monitoring ---"
UP=$(curl -s -m 5 "$PROM/api/v1/query?query=up" 2>/dev/null)
if echo "$UP" | grep -q '"sflow-rt"' && echo "$UP" | grep -q '"1"\]'; then
  ok "Prometheus up and scraping sFlow-RT"
elif [[ -z "$UP" ]]; then
  bad "Prometheus not answering at $PROM" \
      "on onos: sudo docker ps -a | grep prometheus   -- if missing, re-run it WITH --restart=always (see README)"
else
  bad "Prometheus up but sflow-rt target is DOWN" "on onos: curl -s localhost:8008/version  -- restart sFlow-RT via restore_onos.sh"
fi

SCRAPE=$(curl -s -m 5 "$PROM/api/v1/status/config" 2>/dev/null | grep -oP 'scrape_interval: \K[0-9a-z]+' | head -1)
[[ "$SCRAPE" == "5s" ]] && ok "scrape interval 5s" || \
  bad "scrape interval is '${SCRAPE:-unknown}', want 5s" "on onos: sed -i 's/15s/5s/g' ~/prometheus.yml && sudo docker restart prometheus-sflow"

curl -s -m 5 "$SFLOW/version" >/dev/null 2>&1 && ok "sFlow-RT answering" || \
  bad "sFlow-RT not answering at $SFLOW" "run restore_onos.sh on onos"

kubectl top nodes >/dev/null 2>&1 && ok "kubectl top works (metrics-server serving)" || \
  warn "kubectl top not ready yet" "normal for ~1-2 min after boot; re-run this script shortly"

T0=$(date +%s.%N)
PT=$(curl -s -m 5 "$PROM/api/v1/query?query=time()" 2>/dev/null | grep -oP '"result":\[\K[0-9.]+')
T1=$(date +%s.%N)
if [[ -n "$PT" ]]; then
  SKEW=$(python3 -c "print(round($PT - ($T0 + $T1)/2, 2))")
  if python3 -c "import sys; sys.exit(0 if abs($SKEW) < 2 else 1)"; then
    ok "clock skew master vs Prometheus: ${SKEW}s"
  else
    bad "clock skew ${SKEW}s (>2s) -- corrupts every lead-time measurement" \
        "sudo apt install -y chrony && sudo systemctl enable --now chrony   (on master AND onos)"
  fi
else
  warn "could not measure clock skew" "Prometheus unreachable -- see above"
fi

# ------------------------------------------------------------------ tools
echo; echo "--- tools on master ---"
command -v locust >/dev/null && ok "locust on PATH" || \
  bad "locust not on PATH" "echo 'export PATH=\"\$HOME/.local/bin:\$PATH\"' >> ~/.bashrc && source ~/.bashrc"
python3 -c "import pandas" 2>/dev/null && ok "pandas importable" || bad "pandas missing" "pip3 install --user pandas"
[[ -f "$IMAGE" ]] && ok "test image present ($(stat -c%s "$IMAGE") bytes)" || \
  bad "test image missing at $IMAGE" "cp ~/icontinuum-research/exp/test_image.jpg ~/iContinuum-exp/"

# ------------------------------------------------------------------ end to end
echo; echo "--- end-to-end request ---"
if [[ -f "$IMAGE" ]]; then
  BODY=$(curl -s -m 60 -X POST \
    -H "X-Request-ID: health-$(date +%s)" -H "X-Webhooks: $WEBHOOKS" \
    -H "X-Central-DB-URL: http://db-svc:5005/track_time" -H "X-Logs-URL: http://db-svc:5005/log" \
    -H "X-Special-Object: person" -F "image=@$IMAGE" "$ENTRY" 2>/dev/null)
  if echo "$BODY" | grep -q '"message"' && ! echo "$BODY" | grep -q '"error"'; then
    ok "full chain m1 -> m2 -> m3 -> m4 succeeded"
  else
    bad "chain request failed: $(echo $BODY | head -c 120)" \
        "kubectl logs deploy/m1 --tail=30   (remember: the app returns HTTP 200 even on errors)"
  fi
fi

# ------------------------------------------------------------------ summary
echo
echo "=============================================================="
echo " PASS $PASS   FAIL $FAIL   WARN $WARN"
if [[ $FAIL -eq 0 ]]; then
  echo " ALL CLEAR -- safe to run experiments."
else
  echo " Fix the FAIL lines top to bottom -- later checks often depend on earlier ones."
fi
echo "=============================================================="
[[ $FAIL -eq 0 ]]
