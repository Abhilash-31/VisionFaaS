#!/usr/bin/env python3
"""O6 evaluation: the keep-alive policies on steady and bursty traffic, several runs each.

Four copies of the YOLOX-Tiny detection function (python-onnx runtime, HTTP trigger), one per
policy, get exactly the same requests at the same moments:
  o6-a   Policy A   scale to zero, idle time 60 s
  o6-b   Policy B   warm pool (always at least one pod)
  o6-c   Policy C   adaptive: 1.5 x the predicted gap (EWMA), from O5
  o6-c2  Policy C2  adaptive: 1.1 x the 95th percentile of the recent gaps (added in O6)

Each run: wait until A, C and C2 have no pods and B has its warm pod, reset C's and C2's
request history, send the pattern's schedule (bench/o6_traffic.py, a fixed seed per run), then
keep measuring for --tail seconds. Every second it records each function's pods and idle time.

Per request: latency (sent until the result came back), and whether it waited for a pod start
(the pod that served it became ready after the request was queued; both times from the
cluster's clock). Per function and run: requests that waited for a pod start, latency
percentiles, and pod-seconds (pods existing x seconds, over the schedule plus the tail).

Run it ON the AWS instance (see docs/O6-runbook.md), so the latency is the platform's and not
the internet connection's:

  .venv/bin/python bench/o6_eval.py                      3 runs x steady and bursty (about 2.5 h)
  .venv/bin/python bench/o6_eval.py --quick              1 short run of each (about 15 min)
  .venv/bin/python bench/o6_eval.py --resume             continue the latest full experiment (skips finished runs)
  .venv/bin/python bench/o6_eval.py --out bench/results/o6-eval-<time>   continue that one

Results: bench/results/o6-eval-<time>/<pattern>-<run>/ (schedule.json, requests.csv,
timeline.csv, summary.json) and summary.json over all runs. Charts: bench/o6_report.py.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

import o6_traffic as tr
import vfbench as vf

D = vf.DEFAULTS
FUNCS = {"o6-a": "scale-to-zero", "o6-b": "warm-pool", "o6-c": "adaptive", "o6-c2": "adaptive-pct"}
LABEL = {"o6-a": "A scale to zero", "o6-b": "B warm pool", "o6-c": "C adaptive (EWMA)", "o6-c2": "C2 adaptive (p95)"}
ADAPTIVE = ("o6-c", "o6-c2")


# ------------------------------------------------------------------ platform
def api(method: str, path: str, body: dict | None = None):
    req = urllib.request.Request(f"{D['api_url']}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as res:
            return res.status, json.load(res)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def register(name: str, policy: str, cooldown: int) -> None:
    code = (vf.ROOT / "examples" / "detect" / "handler.py").read_text()
    code = re.sub(r'^MODEL = ".*"$', 'MODEL = "yolox_tiny"', code, count=1, flags=re.M)
    body = {"code": code, "runtime": "python-onnx", "memoryMb": 1024, "timeoutS": 60, "policy": policy,
            "cooldownS": cooldown, "maxReplicas": 10, "trigger": {"type": "http"}}
    status, fn = api("POST", "/api/functions", {"name": name, **body})
    if status == 409:
        status, fn = api("PUT", f"/api/functions/{name}", body)
    if status >= 300 or fn.get("status") != "ready":
        raise SystemExit(f"could not register {name}: HTTP {status} {fn}")


class Sampler(threading.Thread):
    """Once a second: each function's pods (existing / ready / wanted) and KEDA idle time."""

    def __init__(self, kube: vf.Kube, t0: float):
        super().__init__(daemon=True)
        self.kube, self.t0, self.rows, self.stop_flag = kube, t0, [], False

    def sample(self) -> dict:
        items = self.kube.json("get", "deployment,scaledobject", "-l", "app.kubernetes.io/managed-by=visionfaas-api")["items"]
        out = {}
        for it in items:
            fn = it["metadata"]["labels"].get("visionfaas.io/function")
            if fn not in FUNCS:
                continue
            row = out.setdefault(fn, {})
            if it["kind"] == "Deployment":
                st = it.get("status", {})
                row["desired"] = int(it["spec"].get("replicas") or 0)
                row["pods"] = int(st.get("replicas") or 0)
                row["ready"] = int(st.get("readyReplicas") or 0)
            else:
                row["cooldown"] = it["spec"].get("cooldownPeriod")
        return out

    def run(self):
        nxt = time.time()
        while not self.stop_flag:
            try:
                s = self.sample()
                t = round(time.time() - self.t0, 2)
                for fn, row in s.items():
                    self.rows.append({"t": t, "function": fn, **row})
            except Exception:
                pass
            nxt += 1.0
            time.sleep(max(0.0, nxt - time.time()))


