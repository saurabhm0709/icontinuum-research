#!/usr/bin/env python3
"""Fluid model of the smoothed response time (Section III-B of the paper).

Closed workload with zero think time and a saturated chain: by Little's law a
request's response time is r(t) = N(t) / mu(t), and the EMA (alpha = 0.02) is
updated once per completion, i.e. at rate mu:

    de/dt = alpha * mu(t) * (N(t)/mu(t) - e)                      (model)

mu switches from mu1 (one replica per stage) to mu2 (two) when the added
replicas are ready, t_r. Nothing is fitted to the misses. Per run, mu1 comes
from the quiet period (5 users / mean response time, 150-240 s), mu2 from the
hold after the new replicas settled (10 users / mean response time, from
t_r + 60 s to the end of the hold), t_r from the replica series.

Outputs
  * per-run predicted vs observed breach time t_b and onset deadline-miss time
  * the warning available before the breach, t_b - ramp start, against the
    onset duration (mean capacities), and the shortest onset duration at which
    a trigger firing at the ramp start avoids the miss, for several readiness
    delays (with instant capacity the warning needed is exactly T_ready)
  * figures/fig_model.pdf (a: predicted vs observed miss; b: warning chart)

Usage (laptop, repo root):
    python exp/fluid_model.py --data data --extra data/phase2_extra.csv --out figures_test
"""
import argparse, json, os
import numpy as np, pandas as pd

ALPHA, D, NQ, NP, RAMP, HOLD = 0.02, 3.0, 5, 10, 240.0, 300.0


def users(t, d):
    """Locust shape used in the runs: round(5 + 5 * fraction of the ramp)."""
    if t < RAMP:
        return NQ
    if d == 0:
        return NP
    return int(round(NQ + (NP - NQ) * min(1.0, (t - RAMP) / d)))


def simulate(d, mu1, mu2, t_r, t_end, dt=0.05):
    """Euler integration from t = 120 s, starting at the quiet steady state."""
    t = np.arange(120.0, t_end, dt)
    e = np.empty_like(t); e[0] = NQ / mu1
    for i in range(1, len(t)):
        mu = mu1 if (t_r is None or t[i] < t_r) else mu2
        e[i] = e[i - 1] + dt * ALPHA * mu * (users(t[i], d) / mu - e[i - 1])
    return t, e


def onset_episode(t, e):
    """Start and length of the first episode above D after the ramp starts."""
    m = (t >= RAMP) & (e > D)
    if not m.any():
        return None, 0.0
    i = int(np.argmax(m)); j = i
    while j < len(e) and e[j] > D:
        j += 1
    return float(t[i]), float(t[min(j, len(t) - 1)] - t[i])


def per_run(data, extra):
    x = pd.read_csv(extra); rows = []
    for _, r in x.iterrows():
        d = int(r.onset_s)
        es = pd.read_csv(os.path.join(data, "runs", r.run, "ema_series.csv"))
        tt = (es.ts_end - es.ts_end.iloc[0]).to_numpy()
        ok = es.success == 1
        t_r = RAMP + r.fire_after_ramp + r.ready_after_fire
        mu1 = NQ / es[(tt >= 150) & (tt < RAMP) & ok].rt_s.mean()
        mu2 = NP / es[(tt >= t_r + 60) & (tt < RAMP + d + HOLD) & ok].rt_s.mean()
        tb_p, _ = onset_episode(*simulate(d, mu1, mu2, None, RAMP + d + HOLD))
        _, miss_p = onset_episode(*simulate(d, mu1, mu2, t_r, RAMP + d + HOLD))
        m = (tt >= 120) & (es.ema_rt.to_numpy() > D)
        tb_o = float(tt[m][0]) if m.any() else np.nan
        thr20 = ((tt >= t_r) & (tt < t_r + 20)).sum() / 20.0
        rows.append(dict(run=r.run, onset_s=d, controller=r.controller, mu1=mu1, mu2=mu2, t_f=r.fire_after_ramp,
                         t_r=t_r - RAMP, tb_pred=tb_p - RAMP, tb_obs=tb_o - RAMP,
                         miss_obs=r.onset_violated_s, miss_pred=miss_p, thr20_over_mu2=thr20 / mu2))
    return pd.DataFrame(rows)


