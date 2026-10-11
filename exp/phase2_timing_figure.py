#!/usr/bin/env python3
"""Figure 5 of the ISORC paper: when capacity arrived vs. deadline-miss time.

For every Phase 2 run it takes, from exp/phase2_summary.py's per-run report,
the controller's fire time, the time all added replicas were ready, and the
onset deadline-miss time. The breach time t_b of each onset condition is the
mean start of the onset episode in its three REACTIVE runs (proactive runs
often have no breach to read it from). x = t_ready - t_b, y = onset miss.

Usage (laptop, repo root, venv active):
    python exp/phase2_timing_figure.py --out figures_test
        (calls phase2_summary.py for every run in data/phase2_summary.csv)
    python exp/phase2_timing_figure.py --from-text p2_detail.txt --out figures_test
        (parses an existing dump of phase2_summary.py output instead)
Writes fig_phase2_timing.pdf/.png and phase2_timing.csv, and prints the table.
"""
import argparse, csv, os, re, subprocess, sys
from statistics import mean
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

RAMP_START = 240.0          # CYCLE_QUIET in every Phase 2 run
QUIET_USERS, PEAK_USERS = 5, 10


def run_reports(summary_csv, log, runs_dir):
    names = [r["run"] for r in csv.DictReader(open(summary_csv))]
    out = []
    for n in names:
        p = subprocess.run([sys.executable, "exp/phase2_summary.py", "--run",
                            os.path.join(runs_dir, n), "--log", log],
                           capture_output=True, text=True, check=True)
        out.append(f"=== {n}\n{p.stdout}")
    return "\n".join(out)


def parse(text):
    rows = {}
    for block in re.split(r"^=== ", text, flags=re.M)[1:]:
        name = block.split()[0]
        m = re.search(r"controller=(\w+)\s+onset=(\d+)s", block)
        if not m:
            continue
        r = dict(run=name, controller=m.group(1), onset_s=int(m.group(2)))
        r["fire_t"] = float(re.search(r"scale-out at\s*:\s*t\+\s*([\d.]+)s", block).group(1))
        r["ready_t"] = float(re.search(r"all replicas ready:\s*t\+\s*([\d.]+)s", block).group(1))
        r["onset_miss"] = float(re.search(r"of which onset\s*:\s*([\d.]+)s", block).group(1))
        ep = re.findall(r"t\+\s*([\d.]+)\s*->\s*t\+\s*([\d.]+).*?ONSET", block)
        r["onset_start"] = float(ep[0][0]) if ep else None
        rows[name] = r          # duplicates (overlapping dumps) collapse here
    return list(rows.values())


