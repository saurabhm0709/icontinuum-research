#!/usr/bin/env python3
"""Phase 2 extra metrics for the review response (Oct 13).

Per closed-loop run, using the same time origins as phase2_summary.py
(ema_series.csv: first completed request; joined.csv: first grid sample;
ramp starts at t = 240 s):
  * request level, over the event window [240, 240 + onset + 300] s:
    share of requests slower than 3 s, p95 and p99 of response time;
  * replica-seconds of m1-m3 inside the same window;
  * fire time and time all six replicas were ready (checks the model inputs).

Usage (laptop, repo root):  python exp/phase2_extra.py --out data/phase2_extra.csv
"""
import argparse, os
import numpy as np, pandas as pd

RAMP, HOLD, D = 240.0, 300.0, 3.0

ap = argparse.ArgumentParser()
ap.add_argument("--data", default="data")
ap.add_argument("--out", default="data/phase2_extra.csv")
a = ap.parse_args()
summ = pd.read_csv(os.path.join(a.data, "phase2_summary.csv"))
rows = []
for _, s in summ.iterrows():
    run = os.path.join(a.data, "runs", s["run"]); onset = int(s["onset_s"])
    lo, hi = RAMP, RAMP + onset + HOLD
    e = pd.read_csv(os.path.join(run, "ema_series.csv"))
    t = e["ts_end"] - e["ts_end"].iloc[0]
    w = e[(t >= lo) & (t <= hi) & (e["success"] == 1)]["rt_s"]
    allw = e[(t >= 120) & (e["success"] == 1)]["rt_s"]
    j = pd.read_csv(os.path.join(run, "joined.csv"))
    jt = j["ts"] - j["ts"].iloc[0]; step = float(jt.diff().median())
    rc = ["replicas_ready__m1", "replicas_ready__m2", "replicas_ready__m3"]
    jw = j[(jt >= lo) & (jt < hi)]
    rep_win = float(jw[rc].apply(pd.to_numeric, errors="coerce").fillna(0).sum().sum() * step)
    fire = jt[pd.to_numeric(j["replicas_desired__m1"], errors="coerce") > 1]
    ready = jt[j[rc].apply(pd.to_numeric, errors="coerce").ge(2).all(axis=1)]
    rows.append(dict(run=s["run"], controller=s["controller"], onset_s=onset,
                     n_req_window=len(w), pct_gt3_window=100 * float((w > D).mean()),
                     p95_window=float(np.percentile(w, 95)), p99_window=float(np.percentile(w, 99)),
                     pct_gt3_run=100 * float((allw > D).mean()),
                     replica_s_window=rep_win,
                     fire_after_ramp=float(fire.iloc[0]) - RAMP if len(fire) else None,
                     ready_after_fire=(float(ready.iloc[0]) - float(fire.iloc[0])) if len(ready) and len(fire) else None,
                     onset_violated_s=s["onset_violated_s"], violated_s=s["violated_s"]))
df = pd.DataFrame(rows)
df.to_csv(a.out, index=False)
pd.set_option("display.width", 200)
print(df.round(2).to_string(index=False))
g = df.groupby(["onset_s", "controller"]).agg(
    pct_gt3=("pct_gt3_window", "mean"), pct_min=("pct_gt3_window", "min"), pct_max=("pct_gt3_window", "max"),
    p95=("p95_window", "mean"), p99=("p99_window", "mean"), rep_win=("replica_s_window", "mean"))
print("\nmeans over three runs (event window):\n", g.round(2).to_string())
print(f"\nwrote {a.out}")
