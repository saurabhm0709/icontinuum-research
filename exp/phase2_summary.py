#!/usr/bin/env python3
"""
phase2_summary.py - Phase 2 reporting layer on top of analyze.py outputs.

Per run it reads (all written by analyze.py / run.sh):
  ema_series.csv  - per-request EMA_RT  (for violation time / episodes)
  joined.csv      - 5 s grid incl. desired/ready replicas (fire time, replica-seconds)
  meta.json       - controller type
  ~/iContinuum-exp/phase2_log.csv (optional) - onset speed per run

Rules (fixed before looking at Phase 2 aggregates):
  * WARMUP_S = 120 s, same as controller.py / replay.py. Violated time and the
    satisfaction denominator both exclude t < WARMUP_S. Episodes inside warmup are
    still listed, marked EXCLUDED.
  * Breach = EMA_RT > 3.0 s; episodes closer than 30 s are merged (as in analyze.py).
  * RAW (no warmup) violated time is printed too: it must match analyze.py.
  * Fire time = first 5 s sample where desired replicas of m1 > 1.
  * Replica-seconds = sum over samples of ready replicas (m1+m2+m3) * grid step.
  * Episode class (fixed Sept 28, before runs 10-18): SATURATION if it starts after
    the ramp reached peak (240 + onset_s) AND all m1-m3 replicas had been ready for
    >= SETTLE_S; otherwise ONSET. Both totals are always reported.

Usage:
  python3 phase2_summary.py --run RUN_DIR [--run RUN_DIR ...] [--csv out.csv]
  python3 phase2_summary.py --run RUN_DIR --show-columns
"""
import argparse, csv, json, os, sys
import pandas as pd

WARMUP_S = 120.0
UPPER = 3.0
MERGE_GAP_S = 30.0
RAMP_START_S = 240.0          # CYCLE_QUIET
SETTLE_S = 20.0               # ~one EMA memory after all replicas ready
STAGES = ("m1", "m2", "m3")
LOG_DEFAULT = os.path.expanduser("~/iContinuum-exp/phase2_log.csv")


def die(msg, df=None):
    print(f"ERROR: {msg}", file=sys.stderr)
    if df is not None:
        print("  columns:", list(df.columns), file=sys.stderr)
    sys.exit(2)


def time_col(df):
    prefs = ["t_s", "t", "t_rel", "elapsed_s", "elapsed", "time_s", "time", "ts", "timestamp", "epoch"]
    low = {c.lower(): c for c in df.columns}
    for p in prefs:
        if p in low:
            return low[p]
    for c in df.columns:
        if c.lower().startswith("t") and pd.api.types.is_numeric_dtype(df[c]):
            return c
    die("no time column found", df)


def rel_time(s):
    s = pd.to_numeric(s, errors="coerce")
    if s.dropna().iloc[0] > 1e9:           # epoch -> relative
        s = s - s.dropna().iloc[0]
    return s


def episodes(t, ema):
    """Breach intervals from a piecewise-constant EMA series, merged if gap < 30 s."""
    eps, start = [], None
    for i in range(len(t)):
        above = ema[i] > UPPER
        if above and start is None:
            start = t[i]
        elif not above and start is not None:
            eps.append([start, t[i]]); start = None
    if start is not None:
        eps.append([start, t[-1]])
    merged = []
    for s, e in eps:
        if merged and s - merged[-1][1] < MERGE_GAP_S:
            merged[-1][1] = e
        else:
            merged.append([s, e])
    return merged


def violated(eps, lo=0.0):
    return sum(max(0.0, e - max(s, lo)) for s, e in eps)


def find_cols(df, key):
    """Return {stage: column} for columns mentioning key and each stage."""
    out = {}
    for st in STAGES:
        for c in df.columns:
            cl = c.lower()
            if key in cl and st in cl.replace("-", "_").split("_") + [cl]:
                out[st] = c; break
        if st not in out:
            for c in df.columns:
                cl = c.lower()
                if key in cl and st in cl:
                    out[st] = c; break
    return out


def onset_from_log(run_name, log_path):
    """Read onset_s / controller for this run from phase2_log.csv by COLUMN NAME."""
    if not os.path.exists(log_path):
        return None, None
    with open(log_path, newline="") as f:
        rdr = csv.DictReader(f)
        if not rdr.fieldnames or "run_dir" not in rdr.fieldnames:
            return None, None          # unheadered log: don't guess
        for row in rdr:
            if (row.get("run_dir") or "").strip() == run_name:
                raw = (row.get("onset_s") or "").strip()
                try:
                    onset = int(raw)
                except ValueError:
                    onset = None
                return onset, (row.get("controller") or "").strip() or None
    return None, None


