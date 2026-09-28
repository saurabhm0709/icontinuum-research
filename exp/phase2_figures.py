#!/usr/bin/env python3
"""Phase 2 figures and table for the ISORC paper.

Reads phase2_summary.csv (written by phase2_summary.py) and produces:
  fig_phase2_violation.pdf/.png  per-run deadline-miss time, R vs P, by onset speed
                                 (a) onset breach only  (b) total scored violation
  fig_phase2_lead.pdf/.png       lead gained by the proactive controller vs the
                                 effective time-to-relief, per onset speed
  table_phase2.tex               per-cell means with min-max, ready for IEEEtran

Every per-run value is plotted as a point; means are short horizontal bars.
No significance tests: n=3 per cell (see paper-log).

Usage (workstation):
  ~/venvs/replay/bin/python exp/phase2_figures.py \
      --csv ~/icontinuum-data/phase2_summary.csv --out ~/icontinuum-data/figures
"""
import argparse
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

ONSETS = [300, 90, 0]                      # plotting order: slow -> fast
LABEL = {300: "300 s ramp", 90: "90 s ramp", 0: "step"}
SHORT = {300: "300 s", 90: "90 s", 0: "step"}
CTRL = {"reactive": dict(marker="o", mfc="white", mec="black", label="Reactive"),
        "proactive": dict(marker="^", mfc="black", mec="black", label="Proactive")}
OFFSET = {"reactive": -0.15, "proactive": 0.15}


def style():
    plt.rcParams.update({"font.size": 8, "axes.labelsize": 8, "legend.fontsize": 7,
                         "xtick.labelsize": 7, "ytick.labelsize": 7,
                         "font.family": "serif", "pdf.fonttype": 42, "ps.fonttype": 42})


def check(df):
    need = {"controller", "onset_s", "onset_violated_s", "violated_s",
            "fire_after_ramp_start_s", "replica_seconds"}
    missing = need - set(df.columns)
    if missing:
        sys.exit(f"missing columns in CSV: {sorted(missing)}")
    counts = df.groupby(["onset_s", "controller"]).size()
    for (o, c), n in counts.items():
        if n != 3:
            print(f"WARNING: {LABEL.get(o, o)} / {c} has n={n} (expected 3)")
    print("cells:", dict(counts))


def strip(ax, df, col, ylabel, title):
    for i, o in enumerate(ONSETS):
        for c, st in CTRL.items():
            v = df[(df.onset_s == o) & (df.controller == c)][col].values
            x = i + OFFSET[c]
            ax.plot([x] * len(v), v, linestyle="none", markersize=4.5, **{k: st[k] for k in ("marker", "mfc", "mec")})
            if len(v):
                ax.hlines(v.mean(), x - 0.1, x + 0.1, colors="black", linewidth=1.0)
    ax.set_xticks(range(len(ONSETS)))
    ax.set_xticklabels([SHORT[o] for o in ONSETS])
    ax.set_xlabel("Load onset")
    ax.set_xlim(-0.6, len(ONSETS) - 0.4)
    ax.set_ylabel(ylabel)
    ax.set_title(title, fontsize=8)
    ax.set_ylim(bottom=-2)
    ax.grid(axis="y", linewidth=0.3, alpha=0.6)


def fig_violation(df, out):
    fig, axes = plt.subplots(1, 2, figsize=(3.5, 1.9), sharey=True)
    strip(axes[0], df, "onset_violated_s", "Deadline-miss time (s)", "(a) onset breach")
    strip(axes[1], df, "violated_s", "", "(b) total scored")
    handles = [plt.Line2D([], [], linestyle="none", markersize=4.5,
                          **{k: st[k] for k in ("marker", "mfc", "mec")}, label=st["label"])
               for st in CTRL.values()]
    fig.legend(handles=handles, loc="upper center", ncol=2, frameon=False,
               bbox_to_anchor=(0.5, 1.03))
    fig.tight_layout(rect=(0, 0, 1, 0.93))
    save(fig, out, "fig_phase2_violation")


