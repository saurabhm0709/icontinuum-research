# Monday lab session — runbook

**Goal:** leave the lab with three things you do not have now —
(1) the **action-latency floor** `F`, (2) the **breach point** `BREACH_USERS`,
(3) proof the **data pipeline works end to end**.

Everything after Monday depends on those three numbers. No modelling today.

**Budget: ~2h45m.** Steps 0–4 are the session. Step 5 is optional overflow.

---

## Before you leave home

```bash
cd ~/iContinuum          # your repo
mkdir -p exp
cp /path/to/monday/* exp/
git add exp && git commit -m "experiment harness" && git push
```

Then on master: `git pull`, and make sure you have a test image:

```bash
mkdir -p ~/iContinuum-exp
ls -la ~/iContinuum-exp/test_image.jpg    # must be a REAL jpeg, ~500 KB
```

If you don't have one, any ~500 KB JPEG works — but **freeze it now and never
change it.** Image size drives processing time; swapping it mid-study silently
invalidates cross-run comparisons.

---

## Step 0 — Restore the testbed · 30 min

```bash
# power on onos, master, worker1, then on onos:
sudo ~/restore_onos.sh
# then the printed follow-ups on master and worker1, including:
sudo ip link set dev tap0 mtu 1400
```

**Checkpoint — do not continue until all three pass:**

```bash
kubectl get nodes                     # master + worker1 both Ready
kubectl get pods -o wide              # p1..p4 Running, spread across nodes
ping -c3 -s 1400 -M do 10.0.0.102     # large packets pass (the GRE MTU trap)
```

That third one is the important one. Small pings passing while large ones
drop is exactly the failure that cost you a session before.

> If the OVS bridges have vanished while Mininet is still alive — the one
> unexplained incident — use the recovery steps in the script footer, note the
> time, and note what you had just done. A second occurrence is what turns it
> from an anomaly into a debuggable pattern.

---

## Step 1 — Drop the scrape interval to 5s · 10 min

At 15s, a 30s prediction horizon is **two data points**. ARIMA can't work with
that. This must happen before any data is collected, or every trace you gather
today has to be thrown away.

On the onos VM, edit `prometheus.yml.j2` (or the rendered `~/prometheus.yml`):

```yaml
global:
  scrape_interval:     5s
  evaluation_interval: 5s
```

```bash
sudo docker restart prometheus-sflow
sleep 20
curl -s 'http://localhost:9090/api/v1/query?query=up' | head -c 300
```

Commit the template change to the repo so it survives a rebuild.

---

## Step 2 — Discover the real metric names · 25 min

**This is the step most likely to surface a nasty surprise, which is exactly
why it goes early.**

```bash
cd ~/iContinuum/exp
python3 discover_metrics.py --prom http://<ONOS_IP>:9090
python3 discover_metrics.py --prom http://<ONOS_IP>:9090 --filter cpu mem util
python3 discover_metrics.py --prom http://<ONOS_IP>:9090 --sample <a_real_name>
```

It also reports clock skew between Prometheus and wherever you run it. **If
skew > 2s, stop and fix NTP** (`sudo apt install chrony`). Every lead-time
number in the paper is a subtraction across those two clocks.

Then edit `metrics_config.py`: set `PROM_URL`, and replace the placeholder
queries with names that actually exist. Smoke test:

```bash
python3 collector.py --smoke
```

It prints the locked column list and flags failed sources. You want node CPU,
node memory, per-pod CPU/memory, and replica counts present and non-blank.

**Fallback if sFlow-RT doesn't expose per-pod metrics:** `ENABLE_KUBECTL_TOP`
is already on and K3s ships metrics-server, so `kubectl top pods` covers pod
CPU/memory independently. If that's carrying the pod metrics, note it — it's a
methods-section detail, not a blocker. Just don't discover it in week six.

---

## Step 3 — Action-latency floor · 20 min

