"""O6 traffic patterns: reproducible request schedules (seconds from the start of a run).

  steady  random arrivals at a constant average rate (a Poisson process): the gaps between
          requests are exponentially distributed around --mean-gap.
  bursty  bursts of 5-15 requests about 2 s apart, separated by quiet periods of 10 to 240 s
          (log-uniform, so short, medium and long pauses are all common). Pauses between 12 s
          and 60 s are where Policy A (60 s idle time) and the adaptive policies differ.

The same seed always gives the same schedule, and every policy in a run gets the same one.
"""
from __future__ import annotations

import math
import random

PATTERNS = ("steady", "bursty")
DEFAULTS = {
    "steady": {"mean_gap": 20.0},
    "bursty": {"burst_min": 5, "burst_max": 15, "burst_gap": 2.0, "pause_min": 10.0, "pause_max": 240.0},
}


def steady(duration: float, rng: random.Random, mean_gap: float = 20.0) -> list[float]:
    times, t = [], 0.0
    while True:
        times.append(round(t, 3))
        t += rng.expovariate(1.0 / mean_gap)
        if t >= duration:
            return times


def bursty(duration: float, rng: random.Random, burst_min: int = 5, burst_max: int = 15, burst_gap: float = 2.0,
           pause_min: float = 10.0, pause_max: float = 240.0) -> list[float]:
    times, t = [], 0.0
    while t < duration:
        for i in range(rng.randint(burst_min, burst_max)):
            if i:
                t += rng.expovariate(1.0 / burst_gap)
            if t >= duration:
                return times
            times.append(round(t, 3))
        t += math.exp(rng.uniform(math.log(pause_min), math.log(pause_max)))
    return times


def schedule(pattern: str, duration: float, seed: int, **params) -> list[float]:
    rng = random.Random(f"{pattern}-{seed}")
    kw = {**DEFAULTS[pattern], **params}
    return steady(duration, rng, **kw) if pattern == "steady" else bursty(duration, rng, **kw)


def describe(times: list[float]) -> dict:
    gaps = sorted(b - a for a, b in zip(times, times[1:]))
    q = lambda p: gaps[min(len(gaps) - 1, int(p * len(gaps)))] if gaps else None
    return {"requests": len(times), "gap_median_s": q(0.5), "gap_p90_s": q(0.9), "gap_max_s": gaps[-1] if gaps else None,
            "gaps_12_60_s": sum(1 for g in gaps if 12 < g <= 60), "gaps_over_60_s": sum(1 for g in gaps if g > 60)}
