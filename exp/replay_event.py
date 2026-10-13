#!/usr/bin/env python3
"""Event-scoped re-scoring of the Phase 1 offline replay (Oct 13 check).

Why: replay.py credits the FIRST alarm within lmax (180 s) before a breach
onset, looking back as far as the end of the previous breach. In the six-cycle
traces the quiet gap before each 90 s ramp is ~180 s, so an alarm raised while
the EMA is still settling after the previous (step) event -- before the next
load increase has begun -- was credited as warning for the next event.

Event-scoped scoring: an alarm counts as warning for an event only if its
alarm run STARTS at or after that event's load increase began (scenario design
times, checked against Locust's user counts). Alarm runs that start in-deadline
outside every [load start, onset) window are false alarms. Forecasting, alarm
debounce, warm-up and MAE are replay.py's own code, unchanged.

Also scores a persistence trigger with a lowered threshold (alarm iff EMA > theta).

Usage (laptop, repo root, venv active):
    python exp/replay_event.py --out data/selection_event.json
"""
import argparse, json, os, sys
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import replay as R  # noqa: E402

LOAD_START = {  # s from trace start: when each event's load increase begins
    "fast_ramp_20260923_125808": [300],
    "cycles_20260923_140607": [180, 480, 870, 1470, 1770, 2160],
    "cycles_20260923_150226": [180, 480, 870, 1470, 1770, 2160],
}
KIND = {300: "fast", 180: "step", 1470: "step", 480: "90s", 1770: "90s", 870: "300s", 2160: "300s"}
MODELS = ["reactive", "linear", "arima12", "arima12d", "arima36", "arima36d"]
HORIZONS = [15, 30, 45, 60, 90, 120, 150]
THETAS = [2.5, 2.6, 2.7, 2.8]
RELIEFS = [15, 20, 25, 30, 40]
THR, WINDOW, LIN_WIN, WARMUP, DEBOUNCE, BUDGET = 3.0, 36, 12, 24, 2, 2.0


def score_events(ema, alarms, events):
    above = ema > THR
    starts = [i for i in range(WARMUP, len(alarms)) if alarms[i] and (i == WARMUP or not alarms[i - 1])]
    leads = []
    for s, o in events:
        st = [i for i in starts if s <= i < o]
        leads.append((o - st[0]) * R.GRID if st else 0.0)
    fa = sum(1 for i in starts if not above[i] and not any(s <= i < o for s, o in events))
    hours = float((~above[WARMUP:]).sum()) * R.GRID / 3600.0
    return leads, fa, hours


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data")
    ap.add_argument("--out", default="data/selection_event.json")
    a = ap.parse_args()
    acc, kinds = {}, []
    for run, loads in LOAD_START.items():
        ts, ema = R.load_series(os.path.join(a.data, run))
        onsets = [o for o in R.breach_onsets(ema, THR) if o > WARMUP]
        events = []
        for o in onsets:
            s = max(x for x in loads if x / R.GRID < o)
            events.append((int(round(s / R.GRID)), o)); kinds.append(KIND[s])
        print(f"{run}: events (load start -> onset, s): "
              + ", ".join(f"{s*R.GRID:.0f}->{o*R.GRID:.0f}" for s, o in events), flush=True)
        for m in MODELS:
            paths = R.forecast_paths(ema, m, int(max(HORIZONS) / R.GRID), WINDOW, WARMUP, LIN_WIN)
            for h in HORIZONS:
                hs = int(round(h / R.GRID))
                al = R.alarms_for(ema, paths, hs, THR, WARMUP, DEBOUNCE)
                leads, fa, hrs = score_events(ema, al, events)
                c = acc.setdefault((m, h), {"leads": [], "fa": 0, "hours": 0.0, "errs": []})
                c["leads"] += leads; c["fa"] += fa; c["hours"] += hrs
                c["errs"] += R.forecast_mae(ema, paths, hs, WARMUP)
                if m == "reactive":
                    break
        for th in THETAS:
            p = (ema * THR / th)[:, None]
            al = R.alarms_for(ema, p, 1, THR, WARMUP, DEBOUNCE)
            leads, fa, hrs = score_events(ema, al, events)
            c = acc.setdefault((f"thr{th}", 0), {"leads": [], "fa": 0, "hours": 0.0, "errs": []})
            c["leads"] += leads; c["fa"] += fa; c["hours"] += hrs

    rows = []
    for (m, h), c in acc.items():
        L = np.array(c["leads"])
        rows.append({"model": m, "horizon_s": h, "events": len(L), "early": int((L > 0).sum()),
                     "prevented": {str(r): int((L >= r).sum()) for r in RELIEFS},
                     "lead_median_s": float(np.median(L)), "lead_mean_s": float(np.mean(L)),
                     "leads_s": L.tolist(), "false_alarms": c["fa"],
                     "false_per_hour": c["fa"] / c["hours"],
                     "mae_s": float(np.mean(c["errs"])) if c["errs"] else None})
    sel = {}
    for r in RELIEFS:
        ok = [x for x in rows if not x["model"].startswith("thr") and x["false_per_hour"] <= BUDGET]
        best = max(x["prevented"][str(r)] for x in ok)
        ties = sorted([x for x in ok if x["prevented"][str(r)] == best], key=lambda x: x["mae_s"])
        sel[str(r)] = {"model": ties[0]["model"], "horizon_s": ties[0]["horizon_s"],
                       "prevented": best, "n_tied": len(ties)}
        print(f"relief {r:2d} s -> {ties[0]['model']}@{ties[0]['horizon_s']}  prevented {best}/{len(kinds)}"
              f"  ({len(ties)} settings tied)")
    print(f"\n{'model':9s} {'H':>4s} {'early':>5s} " + " ".join(f"p{r:>3d}" for r in RELIEFS)
          + f" {'med':>5s} {'fa':>3s} {'fa/h':>5s} {'MAE':>6s}")
    for x in rows:
        print(f"{x['model']:9s} {x['horizon_s']:4d} {x['early']:5d} "
              + " ".join(f"{x['prevented'][str(r)]:4d}" for r in RELIEFS)
              + f" {x['lead_median_s']:5.0f} {x['false_alarms']:3d} {x['false_per_hour']:5.2f} "
              + (f"{x['mae_s']:6.3f}" if x["mae_s"] is not None else "     -"))
    json.dump({"scoring": "event-scoped", "kinds": kinds, "budget_per_hour": BUDGET,
               "rows": rows, "selected": sel}, open(a.out, "w"), indent=1)
    print(f"\nwrote {a.out}")


if __name__ == "__main__":
    main()
