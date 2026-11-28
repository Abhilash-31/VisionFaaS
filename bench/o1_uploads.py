#!/usr/bin/env python3
"""O1 checks: an upload to the object store triggers a registered function end to end.

  smoke    one upload to the thumbnail function's bucket, then one HTTP-trigger call
  uploads  N uploads (default 200) at a fixed rate; success rate and latency
           O1 target: at least 95% of 200 test uploads finish successfully
  warm     with the thumbnail pod already running, upload 5 MB images one at a time
           O1 target: a warm container processes a 5 MB image in about 1 s or less

Uploads go straight to the object store with the S3 API (boto3), like any user upload, so
what is tested is the real path: object store event -> gateway -> Redis queue -> KEDA ->
function pod -> thumbnail in outputs/. The gateway records which job each upload became
(job_by_object:<fn>:<bucket>/<key>), which is how this script finds the result.
Results are saved under bench/results/o1-<mode>-<time>/.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import random
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

import vfbench as vf

D = vf.DEFAULTS


def make_jpeg(target_mb: float, seed: int) -> bytes:
    """A photo-like JPEG of roughly target_mb (smooth shapes plus sensor-like noise)."""
    from PIL import Image, ImageDraw, ImageFilter

    rng = random.Random(seed)
    w = 2000
    for _ in range(6):
        h = int(w * 0.75)
        img = Image.new("RGB", (w, h), tuple(rng.randrange(256) for _ in range(3)))
        draw = ImageDraw.Draw(img)
        for _ in range(60):
            x, y, r = rng.randrange(w), rng.randrange(h), rng.randrange(20, w // 4)
            draw.ellipse([x - r, y - r, x + r, y + r], fill=tuple(rng.randrange(256) for _ in range(3)))
        img = img.filter(ImageFilter.GaussianBlur(2))
        noise = Image.effect_noise((w, h), 40).convert("RGB")
        img = Image.blend(img, noise, 0.25)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=95)
        size = buf.tell() / 1e6
        if abs(size - target_mb) / target_mb < 0.12:
            return buf.getvalue()
        w = int(w * (target_mb / size) ** 0.5)
    return buf.getvalue()


def get_function(name: str) -> dict:
    with urllib.request.urlopen(f"{D['api_url']}/api/functions/{name}", timeout=10) as res:
        return json.load(res)


class Tracker:
    """Upload objects and wait for the jobs the gateway created for them."""

    def __init__(self, fn: dict, timeout: float):
        self.fn, self.timeout = fn, timeout
        self.s3 = vf.s3_client(D["s3_endpoint"], D["s3_access_key"], D["s3_secret_key"])
        import redis

        self.r = redis.Redis(host=D["redis_host"], port=D["redis_port"], max_connections=200)
        self.bucket = fn["trigger"]["bucket"]

    def upload_and_wait(self, key: str, body: bytes) -> dict:
        row = {"key": key, "bytes": len(body), "ok": False}
        t0 = time.time()
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType="image/jpeg")
        t_up = time.time()
        row["upload_s"] = t_up - t0
        marker = f"job_by_object:{self.fn['name']}:{self.bucket}/{key}"
        job_id = None
        while time.time() - t_up < 15:  # how long the gateway may take to see the event
            job_id = self.r.get(marker)
            if job_id:
                break
            time.sleep(0.05)
        if not job_id:
            row["error"] = "no job: the gateway never received an event for this upload"
            return row
        row["job_seen_s"] = time.time() - t_up
        job_id = job_id.decode()
        got = self.r.blpop([f"done:{job_id}"], timeout=int(self.timeout))
        t_done = time.time()
        if got is None:
            row["error"] = f"job {job_id} produced no result within {self.timeout:.0f}s"
            return row
        self.r.rpush(f"done:{job_id}", "1")
        res = json.loads(self.r.get(f"result:{job_id}"))
        row.update({
            "job_id": job_id, "pod": res.get("pod"), "cold": res.get("cold"),
            "e2e_s": t_done - t_up,  # upload finished -> result available
            "processing_s": (res.get("duration_ms") or 0) / 1000,
            "queue_wait_s": (res.get("queue_wait_ms") or 0) / 1000,
            "output": (res.get("output") or {}).get("key"),
        })
        if res.get("status") == "ok" and res.get("output"):
            row["ok"] = True
        else:
            row["error"] = res.get("error") or "no output"
        return row


class ReplicaSampler(threading.Thread):
    def __init__(self, kube: vf.Kube, name: str):
        super().__init__(daemon=True)
        self.kube, self.name, self.max, self.stop_flag = kube, name, 0, False

    def run(self):
        while not self.stop_flag:
            try:
                self.max = max(self.max, self.kube.deployment_replicas(self.name))
            except Exception:
                pass
            time.sleep(1)


def summarize(rows, label):
    ok = [r for r in rows if r["ok"]]
    out = {"label": label, "n": len(rows), "succeeded": len(ok), "success_rate": len(ok) / len(rows) if rows else 0}
    for col in ("e2e_s", "processing_s", "queue_wait_s", "job_seen_s"):
        vals = [r[col] for r in ok if r.get(col) is not None]
        if vals:
            out[col] = {"median": vf.percentile(vals, 50), "p95": vf.percentile(vals, 95), "max": max(vals)}
    out["cold_starts"] = sum(1 for r in ok if r.get("cold"))
    errors = {}
    for r in rows:
        if not r["ok"]:
            errors[r.get("error", "?")] = errors.get(r.get("error", "?"), 0) + 1
    out["errors"] = errors
    return out


def print_summary(s):
    print(f"\n{s['label']}: {s['succeeded']}/{s['n']} succeeded ({100 * s['success_rate']:.1f}%), "
          f"{s['cold_starts']} cold start(s)")
    names = {"e2e_s": "upload done -> result", "processing_s": "processing in the pod",
             "queue_wait_s": "waiting in the queue", "job_seen_s": "upload -> job queued"}
    for col, label in names.items():
        if col in s:
            v = s[col]
            print(f"  {label:<24} median {v['median']:.3f} s   p95 {v['p95']:.3f} s   max {v['max']:.3f} s")
    for err, n in s["errors"].items():
        print(f"  FAILED x{n}: {err}")


def save(mode, rows, summary, extra):
    out = vf.results_dir(f"o1-{mode}")
    if rows:
        cols = sorted({k for r in rows for k in r})
        with open(out / "runs.csv", "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)
    (out / "summary.json").write_text(json.dumps({**summary, **extra}, indent=2, default=str))
    print(f"saved to {out}")


def mode_smoke(args, fn, tracker):
    prefix = fn["trigger"].get("prefix") or ""
    img = make_jpeg(1.0, 1)
    key = f"{prefix}o1-smoke-{uuid.uuid4().hex[:8]}.jpg"
    print(f"1) storage trigger: uploading {len(img) / 1e6:.1f} MB to {tracker.bucket}/{key} ...")
    row = tracker.upload_and_wait(key, img)
    if row["ok"]:
        print(f"   ok: {'cold' if row['cold'] else 'warm'} start, result {row['e2e_s']:.2f}s after upload "
              f"(gateway saw it after {row['job_seen_s']:.2f}s), thumbnail at outputs/{row['output']}")
    else:
        print(f"   FAILED: {row.get('error')}")
        if "never received" in row.get("error", ""):
            print("   -> the object store's notifications are not reaching the gateway. Uploads from the dashboard\n"
                  "      still work (the API notifies the gateway itself); see Troubleshooting in docs/O1-runbook.md.")
    print(f"2) HTTP trigger: POST {D['gateway_url']}/invoke/{fn['name']}?wait=true ...")
    req = urllib.request.Request(f"{D['gateway_url']}/invoke/{fn['name']}?wait=true", data=img,
                                 headers={"content-type": "image/jpeg"}, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=args.timeout) as res:
            body = json.load(res)
        print(f"   ok in {time.time() - t0:.2f}s: status={body.get('status')} output={(body.get('output') or {}).get('key')}")
        http_ok = body.get("status") == "ok"
    except urllib.error.HTTPError as e:
        print(f"   FAILED: HTTP {e.code} {e.read().decode()[:300]}")
        http_ok = False
    return 0 if row["ok"] and http_ok else 1


def mode_uploads(args, fn, tracker, kube):
    prefix = fn["trigger"].get("prefix") or ""
    print(f"generating {args.variants} test images of ~{args.size_mb} MB ...")
    images = [make_jpeg(args.size_mb, i) for i in range(args.variants)]
    run = uuid.uuid4().hex[:6]
    sampler = ReplicaSampler(kube, f"fn-{fn['name']}")
    sampler.start()
    print(f"uploading {args.count} images to {tracker.bucket}/{prefix}o1-{run}/ at {args.rate}/s ...")
    rows, futures = [], []
    t_start = time.time()
    with ThreadPoolExecutor(max_workers=min(64, args.count)) as pool:
        for i in range(args.count):
            target = t_start + i / args.rate
            time.sleep(max(0, target - time.time()))
            key = f"{prefix}o1-{run}/{i:04d}.jpg"
            futures.append(pool.submit(tracker.upload_and_wait, key, images[i % len(images)]))
        for i, f in enumerate(futures, 1):
            try:
                rows.append(f.result())
            except Exception as exc:  # upload itself failed
                rows.append({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            if i % 25 == 0:
                print(f"  {i}/{args.count} finished")
    sampler.stop_flag = True
    s = summarize(rows, f"{args.count} uploads of ~{args.size_mb} MB")
    s["max_pods"] = sampler.max
    s["wall_s"] = time.time() - t_start
    print_summary(s)
    print(f"  peak pods: {sampler.max}   total time: {s['wall_s']:.1f} s   "
          f"target >= 95% -> {'MET' if s['success_rate'] >= 0.95 else 'NOT MET'}")
    save("uploads", rows, s, {"args": vars(args), "function": fn["name"]})
    return 0 if s["success_rate"] >= 0.95 else 1


def mode_warm(args, fn, tracker):
    prefix = fn["trigger"].get("prefix") or ""
    images = [make_jpeg(args.size_mb, 100 + i) for i in range(3)]
    sizes = ", ".join(f"{len(b) / 1e6:.2f}" for b in images)
    print(f"test images: {sizes} MB")
    run = uuid.uuid4().hex[:6]
    print("warming up the function (first job may be a cold start) ...")
    first = tracker.upload_and_wait(f"{prefix}o1-warm-{run}/warmup.jpg", images[0])
    if not first["ok"]:
        print(f"warm-up failed: {first.get('error')}")
        return 1
    rows = []
    for i in range(args.count):
        row = tracker.upload_and_wait(f"{prefix}o1-warm-{run}/{i:03d}.jpg", images[i % len(images)])
        rows.append(row)
        status = f"processing {row['processing_s']:.3f}s, end to end {row['e2e_s']:.3f}s" if row["ok"] else row.get("error")
        print(f"  {i + 1:>2}/{args.count}: {'cold' if row.get('cold') else 'warm'}  {status}")
    s = summarize(rows, f"{args.count} warm requests, ~{args.size_mb} MB images")
    print_summary(s)
    if "processing_s" in s:
        print(f"  target: warm processing of a 5 MB image in about 1 s or less -> "
              f"{'MET' if s['processing_s']['median'] <= 1.0 else 'NOT MET'} (median {s['processing_s']['median']:.3f} s)")
    save("warm", rows, s, {"args": vars(args), "function": fn["name"]})
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["smoke", "uploads", "warm"])
    ap.add_argument("--function", default="thumbnail")
    ap.add_argument("--count", type=int, help="uploads (default 200) or warm requests (default 20)")
    ap.add_argument("--rate", type=float, default=5.0, help="uploads per second in 'uploads' mode")
    ap.add_argument("--size-mb", type=float, default=5.0, help="approximate test image size")
    ap.add_argument("--variants", type=int, default=8, help="distinct test images to cycle through")
    ap.add_argument("--timeout", type=float, default=300)
    args = ap.parse_args()
    if args.count is None:
        args.count = 200 if args.mode == "uploads" else 20

    try:
        fn = get_function(args.function)
    except urllib.error.HTTPError as e:
        print(f"function '{args.function}' not found (HTTP {e.code}). Register it in the dashboard or run "
              f"bench/seed_functions.py")
        return 1
    except urllib.error.URLError as e:
        print(f"API not reachable at {D['api_url']}: {e.reason}")
        return 1
    if fn["trigger"]["type"] != "storage":
        print(f"{args.function} has no upload trigger")
        return 1
    tracker = Tracker(fn, args.timeout)
    if args.mode == "smoke":
        return mode_smoke(args, fn, tracker)
    if args.mode == "uploads":
        return mode_uploads(args, fn, tracker, vf.Kube(D["context"], D["namespace"]))
    return mode_warm(args, fn, tracker)


if __name__ == "__main__":
    sys.exit(main())