def users_at(t, d):
    if d == 0:
        return PEAK_USERS if t >= RAMP_START else QUIET_USERS
    frac = min(max((t - RAMP_START) / d, 0.0), 1.0)
    return QUIET_USERS + (PEAK_USERS - QUIET_USERS) * frac


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--summary", default="data/phase2_summary.csv")
    ap.add_argument("--log", default="data/phase2_log.csv")
    ap.add_argument("--runs-dir", default="data/runs")
    ap.add_argument("--from-text", help="parse an existing phase2_summary.py dump")
    ap.add_argument("--nstar", type=float, default=7.0, help="users at which 1 replica breaches")
    ap.add_argument("--out", default="figures_test")
    a = ap.parse_args()

    text = open(a.from_text).read() if a.from_text else run_reports(a.summary, a.log, a.runs_dir)
    rows = parse(text)
    if len(rows) != 18:
        print(f"warning: parsed {len(rows)} runs, expected 18", file=sys.stderr)

    tb = {}
    for d in sorted({r["onset_s"] for r in rows}):
        starts = [r["onset_start"] for r in rows if r["onset_s"] == d and r["controller"] == "reactive"]
        tb[d] = mean(starts)
    for r in rows:
        r["t_b"] = tb[r["onset_s"]]
        r["warning"] = r["t_b"] - r["fire_t"]              # W in the paper
        r["ready_minus_tb"] = r["ready_t"] - r["t_b"]      # x axis
        r["t_ready"] = r["ready_t"] - r["fire_t"]
        r["depth"] = users_at(r["ready_t"], r["onset_s"]) / a.nstar
        r["recovery"] = r["onset_miss"] - max(0.0, r["ready_minus_tb"]) if r["onset_miss"] > 0 else 0.0

    os.makedirs(a.out, exist_ok=True)
    cols = ["run", "controller", "onset_s", "fire_t", "ready_t", "t_ready", "t_b", "warning",
            "ready_minus_tb", "depth", "onset_miss", "recovery"]
    with open(os.path.join(a.out, "phase2_timing.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in sorted(rows, key=lambda r: (-r["onset_s"], r["controller"], r["run"])):
            w.writerow({k: (round(v, 2) if isinstance(v, float) else v) for k, v in r.items()})

    print("breach time t_b (mean reactive onset start, s after ramp start): " +
          ", ".join(f"{d}s ramp: +{tb[d]-RAMP_START:.1f}" for d in sorted(tb, reverse=True)))
    print(f"{'run':24s} {'ctl':4s} {'d':>4s} {'Tready':>6s} {'W':>6s} {'tr-tb':>6s} {'depth':>5s} {'miss':>5s} {'R':>5s}")
    for r in sorted(rows, key=lambda r: (-r["onset_s"], r["controller"], r["run"])):
        print(f"{r['run']:24s} {r['controller'][:4]:4s} {r['onset_s']:4d} {r['t_ready']:6.1f} "
              f"{r['warning']:6.1f} {r['ready_minus_tb']:6.1f} {r['depth']:5.2f} "
              f"{r['onset_miss']:5.1f} {r['recovery']:5.1f}")

    # ---- figure -------------------------------------------------------------
    INK, MUTED, GRID = "#0b0b0b", "#52514e", "#e4e3df"
    COL = {300: "#2a78d6", 90: "#eb6834", 0: "#1baf7a"}      # validated all-pairs trio
    LAB = {300: "300 s ramp", 90: "90 s ramp", 0: "Step"}
    plt.rcParams.update({
        "font.family": "serif",
        "font.serif": ["Times New Roman", "Times", "Nimbus Roman", "Liberation Serif", "DejaVu Serif"],
        "mathtext.fontset": "stix", "font.size": 7.5, "axes.labelsize": 7.5,
        "xtick.labelsize": 7, "ytick.labelsize": 7, "legend.fontsize": 6.5,
        "pdf.fonttype": 42, "axes.edgecolor": MUTED, "xtick.color": MUTED, "ytick.color": MUTED,
    })
    fig, ax = plt.subplots(figsize=(3.5, 2.3))
    xs = [r["ready_minus_tb"] for r in rows]
    lo, hi = min(xs) - 5, max(xs) + 5
    ax.plot([lo, 0, hi], [0, 0, hi], color=INK, lw=0.8, ls=(0, (4, 2)), zorder=1)
    ax.text(hi - 1, 9, "miss = waiting\nfor capacity only", color=INK, fontsize=6.0, ha="right", va="top")
    ax.axvline(0, color=MUTED, lw=0.5, zorder=0)
    ax.text(0.8, 24, "capacity ready\nat breach time", color=MUTED, fontsize=6.0, va="top")

    for d in (300, 90, 0):
        for ctl, mk in (("reactive", "o"), ("proactive", "^")):
            pts = [r for r in rows if r["onset_s"] == d and r["controller"] == ctl]
            ax.scatter([r["ready_minus_tb"] for r in pts], [r["onset_miss"] for r in pts],
                       s=22, marker=mk, linewidths=0.9, zorder=3,
                       facecolors=COL[d] if ctl == "proactive" else "white",
                       edgecolors=COL[d] if ctl == "reactive" else "white")
    # legends: colour = onset time, shape/fill = controller
    from matplotlib.lines import Line2D
    h1 = [Line2D([], [], marker="s", ls="", color=COL[d], markersize=5, label=LAB[d]) for d in (300, 90, 0)]
    h2 = [Line2D([], [], marker="o", ls="", markerfacecolor="white", markeredgecolor=MUTED,
                 markersize=4.5, label="Reactive"),
          Line2D([], [], marker="^", ls="", markerfacecolor=MUTED, markeredgecolor="white",
                 markersize=5.5, label="Proactive")]
    ax.legend(handles=h1 + h2, loc="upper left", frameon=False, ncol=1, handletextpad=0.3,
              borderaxespad=0.2, labelspacing=0.35)

    ax.set_xlim(lo, hi)
    ax.set_ylim(-2, 57)
    ax.set_xlabel("Capacity ready relative to breach time, $t_r - t_b$ (s)")
    ax.set_ylabel("Onset deadline-miss time (s)")
    ax.grid(axis="y", color=GRID, lw=0.5)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    ax.tick_params(length=2, width=0.5)
    fig.tight_layout()
    for ext in ("pdf", "png"):
        fig.savefig(os.path.join(a.out, f"fig_phase2_timing.{ext}"), dpi=300, bbox_inches="tight")
    print(f"\nwrote {a.out}/fig_phase2_timing.pdf/.png and phase2_timing.csv")


if __name__ == "__main__":
    main()
