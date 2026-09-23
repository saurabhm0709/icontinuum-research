#!/usr/bin/env python3
"""
replay.py -- offline lead-time evaluation of breach forecasters on a recorded trace.

Question it answers, for every recorded breach: at each 5-second step before
the breach, would a forecaster watching EMA_RT have raised an alarm, and how
early? Because the trace was recorded with NO controller acting (Phase 1,
shadow mode), the breaches really happened, so detection and lead time can be
scored honestly -- which is impossible once a controller starts preventing
them.

Forecasters compared (all see only the past EMA_RT series, 5 s grid):
  reactive  -- persistence: alarm when EMA_RT itself exceeds the deadline.
               This IS the IntentContinuum-style trigger; lead time 0 by
               construction. The baseline.
  linear    -- least-squares trend over the last LIN_WIN samples, extrapolated.
               The simple alternative a reviewer will ask about.
  arima<W>[d] -- ARIMA(1,1,1) refitted at every step on the last W samples,
               with ('d') or without a drift term. Pre-declared variants:
               W in {12 (60 s), 36 (3 min)} x drift in {no, yes}.

Model selection (declared Sept 23, before any selection data existed):
Phase 1 traces are the SELECTION set; Phase 2 closed-loop runs are the
held-out TEST set. The (model, horizon) carried into Phase 2 is the one that
prevents the most breaches on Phase 1 with false alarms <= 2 per hour in-SLA
(ties -> lower MAE@H). Headline results must come from Phase 2, never from
this replay. Whole-trace forecast error alone is NOT the criterion: most of a
trace is flat, where persistence trivially wins, so it would select against
trend-following, i.e. against early warning.

For each horizon H, a forecaster alarms at step t if the current EMA_RT or any
forecast point within the next H seconds exceeds the deadline.

Scoring matches controller.py's policy (one-shot, fires on the FIRST alarm).
Per breach event (onset o = first grid step with EMA_RT > deadline):
  lead      -- time from the first alarm in the look-back window to o; the
               window is at most --lmax long and never reaches back past the
               end of the previous breach.
  early     -- lead > 0.
  prevented -- lead >= --relief (default 40 s, the measured time-to-relief:
               an alarm that early gives scaling time to take effect).
False alarms: alarm runs that START in-SLA with no onset within the next
--lmax (where a one-shot controller would scale for nothing). Alarm gaps of
<= --debounce steps are bridged first. Reported per hour of in-SLA time.

Usage (anywhere with pandas + statsmodels; do NOT run on master during a live
trace -- it would compete for CPU with the experiment):
    python3 replay.py --run path/to/run_dir [--run another_dir ...]
    python3 replay.py --run d1 --run d2 --horizons 15,30,45,60,90 --plot
"""

import argparse
import json
import os
import sys
import warnings

import numpy as np
import pandas as pd

GRID = 5.0          # seconds per step (collector / joined.csv grid)
MERGE_STEPS = 6     # 30 s: breach gaps shorter than this merge (matches analyze.py)


def load_series(run_dir):
    j = pd.read_csv(os.path.join(run_dir, "joined.csv"))
    j = j[["ts", "ema_rt"]].copy()
    j["ema_rt"] = pd.to_numeric(j["ema_rt"], errors="coerce").ffill()
    j = j.dropna().reset_index(drop=True)
    return j["ts"].to_numpy(float), j["ema_rt"].to_numpy(float)


def breach_onsets(ema, thr):
    """Indices where a (merged) breach event begins."""
    above = ema > thr
    onsets, last_end = [], -10**9
    i, n = 0, len(ema)
    while i < n:
        if above[i]:
            j = i
            while j + 1 < n and above[j + 1]:
                j += 1
            if i - last_end > MERGE_STEPS:
                onsets.append(i)
            last_end = j
            i = j + 1
        else:
            i += 1
    return onsets


# --------------------------------------------------------------- forecasters

def fc_reactive(hist, steps):
    return np.full(steps, hist[-1])