def settle(kube: vf.Kube, redis, cooldown: int, timeout: float) -> None:
    """A, C, C2 at zero pods with their start idle time, B with its warm pod."""
    s = Sampler(kube, time.time())
    end = time.time() + timeout
    cleared = False
    while True:
        now = s.sample()
        zero = all(now.get(f, {}).get("pods", 1) == 0 and now.get(f, {}).get("desired", 1) == 0
                   for f in ("o6-a", "o6-c", "o6-c2"))
        if zero and not cleared:
            # A clean history for C and C2: the controller then falls back to the start value
            # (60 s) on its next pass, so every run starts the same way.
            redis.delete(*[k for f in ADAPTIVE for k in (f"arrivals:{f}", f"policy:{f}")])
            cleared = True
        reset = all(now.get(f, {}).get("cooldown") == cooldown for f in ADAPTIVE)
        if zero and cleared and reset and now.get("o6-b", {}).get("ready", 0) >= 1:
            return
        if time.time() > end:
            raise RuntimeError(f"functions did not settle within {timeout:.0f} s: {now}")
        time.sleep(3)


# ------------------------------------------------------------------ one run
def send_all(times: list[float], image: bytes, t0: float) -> list[dict]:
    rows, lock, threads = [], threading.Lock(), []

    def one(fn: str, i: int, sched: float):
        req = urllib.request.Request(f"{D['gateway_url']}/invoke/{fn}?wait=true", data=image, method="POST",
                                     headers={"content-type": "image/jpeg"})
        t_sent = time.time()
        row = {"function": fn, "i": i, "sched": sched, "sent": round(t_sent - t0, 3)}
        try:
            with urllib.request.urlopen(req, timeout=180) as res:
                body = json.load(res)
            t_recv = time.time()
            ts, st = body.get("timings") or {}, body.get("startup") or {}
            queued = float(ts["dequeued"]) - float(body.get("queue_wait_ms") or 0) / 1000 if "dequeued" in ts else None
            ready = st.get("ready")
            row.update({
                "latency_s": round(t_recv - t_sent, 4), "status": body.get("status"),
                "queue_wait_s": round(float(body.get("queue_wait_ms") or 0) / 1000, 4),
                "run_s": round(float(body.get("duration_ms") or 0) / 1000, 4),
                "first_job_on_pod": bool(body.get("cold")),
                # waited for a pod start: the pod that served it became ready after it was queued
                "waited_for_pod": bool(queued is not None and ready is not None and float(ready) > queued),
                "pod_ready_after_s": round(float(ready) - queued, 3) if queued is not None and ready is not None else None,
            })
        except Exception as e:  # noqa: BLE001 - recorded, counted as failed
            body = getattr(e, "read", lambda: b"")()
            row.update({"latency_s": round(time.time() - t_sent, 4), "status": "error", "error": f"{e} {body[:200]!r}"[:300]})
        with lock:
            rows.append(row)

    for i, sched in enumerate(times):
        time.sleep(max(0.0, t0 + sched - time.time()))
        for fn in FUNCS:
            th = threading.Thread(target=one, args=(fn, i, sched), daemon=True)
            th.start()
            threads.append(th)
    for th in threads:
        th.join(240)
    return rows


def pct(values: list[float], q: float):
    if not values:
        return None
    v = sorted(values)
    pos = (len(v) - 1) * q
    lo, hi = int(pos), min(len(v) - 1, int(pos) + 1)
    return round(v[lo] + (v[hi] - v[lo]) * (pos - lo), 4)


