#!/usr/bin/env python3
"""Create the object-store buckets and upload the sample image (and optionally the model).

Buckets:  inputs  (uploaded images)   outputs (function results)   models (ONNX files)
"""
from __future__ import annotations

import argparse
import sys
import urllib.request
from pathlib import Path

import vfbench as vf

SAMPLE_URL = "https://raw.githubusercontent.com/Megvii-BaseDetection/YOLOX/main/assets/dog.jpg"


def main() -> int:
    d = vf.DEFAULTS
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--endpoint", default=d["s3_endpoint"])
    ap.add_argument("--access-key", default=d["s3_access_key"])
    ap.add_argument("--secret-key", default=d["s3_secret_key"])
    ap.add_argument("--sample", default=str(vf.ROOT / "bench" / "data" / "dog.jpg"))
    ap.add_argument("--model", help="path to yolox_tiny.onnx to upload to models/")
    args = ap.parse_args()

    sample = Path(args.sample)
    if not sample.exists():
        sample.parent.mkdir(parents=True, exist_ok=True)
        print(f"downloading sample image -> {sample}")
        urllib.request.urlretrieve(SAMPLE_URL, sample)

    s3 = vf.s3_client(args.endpoint, args.access_key, args.secret_key)
    existing = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
    for bucket in ("inputs", "outputs", "models"):
        if bucket not in existing:
            s3.create_bucket(Bucket=bucket)
            print(f"created bucket {bucket}")
    s3.upload_file(str(sample), "inputs", "samples/dog.jpg")
    print("uploaded inputs/samples/dog.jpg")
    if args.model:
        s3.upload_file(args.model, "models", "yolox_tiny.onnx")
        print("uploaded models/yolox_tiny.onnx")
    return 0


if __name__ == "__main__":
    sys.exit(main())
