#!/usr/bin/env python3
"""O0 check for Policy C: does changing a ScaledObject's cooldownPeriod on a running
system actually change when KEDA scales the function back to zero?

Test 1 (static):  for each value in --values, patch cooldownPeriod, run one job, and
                  measure how long after the queue went empty the Deployment is scaled
                  to 0 replicas.
Test 2 (live):    set cooldownPeriod to --live-from (long), run one job, and right after
                  the result arrives (the pod is idle, KEDA is counting down) patch it to
                  --live-to (short). If the patch is picked up live, the scale-down follows
                  --live-to, not --live-from. This is exactly what the Policy C controller
                  will do.

KEDA only re-checks every pollingInterval seconds, so a value counts as matching when
the observed delay is within [cooldown - pollingInterval - 1, cooldown + pollingInterval + 3].
The original cooldownPeriod is restored at the end.
"""
from __future__ import annotations

import argparse
import json
import sys
import time

import vfbench as vf


def time_to_zero(kube, name, poll=0.5, timeout=900):
    end = time.time() + timeout
    while time.time() < end:
        if kube.deployment_replicas(name) == 0:
            return time.time()
        time.sleep(poll)
    raise TimeoutError(f"{name} did not scale to zero within {timeout}s")


def run_job_and_measure(kube, r, args, name, selector, patch_after_result=None):
    kube.wait_for_zero(selector, timeout=args.timeout)
    job = vf.submit_and_wait(r, f"fn:{args.function}", args.bucket, args.key, args.timeout)
    tm = job["result"]["timings"]
    # The queue became empty when the worker dequeued the job. Convert that moment to the
    # Mac's clock using the worker's own processing time (no cross-clock subtraction).
    dequeued_client = job["received"] - (tm["done"] - tm["dequeued"])
    patched_at = None
    if patch_after_result is not None:
        kube.patch_scaledobject(name, {"cooldownPeriod": patch_after_result})
        patched_at = time.time() - dequeued_client
    zero_at = time_to_zero(kube, name)
    return {"observed_s": zero_at - dequeued_client, "patched_after_s": patched_at, "pod": job["result"]["pod"]}


def verdict(observed, cooldown, polling):
    lo, hi = cooldown - polling - 1, cooldown + polling + 3
    return ("PASS" if lo <= observed <= hi else "FAIL"), lo, hi


def main() -> int:
    d = vf.DEFAULTS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--values", default="20,60", help="comma-separated cooldownPeriod values for test 1")
    ap.add_argument("--live-from", type=int, default=120)
    ap.add_argument("--live-to", type=int, default=20)
    ap.add_argument("--skip-live", action="store_true")
    ap.add_argument("--function", default="detect")
    ap.add_argument("--bucket", default="inputs")
    ap.add_argument("--key", default="samples/dog.jpg")
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--context", default=d["context"])
    ap.add_argument("--namespace", default=d["namespace"])
    ap.add_argument("--redis-host", default=d["redis_host"])
    ap.add_argument("--redis-port", type=int, default=d["redis_port"])
    args = ap.parse_args()

    name = f"fn-{args.function}"
    selector = f"visionfaas.io/function={args.function}"
    kube = vf.Kube(args.context, args.namespace)
    r = vf.redis_client(args.redis_host, args.redis_port)
    so = kube.scaledobject(name)
    original = so["spec"].get("cooldownPeriod", 300)
    polling = so["spec"].get("pollingInterval", 30)
    print(f"{name}: pollingInterval={polling}s, current cooldownPeriod={original}s")

    results = []
    ok = True
    try:
        for value in [int(v) for v in args.values.split(",") if v.strip()]:
            kube.patch_scaledobject(name, {"cooldownPeriod": value})
            applied = kube.scaledobject(name)["spec"]["cooldownPeriod"]
            assert applied == value, f"patch not stored: {applied} != {value}"
            m = run_job_and_measure(kube, r, args, name, selector)
            v, lo, hi = verdict(m["observed_s"], value, polling)
            ok &= v == "PASS"
            results.append({"test": "static", "cooldown": value, **m, "window": [lo, hi], "verdict": v})
            print(f"  static  cooldown={value:>4}s  scaled to zero {m['observed_s']:6.1f}s after the queue "
                  f"emptied  (expected {lo:.0f}-{hi:.0f}s)  {v}")

        if not args.skip_live:
            kube.patch_scaledobject(name, {"cooldownPeriod": args.live_from})
            m = run_job_and_measure(kube, r, args, name, selector, patch_after_result=args.live_to)
            v, lo, hi = verdict(m["observed_s"], args.live_to, polling)
            ok &= v == "PASS"
            results.append({"test": "live", "from": args.live_from, "to": args.live_to, **m,
                            "window": [lo, hi], "verdict": v})
            print(f"  live    {args.live_from}s -> {args.live_to}s patched {m['patched_after_s']:.1f}s into the idle "
                  f"period; scaled to zero after {m['observed_s']:.1f}s (expected {lo:.0f}-{hi:.0f}s)  {v}")
    finally:
        kube.patch_scaledobject(name, {"cooldownPeriod": original})
        print(f"restored cooldownPeriod={original}s")

    out = vf.results_dir("cooldown-check")
    (out / "results.json").write_text(json.dumps(
        {"pollingInterval": polling, "results": results, "versions": vf.tool_versions(kube)}, indent=2))
    print(f"\n{'ALL PASS' if ok else 'SOME CHECKS FAILED'} - saved to {out}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
