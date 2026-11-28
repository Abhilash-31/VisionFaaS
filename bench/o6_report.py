#!/usr/bin/env python3
"""O6: tables and charts from a results folder of bench/o6_eval.py.

  python3 bench/o6_report.py bench/results/o6-eval-<time>
  python3 bench/o6_report.py bench/results/o6-eval-<time> --img docs/img --prefix o6

Writes <folder>/report.md (the tables) and three charts:
  <prefix>-tradeoff.png   requests that waited for a pod start vs pod-seconds, per policy and run
  <prefix>-latency.png    latency p50 / p95 / p99 per policy (all runs pooled)
  <prefix>-timeline.png   one bursty run: pods per policy and the adaptive idle times
  <prefix>-frontier.png   the measured policies against Policy A with other fixed idle times,
                          replayed on the same schedules with bench/o6_sim.py
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import matplotlib.ticker  # noqa: E402,F401
from matplotlib import font_manager as fm  # noqa: E402

FUNCS = ["o6-a", "o6-b", "o6-c", "o6-c2"]
NAME = {"o6-a": "A  scale to zero", "o6-b": "B  warm pool", "o6-c": "C  adaptive (EWMA)", "o6-c2": "C2 adaptive (p95)"}
SHORT = {"o6-a": "A", "o6-b": "B", "o6-c": "C", "o6-c2": "C2"}
COLOR = {"o6-a": "#2a78d6", "o6-b": "#eb6834", "o6-c": "#1baf7a", "o6-c2": "#eda100"}  # validated categorical slots 1-4
BG, INK, INK2, GRID, SHADE, MUTED = "#fcfcfb", "#0b0b0b", "#52514e", "#e6e5e1", "#efeeea", "#8a8984"
LABEL_OFFSET = {"o6-a": (8, 6), "o6-b": (8, 6), "o6-c": (8, 6), "o6-c2": (-24, -16)}
PATTERN_TITLE = {"steady": "Steady traffic (random, one request every 20 s on average)",
                 "bursty": "Bursty traffic (bursts of 5-15 requests, pauses of 10-240 s)"}


def style() -> None:
    for f in fm.findSystemFonts():
        if "Inter" in f:
            fm.fontManager.addfont(f)
    plt.rcParams.update({"font.family": ["Inter", "DejaVu Sans"], "font.size": 10.5, "axes.edgecolor": MUTED,
                         "axes.labelcolor": INK2, "xtick.color": INK2, "ytick.color": INK2, "axes.titlesize": 11.5,
                         "axes.titlelocation": "left", "axes.titlecolor": INK, "figure.facecolor": BG, "axes.facecolor": BG})


def axes_clean(ax, grid="y"):
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    ax.grid(axis=grid, color=GRID, lw=0.8)
    ax.set_axisbelow(True)


def load(folder: Path) -> list[dict]:
    runs = []
    for d in sorted(p for p in folder.iterdir() if p.is_dir() and (p / "summary.json").exists()):
        run = json.loads((d / "summary.json").read_text())
        with open(d / "requests.csv") as fh:
            run["requests"] = list(csv.DictReader(fh))
        with open(d / "timeline.csv") as fh:
            run["timeline"] = list(csv.DictReader(fh))
        run["name"] = d.name
        runs.append(run)
    return runs


def pooled_latency(runs: list[dict], pattern: str, fn: str) -> list[float]:
    return [float(r["latency_s"]) for run in runs if run["pattern"] == pattern
            for r in run["requests"] if r["function"] == fn and r["status"] == "ok"]


def quantile(v: list[float], q: float) -> float:
    v = sorted(v)
    pos = (len(v) - 1) * q
    lo = int(pos)
    hi = min(len(v) - 1, lo + 1)
    return v[lo] + (v[hi] - v[lo]) * (pos - lo)


# -------------------------------------------------------------------- tables
def tables(runs: list[dict]) -> str:
    out = []
    for pattern in ("steady", "bursty"):
        rs = [r for r in runs if r["pattern"] == pattern]
        if not rs:
            continue
        nreq = [r["schedule"]["requests"] for r in rs]
        out.append(f"### {pattern.capitalize()} traffic: {len(rs)} runs, {sum(nreq)} requests per policy "
                   f"({', '.join(map(str, nreq))})\n")
        out.append("| Policy | Waited for a pod start | Mean latency | p50 | p95 | p99 | Pod-seconds per run | Idle pod-seconds per run | Failed |")
        out.append("|---|---|---|---|---|---|---|---|---|")
        for fn in FUNCS:
            vals = [r["functions"][fn] for r in rs]
            waited = sum(v["waited_for_pod"] for v in vals)
            ok = sum(v["requests"] - v["failed"] for v in vals)
            lat = pooled_latency(runs, pattern, fn)
            pod = [v["pod_seconds"] for v in vals]
            idle = [v["idle_pod_seconds"] for v in vals]
            sd = lambda xs: f" ± {statistics.stdev(xs):.0f}" if len(xs) > 1 else ""
            out.append(f"| {NAME[fn]} | {waited} / {ok} ({100 * waited / ok:.1f}%) | {statistics.mean(lat):.3f} s | "
                       f"{quantile(lat, .5):.3f} s | {quantile(lat, .95):.3f} s | {quantile(lat, .99):.3f} s | "
                       f"{statistics.mean(pod):.0f}{sd(pod)} | {statistics.mean(idle):.0f}{sd(idle)} | "
                       f"{sum(v['failed'] for v in vals)} |")
        out.append("")
        out.append("Per run (waited for a pod start / pod-seconds):\n")
        out.append("| Run | Requests | " + " | ".join(SHORT[f] for f in FUNCS) + " |")
        out.append("|---|---|" + "---|" * len(FUNCS))
        for r in rs:
            cells = [f"{r['functions'][f]['waited_for_pod']} / {r['functions'][f]['pod_seconds']:.0f}" for f in FUNCS]
            out.append(f"| {r['name']} (seed {r['seed']}) | {r['schedule']['requests']} | " + " | ".join(cells) + " |")
        out.append("")
    return "\n".join(out)


# -------------------------------------------------------------------- charts
def chart_tradeoff(runs: list[dict], path: Path) -> None:
    pats = [p for p in ("steady", "bursty") if any(r["pattern"] == p for r in runs)]
    fig, axes = plt.subplots(1, len(pats), figsize=(5.4 * len(pats), 4.6), squeeze=False)
    for ax, pattern in zip(axes[0], pats):
        rs = [r for r in runs if r["pattern"] == pattern]
        for fn in FUNCS:
            xs = [r["functions"][fn]["pod_seconds"] for r in rs]
            ys = [100 * (r["functions"][fn]["waited_share"] or 0) for r in rs]
            ax.scatter(xs, ys, s=26, color=COLOR[fn], alpha=0.45, linewidths=0, zorder=3)
            mx, my = statistics.mean(xs), statistics.mean(ys)
            ax.scatter([mx], [my], s=90, color=COLOR[fn], edgecolors=BG, linewidths=2, zorder=4)
            ax.annotate(SHORT[fn], (mx, my), xytext=LABEL_OFFSET[fn], textcoords="offset points", fontsize=10.5, color=INK,
                        fontweight="bold", zorder=5)
        ax.set_title(pattern.capitalize() + " traffic")
        ax.set_xlabel("pod-seconds per run (machine time used)")
        ax.set_ylim(bottom=-1)
        ax.set_xlim(left=0)
        axes_clean(ax, "both")
    axes[0][0].set_ylabel("requests that waited for a pod start (%)")
    handles = [plt.Line2D([], [], marker="o", ls="", color=COLOR[f], ms=8, label=NAME[f]) for f in FUNCS]
    handles.append(plt.Line2D([], [], marker="o", ls="", color=MUTED, alpha=0.45, ms=5, label="one run (large dot: mean)"))
    fig.legend(handles=handles, loc="lower center", ncol=5, frameon=False, fontsize=9.5, bbox_to_anchor=(0.5, -0.06))
    fig.text(0.01, 1.0, "Lower left is better: fewer waits, less machine time", fontsize=10, color=INK2, va="bottom")
    fig.tight_layout()
    fig.savefig(path, dpi=170, bbox_inches="tight")
    plt.close(fig)


def chart_latency(runs: list[dict], path: Path) -> None:
    pats = [p for p in ("steady", "bursty") if any(r["pattern"] == p for r in runs)]
    fig, axes = plt.subplots(1, len(pats), figsize=(5.4 * len(pats), 3.6), squeeze=False, sharex=True)
    marks = (("p50", 0.5, "o"), ("p95", 0.95, "D"), ("p99", 0.99, "s"))
    for ax, pattern in zip(axes[0], pats):
        for row, fn in enumerate(reversed(FUNCS)):
            lat = pooled_latency(runs, pattern, fn)
            vals = [quantile(lat, q) for _, q, _ in marks]
            ax.plot([vals[0], vals[-1]], [row, row], color=COLOR[fn], lw=2, alpha=0.5, zorder=2)
            for (lab, _, m), v in zip(marks, vals):
                ax.plot([v], [row], marker=m, ms=8, color=COLOR[fn], mec=BG, mew=1.5, zorder=3, ls="")
            ax.annotate(f"{vals[1]:.2f} s", (vals[1], row), xytext=(0, 9), textcoords="offset points", ha="center",
                        fontsize=8.5, color=INK2)
        ax.set_yticks(range(len(FUNCS)))
        ax.set_yticklabels([SHORT[f] for f in reversed(FUNCS)])
        ax.set_xscale("log")
        ax.set_xticks([0.1, 0.2, 0.5, 1, 2, 5])
        ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:g}"))
        ax.xaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
        ax.set_title(pattern.capitalize() + " traffic")
        ax.set_xlabel("request latency, s (log scale)")
        ax.set_ylim(-0.6, len(FUNCS) - 0.3)
        axes_clean(ax, "x")
    handles = [plt.Line2D([], [], marker=m, ls="", color=MUTED, ms=7, label=lab) for lab, _, m in marks]
    fig.legend(handles=handles, loc="lower center", ncol=3, frameon=False, fontsize=9.5, bbox_to_anchor=(0.5, -0.08))
    fig.tight_layout()
    fig.savefig(path, dpi=170, bbox_inches="tight")
    plt.close(fig)


def chart_timeline(run: dict, path: Path) -> None:
    tl, reqs = run["timeline"], run["requests"]
    sched = sorted({float(r["sched"]) for r in reqs})
    end = run["window_s"]
    last = run["duration_s"]
    fig, axes = plt.subplots(len(FUNCS) + 1, 1, figsize=(10, 9), sharex=True,
                             gridspec_kw={"height_ratios": [1] * len(FUNCS) + [1.3], "hspace": 0.5})
    for ax, fn in zip(axes, FUNCS):
        rows = sorted((r for r in tl if r["function"] == fn), key=lambda r: float(r["t"]))
        t = [0.0] + [float(r["t"]) for r in rows]
        pods = [int(rows[0]["pods"] or 0)] + [int(r["pods"] or 0) for r in rows]
        ax.step(t, pods, where="post", color=COLOR[fn], lw=2, zorder=3)
        ax.fill_between(t, pods, step="post", color=COLOR[fn], alpha=0.15, zorder=2)
        waited = [float(r["sched"]) for r in reqs if r["function"] == fn and r.get("waited_for_pod") == "True"
                  and r.get("first_job_on_pod") == "True"]
        top = max(2, max(pods) + 1)
        ax.plot(sched, [top - 0.35] * len(sched), "|", color=MUTED, ms=6, zorder=3)
        ax.plot(waited, [top - 0.35] * len(waited), "v", color=INK, ms=6, zorder=4)
        ax.set_ylim(0, top)
        ax.set_yticks(range(0, top, max(1, top // 3)))
        w = run["functions"][fn]
        ax.set_title(f"{NAME[fn]}   ·   waited for a pod start: {w['waited_for_pod']} of {w['requests']}   ·   "
                     f"{w['pod_seconds']:.0f} pod-seconds", fontsize=10.5)
        ax.set_ylabel("pods")
        axes_clean(ax)
    ax = axes[-1]
    for fn in ("o6-a", "o6-c", "o6-c2"):
        rows = sorted((r for r in tl if r["function"] == fn and r["cooldown"]), key=lambda r: float(r["t"]))
        if rows:
            ax.step([0.0] + [float(r["t"]) for r in rows], [int(rows[0]["cooldown"])] + [int(r["cooldown"]) for r in rows],
                    where="post", color=COLOR[fn], lw=2, ls="--" if fn == "o6-a" else "-", label=NAME[fn])
    ax.set_title("Idle time before scale to zero (KEDA cooldownPeriod)", fontsize=10.5)
    ax.set_ylabel("seconds")
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.42), frameon=False, fontsize=9, ncol=3)
    axes_clean(ax)
    ax.set_xlim(0, end)
    ax.set_xlabel("seconds from the start of the run   (| request   ▼ request that started a pod and waited for it)")
    for a in axes:
        a.axvspan(last, end, color=SHADE, zorder=0)
    fig.savefig(path, dpi=160, bbox_inches="tight")
    plt.close(fig)


def pod_starts(run: dict, fn: str) -> int:
    """Requests that started a pod and waited for it (one per scale-from-zero)."""
    return sum(1 for r in run["requests"] if r["function"] == fn and r.get("waited_for_pod") == "True"
               and r.get("first_job_on_pod") == "True")


IDLES = (10, 15, 20, 30, 45, 60, 90, 120, 180, 300)


def chart_frontier(runs: list[dict], folder: Path, path: Path) -> list[str]:
    import o6_sim as sim

    pats = [p for p in ("steady", "bursty") if any(r["pattern"] == p for r in runs)]
    fig, axes = plt.subplots(1, len(pats), figsize=(5.4 * len(pats), 4.6), squeeze=False)
    notes = []
    for ax, pattern in zip(axes[0], pats):
        rs = [r for r in runs if r["pattern"] == pattern]
        scheds = [json.loads((folder / r["name"] / "schedule.json").read_text())["times"] for r in rs]
        n = sum(len(t) for t in scheds)
        xs, ys = [], []
        for idle in IDLES:
            starts = pod_s = 0.0
            for times in scheds:
                _, colds, ps = sim.simulate(times, "A", start_cooldown=idle, tail=rs[0]["tail_s"])
                starts += sum(colds)
                pod_s += ps
            xs.append(pod_s / len(scheds))
            ys.append(100 * starts / n)
            notes.append(f"{pattern} A idle {idle} s (simulated): {ys[-1]:.1f} pod starts per 100 requests, {xs[-1]:.0f} pod-s per run")
        ax.plot(xs, ys, color=MUTED, lw=1.5, marker="o", ms=4, zorder=2)
        for x, y, idle in zip(xs, ys, IDLES):
            if idle in ((10, 20, 30, 60) if pattern == "steady" else (10, 20, 30, 60, 120, 300)):
                ax.annotate(f"{idle} s", (x, y), xytext=(-4, 6), textcoords="offset points", ha="right", fontsize=8.5, color=INK2)
        for fn in FUNCS:
            x = statistics.mean(r["functions"][fn]["pod_seconds"] for r in rs)
            y = 100 * sum(pod_starts(r, fn) for r in rs) / n
            ax.scatter([x], [y], s=90, color=COLOR[fn], edgecolors=BG, linewidths=2, zorder=4)
            ax.annotate(SHORT[fn], (x, y), xytext=LABEL_OFFSET[fn], textcoords="offset points", fontsize=10.5, color=INK,
                        fontweight="bold", zorder=5)
        ax.set_title(pattern.capitalize() + " traffic")
        ax.set_xlabel("pod-seconds per run (machine time used)")
        ax.set_xlim(left=0)
        ax.set_ylim(bottom=-1)
        axes_clean(ax, "both")
    axes[0][0].set_ylabel("pod starts per 100 requests")
    handles = [plt.Line2D([], [], marker="o", ls="", color=COLOR[f], ms=8, label=NAME[f] + " (measured)") for f in FUNCS]
    handles.append(plt.Line2D([], [], marker="o", color=MUTED, ms=4, label="A with other idle times (simulated)"))
    fig.legend(handles=handles, loc="lower center", ncol=3, frameon=False, fontsize=9.5, bbox_to_anchor=(0.5, -0.12))
    fig.tight_layout()
    fig.savefig(path, dpi=170, bbox_inches="tight")
    plt.close(fig)
    return notes


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder")
    ap.add_argument("--img", help="folder for the charts (default: the results folder)")
    ap.add_argument("--prefix", default="o6")
    ap.add_argument("--timeline-run", help="run to draw in the timeline (default: the first bursty run)")
    args = ap.parse_args()
    folder = Path(args.folder)
    runs = load(folder)
    if not runs:
        raise SystemExit(f"no finished runs in {folder}")
    style()
    img = Path(args.img) if args.img else folder
    img.mkdir(parents=True, exist_ok=True)
    md = tables(runs)
    (folder / "report.md").write_text(md + "\n")
    print(md)
    chart_tradeoff(runs, img / f"{args.prefix}-tradeoff.png")
    chart_latency(runs, img / f"{args.prefix}-latency.png")
    pick = [r for r in runs if (r["name"] == args.timeline_run if args.timeline_run else r["pattern"] == "bursty")]
    if pick:
        chart_timeline(pick[0], img / f"{args.prefix}-timeline.png")
    for line in chart_frontier(runs, folder, img / f"{args.prefix}-frontier.png"):
        print(line)
    print(f"charts in {img}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
