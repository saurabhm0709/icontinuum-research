#!/usr/bin/env python3
"""Timing-model check for Section VI-D (Oct 13 revision).

Inputs: data/phase2_extra.csv (fire time and fire->all-ready per run, onset
miss) written by exp/phase2_extra.py. Breach times t_b are the mean onset of
the three reactive runs per condition (Section VI-A). N* = 7 users.
Prints per-run lateness t_r - t_b, overload depth delta = N(t_r)/N*, recovery
R = miss - max(0, t_r - t_b), the agreement of "miss iff t_r > t_b", a
least-squares R(delta) line and its leave-one-out error, and the hindsight
(oracle) latest useful fire time t_b - T_ready.
Usage (repo root): python exp/model_check.py --csv data/phase2_extra.csv
"""
import argparse
import numpy as np, pandas as pd

ap = argparse.ArgumentParser(); ap.add_argument("--csv", default="data/phase2_extra.csv"); a = ap.parse_args()
NQ, NP, NSTAR = 5, 10, 7.0
TB = {300: 107.2, 90: 46.0, 0: 7.0}
df = pd.read_csv(a.csv)
def N(d, t): return NP if d == 0 else min(NP, NQ + (NP - NQ) * t / d)
rows = []
for _, r in df.iterrows():
    d = int(r.onset_s); tr = r.fire_after_ramp + r.ready_after_fire; late = tr - TB[d]
    rows.append((d, r.controller[0].upper(), r.fire_after_ramp, r.ready_after_fire, r.onset_violated_s,
                 late, N(d, tr) / NSTAR, r.onset_violated_s - max(0, late)))
print(" d  c  fire ready  miss   late  delta     R")
for x in rows: print("%3d  %s %5.0f %5.0f %5.1f %6.1f %6.2f %6.1f" % x)
miss = np.array([x[4] for x in rows]); late = np.array([x[5] for x in rows])
print("miss iff t_r > t_b:", int(((miss > 0) == (late > 0)).sum()), "of", len(rows))
L = [x for x in rows if x[5] > 0]
b, c = np.polyfit([x[6] - 1 for x in L], [x[7] for x in L], 1)
print(f"R = {c:.1f} + {b:.1f}(delta-1) over {len(L)} late runs")
for lo, hi in [(0.95, 1.05), (1.05, 1.15), (1.15, 1.3), (1.3, 1.5)]:
    s = [x[7] for x in L if lo <= x[6] < hi]
    if s: print(f"  delta [{lo},{hi}): n={len(s)} mean R {np.mean(s):.1f} range {min(s):.1f}..{max(s):.1f}")
e_lin, e_c, e_w = [], [], []
for x in rows:
    if x[5] <= 0:
        e_lin.append(x[4]); e_c.append(x[4]); e_w.append(x[4]); continue
    o = [q for q in L if q is not x]
    bb, cc = np.polyfit([q[6] - 1 for q in o], [q[7] for q in o], 1)
    e_lin.append(abs(x[4] - (x[5] + max(0, cc + bb * (x[6] - 1)))))
    e_c.append(abs(x[4] - (x[5] + np.mean([q[7] for q in o]))))
    e_w.append(abs(x[4] - x[5]))
print(f"leave-one-out MAE: R(delta) {np.mean(e_lin):.1f} s, constant R {np.mean(e_c):.1f} s, "
      f"waiting only {np.mean(e_w):.1f} s; mean onset miss {miss.mean():.1f} s")
for d in (300, 90, 0):
    print(f"oracle latest fire, onset {d}: {TB[d]-15:.0f} s (T_ready 15) / {TB[d]-25:.0f} s (25) after ramp start")
