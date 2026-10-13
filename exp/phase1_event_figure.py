#!/usr/bin/env python3
"""Fig. 2 of the ISORC paper (revised Oct 13): offline selection, event-scoped scoring.

Reads data/selection_event.json (written by exp/replay_event.py) and plots
against the forecast horizon H: (a) median warning per candidate, with the
readiness delay under load (15-25 s) shaded and the pre-declared 40 s line;
(b) false alarms per in-deadline hour, with the 2/h budget.

Usage (laptop, repo root):
    python exp/phase1_event_figure.py --json data/selection_event.json --out figures_test
"""
import argparse, json, os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

STYLE = {
    "arima36d": dict(label="ARIMA, 3 min, drift", color="#2a78d6", marker="o", ls="-",  lw=1.8),
    "arima36":  dict(label="ARIMA, 3 min",        color="#eb6834", marker="s", ls="--", lw=1.1),
    "arima12d": dict(label="ARIMA, 60 s, drift",  color="#1baf7a", marker="^", ls="-.", lw=1.1),
    "arima12":  dict(label="ARIMA, 60 s",         color="#eda100", marker="v", ls=":",  lw=1.1),
    "linear":   dict(label="Linear trend",        color="#e87ba4", marker="D", ls="--", lw=1.1),
    "reactive": dict(label="Reactive (persistence)", color="#7a7974", marker="x", ls="-", lw=1.0),
}
INK, MUTED, GRID = "#0b0b0b", "#52514e", "#e4e3df"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="data/selection_event.json")
    ap.add_argument("--out", default="figures_test")
    ap.add_argument("--deployed", default="arima36d:150")
    ap.add_argument("--theta", default="2.5", help="lowered-threshold persistence shown as reference")
    a = ap.parse_args()
    d = json.load(open(a.json))
    rows = d["rows"]; budget = d["budget_per_hour"]
    series = {}
    for r in rows:
        if r["model"].startswith("thr"):
            continue
        series.setdefault(r["model"], []).append(r)
    for m in series:
        series[m].sort(key=lambda r: r["horizon_s"])
    horizons = sorted({r["horizon_s"] for r in rows if not r["model"].startswith("thr")})
    thr = next(r for r in rows if r["model"] == f"thr{a.theta}")
    dm, dh = a.deployed.split(":"); dh = int(dh)

    plt.rcParams.update({
        "font.family": "serif", "font.serif": ["Times New Roman", "Times", "Nimbus Roman", "Liberation Serif", "DejaVu Serif"],
        "mathtext.fontset": "stix", "font.size": 7.5, "axes.labelsize": 7.5,
        "xtick.labelsize": 7, "ytick.labelsize": 7, "legend.fontsize": 6.5,
        "pdf.fonttype": 42, "ps.fonttype": 42,
        "axes.edgecolor": MUTED, "axes.labelcolor": INK, "xtick.color": MUTED, "ytick.color": MUTED,
    })
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(3.5, 2.2), sharex=True)
    ax1.axhspan(15, 25, color="#d8d7d2", alpha=0.6, lw=0, zorder=0)
    ax1.axhline(40, color=INK, lw=0.7, ls=(0, (4, 2)), zorder=1)
    ax1.text(horizons[0], 41.5, "pre-declared: 40 s", fontsize=6.0, color=INK, va="bottom")
    ax1.axhline(thr["lead_median_s"], color=MUTED, lw=0.8, ls=(0, (1, 1.5)), zorder=1)
    ax1.text(horizons[0] + 2, thr["lead_median_s"] + 1.0, f"threshold {a.theta} s", fontsize=5.6,
             color=MUTED, va="bottom")
    ax2.axhline(budget, color=INK, lw=0.7, ls=(0, (4, 2)), zorder=1)
    ax2.text(92, budget + 0.2, f"budget: {budget:.0f}/h", fontsize=6.0, color=INK, va="bottom")

    for m in ["reactive", "linear", "arima12", "arima12d", "arima36", "arima36d"]:
        st = STYLE[m]; rs = series[m]
        if m == "reactive":
            hs = horizons; lead = [rs[0]["lead_median_s"]] * len(hs); fa = [rs[0]["false_per_hour"]] * len(hs)
            kw = dict(marker=None)
        else:
            hs = [r["horizon_s"] for r in rs]; lead = [r["lead_median_s"] for r in rs]
            fa = [r["false_per_hour"] for r in rs]
            kw = dict(marker=st["marker"], markersize=3.2, markeredgewidth=0.6,
                      markerfacecolor=st["color"] if m == dm else "white")
        common = dict(color=st["color"], ls=st["ls"], lw=st["lw"], label=st["label"], zorder=3 if m == dm else 2)
        ax1.plot(hs, lead, **common, **kw)
        ax2.plot(hs, fa, **common, **kw)
    dep = next(r for r in series[dm] if r["horizon_s"] == dh)
    ax2.annotate("deployed", xy=(dh, dep["false_per_hour"]), xytext=(dh - 78, dep["false_per_hour"] - 0.4),
                 fontsize=6.0, color=INK,
                 arrowprops=dict(arrowstyle="-", lw=0.6, color=INK, shrinkA=0, shrinkB=3))
    for ax in (ax1, ax2):
        ax.set_xlabel("Forecast horizon $H$ (s)")
        ax.set_xticks([15, 60, 90, 120, 150])
        ax.grid(axis="y", color=GRID, lw=0.5); ax.set_axisbelow(True)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        ax.tick_params(length=2, width=0.5)
    ax1.set_ylabel("Median warning (s)"); ax1.set_ylim(-2, 50)
    ax2.set_ylabel("False alarms per hour"); ax2.set_ylim(-0.3, 7.2)
    ax1.set_title("(a)", fontsize=7.5, loc="left", pad=2); ax2.set_title("(b)", fontsize=7.5, loc="left", pad=2)
    h, l = ax1.get_legend_handles_labels()
    fig.legend(h, l, loc="upper center", ncol=3, frameon=False, handlelength=2.4, columnspacing=1.0,
               bbox_to_anchor=(0.5, 1.02))
    fig.tight_layout(rect=(0, 0, 1, 0.80), w_pad=1.2)
    os.makedirs(a.out, exist_ok=True)
    for ext in ("pdf", "png"):
        fig.savefig(os.path.join(a.out, f"fig_phase1_lead.{ext}"), dpi=300, bbox_inches="tight")
    print("median warning (event-scoped):")
    for m in series:
        print(f"  {m:9s}", [(r["horizon_s"], r["lead_median_s"], round(r["false_per_hour"], 2)) for r in series[m]])
    print(f"  threshold {a.theta}: median {thr['lead_median_s']}, fa/h {thr['false_per_hour']:.2f}")


if __name__ == "__main__":
    main()