def summarize(requests: list[dict], timeline: list[dict], window: float) -> dict:
    out = {}
    for fn in FUNCS:
        reqs = [r for r in requests if r["function"] == fn]
        ok = [r for r in reqs if r.get("status") == "ok"]
        lat = [r["latency_s"] for r in ok]
        waited = sum(1 for r in ok if r.get("waited_for_pod"))
        rows = sorted((r for r in timeline if r["function"] == fn and r["t"] <= window), key=lambda r: r["t"])
        pod_s = 0.0
        for a, b in zip(rows, rows[1:]):  # pods existing x seconds (step: value holds until the next sample)
            pod_s += a.get("pods", 0) * (b["t"] - a["t"])
        if rows:
            pod_s += rows[-1].get("pods", 0) * max(0.0, window - rows[-1]["t"])
            pod_s += rows[0].get("pods", 0) * rows[0]["t"]
        busy = sum(r.get("run_s") or 0 for r in ok)
        cds = [r["cooldown"] for r in rows if r.get("cooldown") is not None]
        out[fn] = {
            "policy": FUNCS[fn], "requests": len(reqs), "failed": len(reqs) - len(ok),
            "waited_for_pod": waited, "waited_share": round(waited / len(ok), 4) if ok else None,
            "latency_mean_s": round(statistics.mean(lat), 4) if lat else None,
            "latency_p50_s": pct(lat, 0.5), "latency_p95_s": pct(lat, 0.95), "latency_p99_s": pct(lat, 0.99),
            "latency_max_s": max(lat) if lat else None,
            "pod_seconds": round(pod_s, 1), "busy_seconds": round(busy, 1), "idle_pod_seconds": round(pod_s - busy, 1),
            "max_pods": max((r.get("pods", 0) for r in rows), default=0),
            "idle_time_min_s": min(cds) if cds else None, "idle_time_max_s": max(cds) if cds else None,
        }
    return out


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def one_run(kube, redis, image: bytes, pattern: str, seed: int, args, out: Path) -> dict:
    params = {"mean_gap": args.steady_gap} if pattern == "steady" else {}
    times = tr.schedule(pattern, args.duration, seed, **params)
    desc = tr.describe(times)
    print(f"\n== {out.name}: {pattern}, seed {seed}, {desc['requests']} requests over {args.duration:.0f} s "
          f"(gaps 12-60 s: {desc['gaps_12_60_s']}, over 60 s: {desc['gaps_over_60_s']})", flush=True)
    print("   settling (A, C, C2 at zero pods; B warm) ...", flush=True)
    settle(kube, redis, args.cooldown, args.cooldown + 600)
    t0 = time.time()
    sampler = Sampler(kube, t0)
    sampler.start()
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    requests = send_all(times, image, t0)
    window = args.duration + args.tail
    print(f"   traffic done at +{time.time() - t0:.0f} s; measuring until +{window:.0f} s ...", flush=True)
    time.sleep(max(0.0, t0 + window - time.time()))
    sampler.stop_flag = True
    sampler.join(5)
    summary = summarize(requests, sampler.rows, window)
    out.mkdir(parents=True, exist_ok=True)
    (out / "schedule.json").write_text(json.dumps({"pattern": pattern, "seed": seed, "params": params,
                                                   "duration_s": args.duration, "times": times, **desc}, indent=1))
    write_csv(out / "requests.csv", sorted(requests, key=lambda r: (r["function"], r["i"])),
              ["function", "i", "sched", "sent", "latency_s", "status", "waited_for_pod", "first_job_on_pod",
               "pod_ready_after_s", "queue_wait_s", "run_s", "error"])
    write_csv(out / "timeline.csv", sampler.rows, ["t", "function", "desired", "pods", "ready", "cooldown"])
    run = {"pattern": pattern, "seed": seed, "started": started, "duration_s": args.duration, "tail_s": args.tail,
           "window_s": window, "schedule": desc, "functions": summary}
    (out / "summary.json").write_text(json.dumps(run, indent=2))
    print_table(summary)
    return run


def print_table(summary: dict) -> None:
    print(f"   {'policy':<20}{'requests':>9}{'failed':>7}{'waited':>8}{'p50':>8}{'p95':>8}{'p99':>8}{'pod-s':>8}{'idle':>8}")
    for fn, s in summary.items():
        f = lambda v: "-" if v is None else f"{v:.2f}"
        print(f"   {LABEL[fn]:<20}{s['requests']:>9}{s['failed']:>7}{s['waited_for_pod']:>8}{f(s['latency_p50_s']):>8}"
              f"{f(s['latency_p95_s']):>8}{f(s['latency_p99_s']):>8}{s['pod_seconds']:>8.0f}{s['idle_time_min_s'] or '-':>8}", flush=True)


