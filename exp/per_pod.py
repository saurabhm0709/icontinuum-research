#!/usr/bin/env python3
"""
per_pod.py -- which replica served each request, and how fast was it?

Joins Locust's per-request log (client-side response time) with the db
service's per-stage records (which pod handled each stage of each request,
keyed by X-Request-ID). Answers: after a scale-out, is traffic split evenly
across replicas, and are the slow requests the ones going through one pod?

Run on MASTER:
    python3 per_pod.py --run ~/iContinuum-exp/runs/hold_20260922_103614 \
                       --after 1790053895 --skip 120
"""
import argparse
import json
import subprocess
import sys

import pandas as pd


def kubectl(args):
    return subprocess.run(["kubectl"] + args, capture_output=True, text=True, check=True).stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--after", type=float, default=None,
                    help="epoch seconds; only requests completing after this (e.g. scale time)")
    ap.add_argument("--skip", type=float, default=0,
                    help="extra seconds to skip after --after, so new replicas are warm")
    args = ap.parse_args()

    # 1. db per-stage records, fetched from inside the db pod
    raw = kubectl(["exec", "deploy/db", "--", "python", "-c",
                   "import urllib.request;print(urllib.request.urlopen("
                   "'http://localhost:5005/get_time').read().decode())"])
    db = json.loads(raw)

    # 2. pod UID -> "name@node" for pods that still exist
    names = {}
    for line in kubectl(["get", "pods", "-o",
                         "custom-columns=N:.metadata.name,U:.metadata.uid,H:.spec.nodeName",
                         "--no-headers"]).splitlines():
        parts = line.split()
        if len(parts) == 3:
            names[parts[1]] = f"{parts[0]}@{parts[2]}"

    def label(uid):
        if not uid:
            return "(none)"
        return names.get(uid, f"gone:{uid[:8]} (scaled-down replica)")

    # 3. client-side log
    r = pd.read_csv(f"{args.run}/requests.csv")
    r = r[r["success"] == 1].copy()
    if args.after:
        r = r[r["ts_end"] > args.after + args.skip]
    r["rt_s"] = r["response_time_ms"] / 1000.0

    rows = []
    for rid, rt in zip(r["request_id"], r["rt_s"]):
        rec = db.get(str(rid))
        if not isinstance(rec, dict):
            continue
        row = {"rt_s": rt}
        for i in (1, 2, 3):
            st = rec.get(f"microservice{i}", {}) or {}
            row[f"m{i}"] = label(st.get("pod_uid"))
        rows.append(row)

    if not rows:
        sys.exit("No requests matched between requests.csv and the db. "
                 "Check --run and --after.")
    d = pd.DataFrame(rows)
    print(f"matched {len(d)} of {len(r)} requests in the window\n")

    for stage in ("m1", "m2", "m3"):
        g = d.groupby(stage)["rt_s"].agg(["count", "mean", "median"])
        g["share"] = g["count"] / g["count"].sum() * 100
        print(f"--- by {stage} replica (client response time) ---")
        for pod, s in g.sort_values("count", ascending=False).iterrows():
            print(f"  {pod:55s} {int(s['count']):5d} req ({s['share']:4.1f}%)  "
                  f"mean {s['mean']:5.2f}s  median {s['median']:5.2f}s")
        print()

    fast = (d["rt_s"] < 3).mean() * 100
    print(f"requests under 3s: {fast:.1f}%   over 3s: {100 - fast:.1f}%")


if __name__ == "__main__":
    main()