def fc_linear(hist, steps, win):
    y = hist[-win:]
    x = np.arange(len(y))
    if len(y) < 3:
        return np.full(steps, y[-1])
    slope, intercept = np.polyfit(x, y, 1)
    fut = np.arange(len(y), len(y) + steps)
    return intercept + slope * fut


def fc_arima(hist, steps, drift=False):
    from statsmodels.tsa.arima.model import ARIMA
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            res = ARIMA(hist, order=(1, 1, 1), trend=("t" if drift else "n")).fit()
            return np.asarray(res.forecast(steps=steps), dtype=float)
        except Exception:
            return np.full(steps, hist[-1])   # fallback: persistence


def parse_model(name, default_window):
    """'reactive' | 'linear' | 'arima' | 'arima<W>' | 'arima<W>d'  ->  (kind, window, drift)."""
    if name.startswith("arima"):
        rest = name[5:]
        drift = rest.endswith("d")
        if drift:
            rest = rest[:-1]
        window = int(rest) if rest else default_window
        return "arima", window, drift
    return name, default_window, False


def forecast_paths(ema, model, max_steps, window, warmup, lin_win):
    """paths[t] = forecast of the next max_steps values, using ema[:t+1]."""
    kind, window, drift = parse_model(model, window)
    n = len(ema)
    paths = np.full((n, max_steps), np.nan)
    for t in range(warmup, n):
        hist = ema[max(0, t - window + 1): t + 1]
        if kind == "reactive":
            p = fc_reactive(hist, max_steps)
        elif kind == "linear":
            p = fc_linear(hist, max_steps, lin_win)
        elif kind == "arima":
            p = fc_arima(hist, max_steps, drift)
        else:
            raise ValueError(model)
        paths[t] = p
    return paths


def forecast_mae(ema, paths, h_steps, warmup):
    """Mean |forecast h steps ahead - what actually happened|. Model-selection
    criterion that is independent of the detection scoring."""
    n = len(ema)
    errs = [abs(paths[t, h_steps - 1] - ema[t + h_steps])
            for t in range(warmup, n - h_steps) if not np.isnan(paths[t, h_steps - 1])]
    return errs


# --------------------------------------------------------------- scoring

def alarms_for(ema, paths, h_steps, thr, warmup, debounce):
    n = len(ema)
    a = np.zeros(n, dtype=bool)
    for t in range(warmup, n):
        a[t] = ema[t] > thr or np.nanmax(paths[t, :h_steps]) > thr
    # Debounce: bridge gaps of <= `debounce` steps between alarm runs. A real
    # controller holds its decision briefly (cooldown); without this, a
    # one-step flicker splits a single warning into two runs, which both
    # counts as a false alarm and restarts the lead-time clock.
    if debounce > 0:
        i = 0
        while i < n:
            if not a[i]:
                j = i
                while j + 1 < n and not a[j + 1]:
                    j += 1
                gap = j - i + 1
                if 0 < i and j + 1 < n and a[i - 1] and a[j + 1] and gap <= debounce:
                    a[i:j + 1] = True
                i = j + 1
            else:
                i += 1
    return a