# ------------------------------------------------------------------ all runs
def aggregate(runs: list[dict]) -> dict:
    agg = {}
    for pattern in tr.PATTERNS:
        rs = [r for r in runs if r["pattern"] == pattern]
        if not rs:
            continue
        agg[pattern] = {"runs": len(rs), "functions": {}}
        for fn in FUNCS:
            vals = [r["functions"][fn] for r in rs]
            entry = {}
            for k in ("waited_share", "latency_mean_s", "latency_p50_s", "latency_p95_s", "latency_p99_s", "pod_seconds",
                      "idle_pod_seconds"):
                xs = [v[k] for v in vals if v[k] is not None]
                entry[k] = {"mean": round(statistics.mean(xs), 4) if xs else None,
                            "sd": round(statistics.stdev(xs), 4) if len(xs) > 1 else None}
            entry["requests"] = sum(v["requests"] for v in vals)
            entry["failed"] = sum(v["failed"] for v in vals)
            entry["waited_for_pod"] = sum(v["waited_for_pod"] for v in vals)
            agg[pattern]["functions"][fn] = entry
    return agg


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--patterns", default="steady,bursty")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--duration", type=float, default=1200, help="seconds of traffic per run (default 1200)")
    ap.add_argument("--tail", type=float, default=120, help="seconds measured after the schedule ends (default 120)")
    ap.add_argument("--steady-gap", type=float, default=20, help="steady: average seconds between requests")
    ap.add_argument("--cooldown", type=int, default=60, help="A's idle time, and C's and C2's start value")
    ap.add_argument("--first-seed", type=int, default=1)
    ap.add_argument("--quick", action="store_true", help="1 run of 4 minutes per pattern (a trial of the setup)")
    ap.add_argument("--out", help="results folder (an existing one resumes, skipping finished runs)")
    ap.add_argument("--resume", action="store_true", help="continue the most recent full (not --quick) experiment")
    ap.add_argument("--image", default=str(vf.ROOT / "bench" / "data" / "dog.jpg"))
    args = ap.parse_args()
    if args.quick:
        args.runs, args.duration, args.tail = 1, 240, 60
    patterns = [p.strip() for p in args.patterns.split(",") if p.strip()]
    if any(p not in tr.PATTERNS for p in patterns):
        raise SystemExit(f"patterns: choose from {', '.join(tr.PATTERNS)}")

    if args.resume and not args.out:
        full = [d for d in sorted((vf.ROOT / "bench" / "results").glob("o6-eval-*"))
                if (d / "config.json").exists() and not json.loads((d / "config.json").read_text()).get("quick")]
        if not full:
            raise SystemExit("--resume: no earlier full experiment in bench/results/")
        args.out = str(full[-1])
        print(f"resuming {args.out}", flush=True)
    out = Path(args.out) if args.out else vf.results_dir("o6-eval")
    out.mkdir(parents=True, exist_ok=True)
    kube = vf.Kube(D["context"], D["namespace"])
    redis = vf.redis_client(D["redis_host"], D["redis_port"])
    image = Path(args.image).read_bytes()
    print(f"O6: {args.runs} run(s) x {', '.join(patterns)}, {args.duration:.0f} s each; results in {out}", flush=True)
    print("registering o6-a (A), o6-b (B), o6-c (C), o6-c2 (C2): YOLOX-Tiny, HTTP trigger ...", flush=True)
    for name, policy in FUNCS.items():
        register(name, policy, args.cooldown)
    (out / "config.json").write_text(json.dumps({**vars(args), "functions": FUNCS,
                                                 "versions": vf.tool_versions(kube)}, indent=2, default=str))

    runs = []
    for k in range(args.runs):
        for pattern in patterns:  # alternate patterns, so a slow drift affects both alike
            seed = args.first_seed + k
            run_dir = out / f"{pattern}-{k + 1}"
            if (run_dir / "summary.json").exists():
                print(f"\n== {run_dir.name}: already done, skipped", flush=True)
                runs.append(json.loads((run_dir / "summary.json").read_text()))
                continue
            for attempt in (1, 2):
                try:
                    runs.append(one_run(kube, redis, image, pattern, seed, args, run_dir))
                    break
                except Exception:  # noqa: BLE001 - one retry, then carry on with the next run
                    traceback.print_exc()
                    print(f"   run failed (attempt {attempt})", flush=True)
            (out / "summary.json").write_text(json.dumps({"runs": len(runs), "aggregate": aggregate(runs)}, indent=2))

    agg = aggregate(runs)
    (out / "summary.json").write_text(json.dumps({"runs": len(runs), "aggregate": agg}, indent=2))
    print("\n== all runs (mean over runs; waited = share of requests that waited for a pod start)")
    for pattern, a in agg.items():
        print(f"\n{pattern} ({a['runs']} runs)")
        print(f"   {'policy':<20}{'waited':>9}{'mean':>8}{'p95':>8}{'p99':>8}{'pod-s':>8}")
        for fn, e in a["functions"].items():
            m = lambda k, d=2: "-" if e[k]["mean"] is None else f"{e[k]['mean']:.{d}f}"
            share = e["waited_share"]["mean"]
            print(f"   {LABEL[fn]:<20}{(100 * share if share is not None else 0):>8.1f}%{m('latency_mean_s'):>8}"
                  f"{m('latency_p95_s'):>8}{m('latency_p99_s'):>8}{m('pod_seconds', 0):>8}")
    print(f"\nsaved to {out}")
    print("DONE", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
