#!/usr/bin/env python3
"""
analyze.py -- validate a run and build the modelling-ready time series.

Run this immediately after every run, in the lab, before packing up. It is
the difference between discovering a broken run on Monday and discovering
it in week six when the data is unreproducible.

What it does:
  1. Computes EMA_RT exactly as iContinuum defines it:
         EMA_t = (1 - alpha) * EMA_{t-1} + alpha * RT_t
     over individual requests in completion order, alpha = 0.02.
  2. Detects breach events (EMA_RT above the upper threshold), merging
     events separated by less than MERGE_GAP seconds so one wobble around
     the threshold is not counted as five breaches.
  3. Reports intent satisfaction % and total violated time -- directly
     comparable to Table IV of the IntentContinuum paper.
  4. Resamples onto the 5s grid and joins with metrics.csv, producing
     joined.csv: one row per 5s bucket, the file the forecasting work uses.
  5. Runs health checks that catch contaminated runs.

Needs pandas (and numpy). matplotlib optional.
    pip3 install pandas matplotlib

Usage:
    python3 analyze.py --run ~/iContinuum-exp/runs/fast_ramp_20260921_101500
    python3 analyze.py --run <dir> --calibrate      # for the staircase run
"""

import argparse
import json
import os
import sys

try:
    import pandas as pd
except ImportError:
    sys.exit("ERROR: pandas required.  pip3 install pandas")

ALPHA = 0.02          # matches iContinuum
UPPER_S = 3.0         # SLA upper threshold
LOWER_S = 1.0         # SLA lower threshold (over-provisioning signal)
MERGE_GAP_S = 30.0    # breach events closer than this are one event
GRID_S = 5


def compute_ema(rt_seconds, alpha=ALPHA):
    """EMA over requests in completion order, seeded with the first sample."""
    ema = []
    current = None
    for rt in rt_seconds:
        current = rt if current is None else (1 - alpha) * current + alpha * rt
        ema.append(current)
    return ema


def find_events(times, values, threshold, above=True, merge_gap=MERGE_GAP_S):
    """Return [(start_ts, end_ts, peak), ...] for excursions past threshold."""
    flag = [(v > threshold) if above else (v < threshold) for v in values]
    raw = []
    start = None
    for i, f in enumerate(flag):
        if f and start is None:
            start = i
        elif not f and start is not None:
            raw.append((start, i - 1))
            start = None
    if start is not None:
        raw.append((start, len(flag) - 1))

    merged = []
    for s, e in raw:
        if merged and times[s] - merged[-1][1] < merge_gap:
            merged[-1] = (merged[-1][0], times[e])
        else:
            merged.append((times[s], times[e]))

    out = []
    for s_ts, e_ts in merged:
        window = [v for t, v in zip(times, values) if s_ts <= t <= e_ts]
        peak = (max(window) if above else min(window)) if window else float("nan")
        out.append((s_ts, e_ts, peak))
    return out


def health_checks(req, metrics, run_dir):
    print("\n--- HEALTH CHECKS ---")
    problems = []

    fail_rate = 1.0 - req["success"].mean()
    status = "ok" if fail_rate < 0.01 else ("WARN" if fail_rate < 0.05 else "FAIL")
    print(f"  [{status}] request failure rate: {fail_rate * 100:.2f}%")
    if fail_rate >= 0.05:
        problems.append(
            f"{fail_rate*100:.1f}% of requests failed -- you may be measuring "
            "error paths (fast 500s) rather than processing time, which makes "
            "RT look artificially good")

    gaps = req["ts_end"].diff().dropna()
    biggest = gaps.max() if len(gaps) else 0
    status = "ok" if biggest < 30 else "WARN"
    print(f"  [{status}] largest gap between requests: {biggest:.1f}s")
    if biggest >= 30:
        problems.append(f"{biggest:.0f}s with no completed requests -- "
                        "possible app stall or Locust hiccup")

    if metrics is not None and len(metrics):
        expected = (metrics["ts"].iloc[-1] - metrics["ts"].iloc[0]) / GRID_S + 1
        coverage = len(metrics) / expected if expected > 0 else 0
        status = "ok" if coverage > 0.95 else "WARN"
        print(f"  [{status}] metrics sample coverage: {coverage * 100:.1f}% "
              f"({len(metrics)} of ~{expected:.0f} expected)")
        if coverage <= 0.95:
            problems.append("missed metric samples -- collector was starved "
                            "or Prometheus queries timed out")

        blank = [c for c in metrics.columns
                 if c not in ("ts", "skew_s") and metrics[c].isna().all()]
        if blank:
            print(f"  [WARN] {len(blank)} all-blank metric columns: "
                  f"{', '.join(blank[:6])}{'...' if len(blank) > 6 else ''}")
            problems.append("some metric columns are entirely empty")
        else:
            print("  [ok] no all-blank metric columns")

        for col in metrics.columns:
            if "mem_pct" in col or "mem_util" in col:
                try:
                    peak = pd.to_numeric(metrics[col], errors="coerce").max()
                except Exception:
                    continue
                if pd.notna(peak) and peak > 90:
                    print(f"  [WARN] {col} peaked at {peak:.0f}% -- "
                          "memory pressure can confound RT")
                    problems.append(f"{col} peaked above 90%")

        if "skew_s" in metrics.columns:
            skew = pd.to_numeric(metrics["skew_s"], errors="coerce").dropna()
            if len(skew) and abs(skew.iloc[0]) > 2:
                print(f"  [FAIL] clock skew {skew.iloc[0]:+.2f}s -- "
                      "lead-time measurements will be wrong")
                problems.append("clock skew above 2s; fix NTP and re-run")
            elif len(skew):
                print(f"  [ok] clock skew {skew.iloc[0]:+.2f}s")

    print("\n  VERDICT: " + ("USABLE" if not problems else "REVIEW BEFORE USING"))
    for p in problems:
        print(f"    - {p}")
    return problems


