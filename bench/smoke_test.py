#!/usr/bin/env python3
"""Send one job to fn-detect and print what came back. Use it right after setup to
check the whole path works: Redis queue -> KEDA scales 0->1 -> worker -> object store -> result."""
from __future__ import annotations

import argparse
import json
import sys

import vfbench as vf


def main() -> int:
    d = vf.DEFAULTS
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--function", default="detect")
    ap.add_argument("--bucket", default="inputs")
    ap.add_argument("--key", default="samples/dog.jpg")
    ap.add_argument("--timeout", type=float, default=300)
    args = ap.parse_args()

    r = vf.redis_client(d["redis_host"], d["redis_port"])
    print(f"queued 1 job on fn:{args.function}; waiting (the first one can take a while: 0 -> 1 pod)...")
    job = vf.submit_and_wait(r, f"fn:{args.function}", args.bucket, args.key, args.timeout)
    res = job["result"]
    st = res["startup"]
    print(f"done in {job['e2e_s']:.2f}s on pod {res['pod']} (first job on that pod: {res['first_job_on_pod']})")
    print(f"  worker startup: imports {st['imports_done'] - st['process_start']:.3f}s, "
          f"model load {st['model_loaded'] - st['imports_done']:.3f}s")
    print("  detections:")
    for det in res["detections"]:
        print(f"    {det['label']:<12} {det['score']:.2f}  {det['box']}")
    print(json.dumps({k: res[k] for k in ("job_id", "pod", "image")}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
