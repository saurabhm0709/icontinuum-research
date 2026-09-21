#!/usr/bin/env python3
"""
scale_latency.py -- measure the action-latency floor.

This is the single most load-bearing number in the paper. The headline
finding is "proactive scheduling helps only when prediction lead time
exceeds the system's action-latency floor" -- so that floor has to be
MEASURED, not assumed. If it turns out to be 40s rather than the ~10s
you'd guess, the entire lead-time sweep range shifts and you need to
know that before collecting a single training trace.

Measures two things per trial:
  ready_s     -- API call -> deployment reports N ready replicas
  endpoints_s -- API call -> the Service has N endpoint addresses

endpoints_s is the honest number. Ready means the readiness probe passed;
endpoints means kube-proxy is actually routing traffic to the new pod.
Report endpoints_s as the floor, ready_s as supporting detail.

Stdlib only. Run on master.

Usage:
    python3 scale_latency.py --deployment p1 --service p1 --from 1 --to 3 --trials 10
"""

import argparse
import csv
import json
import statistics
import subprocess
import sys
import time


def kubectl(args, timeout=30):
    cmd = ["kubectl"] + args
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"kubectl timed out: {' '.join(cmd)}")
    if out.returncode != 0:
        raise RuntimeError(f"kubectl failed: {' '.join(cmd)}\n{out.stderr.strip()}")
    return out.stdout


def ready_replicas(deployment, ns):
    raw = kubectl(["get", "deploy", deployment, "-n", ns, "-o", "json"])
    status = json.loads(raw).get("status", {})
    return int(status.get("readyReplicas", 0) or 0)


def endpoint_count(service, ns):
    """Count ready endpoint addresses for a Service.

    Tries the modern EndpointSlice API first and falls back to the older
    Endpoints object, since which one is authoritative varies by version.
    """
    try:
        raw = kubectl(["get", "endpointslice", "-n", ns,
                       "-l", f"kubernetes.io/service-name={service}", "-o", "json"])
        items = json.loads(raw).get("items", [])
        if items:
            total = 0
            for slice_ in items:
                for ep in slice_.get("endpoints", []):
                    conditions = ep.get("conditions", {})
                    if conditions.get("ready", True):
                        total += len(ep.get("addresses", []))
            return total
    except RuntimeError:
        pass

    raw = kubectl(["get", "endpoints", service, "-n", ns, "-o", "json"])
    subsets = json.loads(raw).get("subsets", []) or []
    return sum(len(s.get("addresses", []) or []) for s in subsets)


def scale(deployment, ns, replicas):
    kubectl(["scale", "deploy", deployment, "-n", ns, f"--replicas={replicas}"])


def wait_for(fn, target, timeout, poll=0.25, start=None):
    """Poll fn() until it returns >= target.

    Returns seconds elapsed since `start` (defaults to now), or None on timeout.
    Passing the scale command's own start time matters: without it, a second
    wait measured after a first one would only report the EXTRA time beyond the
    first, not the time from the scale command -- which made endpoints look
    ready 25x sooner than they really were.
    """
    if start is None:
        start = time.monotonic()
    while time.monotonic() - start < timeout:
        try:
            if fn() >= target:
                return time.monotonic() - start
        except RuntimeError as e:
            print(f"    (poll error, retrying: {e})", file=sys.stderr)
        time.sleep(poll)
    return None


def settle(deployment, service, ns, replicas, timeout=120):
    scale(deployment, ns, replicas)
    ok_ready = wait_for(lambda: ready_replicas(deployment, ns), replicas, timeout)
    ok_ep = wait_for(lambda: endpoint_count(service, ns), replicas, timeout)
    return ok_ready is not None and ok_ep is not None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--deployment", required=True)
    ap.add_argument("--service", required=True,
                    help="Service name fronting the deployment")
    ap.add_argument("--namespace", "-n", default="default")
    ap.add_argument("--from", dest="base", type=int, default=1)
    ap.add_argument("--to", dest="target", type=int, default=3)
    ap.add_argument("--trials", type=int, default=10)
    ap.add_argument("--settle", type=float, default=45.0,
                    help="seconds to wait after scaling back down")
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--out", default="scale_latency.csv")
    args = ap.parse_args()

    print(f"Action-latency floor: {args.deployment} {args.base} -> {args.target} "
          f"replicas, {args.trials} trials (+1 warmup)")
    print("Make sure the container image is already pulled on every node, "
          "or trial 1 will measure image pull time.\n")

    rows = []
    # Trial 0 is a discarded warmup -- absorbs first-time image pull and any
    # cold scheduler caches.
    for trial in range(0, args.trials + 1):
        label = "warmup" if trial == 0 else f"trial {trial}"
        print(f"[{label}] settling to {args.base} replicas...")
        if not settle(args.deployment, args.service, args.namespace,
                      args.base, args.timeout):
            print("  FAILED to settle at base replica count. Aborting.", file=sys.stderr)
            sys.exit(1)
        time.sleep(args.settle)

        print(f"[{label}] scaling up to {args.target}...")
        t0 = time.monotonic()
        scale(args.deployment, args.namespace, args.target)
        # Both measured from t0, the moment the scale command was issued.
        ready_s = wait_for(lambda: ready_replicas(args.deployment, args.namespace),
                           args.target, args.timeout, start=t0)
        endpoints_s = wait_for(lambda: endpoint_count(args.service, args.namespace),
                               args.target, args.timeout, start=t0)
        wall = time.monotonic() - t0

        if ready_s is None or endpoints_s is None:
            print(f"  TIMEOUT after {wall:.1f}s (ready={ready_s}, ep={endpoints_s})")
        else:
            print(f"  ready={ready_s:.2f}s  endpoints={endpoints_s:.2f}s")

        if trial > 0:
            rows.append({
                "trial": trial,
                "from_replicas": args.base,
                "to_replicas": args.target,
                "ready_s": round(ready_s, 3) if ready_s is not None else "",
                "endpoints_s": round(endpoints_s, 3) if endpoints_s is not None else "",
                "timed_out": ready_s is None or endpoints_s is None,
            })

    print(f"\n[cleanup] scaling back to {args.base}...")
    settle(args.deployment, args.service, args.namespace, args.base, args.timeout)

    with open(args.out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    print("\n" + "=" * 60)
    print("ACTION-LATENCY FLOOR")
    print("=" * 60)
    for field in ("ready_s", "endpoints_s"):
        vals = [float(r[field]) for r in rows if r[field] != ""]
        if not vals:
            print(f"  {field}: no successful trials")
            continue
        vals_sorted = sorted(vals)
        p95 = vals_sorted[min(len(vals_sorted) - 1, int(0.95 * len(vals_sorted)))]
        print(f"  {field}:")
        print(f"    n      = {len(vals)}")
        print(f"    mean   = {statistics.mean(vals):.2f}s")
        print(f"    median = {statistics.median(vals):.2f}s")
        print(f"    stdev  = {statistics.stdev(vals):.2f}s" if len(vals) > 1 else "    stdev  = n/a")
        print(f"    min    = {min(vals):.2f}s")
        print(f"    p95    = {p95:.2f}s")
        print(f"    max    = {max(vals):.2f}s")
    print(f"\n  Saved to {args.out}")
    print("\n  Use the MEDIAN of endpoints_s as the action-latency floor F.")
    print("  Build the lead-time sweep around it: roughly 0.5F, F, 1.5F, 2F, 3F, 5F.")
    print("=" * 60)


if __name__ == "__main__":
    main()