def calibration_report(req):
    """For the staircase run: find where EMA_RT crosses the upper threshold."""
    print("\n--- CALIBRATION (staircase) ---")
    t0 = req["ts_end"].iloc[0]
    steps = [5, 10, 15, 20, 25, 30, 40]
    print(f"  {'users':>6} {'mean RT':>9} {'p95 RT':>9} {'EMA end':>9} "
          f"{'rps':>7} {'fail%':>6}  {'band':<8}")
    breach_at = None
    in_band = []
    for i, users in enumerate(steps):
        lo, hi = t0 + i * 180, t0 + (i + 1) * 180
        # Skip the first 45s of each step: that is spawn-up transient, not
        # steady-state behaviour at that concurrency level.
        window = req[(req["ts_end"] >= lo + 45) & (req["ts_end"] < hi)]
        if window.empty:
            print(f"  {users:>6} {'(no data)':>9}")
            continue
        mean_rt = window["rt_s"].mean()
        p95 = window["rt_s"].quantile(0.95)
        ema_end = window["ema_rt"].iloc[-1]
        rps = len(window) / max(1.0, (window["ts_end"].iloc[-1] - window["ts_end"].iloc[0]))
        failpct = (1 - window["success"].mean()) * 100
        if ema_end > UPPER_S:
            band = "OVER"
        elif ema_end < LOWER_S:
            band = "under"
        else:
            band = "IN BAND"
        marker = ""
        if ema_end > UPPER_S and breach_at is None:
            breach_at = users
            marker = "  <-- first breach"
        if band == "IN BAND":
            in_band.append(users)
        print(f"  {users:>6} {mean_rt:>9.3f} {p95:>9.3f} {ema_end:>9.3f} "
              f"{rps:>7.2f} {failpct:>6.1f}  {band:<8}{marker}")

    print()
    if breach_at:
        print(f"  BREACH_USERS = {breach_at}")
        if in_band:
            quiet = max(in_band)
            frac = quiet / breach_at
            print(f"  Highest in-band (1s < EMA < 3s) level: {quiet} users")
            print(f"  -> use LOW_FRAC={frac:.2f} so the quiet periods sit inside")
            print(f"     the SLA band instead of tripping the lower threshold.")
        else:
            print("  WARNING: no step landed inside the 1s-3s band. Either the")
            print("  app is far too fast at every level (lower the pod CPU")
            print("  limits) or it breaches immediately (raise them). Without")
            print("  an in-band quiet level, every run will show a permanent")
            print("  lower-threshold violation.")
    else:
        print("  EMA_RT never crossed 3s, even at 40 users.")
        print("  Either extend the staircase (50, 60, 80) or reduce pod CPU")
        print("  limits. Do NOT proceed until you have a breach point --")
        print("  every scenario is defined relative to it.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True, help="run directory")
    ap.add_argument("--calibrate", action="store_true",
                    help="treat as the calibration staircase run")
    ap.add_argument("--include-failed", action="store_true",
                    help="include failed requests in EMA (default: exclude)")
    ap.add_argument("--plot", action="store_true")
    args = ap.parse_args()

    run_dir = os.path.abspath(args.run)
    req_path = os.path.join(run_dir, "requests.csv")
    met_path = os.path.join(run_dir, "metrics.csv")
    if not os.path.isfile(req_path):
        sys.exit(f"ERROR: no requests.csv in {run_dir}")

    req = pd.read_csv(req_path)
    req = req.sort_values("ts_end").reset_index(drop=True)
    req["rt_s"] = req["response_time_ms"] / 1000.0
    total_requests = len(req)
    # Keep the unfiltered frame for health checks. The failure-rate check
    # exists precisely to catch the app's fake-200 error responses, so it
    # must run BEFORE failures are dropped -- otherwise it always reads 0%.
    req_all = req.copy()

    if not args.include_failed:
        req = req[req["success"] == 1].reset_index(drop=True)
    # Excluding failures is the defensible default: a timed-out request has a
    # response time of exactly the timeout, which is an artefact of the client
    # rather than a measurement of the service. Say so explicitly in the paper.

    if req.empty:
        sys.exit("ERROR: no successful requests in this run.")

    req["ema_rt"] = compute_ema(req["rt_s"].tolist())

    meta = {}
    if os.path.isfile(os.path.join(run_dir, "meta.json")):
        with open(os.path.join(run_dir, "meta.json")) as f:
            meta = json.load(f)

    duration = req["ts_end"].iloc[-1] - req["ts_end"].iloc[0]
    print("=" * 62)
    print(f" RUN: {os.path.basename(run_dir)}")
    print(f" scenario={meta.get('scenario', '?')}  "
          f"breach_users={meta.get('breach_users', '?')}")
    print("=" * 62)
    print(f"  duration          : {duration:.0f}s ({duration/60:.1f} min)")
    print(f"  requests total    : {total_requests}")
    print(f"  requests analysed : {len(req)}  "
          f"({'incl' if args.include_failed else 'excl'} failures)")
    failed_n = total_requests - int(req_all["success"].sum())
    print(f"  requests failed   : {failed_n} ({failed_n/max(total_requests,1)*100:.1f}%)")
    if failed_n and "exception" in req_all.columns:
        top = req_all.loc[req_all["success"] == 0, "exception"].fillna("").str[:60].value_counts().head(3)
        for reason, count in top.items():
            print(f"      {count:>6} x {reason}")
    print(f"  throughput        : {len(req)/max(duration,1):.2f} req/s")
    print(f"  RT mean / p50 / p95 / max : "
          f"{req['rt_s'].mean():.3f} / {req['rt_s'].median():.3f} / "
          f"{req['rt_s'].quantile(0.95):.3f} / {req['rt_s'].max():.3f} s")
    print(f"  EMA_RT min / max  : {req['ema_rt'].min():.3f} / "
          f"{req['ema_rt'].max():.3f} s")
    print(f"  EMA alpha={ALPHA} -> effective memory ~{int(1/ALPHA)} requests "
          f"(~{int(1/ALPHA)/max(len(req)/max(duration,1),0.01):.0f}s at this rate)")

    times = req["ts_end"].tolist()
    ema = req["ema_rt"].tolist()

    upper = find_events(times, ema, UPPER_S, above=True)
    lower = find_events(times, ema, LOWER_S, above=False)

    upper_time = sum(e - s for s, e, _ in upper)
    lower_time = sum(e - s for s, e, _ in lower)
    violated = upper_time + lower_time
    satisfaction = 100.0 * (1 - violated / duration) if duration > 0 else 0
    sat_upper = 100.0 * (1 - upper_time / duration) if duration > 0 else 0
    sat_lower = 100.0 * (1 - lower_time / duration) if duration > 0 else 0

    print(f"\n--- INTENT (upper {UPPER_S}s / lower {LOWER_S}s) ---")
    print(f"  upper breaches    : {len(upper)}")
    for i, (s, e, peak) in enumerate(upper, 1):
        print(f"    U{i}: t+{s - times[0]:7.1f}s -> t+{e - times[0]:7.1f}s "
              f"({e - s:6.1f}s, peak {peak:.2f}s)")
    print(f"  lower excursions  : {len(lower)}")
    for i, (s, e, trough) in enumerate(lower, 1):
        print(f"    L{i}: t+{s - times[0]:7.1f}s -> t+{e - times[0]:7.1f}s "
              f"({e - s:6.1f}s, trough {trough:.2f}s)")
    print(f"\n  violated: upper {upper_time:.0f}s | lower {lower_time:.0f}s "
          f"| total {violated:.0f}s of {duration:.0f}s")
    print(f"  satisfaction (upper only) : {sat_upper:.1f}%   <-- the SLA-breach number")
    print(f"  satisfaction (lower only) : {sat_lower:.1f}%")
    print(f"  satisfaction (both bounds): {satisfaction:.1f}%   "
          f"(IntentContinuum: 85%; HPA: 43/79.5/82.5%)")
    if lower_time > 0.5 * duration:
        print("\n  *** WARNING: over half the run sits BELOW the 1s lower bound. ***")
        print("  *** The quiet load level is too low, so the both-bounds number")
        print("  *** is dominated by over-provisioning rather than SLA breaches.")
        print("  *** Raise LOW_FRAC so baseline EMA_RT lands between 1s and 3s,")
        print("  *** or report the upper-only figure and say so explicitly. ***")

    metrics = None
    if os.path.isfile(met_path):
        metrics = pd.read_csv(met_path)
        metrics["ts"] = pd.to_numeric(metrics["ts"], errors="coerce")
        metrics = metrics.dropna(subset=["ts"])

    health_checks(req_all, metrics, run_dir)

    if args.calibrate:
        calibration_report(req)

    # ---- joined 5s grid ----
    grid_start = (int(times[0]) // GRID_S) * GRID_S
    grid_end = int(times[-1]) + GRID_S
    grid = pd.DataFrame({"ts": range(grid_start, grid_end, GRID_S)})

    req["bucket"] = (req["ts_end"] // GRID_S * GRID_S).astype(int)
    agg = req.groupby("bucket").agg(
        rt_mean=("rt_s", "mean"),
        rt_p95=("rt_s", lambda s: s.quantile(0.95)),
        rt_max=("rt_s", "max"),
        rt_count=("rt_s", "size"),
        ema_rt=("ema_rt", "last"),
    ).reset_index().rename(columns={"bucket": "ts"})

    joined = grid.merge(agg, on="ts", how="left")
    # EMA is a running state: if a bucket has no completed requests, the EMA
    # has not changed, so carry it forward rather than interpolating.
    joined["ema_rt"] = joined["ema_rt"].ffill()
    joined["rt_count"] = joined["rt_count"].fillna(0)

    if metrics is not None and len(metrics):
        metrics["ts_bucket"] = (metrics["ts"] // GRID_S * GRID_S).astype(int)
        met_agg = metrics.drop(columns=["ts"]).groupby("ts_bucket").last().reset_index()
        met_agg = met_agg.rename(columns={"ts_bucket": "ts"})
        joined = joined.merge(met_agg, on="ts", how="left")

    joined["breach"] = (joined["ema_rt"] > UPPER_S).astype(int)
    # Forecasting labels: does a breach begin within the next H seconds?
    # Pre-computing these means the replay harness does not have to re-derive
    # labels for every candidate lead time.
    for horizon in (10, 15, 20, 30, 45, 60, 90, 120):
        steps = max(1, horizon // GRID_S)
        # Reverse -> backward rolling max -> reverse gives a FORWARD window:
        # fwd[i] = max(breach[i .. i+steps-1]). Shifting by -1 moves it to
        # rows i+1 .. i+steps, i.e. strictly the future.
        fwd = (joined["breach"].iloc[::-1]
               .rolling(window=steps, min_periods=1).max().iloc[::-1])
        joined[f"breach_within_{horizon}s"] = (
            fwd.shift(-1).fillna(0).astype(int))

    out = os.path.join(run_dir, "joined.csv")
    joined.to_csv(out, index=False)
    print(f"\n  wrote {out}  ({len(joined)} rows x {len(joined.columns)} cols)")

    ema_out = os.path.join(run_dir, "ema_series.csv")
    req[["ts_end", "rt_s", "ema_rt", "success"]].to_csv(ema_out, index=False)
    print(f"  wrote {ema_out}")

    if args.plot:
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            t0 = times[0]
            fig, ax = plt.subplots(figsize=(11, 4.5))
            ax.plot([t - t0 for t in times], req["rt_s"], ".",
                    ms=1.2, alpha=0.25, label="RT")
            ax.plot([t - t0 for t in times], ema, "-", lw=1.6,
                    color="crimson", label="EMA_RT")
            ax.axhline(UPPER_S, color="navy", lw=1)
            ax.axhline(LOWER_S, color="navy", lw=1)
            for s, e, _ in upper:
                ax.axvspan(s - t0, e - t0, color="red", alpha=0.12)
            ax.set_xlabel("Time (s)")
            ax.set_ylabel("Response Time (s)")
            ax.set_title(f"{meta.get('scenario', os.path.basename(run_dir))}")
            ax.legend()
            fig.tight_layout()
            png = os.path.join(run_dir, "response_time.png")
            fig.savefig(png, dpi=130)
            print(f"  wrote {png}")
        except ImportError:
            print("  (matplotlib not installed, skipping plot)")

    print("=" * 62)


if __name__ == "__main__":
    main()
