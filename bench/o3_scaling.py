#!/usr/bin/env python3
"""O3 scaling check: a function scales from zero to N pods on queue length and back to zero
after its idle time (cooldown).

  1. waits until the function has no pods (0 replicas)
  2. uploads a burst of images to its trigger prefix (default 500 at 50/s, storage trigger)
  3. samples, once a second, the desired/ready pod counts, the queue length and how many
     results are in, until the function is back at zero pods
  4. checks:  started at 0 pods  |  reached at least --target pods  |  every upload produced
     a result  |  scaled back to 0 about <cooldown> s after the last result

Default function: yolo-m (YOLOX-M, ~0.7 s per image per CPU), heavy enough that a burst
builds a queue long enough to ask for 10 pods (KEDA asks for one pod per 5 queued jobs).

  .venv/bin/python bench/o3_scaling.py
  .venv/bin/python bench/o3_scaling.py --cooldown 30          (sets the function's cooldown first)
  .venv/bin/python bench/o3_scaling.py --trigger http         (POST /invoke instead of uploads)

Results: bench/results/o3-scaling-<function>-<time>/ (timeline.csv, uploads.csv, summary.json).
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

import vfbench as vf

D = vf.DEFAULTS


def api(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(f"{D['api_url']}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as res:
        return json.load(res)


class Cluster:
    """Pod counts for one function from a single kubectl call."""

    def __init__(self, fn: str):
        self.kube = vf.Kube(D["context"], D["namespace"])
        self.fn = fn

    def sample(self) -> dict:
        items = self.kube.json("get", "deployment,pods", "-l", f"visionfaas.io/function={self.fn}")["items"]
        out = {"desired": 0, "ready": 0, "pods": 0, "terminating": 0}
        for it in items:
            if it["kind"] == "Deployment":
                out["desired"] = int(it["spec"].get("replicas") or 0)
            elif it["metadata"].get("deletionTimestamp"):
                out["terminating"] += 1
            else:
                out["pods"] += 1
                conds = it.get("status", {}).get("conditions") or []
                out["ready"] += any(c["type"] == "Ready" and c["status"] == "True" for c in conds)
        return out


class Timeline(threading.Thread):
    """Samples pods, queue length and results once a second."""

    def __init__(self, cluster: Cluster, r, fn: str, jobs: "Jobs", t0: float):
        super().__init__(daemon=True)
        self.cluster, self.r, self.fn, self.jobs, self.t0 = cluster, r, fn, jobs, t0
        self.rows: list[dict] = []
        self.stop_flag = False

    def run(self):
        nxt = time.time()
        while not self.stop_flag:
            try:
                s = self.cluster.sample()
                s["queue"] = int(self.r.llen(f"fn:{self.fn}"))
            except Exception as e:  # keep sampling through a slow kubectl call
                s = {"error": str(e)[:200]}
            s.update(t=round(time.time() - self.t0, 2), uploaded=self.jobs.uploaded, done=self.jobs.done)
            self.rows.append(s)
            nxt += 1.0
            time.sleep(max(0.0, nxt - time.time()))

    def last(self) -> dict:
        return next((r for r in reversed(self.rows) if "desired" in r), {})


class Jobs:
    """Tracks every upload until its result is in Redis."""

    def __init__(self, r, fn: dict, trigger: str):
        self.r, self.fn, self.trigger = r, fn, trigger
        self.rows: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.uploaded = 0
        self.done = 0

    def add(self, key: str, t_sent: float, t_up: float, job_id: str | None = None, error: str | None = None):
        with self.lock:
            self.rows[key] = {"key": key, "sent": t_sent, "uploaded": t_up, "job_id": job_id, "ok": False}
            if error:
                self.rows[key].update(error=error, finished=t_up)
            self.uploaded += 1

    def poll(self):
        """One pass: find job ids for new uploads, then fetch finished results."""
        with self.lock:
            open_rows = [r for r in self.rows.values() if "finished" not in r]
        need_id = [r for r in open_rows if not r["job_id"]]
        if need_id:
            pipe = self.r.pipeline()
            bucket = self.fn["trigger"]["bucket"]
            for r in need_id:
                pipe.get(f"job_by_object:{self.fn['name']}:{bucket}/{r['key']}")
            for r, jid in zip(need_id, pipe.execute()):
                if jid:
                    r["job_id"], r["queued"] = jid.decode(), time.time()
        have_id = [r for r in open_rows if r["job_id"]]
        if have_id:
            pipe = self.r.pipeline()
            for r in have_id:
                pipe.get(f"result:{r['job_id']}")
            now = time.time()
            for r, raw in zip(have_id, pipe.execute()):
                if raw:
                    res = json.loads(raw)
                    r.update(finished=now, ok=res.get("status") == "ok", pod=res.get("pod"), cold=res.get("cold"),
                             duration_s=(res.get("duration_ms") or 0) / 1000,
                             queue_wait_s=(res.get("queue_wait_ms") or 0) / 1000,
                             error=res.get("error"))
                    with self.lock:
                        self.done += 1

    def all_finished(self) -> bool:
        with self.lock:
            return all("finished" in r for r in self.rows.values())


def wait_for_zero(cluster: Cluster, limit: float) -> bool:
    end = time.time() + limit
    shown = False
    while time.time() < end:
        s = cluster.sample()
        if s["desired"] == 0 and s["pods"] == 0 and s["terminating"] == 0:
            return True
        if not shown:
            print(f"waiting for {cluster.fn} to scale to zero first (now {s['desired']} desired, {s['pods']} pods) ...")
            shown = True
        time.sleep(2)
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--function", default="yolo-m")
    ap.add_argument("--count", type=int, default=500, help="number of uploads (default 500)")
    ap.add_argument("--rate", type=float, default=50, help="uploads per second (default 50)")
    ap.add_argument("--target", type=int, default=10, help="pods the function must reach (default 10)")
    ap.add_argument("--cooldown", type=int, help="set the function's cooldown (idle time, s) before the run")
    ap.add_argument("--trigger", choices=["storage", "http"], default="storage")
    ap.add_argument("--image", default=str(vf.ROOT / "bench" / "data" / "dog.jpg"))
    ap.add_argument("--max-wait", type=float, default=600, help="give up waiting for results after this many s")
    args = ap.parse_args()

    try:
        fn = api("GET", f"/api/functions/{args.function}")
    except urllib.error.HTTPError as e:
        print(f"function {args.function}: HTTP {e.code}. Register it with  .venv/bin/python bench/seed_functions.py")
        return 2
    except urllib.error.URLError as e:
        print(f"API not reachable at {D['api_url']}: {e.reason}")
        return 2
    if args.cooldown is not None and args.cooldown != fn["cooldownS"]:
        fn = api("PUT", f"/api/functions/{args.function}", {"cooldownS": args.cooldown})
        print(f"set {args.function} cooldown to {fn['cooldownS']} s")
    if fn["policy"] == "warm-pool":
        print("this function uses the warm-pool policy (never scales to zero); pick a scale-to-zero function")
        return 2
    if args.trigger == "storage" and fn["trigger"]["type"] != "storage":
        print(f"{args.function} has an HTTP trigger; use --trigger http")
        return 2
    if fn["maxReplicas"] < args.target:
        print(f"{args.function} allows at most {fn['maxReplicas']} pods, below --target {args.target}")
        return 2
    cooldown = fn["cooldownS"]
    image = open(args.image, "rb").read()

    cluster = Cluster(args.function)
    r = vf.redis_client(D["redis_host"], D["redis_port"])
    if not wait_for_zero(cluster, cooldown + 180):
        print("the function did not scale to zero; is something still sending it requests?")
        return 1

    jobs = Jobs(r, fn, args.trigger)
    s3 = vf.s3_client(D["s3_endpoint"], D["s3_access_key"], D["s3_secret_key"])
    run = uuid.uuid4().hex[:8]
    prefix = fn["trigger"].get("prefix") or ""

    def send(i: int, at: float):
        time.sleep(max(0.0, at - time.time()))
        t_sent = time.time()
        if args.trigger == "storage":
            key = f"{prefix}o3-{run}-{i:05d}.jpg"
            try:
                s3.put_object(Bucket=fn["trigger"]["bucket"], Key=key, Body=image, ContentType="image/jpeg")
                jobs.add(key, t_sent, time.time())
            except Exception as e:
                jobs.add(key, t_sent, time.time(), error=f"upload failed: {e}")
        else:
            key = f"http-{i:05d}"
            req = urllib.request.Request(f"{D['gateway_url']}/invoke/{args.function}", data=image, method="POST",
                                         headers={"content-type": "image/jpeg"})
            try:
                with urllib.request.urlopen(req, timeout=30) as res:
                    jobs.add(key, t_sent, time.time(), job_id=json.load(res)["jobId"])
            except Exception as e:
                jobs.add(key, t_sent, time.time(), error=f"invoke failed: {e}")

    print(f"O3 scaling: {args.function} ({fn['runtime']} runtime), {args.count} x {len(image) / 1e3:.0f} kB "
          f"{'uploads' if args.trigger == 'storage' else 'HTTP requests'} at {args.rate:g}/s; "
          f"cooldown {cooldown} s, target {args.target} pods")
    t0 = time.time()
    timeline = Timeline(cluster, r, args.function, jobs, t0)
    timeline.start()
    pool = ThreadPoolExecutor(max_workers=32)
    for i in range(args.count):
        pool.submit(send, i, t0 + i / args.rate)

    # Results, with a progress line every 5 s.
    deadline = t0 + args.count / args.rate + args.max_wait
    last_print = 0.0
    while time.time() < deadline:
        jobs.poll()
        if jobs.uploaded == args.count and jobs.all_finished():
            break
        if time.time() - last_print >= 5:
            s = timeline.last()
            print(f"  +{time.time() - t0:5.0f}s  sent {jobs.uploaded:4d}  done {jobs.done:4d}  queue {s.get('queue', '?'):>4}  "
                  f"pods desired {s.get('desired', '?'):>2} ready {s.get('ready', '?'):>2}")
            last_print = time.time()
        time.sleep(0.5)
    pool.shutdown(wait=True)
    rows = list(jobs.rows.values())
    finished = [x["finished"] for x in rows if "finished" in x]
    t_last = max(finished) if finished else time.time()
    print(f"  +{t_last - t0:5.0f}s  all results in; now waiting for the scale-down (cooldown {cooldown} s) ...")

    # Scale-down: until zero pods and nothing terminating (or cooldown + 3 min).
    end = t_last + cooldown + 180
    while time.time() < end:
        s = timeline.last()
        if s and s.get("desired") == 0 and s.get("pods") == 0 and s.get("terminating") == 0 and time.time() - t_last > 5:
            break
        time.sleep(1)
    time.sleep(2)
    timeline.stop_flag = True
    timeline.join(5)

    # ---------------------------------------------------------------- analysis
    tl = [x for x in timeline.rows if "desired" in x]
    rel_last = t_last - t0

    def first(cond, after=0.0):
        return next((x["t"] for x in tl if x["t"] >= after and cond(x)), None)

    ok = [x for x in rows if x["ok"]]
    peak_desired = max((x["desired"] for x in tl), default=0)
    peak_ready = max((x["ready"] for x in tl), default=0)
    peak_queue = max((x["queue"] for x in tl), default=0)
    t_first_ready = first(lambda x: x["ready"] >= 1)
    t_peak = first(lambda x: x["ready"] >= peak_ready) if peak_ready else None
    t_one = first(lambda x: x["desired"] <= 1, after=rel_last)
    t_zero = first(lambda x: x["desired"] == 0, after=rel_last)
    t_gone = first(lambda x: x["desired"] == 0 and x["pods"] == 0 and x["terminating"] == 0, after=rel_last)
    idle_to_zero = (t_zero - rel_last) if t_zero is not None else None
    lat = [x["finished"] - x["uploaded"] for x in ok]

    checks = {
        "started_at_zero": bool(tl) and tl[0]["desired"] == 0 and tl[0]["pods"] == 0,
        "reached_target": peak_ready >= args.target,
        "all_results": len(ok) == args.count,
        # KEDA sets 0 replicas once the function has been idle for the cooldown. Idle starts when the
        # queue empties (just before the last result) and KEDA checks every polling interval (1 s),
        # so allow -5 s / +15 s around the cooldown.
        "back_to_zero_after_cooldown": idle_to_zero is not None and cooldown - 5 <= idle_to_zero <= cooldown + 15,
    }

    def fmt(v, unit="s"):
        return "never" if v is None else f"+{v:.1f} {unit}"

    print(f"\n{'Uploads' if args.trigger == 'storage' else 'Requests'}: {len(ok)}/{args.count} produced a result"
          f" ({sum(1 for x in ok if x.get('cold'))} on a fresh pod)")
    if lat:
        print(f"  request -> result      median {vf.percentile(lat, 50):.1f} s   p95 {vf.percentile(lat, 95):.1f} s   max {max(lat):.1f} s")
        dur = [x["duration_s"] for x in ok]
        print(f"  processing in the pod  median {vf.percentile(dur, 50):.2f} s")
    errs = {}
    for x in rows:
        if not x["ok"]:
            errs[x.get("error") or "no result"] = errs.get(x.get("error") or "no result", 0) + 1
    for e, n in errs.items():
        print(f"  FAILED x{n}: {e}")
    print("Timeline (from the first upload):")
    print(f"  first pod ready        {fmt(t_first_ready)}")
    print(f"  peak                   {peak_ready} pods ready ({peak_desired} desired), queue up to {peak_queue}; "
          f"reached at {fmt(t_peak)}")
    print(f"  last result            {fmt(rel_last)}")
    print(f"  down to 1 pod          {fmt(None if t_one is None else t_one - rel_last)} after the last result")
    print(f"  down to 0 pods         {fmt(idle_to_zero)} after the last result (cooldown {cooldown} s)")
    print(f"  all pods gone          {fmt(None if t_gone is None else t_gone - rel_last)} after the last result")
    print("Checks:")
    labels = {
        "started_at_zero": "started from 0 pods",
        "reached_target": f"reached {args.target} ready pods",
        "all_results": "every request produced a result",
        "back_to_zero_after_cooldown": f"back to 0 pods {cooldown - 5}-{cooldown + 15} s after the last result",
    }
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'}  {labels[k]}")

    out = vf.results_dir(f"o3-scaling-{args.function}")
    cols = ["t", "desired", "ready", "pods", "terminating", "queue", "uploaded", "done"]
    with open(out / "timeline.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(tl)
    with open(out / "uploads.csv", "w", newline="") as fh:
        ucols = ["key", "job_id", "ok", "pod", "cold", "sent", "uploaded", "queued", "finished",
                 "duration_s", "queue_wait_s", "error"]
        w = csv.DictWriter(fh, fieldnames=ucols, extrasaction="ignore")
        w.writeheader()
        for x in sorted(rows, key=lambda x: x["sent"]):
            w.writerow({**x, **{k: round(x[k] - t0, 3) for k in ("sent", "uploaded", "queued", "finished") if x.get(k)}})
    summary = {
        "function": args.function, "runtime": fn["runtime"], "trigger": args.trigger, "count": args.count,
        "rate": args.rate, "image_bytes": len(image), "cooldown_s": cooldown, "polling_interval_s": 1,
        "target": args.target, "max_replicas": fn["maxReplicas"],
        "succeeded": len(ok), "peak_desired": peak_desired, "peak_ready": peak_ready, "peak_queue": peak_queue,
        "first_pod_ready_s": t_first_ready, "peak_reached_s": t_peak, "last_result_s": rel_last,
        "to_one_after_last_s": None if t_one is None else t_one - rel_last, "to_zero_after_last_s": idle_to_zero,
        "pods_gone_after_last_s": None if t_gone is None else t_gone - rel_last,
        "latency_s": {"median": vf.percentile(lat, 50), "p95": vf.percentile(lat, 95), "max": max(lat)} if lat else None,
        "errors": errs, "checks": checks, "started": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t0)),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    print(f"saved to {out}")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