Pre-pull images on both nodes first, or trial 1 measures image pull time:

```bash
kubectl get pods -o jsonpath='{.items[*].spec.containers[*].image}'
# on each node: sudo k3s crictl pull <image>
```

Then:

```bash
python3 scale_latency.py --deployment m3 --service m3-svc --from 1 --to 3 --trials 10
```

**Record the median `endpoints_s`. That is `F`.**

`ready_s` = readiness probe passed. `endpoints_s` = kube-proxy is actually
routing traffic. `endpoints_s` is the honest floor; report the other as
supporting detail.

Your lead-time sweep then becomes roughly `0.5F, F, 1.5F, 2F, 3F, 5F`. If `F`
comes out much larger than expected (say 40s rather than 10s), that is a
finding in itself — it raises the bar a predictor must clear, and it is worth
a sentence in the paper.

---

## Step 4 — Deploy the app, smoke-test, calibrate · 45 min

**Deploy the real chain** (the Ansible run only deployed a placeholder nginx):

```bash
sudo kubectl delete deployment nginx-deployment; sudo kubectl delete svc nginx-service
sudo kubectl apply -f app-deployment.yaml
sudo kubectl get pods -o wide -w      # wait for all 5 to show 1/1 Running
```

m3 is 470 MB and loads an SSD model, so it's the slowest to become Ready.
If m3 sits at `0/1` for more than ~3 minutes, see the note on its readiness
probe inside `app-deployment.yaml`.

**One request by hand** — the chain is routed by headers, so a bare POST fails:

```bash
curl -s -X POST \
  -H "X-Request-ID: manual-1" \
  -H "X-Webhooks: http://m2-svc:5002/bw,http://m3-svc:80/,http://m4-svc:5004/notify" \
  -H "X-Central-DB-URL: http://db-svc:5005/track_time" \
  -H "X-Logs-URL: http://db-svc:5005/log" \
  -H "X-Special-Object: person" \
  -F "image=@$HOME/iContinuum-exp/test_image.jpg" \
  http://10.0.0.101:30001/resize
```

A JSON body **without** an `"error"` key means success. If you see `"error"`,
follow it down the chain: `sudo kubectl logs deploy/m1`, then m2, m3.

> The app's error handlers return HTTP **200** with an `{"error": ...}` body.
> The harness checks the body for this, so errors are counted as failures —
> but when reading anything by eye, a 200 on its own proves nothing.

**Smoke run** — one minute, proves the whole pipeline before spending 21:

```bash
./run.sh smoke 0 http://10.0.0.101:30001
python3 analyze.py --run ~/iContinuum-exp/runs/smoke_<stamp>
```

Want: failure rate ~0%, metrics coverage >95%, no all-blank columns.

Then the staircase (5→40 users, 3 min each, ~21 min):

```bash
chmod +x run.sh
./run.sh calibrate 0 http://10.0.0.101:30001
python3 analyze.py --run ~/iContinuum-exp/runs/calibrate_<stamp> --calibrate
```

You get a table like:

```
 users   mean RT    p95 RT   EMA end     rps  fail%  band
     5     0.452     0.603     0.470   11.07    0.0  under
    15     1.407     1.865     1.442   10.66    0.0  IN BAND
    25     3.387     4.477     3.357    7.39    0.0  OVER    <-- first breach

BREACH_USERS = 25
-> use LOW_FRAC=0.80
```

**Write down `BREACH_USERS` and `LOW_FRAC`.** Both feed every later scenario.

> **Why `LOW_FRAC` matters more than it looks.** The intent has *two* bounds:
> above 3s is a breach, below 1s is over-provisioning. If your quiet level sits
> under 1s, every run shows a permanent lower-bound violation and the headline
> satisfaction number stops being about SLA breaches at all. Testing the
> analysis on synthetic data produced exactly this: 85% satisfaction on the
> upper bound but 13% combined, purely from an idle baseline. Pick the quiet
> level *inside* the band. `analyze.py` warns you if you didn't.