def warning_chart(mu1, mu2, durations, readiness):
    avail = []
    for d in durations:
        tb, _ = onset_episode(*simulate(d, mu1, mu2, None, RAMP + d + HOLD, dt=0.1))
        avail.append(tb - RAMP)
    dmin = {}
    for T in readiness:
        ok = [d for d, a in zip(durations, avail) if a >= T]
        dmin[T] = min(ok) if ok else None
    return avail, dmin


def figure(df, durations, avail, readiness, out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    INK, MUTED, GRID = "#0b0b0b", "#52514e", "#e4e3df"
    COL = {300: "#2a78d6", 90: "#eb6834", 0: "#1baf7a"}
    LAB = {300: "300 s ramp", 90: "90 s ramp", 0: "Step"}
    plt.rcParams.update({
        "font.family": "serif", "font.serif": ["Times New Roman", "Times", "Nimbus Roman", "Liberation Serif", "DejaVu Serif"],
        "mathtext.fontset": "stix", "font.size": 7.5, "axes.labelsize": 7.5, "xtick.labelsize": 7,
        "ytick.labelsize": 7, "legend.fontsize": 6.3, "pdf.fonttype": 42, "ps.fonttype": 42,
        "axes.edgecolor": MUTED, "axes.labelcolor": INK, "xtick.color": MUTED, "ytick.color": MUTED})
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(3.5, 1.95), gridspec_kw={"width_ratios": [1, 1.25]})
    lim = 56
    a1.plot([0, lim], [0, lim], color=MUTED, lw=0.7, ls=(0, (4, 2)), zorder=1)
    for d in (300, 90, 0):
        for c, mk in (("reactive", "o"), ("proactive", "^")):
            s = df[(df.onset_s == d) & (df.controller == c)]
            a1.scatter(s.miss_pred, s.miss_obs, s=13, marker=mk, linewidths=0.8, zorder=3,
                       facecolors="none" if c == "reactive" else COL[d], edgecolors=COL[d])
    a1.set_xlim(-2, lim); a1.set_ylim(-2, lim)
    a1.set_xlabel("Predicted onset miss (s)"); a1.set_ylabel("Observed onset miss (s)")
    a1.set_title("(a)", fontsize=7.5, loc="left", pad=2)
    a1.set_aspect("equal", adjustable="box")

    a2.plot(durations, avail, color=INK, lw=1.4, zorder=3, label="available (model)")
    for T, ls in zip(readiness, ["-", "--", ":"]):
        a2.axhline(T, color=MUTED, lw=0.8, ls=ls, zorder=1)
    a2.text(190, readiness[0] - 1.5, f"{readiness[0]} s", fontsize=5.8, color=MUTED, va="top")
    a2.text(190, readiness[1] + 1.5, f"{readiness[1]} s", fontsize=5.8, color=MUTED, va="bottom")
    a2.text(190, readiness[2] + 1.5, f"{readiness[2]} s (cold)", fontsize=5.8, color=MUTED, va="bottom")
    # measured: reactive breach time (squares) and proactive warnings W = t_b - t_f
    # (triangles; filled = no onset miss, hollow = onset miss)
    tb_obs = {d: df[(df.onset_s == d) & (df.controller == "reactive")].tb_obs.mean() for d in (0, 90, 300)}
    for d in (300, 90, 0):
        a2.scatter([d], [tb_obs[d]], s=16, marker="s", facecolors="white", edgecolors=COL[d],
                   linewidths=0.9, zorder=4)
        s = df[(df.onset_s == d) & (df.controller == "proactive")]
        for k, (_, r) in enumerate(s.iterrows()):
            W = tb_obs[d] - r.t_f
            a2.scatter([d + (k - 1) * 7], [W], s=14, marker="^", linewidths=0.8, zorder=5,
                       facecolors=COL[d] if r.miss_obs < 0.5 else "white", edgecolors=COL[d])
    a2.set_xlabel("Onset duration $d$ (s)"); a2.set_ylabel("Warning (s)")
    a2.set_xlim(-12, durations[-1]); a2.set_ylim(-8, max(avail) * 1.05)
    a2.set_title("(b)", fontsize=7.5, loc="left", pad=2)
    for ax in (a1, a2):
        ax.grid(color=GRID, lw=0.5); ax.set_axisbelow(True)
        for sp in ("top", "right"):
            ax.spines[sp].set_visible(False)
        ax.tick_params(length=2, width=0.5)
    from matplotlib.lines import Line2D
    h = [Line2D([], [], color=COL[d], lw=2.2, label=LAB[d]) for d in (300, 90, 0)]
    h += [Line2D([], [], color=MUTED, marker="o", mfc="none", ls="", ms=3.5, label="Reactive"),
          Line2D([], [], color=MUTED, marker="^", ls="", ms=3.5, label="Proactive")]
    fig.legend(handles=h, loc="upper center", ncol=5, frameon=False, handletextpad=0.4, handlelength=1.3,
               columnspacing=0.8, bbox_to_anchor=(0.5, 1.03))
    fig.tight_layout(rect=(0, 0, 1, 0.9), w_pad=1.0)
    os.makedirs(out, exist_ok=True)
    for ext in ("pdf", "png"):
        fig.savefig(os.path.join(out, f"fig_model.{ext}"), dpi=300, bbox_inches="tight")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data")
    ap.add_argument("--extra", default="data/phase2_extra.csv")
    ap.add_argument("--out", default="figures_test")
    a = ap.parse_args()
    df = per_run(a.data, a.extra)
    pd.set_option("display.width", 200)
    print(df.drop(columns=["run"]).round(2).to_string(index=False))
    R = df[df.controller == "reactive"]
    late = df[df.miss_obs > 0]
    print(f"\nmu1 mean {df.mu1.mean():.2f} ({df.mu1.min():.2f}-{df.mu1.max():.2f}), "
          f"mu2 mean {df.mu2.mean():.2f} ({df.mu2.min():.2f}-{df.mu2.max():.2f})")
    print(f"t_b, reactive runs: mean |pred-obs| {np.mean(np.abs(R.tb_pred - R.tb_obs)):.1f} s, "
          f"max {np.max(np.abs(R.tb_pred - R.tb_obs)):.1f} s, mean pred-obs {np.mean(R.tb_pred - R.tb_obs):+.1f} s")
    agree = int(((df.miss_pred > 0.5) == (df.miss_obs > 0.5)).sum())
    print(f"miss / no-miss agreement: {agree} of {len(df)}")
    print(f"onset miss: MAE {np.mean(np.abs(df.miss_pred - df.miss_obs)):.1f} s over all runs, "
          f"mean pred-obs over runs with a miss {np.mean(late.miss_pred - late.miss_obs):+.1f} s (n={len(late)}); "
          f"mean observed {df.miss_obs.mean():.1f} s")
    lr = df[df.t_r > df.tb_obs.fillna(1e9)]
    print(f"throughput in the 20 s after t_r: {df.thr20_over_mu2.mean():.2f} of mu2 "
          f"(range {df.thr20_over_mu2.min():.2f}-{df.thr20_over_mu2.max():.2f})")
    durations = [0, 10, 20, 30, 45, 60, 75, 90, 120, 150, 180, 240, 300, 360]
    readiness = [15, 25, 55]
    avail, dmin = warning_chart(df.mu1.mean(), df.mu2.mean(), durations, readiness)
    print("available warning t_b - ramp start (model):", dict(zip(durations, [round(v, 1) for v in avail])))
    print("shortest onset duration with available >= T_ready:", dmin)
    tb_mean = {d: round(float(R[R.onset_s == d].tb_obs.mean()), 1) for d in (0, 90, 300)}
    print("observed mean reactive t_b - ramp start:", tb_mean)
    figure(df, durations, avail, readiness, a.out)
    json.dump({"per_run": df.to_dict("records"), "durations": durations, "available": avail,
               "dmin": {str(k): v for k, v in dmin.items()}, "tb_obs": tb_mean},
              open(os.path.join(a.out, "fluid_model.json"), "w"), indent=1, default=float)
    print(f"wrote {a.out}/fig_model.pdf and fluid_model.json")


if __name__ == "__main__":
    main()
