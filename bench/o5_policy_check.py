#!/usr/bin/env python3
"""O5 check: the three keep-alive policies side by side on the same traffic.

Registers (or updates) three copies of the thumbnail function with an HTTP trigger:
  pol-a  Policy A, scale to zero, fixed cooldown 60 s
  pol-b  Policy B, warm pool (always at least one pod)
  pol-c  Policy C, adaptive keep-alive (starts at 60 s; the controller sets the idle time)

Then sends the same traffic to all three at once: one request every --interval seconds for
--duration seconds, stops, and watches for --watch seconds. Every second it records each
function's pods and the idle time (cooldownPeriod) KEDA is using.

Checks:
  A  one cold start (the first request); 0 pods about 60 s after the last request
  B  no cold start; still one pod at the end
  C  one cold start; the idle time follows the traffic (1.5 x the interval, at least 10 s);
     0 pods about that long after the last request, i.e. much sooner than A

  .venv/bin/python bench/o5_policy_check.py
  .venv/bin/python bench/o5_policy_check.py --interval 20     (C should settle at 30 s)

Results: bench/results/o5-policies-<time>/ (timeline.csv, requests.csv, summary.json)
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import threading
import time
import urllib.error
import urllib.request

import vfbench as vf
from o1_uploads import make_jpeg

D = vf.DEFAULTS
FUNCS = {"pol-a": "scale-to-zero", "pol-b": "warm-pool", "pol-c": "adaptive"}
LABEL = {"pol-a": "A scale to zero", "pol-b": "B warm pool", "pol-c": "C adaptive"}


def api(method: str, path: str, body: dict | None = None):
    req = urllib.request.Request(f"{D['api_url']}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            return res.status, json.load(res)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def register(name: str, policy: str, cooldown: int) -> dict:
    code = (vf.ROOT / "examples" / "thumbnail" / "handler.py").read_text()
    body = {"code": code, "runtime": "python", "memoryMb": 256, "timeoutS": 30, "policy": policy,
            "cooldownS": cooldown, "maxReplicas": 10, "trigger": {"type": "http"}}
    status, fn = api("POST", "/api/functions", {"name": name, **body})
    if status == 409:
        status, fn = api("PUT", f"/api/functions/{name}", body)
    if status >= 300 or fn.get("status") != "ready":
        raise SystemExit(f"could not register {name}: HTTP {status} {fn}")
    return fn


class Sampler(threading.Thread):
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
                row["desired"] = int(it["spec"].get("replicas") or 0)
                row["ready"] = int(it.get("status", {}).get("readyReplicas") or 0)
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--interval", type=float, default=8, help="seconds between requests (default 8)")
    ap.add_argument("--duration", type=float, default=120, help="seconds of traffic (default 120)")
    ap.add_argument("--watch", type=float, default=100, help="seconds to watch after the last request")
    ap.add_argument("--cooldown", type=int, default=60, help="A's cooldown and C's start value")
    args = ap.parse_args()

    kube = vf.Kube(D["context"], D["namespace"])
    print("registering pol-a (A), pol-b (B), pol-c (C) ...")
    for name, policy in FUNCS.items():
        register(name, policy, args.cooldown)

    print("waiting until pol-a and pol-c have no pods and pol-b has its warm pod ...")
    s = Sampler(kube, time.time())

    def settled():
        now = s.sample()
        return (now.get("pol-a", {}).get("desired") == 0 and now.get("pol-c", {}).get("desired") == 0
                and now.get("pol-b", {}).get("ready", 0) >= 1)

    end = time.time() + args.cooldown + 240
    while not settled():
        if time.time() > end:
            print("the functions did not settle; is something else sending them requests?")
            return 1
        time.sleep(3)

    # Start Policy C from a clean history, so earlier runs' requests (and the pause since
    # them) don't change what this run measures. Arrivals are kept for an hour otherwise.
    r = vf.redis_client(D["redis_host"], D["redis_port"])
    r.delete("arrivals:pol-c", "policy:pol-c")

    image = make_jpeg(0.3, 5)
    t0 = time.time()
    sampler = Sampler(kube, t0)
    sampler.start()
    requests: list[dict] = []
    lock = threading.Lock()

    def one(fn: str, i: int):
        req = urllib.request.Request(f"{D['gateway_url']}/invoke/{fn}?wait=true", data=image, method="POST",
                                     headers={"content-type": "image/jpeg"})
        t_sent = time.time()
        try:
            with urllib.request.urlopen(req, timeout=180) as res:
                body = json.load(res)
            t_recv = time.time()
            # A cold start = the job waited for a pod that started after the job was queued. (The
            # runtime's own "cold" flag marks a pod's first job, which for Policy B's warm pod
            # is not a cold start.) Both times come from the cluster's clock: comparing the pod's
            # start with this machine's clock missed a cold start on AWS, where the two clocks
            # differ by a second or more.
            started = (body.get("startup") or {}).get("process_start") or 0
            timings = body.get("timings") or {}
            if timings.get("dequeued") is not None and body.get("queue_wait_ms") is not None:
                queued = float(timings["dequeued"]) - float(body["queue_wait_ms"]) / 1000
            else:
                queued = t_sent
            row = {"function": fn, "i": i, "sent": round(t_sent - t0, 3), "latency_s": round(t_recv - t_sent, 3),
                   "status": body.get("status"), "cold": bool(body.get("cold")) and started > queued - 1,
                   "pod_age_s": round(queued - started, 2) if started else None}
            if timings.get("done") is not None:  # cluster clock minus this machine's clock lies in this range
                row["clock_offset_s"] = (float(timings["done"]) - t_recv, float(timings["done"]) - t_sent)
        except Exception as e:
            row = {"function": fn, "i": i, "sent": round(t_sent - t0, 3), "status": "error", "error": str(e)[:200]}
        with lock:
            requests.append(row)

    n = int(args.duration // args.interval) + 1
    print(f"traffic: {n} requests to each function, one every {args.interval:g} s ...")
    threads = []
    for i in range(n):
        time.sleep(max(0.0, t0 + i * args.interval - time.time()))
        for fn in FUNCS:
            th = threading.Thread(target=one, args=(fn, i), daemon=True)
            th.start()
            threads.append(th)
    for th in threads:
        th.join(200)
    t_last = max(r["sent"] for r in requests)
    print(f"last request at +{t_last:.0f} s; watching for {args.watch:g} s ...")
    time.sleep(max(0.0, t0 + t_last + args.watch - time.time()))
    sampler.stop_flag = True
    sampler.join(5)

    # ------------------------------------------------------------------ analysis
    summary, checks = {}, {}
    for fn in FUNCS:
        rows = [r for r in sampler.rows if r["function"] == fn]
        reqs = [r for r in requests if r["function"] == fn]
        cold = sum(1 for r in reqs if r.get("cold"))
        failed = sum(1 for r in reqs if r.get("status") != "ok")
        last_cd = next((r.get("cooldown") for r in reversed(rows) if r["t"] <= t_last), None)
        zero = next((r["t"] for r in rows if r["t"] > t_last and r.get("desired") == 0), None)
        idle_pod_s = sum(r.get("ready", 0) for r in rows if r["t"] > t_last)  # one sample per second
        lat = sorted(r["latency_s"] for r in reqs if "latency_s" in r)
        summary[fn] = {"policy": FUNCS[fn], "requests": len(reqs), "failed": failed, "cold_starts": cold,
                       "cooldown_at_last_request": last_cd,
                       "zero_after_last_s": None if zero is None else round(zero - t_last, 1),
                       "pod_seconds_after_last": idle_pod_s,
                       "latency_median_s": lat[len(lat) // 2] if lat else None,
                       "latency_max_s": lat[-1] if lat else None}
    a, b, c = summary["pol-a"], summary["pol-b"], summary["pol-c"]
    want_c = max(10, math.ceil(1.5 * args.interval))
    if 1.5 * args.interval > 300:
        want_c = 10

    def near_zero(sm, cd):
        z = sm["zero_after_last_s"]
        return z is not None and cd is not None and cd - 3 <= z <= cd + 10

    checks["A: one cold start"] = a["cold_starts"] == 1
    checks[f"A: 0 pods about {args.cooldown} s after the last request"] = near_zero(a, args.cooldown)
    checks["B: no cold start"] = b["cold_starts"] == 0
    checks["B: still at least one pod at the end"] = b["zero_after_last_s"] is None
    checks["C: one cold start"] = c["cold_starts"] == 1
    checks[f"C: idle time follows the traffic (~{want_c} s)"] = c["cooldown_at_last_request"] is not None and abs(c["cooldown_at_last_request"] - want_c) <= max(2, 0.15 * want_c)
    # How fast C adapted: first second at which KEDA used the target idle time.
    c_rows = [r for r in sampler.rows if r["function"] == "pol-c" and r.get("cooldown") is not None]
    t_adapt = next((r["t"] for r in c_rows if abs(r["cooldown"] - want_c) <= max(2, 0.15 * want_c)), None)
    summary["pol-c"]["adapted_after_s"] = t_adapt
    checks["C: adapted within 45 s of the first request"] = t_adapt is not None and t_adapt <= 45
    checks["C: 0 pods about that long after the last request"] = near_zero(c, c["cooldown_at_last_request"])
    checks["every request succeeded"] = all(sm["failed"] == 0 for sm in summary.values())

    print(f"\n{'policy':<18}{'requests':>9}{'cold':>6}{'idle time':>11}{'0 pods after':>14}{'pod-s after':>13}{'median':>9}{'max':>8}")
    for fn, sm in summary.items():
        zero = "never" if sm["zero_after_last_s"] is None else f"{sm['zero_after_last_s']:.0f} s"
        cd = "-" if sm["cooldown_at_last_request"] is None else f"{sm['cooldown_at_last_request']} s"
        print(f"{LABEL[fn]:<18}{sm['requests']:>9}{sm['cold_starts']:>6}{cd:>11}{zero:>14}{sm['pod_seconds_after_last']:>13}"
              f"{sm['latency_median_s'] or 0:>8.2f}s{sm['latency_max_s'] or 0:>7.2f}s")
    print("idle time = KEDA cooldownPeriod at the last request; pod-s after = ready pod-seconds in the "
          f"{args.watch:g} s after the last request; median/max = request latency")
    if c["adapted_after_s"] is not None:
        print(f"C reached its {want_c} s idle time {c['adapted_after_s']:.0f} s after the first request")
    offs = [r["clock_offset_s"] for r in requests if "clock_offset_s" in r]
    if offs:  # the fastest request bounds it most tightly
        lo, hi = min(offs, key=lambda o: o[1] - o[0])
        print(f"cluster clock minus this machine's clock: between {lo:+.2f} and {hi:+.2f} s (not used for the checks)")
    print("Checks:")
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'}  {k}")

    out = vf.results_dir("o5-policies")
    with open(out / "timeline.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["t", "function", "desired", "ready", "cooldown"], extrasaction="ignore")
        w.writeheader()
        w.writerows(sampler.rows)
    with open(out / "requests.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["function", "i", "sent", "latency_s", "status", "cold", "pod_age_s", "error"], extrasaction="ignore")
        w.writeheader()
        w.writerows(sorted(requests, key=lambda r: (r["function"], r["i"])))
    (out / "summary.json").write_text(json.dumps({"interval_s": args.interval, "duration_s": args.duration,
                                                  "watch_s": args.watch, "cooldown_s": args.cooldown,
                                                  "last_request_s": t_last, "functions": summary, "checks": checks}, indent=2))
    print(f"saved to {out}")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
