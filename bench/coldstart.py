#!/usr/bin/env python3
"""O0 / RQ1: measure the cold start of the detection function, split into steps.

Each run:
  1. waits until fn-detect has zero pods (scaled to zero),
  2. optionally deletes the image from the kind node (--cold-image) so the pull is measured,
  3. pushes one job and waits for its result  -> cold end-to-end latency,
  4. immediately pushes a second job to the same pod -> warm latency, for comparison.

Steps reported per cold run (seconds):
  activation      job queued -> pod object created (KEDA noticing the queue + scaling 0->1)
  scheduling      pod created -> pod bound to a node
  image_pull      from the kubelet 'Pulled' event (0 when the image was already on the node)
  container_start bound -> worker process started, minus the image pull
                  (sandbox + container creation + Python interpreter boot)
  python_imports  interpreter start -> numpy/onnxruntime/boto3 imported   (worker clock)
  model_load      ONNX model file -> InferenceSession ready (incl. download if not baked in)
  fetch_image     download the input image from the object store
  inference       session.run() only
  other           everything left over (pre/post-processing, Redis round trips, status
                  reporting lag) so that the steps add up to the end-to-end time

activation and scheduling are measured on this Mac's clock by watching the pod (the API's
own timestamps only have 1 s resolution). Worker steps are differences of the worker's own
timestamps. To place the worker's process start on the Mac's clock, each run estimates the
clock offset from the moment the result arrives (worker 'done' stamp vs. arrival here),
which is accurate to a few milliseconds.

During the benchmark the ScaledObject's cooldownPeriod is set to --drain-cooldown so
runs don't wait 60 s between them; the original value is restored at the end.

Arrival jitter: KEDA scales to zero on one of its polls, so if the next job were sent
right after the pod disappears it would always arrive at the same point of KEDA's
polling cycle and 'activation' would look far more stable than it is. Each run therefore
waits a random 0..pollingInterval seconds before sending the job, so arrivals are spread
uniformly over the cycle, like real uploads (disable with --no-jitter).

Runs that are not a clean measurement (job landed on a warm pod, or --cold-image was
requested but the image was not really removed) are kept in runs.csv with valid=False
and left out of the summary.
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import subprocess
import sys
import time

import vfbench as vf

STEP_LABELS = {
    "activation_s": "activation (KEDA 0->1)",
    "scheduling_s": "scheduling",
    "image_pull_s": "image pull",
    "container_start_s": "container start",
    "python_imports_s": "python imports",
    "model_load_s": "model load",
    "fetch_image_s": "fetch image",
    "inference_s": "inference",
    "other_s": "other",
    "e2e_cold_s": "END-TO-END cold",
    "e2e_warm_s": "END-TO-END warm",
    "warm_inference_s": "inference (warm)",
}


MIN_REAL_PULL_S = 0.2  # a "pull" faster than this only re-tagged layers still on the node


def evict_image(node: str, image: str, attempts: int = 10) -> bool:
    """Remove the image from the kind node. The kubelet may still hold the exited
    container of the previous pod for a moment, so retry until the image is gone."""
    for _ in range(attempts):
        subprocess.run(["docker", "exec", node, "crictl", "rmi", image], capture_output=True, text=True)
        still = subprocess.run(["docker", "exec", node, "crictl", "inspecti", image],
                               capture_output=True, text=True)
        if still.returncode != 0:
            return True
        time.sleep(1)
    return False


def one_run(i, args, kube, r, selector, image):
    kube.wait_for_zero(selector, timeout=args.timeout)
    evicted = evict_image(args.kind_node, image) if args.cold_image else None
    jitter = random.uniform(0, args.polling) if args.jitter else 0.0
    time.sleep(jitter)
    watcher = vf.PodWatcher(kube, selector).start()
    try:
        cold = vf.submit_and_wait(r, args.queue, args.bucket, args.key, args.timeout)
        warm = vf.submit_and_wait(r, args.queue, args.bucket, args.key, args.timeout)
        time.sleep(0.5)  # let the watch deliver the last status updates
    finally:
        watcher.stop()

    res = cold["result"]
    pod = res["pod"]
    seen = watcher.get(pod)
    st, tm = res["startup"], res["timings"]
    pull = vf.pull_seconds_from_events(kube.events_for(pod))
    problems = []
    if not res.get("first_job_on_pod", False):
        problems.append("job landed on an already-warm pod")
    if args.cold_image and (not evicted or pull["pull_s"] < MIN_REAL_PULL_S):
        problems.append(f"image was not really removed (pull took {pull['pull_s']:.3f}s)")

    row = {
        "run": i,
        "valid": not problems,
        "problem": "; ".join(problems),
        "arrival_jitter_s": jitter,
        "pod": pod,
        "cold_image": args.cold_image,
        "image_pulled": pull["pulled"],
        "image_bytes": pull["image_bytes"],
        "e2e_cold_s": cold["e2e_s"],
        "e2e_warm_s": warm["e2e_s"],
        "warm_same_pod": warm["result"]["pod"] == pod,
        "image_pull_s": pull["pull_s"],
        "python_imports_s": st["imports_done"] - st["process_start"],
        "model_load_s": st["model_loaded"] - st["imports_done"],
        "worker_ready_s": st["ready"] - st["process_start"],
        "fetch_image_s": tm["fetched"] - tm["dequeued"],
        "inference_s": tm["inferred"] - tm["preprocessed"],
        "processing_s": tm["done"] - tm["dequeued"],
        "warm_inference_s": warm["result"]["timings"]["inferred"] - warm["result"]["timings"]["preprocessed"],
        "detections": len(res["detections"]),
    }
    # Place the worker's timestamps on the Mac's clock. The result notification reaches us
    # a few ms after the worker's 'done' stamp, so this offset is accurate to a few ms.
    # (The pod's 'running' status is not used for this: the kubelet reports it up to ~1 s late.)
    offset = cold["received"] - tm["done"]
    row["clock_offset_s"] = offset
    if "running" in seen:
        row["running_seen_after_scheduled_s"] = seen["running"] - seen.get("scheduled", seen["running"])
    if {"created", "scheduled"} <= seen.keys():
        row["activation_s"] = seen["created"] - cold["enqueued"]
        row["scheduling_s"] = seen["scheduled"] - seen["created"]
        row["container_start_s"] = (st["process_start"] + offset) - seen["scheduled"] - pull["pull_s"]
        accounted = sum(row[k] for k in (
            "activation_s", "scheduling_s", "image_pull_s", "container_start_s",
            "python_imports_s", "model_load_s", "fetch_image_s", "inference_s"))
        row["other_s"] = row["e2e_cold_s"] - accounted
    else:
        print(f"  run {i}: pod watch missed some transitions {sorted(seen)}; breakdown incomplete")
    return row


def main() -> int:
    d = vf.DEFAULTS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=20)
    ap.add_argument("--cold-image", action="store_true", help="remove the image from the node before each run")
    ap.add_argument("--function", default="detect")
    ap.add_argument("--bucket", default="inputs")
    ap.add_argument("--key", default="samples/dog.jpg")
    ap.add_argument("--drain-cooldown", type=int, default=10, help="cooldownPeriod used while benchmarking")
    ap.add_argument("--polling-interval", type=int, default=0,
                    help="temporarily set KEDA's pollingInterval (s) for this benchmark; 0 = keep current")
    ap.add_argument("--no-jitter", dest="jitter", action="store_false",
                    help="send each job immediately after the function reaches zero pods")
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument("--label", default="", help="extra name for the results folder, e.g. 'slim-image'")
    ap.add_argument("--context", default=d["context"])
    ap.add_argument("--namespace", default=d["namespace"])
    ap.add_argument("--kind-node", default=d["kind_node"])
    ap.add_argument("--redis-host", default=d["redis_host"])
    ap.add_argument("--redis-port", type=int, default=d["redis_port"])
    args = ap.parse_args()
    args.queue = f"fn:{args.function}"
    name = f"fn-{args.function}"
    selector = f"visionfaas.io/function={args.function}"

    kube = vf.Kube(args.context, args.namespace)
    r = vf.redis_client(args.redis_host, args.redis_port)
    so = kube.scaledobject(name)
    deploy = kube.json("get", "deployment", name)
    image = deploy["spec"]["template"]["spec"]["containers"][0]["image"]
    original_cooldown = so["spec"].get("cooldownPeriod", 300)
    original_polling = so["spec"].get("pollingInterval", 30)
    polling = args.polling_interval or original_polling
    args.polling = polling

    parts = ["coldstart"]
    if args.function != "detect":
        parts.append(args.function)
    if args.polling_interval:
        parts.append(f"poll{polling}s")
    if args.label:
        parts.append(args.label)
    if args.cold_image:
        parts.append("coldimage")
    out = vf.results_dir("-".join(parts))
    meta = {
        "args": vars(args), "image": image, "pollingInterval": polling, "original_pollingInterval": original_polling,
        "original_cooldownPeriod": original_cooldown, "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "versions": vf.tool_versions(kube),
    }
    print(f"fn-{args.function}: image={image} pollingInterval={original_polling}s -> {polling}s "
          f"cooldown {original_cooldown}s -> {args.drain_cooldown}s for the benchmark")
    print(f"results -> {out}")

    rows = []
    kube.patch_scaledobject(name, {"cooldownPeriod": args.drain_cooldown, "pollingInterval": polling})
    try:
        for i in range(1, args.runs + 1):
            row = one_run(i, args, kube, r, selector, image)
            rows.append(row)
            print(f"  run {i:>2}/{args.runs}: cold {row['e2e_cold_s']:.2f}s  warm {row['e2e_warm_s']:.2f}s  "
                  f"activation {row.get('activation_s', float('nan')):.2f}s  pull {row['image_pull_s']:.2f}s  "
                  f"model_load {row['model_load_s']:.3f}s" + ("" if row["valid"] else f"  INVALID: {row['problem']}"))
    except KeyboardInterrupt:
        print("interrupted; saving what was collected")
    finally:
        kube.patch_scaledobject(name, {"cooldownPeriod": original_cooldown, "pollingInterval": original_polling})
        print(f"restored cooldownPeriod={original_cooldown}s pollingInterval={original_polling}s")

    if not rows:
        return 1
    cols = sorted({k for row in rows for k in row})
    with open(out / "runs.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    valid = [row for row in rows if row["valid"]]
    if len(valid) < len(rows):
        print(f"\nleft {len(rows) - len(valid)} invalid run(s) out of the summary (see 'problem' in runs.csv)")
    summary = vf.summarize(valid, list(STEP_LABELS))
    meta["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    (out / "summary.json").write_text(json.dumps({"meta": meta, "summary": summary}, indent=2))
    print()
    print(vf.format_table(summary, STEP_LABELS))
    print(f"\nsaved {len(rows)} runs ({len(valid)} valid) to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
