# Frame-skipping gateway (degrade action)

A small program placed in front of m1. Normally it passes every camera frame on.
When the controller turns on degrade, it passes only 1 of every k frames per
camera and answers the rest at once with `{"skipped": true}`. This cuts the work
of every stage (m1 to m4) straight away, with no new pods. It is meant to bridge
the 15 to 25 s while scale-out gets ready, then be switched off.

## Files

| File | What it is |
| --- | --- |
| `gateway.py` | The gateway (Python, aiohttp) |
| `test_gateway.py` | 17 checks against a fake m1, no cluster needed |
| `Dockerfile`, `requirements.txt` | Build the container image |
| `gateway.yaml` | Kubernetes Deployment + Service |

## Test it (laptop, WSL)

```bash
# laptop (WSL)
pip install aiohttp==3.14.5
python3 test_gateway.py        # should end with: ALL CHECKS PASSED
```

## Switch degrade on and off (from the master VM, or from the controller)

```bash
# master VM
curl -s -X POST http://gateway-svc:8080/gw/mode -H 'Content-Type: application/json' \
     -H 'X-Changed-By: manual' -d '{"keep_every": 2}'     # keep 1 of 2 frames
curl -s -X POST http://gateway-svc:8080/gw/mode -H 'Content-Type: application/json' \
     -d '{"keep_every": 1}'                               # back to normal
curl -s http://gateway-svc:8080/gw/metrics                # counters for Prometheus
```

Service names like `gateway-svc` work only from inside the cluster. From the
master VM use `kubectl port-forward svc/gateway-svc 8080:8080` and then
`http://127.0.0.1:8080`.

## Rules for fair experiments

- The gateway runs in **every** condition, baselines included, so its extra delay
  (a few ms) is the same for all controllers. Measure it once and report it.
- Results always report frames skipped next to the SLO numbers, and missed and
  late events from a test video where objects enter and leave.
- The load generator must send each camera's frames at a fixed rate (open loop).
  In the old closed-loop setup a skipped frame returns at once and the user just
  sends the next one, so skipping would not reduce the load.

## Not done yet

- Load generator changes: an `X-Camera-ID` header per camera, open-loop frame
  rate, and counting skipped replies separately from processed frames.
- Building and pushing the image (Docker Hub account or GCP Artifact Registry).
- Prometheus scrape job for `/gw/metrics`.
