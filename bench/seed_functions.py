#!/usr/bin/env python3
"""Register the example functions through the REST API (updates them if they already exist).

  thumbnail  python runtime, uploads/photos/      (O1)
  yolo-tiny  python-onnx runtime, YOLOX-Tiny, uploads/detect-tiny/   (O3)
  yolo-m     python-onnx runtime, YOLOX-M,    uploads/detect-m/      (O3 scaling test)

All use Policy A (scale to zero, 60 s cooldown) and up to 10 pods. Same as using
"Load thumbnail example" / "Load detection example" in the dashboard.

  python bench/seed_functions.py               register all three
  python bench/seed_functions.py yolo-m        only the named ones
"""
from __future__ import annotations

import json
import re
import sys
import urllib.error
import urllib.request

import vfbench as vf

API = vf.DEFAULTS["api_url"]


def detect_code(model: str) -> str:
    code = (vf.ROOT / "examples" / "detect" / "handler.py").read_text()
    return re.sub(r'^MODEL = ".*"$', f'MODEL = "{model}"', code, count=1, flags=re.M)


def functions() -> dict[str, dict]:
    common = {"timeoutS": 60, "policy": "scale-to-zero", "cooldownS": 60, "maxReplicas": 10}
    return {
        "thumbnail": {**common, "timeoutS": 30, "runtime": "python", "memoryMb": 256,
                      "code": (vf.ROOT / "examples" / "thumbnail" / "handler.py").read_text(),
                      "trigger": {"type": "storage", "bucket": "uploads", "prefix": "photos/"}},
        "yolo-tiny": {**common, "runtime": "python-onnx", "memoryMb": 1024, "code": detect_code("yolox_tiny"),
                      "trigger": {"type": "storage", "bucket": "uploads", "prefix": "detect-tiny/"}},
        "yolo-m": {**common, "runtime": "python-onnx", "memoryMb": 1024, "code": detect_code("yolox_m"),
                   "trigger": {"type": "storage", "bucket": "uploads", "prefix": "detect-m/"}},
    }


def call(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else b""
    req = urllib.request.Request(f"{API}{path}", data=data if method != "GET" else None, method=method,
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as res:
        return json.load(res)


def upsert(name: str, body: dict) -> bool:
    try:
        fn = call("POST", "/api/functions", {"name": name, **body})
        action = "registered"
    except urllib.error.HTTPError as e:
        if e.code != 409:
            print(f"could not register {name}: HTTP {e.code} {e.read().decode()[:300]}")
            return False
        # Already there: update it (also redeploys with the current platform settings).
        try:
            fn = call("PUT", f"/api/functions/{name}", body)
        except urllib.error.HTTPError as e2:
            print(f"could not update {name}: HTTP {e2.code} {e2.read().decode()[:300]}")
            return False
        action = "updated"
    msg = fn.get("statusMessage") or ""
    print(f"{action} {name}: runtime={fn.get('runtime')} status={fn['status']} {msg}".rstrip())
    return True


def main() -> int:
    wanted = sys.argv[1:]
    fns = functions()
    unknown = [n for n in wanted if n not in fns]
    if unknown:
        print(f"unknown function(s): {', '.join(unknown)}; choose from {', '.join(fns)}")
        return 2
    try:
        call("GET", "/api/health")
    except (urllib.error.URLError, OSError) as e:
        print(f"API not reachable at {API}: {getattr(e, 'reason', e)}")
        return 1
    ok = all([upsert(n, b) for n, b in fns.items() if not wanted or n in wanted])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