def summarise(run, log_path, show_columns=False):
    name = os.path.basename(os.path.normpath(run))
    ema_df = pd.read_csv(os.path.join(run, "ema_series.csv"))
    jn = pd.read_csv(os.path.join(run, "joined.csv"))
    if show_columns:
        print(f"[{name}] ema_series.csv:", list(ema_df.columns))
        print(f"[{name}] joined.csv    :", list(jn.columns))
        return None

    # ---- EMA / violation ----
    tc = time_col(ema_df)
    ec = next((c for c in ema_df.columns if "ema" in c.lower()), None) or die("no EMA column", ema_df)
    e = ema_df[[tc, ec]].copy()
    e[tc] = rel_time(e[tc]); e = e.dropna().sort_values(tc)
    t, ema = e[tc].to_numpy(), e[ec].to_numpy()
    dur = float(t[-1])
    eps = episodes(t, ema)
    raw_v = violated(eps)
    adj_v = violated(eps, WARMUP_S)
    adj_den = max(dur - WARMUP_S, 1e-9)
    counted = [x for x in eps if x[1] > WARMUP_S]

    # ---- replicas (5 s grid) ----
    jt = time_col(jn)
    jn = jn.copy(); jn[jt] = rel_time(jn[jt]); jn = jn.sort_values(jt)
    step = float(jn[jt].diff().median())
    desired = find_cols(jn, "desired")
    ready = find_cols(jn, "ready")
    fire_t = None
    if "m1" in desired:
        hit = jn[pd.to_numeric(jn[desired["m1"]], errors="coerce") > 1]
        fire_t = float(hit[jt].iloc[0]) if len(hit) else None
    rep_s = None
    if len(ready) == 3:
        rep_s = float(sum(pd.to_numeric(jn[c], errors="coerce").fillna(0).sum()
                          for c in ready.values()) * step)

    ready_all_t = None
    if len(ready) == 3:
        ok = jn[[ready[k] for k in STAGES]].apply(pd.to_numeric, errors="coerce").ge(2).all(axis=1)
        if ok.any():
            ready_all_t = float(jn.loc[ok, jt].iloc[0])

    meta = {}
    mp = os.path.join(run, "meta.json")
    if os.path.exists(mp):
        with open(mp) as f: meta = json.load(f)
    onset, ctrl_log = onset_from_log(name, log_path)
    ctrl = meta.get("controller") or ctrl_log or "?"

    ramp_end = RAMP_START_S + onset if onset is not None else None

    def cls(ep):
        if ramp_end is None or ready_all_t is None:
            return "?"
        return "saturation" if (ep[0] >= ramp_end and ep[0] >= ready_all_t + SETTLE_S) else "onset"

    on_v = sum(max(0.0, e - max(s_, WARMUP_S)) for s_, e in counted if cls((s_, e)) == "onset")
    sat_v = sum(max(0.0, e - max(s_, WARMUP_S)) for s_, e in counted if cls((s_, e)) == "saturation")
    on_n = sum(1 for x in counted if cls(x) == "onset")

    # ---- print ----
    print("=" * 66)
    print(f" {name}   controller={ctrl}   onset={onset if onset is not None else '?'}s")
    print("=" * 66)
    print(f"  duration {dur:.0f}s | warmup excluded 0-{WARMUP_S:.0f}s | scored window {adj_den:.0f}s")
    for i, (s, en) in enumerate(eps, 1):
        tag = "EXCLUDED (warmup)" if en <= WARMUP_S else cls((s, en)).upper()
        print(f"    B{i}: t+{s:7.1f} -> t+{en:7.1f}  ({en-s:5.1f}s)  {tag}")
    print(f"  RAW violated      : {raw_v:6.1f}s   <-- must equal analyze.py's 'upper' number")
    print(f"  violated (scored) : {adj_v:6.1f}s  over {len(counted)} episode(s)")
    print(f"    of which onset  : {on_v:6.1f}s over {on_n} | saturation: {sat_v:6.1f}s")
    print(f"  satisfaction      : {100*(1-adj_v/adj_den):5.1f}%  (raw {100*(1-raw_v/dur):5.1f}%)")
    print(f"  all replicas ready: " + (f"t+{ready_all_t:.0f}s" if ready_all_t is not None else "never/n.a."))
    if fire_t is not None:
        print(f"  scale-out at      : t+{fire_t:.0f}s  (= ramp start +{fire_t-RAMP_START_S:.0f}s, 5s resolution)")
    else:
        print(f"  scale-out at      : not detected (desired cols found: {desired or 'none'})")
    print(f"  replica-seconds   : {rep_s:.0f}" if rep_s is not None
          else f"  replica-seconds   : n/a (ready cols found: {ready or 'none'})")

    return dict(run=name, controller=ctrl, onset_s=onset, duration_s=round(dur, 1),
                raw_violated_s=round(raw_v, 1), violated_s=round(adj_v, 1),
                episodes=len(counted), onset_violated_s=round(on_v, 1), onset_episodes=on_n,
                saturation_violated_s=round(sat_v, 1), satisfaction_pct=round(100*(1-adj_v/adj_den), 2),
                fire_t_s=fire_t, fire_after_ramp_start_s=None if fire_t is None else fire_t-RAMP_START_S,
                replica_seconds=None if rep_s is None else round(rep_s))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", action="append", required=True)
    ap.add_argument("--log", default=LOG_DEFAULT)
    ap.add_argument("--csv", help="write per-run rows + print controller x onset table")
    ap.add_argument("--show-columns", action="store_true")
    a = ap.parse_args()
    rows = [r for r in (summarise(r, a.log, a.show_columns) for r in a.run) if r]
    if not rows or a.show_columns:
        return
    df = pd.DataFrame(rows)
    if len(df) > 1:
        print("\n=== controller x onset (mean over repetitions) ===")
        g = df.groupby(["onset_s", "controller"], dropna=False).agg(
            n=("run", "count"), violated_s=("violated_s", "mean"),
            episodes=("episodes", "mean"), onset_v=("onset_violated_s", "mean"),
            onset_ep=("onset_episodes", "mean"), sat_v=("saturation_violated_s", "mean"),
            satisfaction=("satisfaction_pct", "mean"),
            fire_after_ramp=("fire_after_ramp_start_s", "mean"),
            replica_s=("replica_seconds", "mean"))
        print(g.round(1).to_string())
    if a.csv:
        df.to_csv(a.csv, index=False); print(f"\nwrote {a.csv}")


if __name__ == "__main__":
    main()