def score(ema, alarms, onsets, thr, lmax_steps, relief_steps, warmup):
    """Score the policy controller.py actually executes: ONE-SHOT, FIRST ALARM.

    lead  -- for each onset o: time from the FIRST alarm in the look-back
             window to o. The window starts at the latest of (o - lmax), the
             end of the previous breach, and warmup -- so an alarm belonging
             to an earlier breach, or a stale one from long before, is never
             credited. 0 if no alarm in the window.
    false -- an alarm run that STARTS in-SLA with no onset within the next
             lmax: exactly the case where a one-shot controller scales for
             nothing.
    Earlier versions credited only the unbroken alarm run just before the
    onset; that under-scored early warnings that briefly dropped out and
    counted the early part as a false alarm, i.e. it scored a different policy
    from the one Phase 2 runs.
    """
    n = len(ema)
    above = ema > thr
    leads = []
    for o in onsets:
        if o <= warmup:
            continue          # breach began before the forecaster had history
        prev = o - 1
        while prev >= warmup and not above[prev]:
            prev -= 1
        lo = max(prev + 1, o - lmax_steps, warmup)
        hits = np.flatnonzero(alarms[lo:o])
        leads.append(int(o - (lo + hits[0])) if len(hits) else 0)

    onset_arr = np.asarray(onsets)
    false_runs = 0
    for i in range(warmup, n):
        run_start = alarms[i] and (i == warmup or not alarms[i - 1])
        if run_start and not above[i]:
            upcoming = onset_arr[(onset_arr > i) & (onset_arr <= i + lmax_steps)]
            if len(upcoming) == 0:
                false_runs += 1

    ok_steps = int(np.sum(~above[warmup:]))
    hours = ok_steps * GRID / 3600.0
    leads_s = [k * GRID for k in leads]
    return {
        "events": len(leads),
        "early": sum(1 for k in leads if k > 0),
        "prevented": sum(1 for k in leads if k >= relief_steps),
        "lead_mean_s": float(np.mean(leads_s)) if leads_s else float("nan"),
        "lead_median_s": float(np.median(leads_s)) if leads_s else float("nan"),
        "leads_s": leads_s,
        "false_alarms": false_runs,
        "false_per_hour": false_runs / hours if hours > 0 else float("nan"),
        "ok_hours": hours,
    }