def fig_lead(df, out, relief, warning):
    fig, ax = plt.subplots(figsize=(3.5, 2.0))
    order = sorted(ONSETS)                      # step, 90, 300: warning grows left->right
    ticks = []
    for i, o in enumerate(order):
        r_fire = df[(df.onset_s == o) & (df.controller == "reactive")].fire_after_ramp_start_s.mean()
        p_fire = df[(df.onset_s == o) & (df.controller == "proactive")].fire_after_ramp_start_s.values
        lead = r_fire - p_fire
        ax.plot([i] * len(lead), lead, linestyle="none", marker="^", mfc="black",
                mec="black", markersize=4.5)
        ax.hlines(lead.mean(), i - 0.12, i + 0.12, colors="black", linewidth=1.0)
        if o in warning:
            ax.plot(i + 0.25, warning[o], linestyle="none", marker="s", mfc="white",
                    mec="gray", markersize=4.5)
        r_on = df[(df.onset_s == o) & (df.controller == "reactive")].onset_violated_s.mean()
        p_on = df[(df.onset_s == o) & (df.controller == "proactive")].onset_violated_s.mean()
        ticks.append(f"{LABEL[o]}\nonset miss\n{r_on:.1f}$\\rightarrow${p_on:.1f} s")
    ax.axhline(relief, linestyle="--", color="gray", linewidth=0.8)
    ax.text(-0.45, relief + 2, f"time-to-relief ≈ {relief:.0f} s",
            ha="left", va="bottom", fontsize=6.5, color="gray")
    ax.set_xticks(range(len(order)))
    ax.set_xticklabels(ticks)
    ax.set_xlim(-0.5, len(order) - 0.5)
    ax.set_ylim(-2, max(max(warning.values(), default=0), relief) * 1.15)
    ax.set_ylabel("Seconds")
    handles = [plt.Line2D([], [], linestyle="none", marker="^", mfc="black", mec="black",
                          markersize=4.5, label="Lead gained (proactive vs reactive fire)")]
    if warning:
        handles.append(plt.Line2D([], [], linestyle="none", marker="s", mfc="white",
                                  mec="gray", markersize=4.5, label="Available warning (timing budget)"))
    ax.legend(handles=handles, loc="upper left", frameon=False)
    ax.grid(axis="y", linewidth=0.3, alpha=0.6)
    fig.tight_layout()
    save(fig, out, "fig_phase2_lead")


def table(df, out):
    rows = []
    for o in ONSETS:
        g = {c: df[(df.onset_s == o) & (df.controller == c)] for c in CTRL}
        r_fire = g["reactive"].fire_after_ramp_start_s.mean()
        for c in CTRL:
            d = g[c]
            rng = lambda s: f"{s.mean():.1f} ({s.min():.1f}--{s.max():.1f})"
            lead = r_fire - d.fire_after_ramp_start_s.mean()
            over = 100 * (d.replica_seconds.mean() / g["reactive"].replica_seconds.mean() - 1)
            rows.append((LABEL[o] if c == "reactive" else "", CTRL[c]["label"], len(d),
                         rng(d.onset_violated_s), rng(d.violated_s),
                         f"{lead:.0f}" if c == "proactive" else "--",
                         f"{over:+.1f}\\%" if c == "proactive" else "--"))
    lines = [r"\begin{table}[t]", r"\centering",
             r"\caption{Phase 2 closed-loop results: mean (min--max) over $n$ runs.}",
             r"\label{tab:phase2}", r"\footnotesize",
             r"\begin{tabular}{llcccrr}", r"\hline",
             r"Onset & Ctrl & $n$ & Onset miss (s) & Total miss (s) & Lead (s) & Cost \\", r"\hline"]
    for i, r in enumerate(rows):
        lines.append(" & ".join(str(x) for x in r) + r" \\")
        if i % 2 == 1 and i < len(rows) - 1:
            lines.append(r"\hline")
    lines += [r"\hline", r"\end{tabular}", r"\end{table}"]
    path = os.path.join(out, "table_phase2.tex")
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    print("wrote", path)
    for r in rows:
        print("  ", r)


def save(fig, out, name):
    for ext in ("pdf", "png"):
        p = os.path.join(out, f"{name}.{ext}")
        fig.savefig(p, dpi=300, bbox_inches="tight")
        print("wrote", p)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--relief", type=float, default=40.0,
                    help="effective time-to-relief under load, s (timing budget)")
    ap.add_argument("--warning", default="0:6,90:45,300:105",
                    help="available warning per onset from the timing budget, onset:s,... ('' to omit)")
    a = ap.parse_args()
    os.makedirs(os.path.expanduser(a.out), exist_ok=True)
    out = os.path.expanduser(a.out)
    warning = {int(k): float(v) for k, v in (p.split(":") for p in a.warning.split(",") if p)}
    df = pd.read_csv(os.path.expanduser(a.csv))
    check(df)
    style()
    fig_violation(df, out)
    fig_lead(df, out, a.relief, warning)
    table(df, out)


if __name__ == "__main__":
    main()
