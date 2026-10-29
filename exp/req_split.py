"""Late requests (>3 s) split into a common onset window and the rest of the event window.
Onset window per onset condition: [ramp start, mean reactive capacity-ready time + 20 s]."""
import sys, numpy as np, pandas as pd
DATA, EXTRA = sys.argv[1], sys.argv[2]
RAMP, HOLD, D = 240.0, 300.0, 3.0
x = pd.read_csv(EXTRA)
x["t_r"] = x.fire_after_ramp + x.ready_after_fire
cut = {d: x[(x.onset_s == d) & (x.controller == "reactive")].t_r.mean() + 20 for d in (0, 90, 300)}
rows = []
for _, r in x.iterrows():
    d = int(r.onset_s); es = pd.read_csv(f"{DATA}/runs/{r.run}/ema_series.csv")
    tt = (es.ts_end - es.ts_end.iloc[0]).values; late = es.rt_s.values > D
    on = (tt >= RAMP) & (tt < RAMP + cut[d]); rest = (tt >= RAMP + cut[d]) & (tt < RAMP + d + HOLD)
    rows.append(dict(d=d, c=r.controller, late_on=late[on].sum(), n_on=on.sum(), late_rest=late[rest].sum(),
                     n_rest=rest.sum()))
df = pd.DataFrame(rows)
g = df.groupby(["d", "c"]).mean()
g["pct_on"] = 100 * g.late_on / g.n_on; g["pct_rest"] = 100 * g.late_rest / g.n_rest
print("onset window end (s after ramp start):", {k: round(v, 1) for k, v in cut.items()})
print(g.round(1))
for d in (300, 90, 0):
    a, b = g.loc[(d, "reactive")], g.loc[(d, "proactive")]
    print(d, "late in onset window: R %.0f -> P %.0f (%.0f%% fewer); rest: R %.1f%% P %.1f%%" %
          (a.late_on, b.late_on, 100 * (1 - b.late_on / a.late_on), a.pct_rest, b.pct_rest))