# --------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", action="append", required=True, help="run dir (repeatable)")
    ap.add_argument("--models", default="reactive,linear,arima12,arima12d,arima36,arima36d",
                    help="arima<W>[d]: W = history samples (12 = 60s, 36 = 3min), d = with drift")
    ap.add_argument("--horizons", default="15,30,45,60,90", help="seconds")
    ap.add_argument("--threshold", type=float, default=3.0)
    ap.add_argument("--window", type=int, default=36, help="history samples for fitting (36 = 3 min)")
    ap.add_argument("--lin-win", type=int, default=12, help="samples for linear trend (12 = 60 s)")
    ap.add_argument("--warmup", type=int, default=24, help="samples before forecasting starts (24 = 2 min)")
    ap.add_argument("--lmax", type=float, default=180, help="cap on credited lead time, s")
    ap.add_argument("--relief", type=float, default=40, help="lead needed to count as prevented, s")
    ap.add_argument("--debounce", type=int, default=2, help="bridge alarm gaps of <= N steps (2 = 10 s)")
    ap.add_argument("--out", default=None, help="write results JSON here")
    ap.add_argument("--plot", action="store_true")
    args = ap.parse_args()

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    horizons = [int(h) for h in args.horizons.split(",")]
    max_steps = max(1, int(round(max(horizons) / GRID)))
    lmax_steps = int(round(args.lmax / GRID))
    relief_steps = int(round(args.relief / GRID))

    results = {m: {h: [] for h in horizons} for m in models}
    per_run = []
    for run in args.run:
        ts, ema = load_series(run)
        onsets = breach_onsets(ema, args.threshold)
        name = os.path.basename(os.path.normpath(run))
        print(f"\n=== {name}: {len(ema)} steps ({len(ema)*GRID/60:.1f} min), "
              f"{len(onsets)} breach onset(s) at t+" +
              ", ".join(f"{(o*GRID):.0f}s" for o in onsets))
        run_rec = {"run": name, "onsets_s": [o * GRID for o in onsets], "alarms": {}}
        for m in models:
            print(f"  forecasting with {m} ...", end="", flush=True)
            paths = forecast_paths(ema, m, max_steps, args.window, args.warmup, args.lin_win)
            print(" done")
            for h in horizons:
                hs = max(1, int(round(h / GRID)))
                al = alarms_for(ema, paths, hs, args.threshold, args.warmup, args.debounce)
                sc = score(ema, al, onsets, args.threshold, lmax_steps, relief_steps, args.warmup)
                sc["abs_errs"] = forecast_mae(ema, paths, hs, args.warmup)
                results[m][h].append(sc)
                run_rec["alarms"][f"{m}@{h}"] = al.astype(int).tolist()
        run_rec["ema"] = ema.tolist()
        per_run.append(run_rec)

    # ---- pooled summary across all runs
    print("\n" + "=" * 86)
    print(f" POOLED over {len(args.run)} run(s) -- deadline {args.threshold}s, "
          f"'prevented' = lead >= {args.relief:.0f}s")
    print("=" * 86)
    print(f"  {'model':9s} {'H(s)':>5s} {'events':>6s} {'early':>6s} {'prevent':>8s} "
          f"{'lead mean':>10s} {'lead med':>9s} {'false':>6s} {'false/h':>8s} {'MAE@H':>7s}")
    summary = []
    for m in models:
        for h in horizons:
            rs = results[m][h]
            ev = sum(r["events"] for r in rs)
            ea = sum(r["early"] for r in rs)
            pv = sum(r["prevented"] for r in rs)
            leads = [x for r in rs for x in r["leads_s"]]
            fa = sum(r["false_alarms"] for r in rs)
            hrs = sum(r["ok_hours"] for r in rs)
            lm = float(np.mean(leads)) if leads else float("nan")
            lmed = float(np.median(leads)) if leads else float("nan")
            fph = fa / hrs if hrs > 0 else float("nan")
            errs = [x for r in rs for x in r["abs_errs"]]
            mae = float(np.mean(errs)) if errs else float("nan")
            print(f"  {m:9s} {h:5d} {ev:6d} {ea:6d} {pv:8d} {lm:9.1f}s {lmed:8.1f}s {fa:6d} {fph:8.2f} {mae:6.3f}s")
            summary.append({"model": m, "horizon_s": h, "events": ev, "early": ea,
                            "prevented": pv, "lead_mean_s": lm, "lead_median_s": lmed,
                            "false_alarms": fa, "false_per_hour": fph, "mae_s": mae})
            if m == "reactive":
                break   # reactive ignores the horizon; one row is enough
    print("  lead = first alarm -> onset (one-shot policy, <= lmax); false/h = alarm runs with no breach within lmax, per hour in-SLA")
    print("  MAE@H = mean |forecast H s ahead - actual| over the whole trace (supporting")
    print("          information; dominated by flat periods, so it favours cautious models)")

    if args.out:
        with open(args.out, "w") as f:
            json.dump({"args": vars(args), "summary": summary}, f, indent=1)
        print(f"\n  wrote {args.out}")

    if args.plot:
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
        except ImportError:
            print("  (matplotlib not installed, skipping plot)")
            return
        pick_h = 45 if 45 in horizons else horizons[len(horizons) // 2]
        for rec in per_run:
            ema = np.array(rec["ema"]); t = np.arange(len(ema)) * GRID
            show = [m for m in models if m != "reactive"]
            fig, axes = plt.subplots(1 + len(show), 1, figsize=(11, 2.2 + 1.2 * len(show)),
                                     sharex=True, gridspec_kw={"height_ratios": [3] + [1] * len(show)})
            axes = np.atleast_1d(axes)
            axes[0].plot(t, ema, color="crimson", lw=1.5, label="EMA_RT")
            axes[0].axhline(args.threshold, color="navy", lw=1)
            for o in rec["onsets_s"]:
                axes[0].axvline(o, color="k", ls="--", lw=0.8)
            axes[0].set_ylabel("EMA_RT (s)")
            axes[0].set_title(f"{rec['run']} -- alarms at H={pick_h}s (dashed = breach onset)")
            for ax, m in zip(axes[1:], show):
                al = np.array(rec["alarms"][f"{m}@{pick_h}"])
                ax.fill_between(t, 0, al, step="post", alpha=0.6)
                ax.set_yticks([]); ax.set_ylabel(m, rotation=0, ha="right", va="center")
                for o in rec["onsets_s"]:
                    ax.axvline(o, color="k", ls="--", lw=0.8)
            axes[-1].set_xlabel("time (s)")
            fig.tight_layout()
            png = f"replay_{rec['run']}.png"
            fig.savefig(png, dpi=120)
            print(f"  wrote {png}")


if __name__ == "__main__":
    main()
