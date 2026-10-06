#!/usr/bin/env python3
"""Figure 3 of the ISORC paper: offline forecaster selection (Phase 1).

Reads data/selection.json (written by exp/replay.py) and plots, against the
forecast horizon H, (a) the median warning each candidate gave and (b) how
many of the selection events it warned about at least `relief` seconds ahead.

Usage (laptop, inside the repo, venv active):
    python exp/phase1_figure.py --json data/selection.json --out figures_test
Writes fig_phase1_lead.pdf (for the paper) and fig_phase1_lead.png (to look at),
and prints the plotted numbers so they can be checked against the text.
"""
import argparse, json, os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# Fixed entity -> style mapping (validated CVD-safe palette; markers and line
# styles carry identity too, so the figure survives grayscale printing).
STYLE = {
    "arima36d": dict(label="ARIMA, 3 min, drift", color="#2a78d6", marker="o", ls="-",  lw=1.8),
    "arima36":  dict(label="ARIMA, 3 min",        color="#eb6834", marker="s", ls="--", lw=1.1),
    "arima12d": dict(label="ARIMA, 60 s, drift",  color="#1baf7a", marker="^", ls="-.", lw=1.1),
    "arima12":  dict(label="ARIMA, 60 s",         color="#eda100", marker="v", ls=":",  lw=1.1),
    "linear":   dict(label="Linear trend",        color="#e87ba4", marker="D", ls="--", lw=1.1),
    "reactive": dict(label="Reactive (persistence)", color="#7a7974", marker="x", ls="-", lw=1.0, ms=0),
}
INK, MUTED, GRID = "#0b0b0b", "#52514e", "#e4e3df"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="data/selection.json")
    ap.add_argument("--out", default="figures_test")
    ap.add_argument("--ceiling", type=int, default=9,
                    help="events where enough warning is physically possible (non-step events)")
    ap.add_argument("--selected", default="arima36d:150", help="model:horizon chosen by the rule")
    a = ap.parse_args()

    d = json.load(open(a.json))
    relief = d["args"].get("relief", 40)
    rows = d["summary"]
    n_events = rows[0]["events"]
    sel_model, sel_h = a.selected.split(":")
    sel_h = int(sel_h)

    series = {}
    for r in rows:
        series.setdefault(r["model"], []).append(r)
    for m in series:
        series[m].sort(key=lambda r: r["horizon_s"])
    horizons = sorted({r["horizon_s"] for r in rows})

    plt.rcParams.update({
        "font.family": "serif", "font.serif": ["Times New Roman", "Times", "Nimbus Roman", "Liberation Serif", "DejaVu Serif"],
        "mathtext.fontset": "stix", "font.size": 7.5, "axes.labelsize": 7.5,
        "xtick.labelsize": 7, "ytick.labelsize": 7, "legend.fontsize": 6.5,
        "pdf.fonttype": 42, "ps.fonttype": 42,
        "axes.edgecolor": MUTED, "axes.labelcolor": INK,
        "xtick.color": MUTED, "ytick.color": MUTED,
    })
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(3.5, 2.15), sharex=True)

    order = ["reactive", "linear", "arima12", "arima12d", "arima36", "arima36d"]
    for m in [m for m in order if m in series] + [m for m in series if m not in order]:
        st = STYLE.get(m, dict(label=m, color=MUTED, marker=".", ls="-", lw=1.0))
        hs = [r["horizon_s"] for r in series[m]]
        if m == "reactive" and len(hs) == 1:      # persistence has no horizon
            hs = horizons
            lead = [series[m][0]["lead_median_s"]] * len(hs)
            prev = [series[m][0]["prevented"]] * len(hs)
            kw = dict(marker=None)
        else:
            lead = [r["lead_median_s"] for r in series[m]]
            prev = [r["prevented"] for r in series[m]]
            kw = dict(marker=st["marker"], markersize=3.2, markeredgewidth=0.6,
                      markerfacecolor="white" if m != sel_model else st["color"])
        common = dict(color=st["color"], ls=st["ls"], lw=st["lw"], label=st["label"],
                      zorder=3 if m == sel_model else 2)
        ax1.plot(hs, lead, **common, **kw)
        ax2.plot(hs, prev, **common, **kw)

    # reference lines, labelled directly (no extra legend entries)
    ax1.axhline(relief, color=INK, lw=0.7, ls=(0, (4, 2)), zorder=1)
    ax1.text(horizons[0], relief + 3, f"needed: {relief} s", color=INK, fontsize=6.3, va="bottom")
    ax2.axhline(a.ceiling, color=INK, lw=0.7, ls=(0, (4, 2)), zorder=1)
    ax2.text(horizons[0], a.ceiling + 0.25, f"most possible: {a.ceiling}", color=INK,
             fontsize=6.3, va="bottom")

    # mark the selected setting
    sel = next(r for r in rows if r["model"] == sel_model and r["horizon_s"] == sel_h)
    ax2.annotate("selected", xy=(sel_h, sel["prevented"]), xytext=(sel_h - 72, sel["prevented"] - 0.3),
                 fontsize=6.3, color=INK,
                 arrowprops=dict(arrowstyle="-", lw=0.6, color=INK, shrinkA=0, shrinkB=3))

    for ax in (ax1, ax2):
        ax.set_xlabel("Forecast horizon $H$ (s)")
        ax.set_xticks([h for h in horizons if h in (15, 60, 90, 120, 150)] or horizons)
        ax.grid(axis="y", color=GRID, lw=0.5)
        ax.set_axisbelow(True)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        ax.tick_params(length=2, width=0.5)
    ax1.set_ylabel("Median warning (s)")
    ax2.set_ylabel(f"Events with $\\geq${relief} s warning")
    ax1.set_ylim(bottom=-2)
    ax2.set_ylim(-0.4, a.ceiling + 2.5)
    ax2.yaxis.get_major_locator().set_params(integer=True)
    ax1.set_title("(a)", fontsize=7.5, loc="left", pad=2)
    ax2.set_title("(b)", fontsize=7.5, loc="left", pad=2)

    h, l = ax1.get_legend_handles_labels()
    fig.legend(h, l, loc="upper center", ncol=3, frameon=False, handlelength=2.4,
               columnspacing=1.0, bbox_to_anchor=(0.5, 1.02))
    fig.tight_layout(rect=(0, 0, 1, 0.80), w_pad=1.2)

    os.makedirs(a.out, exist_ok=True)
    for ext in ("pdf", "png"):
        fig.savefig(os.path.join(a.out, f"fig_phase1_lead.{ext}"), dpi=300, bbox_inches="tight")

    print(f"{'model':10s} {'H':>4s} {'early':>5s} {'prev':>4s} {'med':>6s} {'false/h':>7s} {'mae':>6s}")
    for r in sorted(rows, key=lambda r: (r["model"], r["horizon_s"])):
        print(f"{r['model']:10s} {r['horizon_s']:4d} {r['early']:5d} {r['prevented']:4d} "
              f"{r['lead_median_s']:6.1f} {r['false_per_hour']:7.2f} {r['mae_s']:6.3f}")
    print(f"\nwrote {a.out}/fig_phase1_lead.pdf and .png  (relief={relief}s, ceiling={a.ceiling}, "
          f"events={n_events}, selected={a.selected})")


if __name__ == "__main__":
    main()
