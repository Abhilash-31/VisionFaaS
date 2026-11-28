#!/usr/bin/env python3
"""O6: replays the traffic patterns through the four policies' rules, offline (no cluster).

Used to choose the experiment's traffic settings before spending AWS time, and afterwards to
compare the measured results with what the rules alone predict.

Model (one pod per function; a request takes `service` seconds on a warm pod):
  * the pod is removed once it has been idle for the current idle time (KEDA cooldownPeriod),
    plus KEDA's polling (1 s); Policy B never removes it
  * a request that finds no pod starts one and waits `cold` seconds (activation + pod start)
  * Policies C and C2 recompute the idle time every 15 s from the arrivals so far, with the
    platform's own rules (ported from services/platform/src/policy.js)

  python3 bench/o6_sim.py                       (the default settings, 3 seeds per pattern)
  python3 bench/o6_sim.py --steady-gap 30 --duration 1200 --seeds 20
"""
from __future__ import annotations

import argparse
import math
import statistics

import o6_traffic as tr

CFG = {"alpha": 0.3, "margin": 1.5, "minS": 10, "maxS": 300, "minArrivals": 4, "minChange": 0.1, "intervalS": 15,
       "pctile": 0.95, "pctMargin": 1.1, "pctMinGaps": 8, "pctMaxGaps": 100}
POLICIES = ("A", "B", "C", "C2")


def ewma_gap(times, alpha, break_s):
    g = None
    for a, b in zip(times, times[1:]):
        gap = b - a
        g = None if gap > break_s else (gap if g is None else alpha * gap + (1 - alpha) * g)
    return g


def quantile(values, q):
    v = sorted(values)
    pos = (len(v) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return v[lo] + (v[hi] - v[lo]) * (pos - lo)


def decide_c(times, fallback, cfg=CFG):
    if len(times) < cfg["minArrivals"]:
        return fallback
    g = ewma_gap(times, cfg["alpha"], cfg["maxS"] / cfg["margin"])
    if g is None:
        return cfg["minS"]
    return max(cfg["minS"], min(cfg["maxS"], math.ceil(g * cfg["margin"])))


def decide_c2(times, fallback, cfg=CFG):
    gaps = [b - a for a, b in zip(times, times[1:])][-cfg["pctMaxGaps"]:]
    if len(gaps) < cfg["pctMinGaps"]:
        return fallback
    return max(cfg["minS"], min(cfg["maxS"], math.ceil(quantile(gaps, cfg["pctile"]) * cfg["pctMargin"])))


def simulate(times, policy, start_cooldown=60, cold=2.5, service=0.15, poll=1.0, tail=120.0, cfg=CFG, trace=None):
    """Returns per-request latencies, cold flags and pod-seconds over [0, last request + tail].
    If `trace` is a dict, it receives the pod intervals and the idle-time changes."""
    end = times[-1] + tail
    cooldown = start_cooldown
    applied = None
    pod_up_since = 0.0 if policy == "B" else None
    pod_seconds = 0.0
    busy_until = -1.0  # when the pod finishes its current work
    lat, colds = [], []
    next_tick = 0.0

    def controller(now, seen):
        nonlocal cooldown, applied
        if policy not in ("C", "C2"):
            return
        d = (decide_c if policy == "C" else decide_c2)(seen, start_cooldown, cfg)
        if applied is None or abs(d - cooldown) >= max(2, cfg["minChange"] * cooldown):
            cooldown, applied = d, d
            if trace is not None:
                trace.setdefault("cooldown", []).append((now, d))

    def maybe_remove(now):
        nonlocal pod_up_since, pod_seconds
        if policy == "B" or pod_up_since is None:
            return
        gone = max(busy_until, pod_up_since) + cooldown + poll / 2
        if gone <= now:
            pod_seconds += gone - pod_up_since
            if trace is not None:
                trace.setdefault("pods", []).append((pod_up_since, gone))
            pod_up_since = None

    for i, t in enumerate(times):
        while next_tick <= t:  # controller passes before this request; the pod may expire in between
            maybe_remove(next_tick)
            controller(next_tick, [x for x in times[:i]])
            next_tick += cfg["intervalS"]
        maybe_remove(t)
        is_cold = pod_up_since is None
        if is_cold:
            pod_up_since = t
            ready = t + cold
        else:
            ready = t
        start = max(ready, busy_until)
        busy_until = start + service
        lat.append(busy_until - t)
        colds.append(is_cold)
    while next_tick <= end:
        maybe_remove(next_tick)
        controller(next_tick, times)
        next_tick += cfg["intervalS"]
    maybe_remove(end)
    if pod_up_since is not None:
        pod_seconds += end - pod_up_since
        if trace is not None:
            trace.setdefault("pods", []).append((pod_up_since, end))
    return lat, colds, pod_seconds


def p95(v):
    return quantile(v, 0.95)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--duration", type=float, default=1200)
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--steady-gap", type=float, default=tr.DEFAULTS["steady"]["mean_gap"])
    ap.add_argument("--cold", type=float, default=2.5, help="seconds a request waits for a new pod")
    args = ap.parse_args()

    for pattern in tr.PATTERNS:
        params = {"mean_gap": args.steady_gap} if pattern == "steady" else {}
        rows = {p: [] for p in POLICIES}
        reqs = []
        for seed in range(1, args.seeds + 1):
            times = tr.schedule(pattern, args.duration, seed, **params)
            reqs.append(len(times))
            for p in POLICIES:
                lat, colds, pod_s = simulate(times, p, cold=args.cold)
                rows[p].append((sum(colds) / len(colds), p95(lat), statistics.mean(lat), pod_s))
        label = f"steady (mean gap {args.steady_gap:g} s)" if pattern == "steady" else "bursty"
        print(f"\n{label}: {args.seeds} runs of {args.duration:g} s, {statistics.mean(reqs):.0f} requests per run")
        print(f"{'policy':<8}{'cold %':>8}{'p95 latency':>13}{'mean latency':>14}{'pod-seconds':>13}")
        for p in POLICIES:
            r = rows[p]
            print(f"{p:<8}{100 * statistics.mean(x[0] for x in r):>7.1f}%{statistics.mean(x[1] for x in r):>12.2f}s"
                  f"{statistics.mean(x[2] for x in r):>13.2f}s{statistics.mean(x[3] for x in r):>13.0f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