**If nothing breaches even at 40 users:** the cluster is too fast for the
load. Lower pod CPU limits (`p1,p2,p4: 0.3` → `0.2`; `p3: 0.5` → `0.3`) and
re-run the staircase. Do not proceed without a breach point.

---

## Step 5 — First real trace · 25 min *(only if ≥30 min left)*

```bash
./run.sh fast_ramp <BREACH_USERS> http://10.0.0.101:30001
python3 analyze.py --run ~/iContinuum-exp/runs/fast_ramp_<stamp> --plot
```

Success looks like: at least one clean upper breach, health checks all `ok`,
`joined.csv` with no blank columns. That single file is what I'll build the
ARIMA replay harness against.

Don't start this with less than 30 minutes left — a half-finished run is worse
than no run, because it looks usable later.

---

## Before you leave · 10 min

```bash
cd ~/iContinuum-exp && tar czf monday_$(date +%Y%m%d).tar.gz runs/
cd ~/iContinuum && git add -A && git commit -m "monday: calibration + latency floor" && git push
```

Copy the tarball off the workstation. Then fill in the `notes` field in each
`meta.json` — *while you still remember*. "worker1 felt slow", "restarted
prometheus mid-run", "someone else was on the machine". In six weeks that one
line is the only way to tell a real effect from a contaminated run.

**Send me:** `BREACH_USERS`, `LOW_FRAC`, median `endpoints_s` (`F`), the
collector's locked column list, and `joined.csv` if you got to step 5.

---

## If something goes wrong

| Symptom | Likely cause | Move |
|---|---|---|
| Nodes `NotReady` after restore | GRE MTU | `ip link set dev tap0 mtu 1400` both nodes |
| `discover_metrics.py` returns almost nothing | Prometheus not scraping sFlow-RT | check sFlow-RT on :8008, then the target in prometheus.yml |
| Collector columns all blank | wrong metric names in config | re-run discovery, don't guess |
| Locust: every request fails | wrong path/field name | the `curl` in step 4 — always |
| RT suspiciously flat and fast | requests erroring out fast | check `fail%`; error paths aren't processing time |
| Skew > 2s | no NTP between VMs | install chrony before collecting anything |
| Ran out of time | — | steps 0–4 are the session; step 5 is a bonus |

---

## Files

| File | Runs on | What it does |
|---|---|---|
| `discover_metrics.py` | anywhere | lists real Prometheus metric names + clock skew |
| `metrics_config.py` | — | **edit this Monday** — what to poll |
| `collector.py` | master | 5s-grid sampling → `metrics.csv` |
| `locustfile.py` | master | load shapes + per-request logging |
| `scale_latency.py` | master | measures the action-latency floor |
| `run.sh` | master | one scenario run + metadata capture |
| `analyze.py` | master or WSL | EMA_RT, breach detection, `joined.csv` |

`discover_metrics.py`, `collector.py`, `scale_latency.py` are stdlib-only.
`analyze.py` needs `pandas` (and `matplotlib` for `--plot`).

## Scenarios

| Name | Onset | Duration | Purpose |
|---|---|---|---|
| `calibrate` | staircase | 21 min | finds `BREACH_USERS` |
| `steady` | none | 30 min | negative control — false-positive rate |
| `slow_ramp` | ~30 min | 40 min | long warning; proactive should win |
| `fast_ramp` | ~3 min | 20 min | short warning; the interesting middle |
| `burst` | instant ×3 | 30 min | expected failure mode — a finding, not a bug |
| `oscillate` | sawtooth | 32 min | thrashing / cooldown behaviour |
| `composite` | mixed | 42 min | headline figure candidate |

Onset steepness is the deliberate independent variable: achievable lead time
is a function of how fast load arrives, which is the mechanism behind the
headline finding.
