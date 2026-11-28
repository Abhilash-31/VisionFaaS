"""Shared setup for the O3 end-to-end tests. They run on the Mac against the local cluster
(scripts/setup-local.sh must have run, which also registers thumbnail, yolo-tiny and yolo-m).

    .venv/bin/python -m pytest tests/e2e -v
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "bench"))

import vfbench as vf  # noqa: E402

D = vf.DEFAULTS
SAMPLE = ROOT / "bench" / "data" / "dog.jpg"  # YOLOX's sample: a dog, a bicycle and a truck


def http(method: str, url: str, body: bytes | None = None, ctype: str | None = None, timeout: float = 180):
    """Returns (status, parsed JSON body or raw text). Never raises for HTTP errors."""
    req = urllib.request.Request(url, data=body, method=method, headers={"content-type": ctype} if ctype else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            status, raw = res.status, res.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    try:
        return status, json.loads(raw or b"null")
    except ValueError:
        return status, raw.decode(errors="replace")


@pytest.fixture(scope="session")
def platform():
    for name, url in (("API", f"{D['api_url']}/api/health"), ("gateway", f"{D['gateway_url']}/healthz")):
        try:
            urllib.request.urlopen(url, timeout=5).read()
        except (urllib.error.URLError, OSError) as e:
            pytest.exit(f"{name} not reachable at {url} ({e}). Is the cluster up? Run ./scripts/status.sh", returncode=2)
    return D


@pytest.fixture(scope="session")
def functions(platform):
    """name -> function definition from the API, for the three example functions."""
    out = {}
    for name in ("thumbnail", "yolo-tiny"):
        status, fn = http("GET", f"{D['api_url']}/api/functions/{name}", timeout=10)
        if status != 200:
            pytest.exit(f"function {name} is not registered: run  .venv/bin/python bench/seed_functions.py", returncode=2)
        assert fn["status"] == "ready", f"{name} is {fn['status']}: {fn.get('statusMessage')}"
        out[name] = fn
    return out


@pytest.fixture(scope="session")
def s3(platform):
    return vf.s3_client(D["s3_endpoint"], D["s3_access_key"], D["s3_secret_key"])


@pytest.fixture(scope="session")
def redis_conn(platform):
    return vf.redis_client(D["redis_host"], D["redis_port"])


@pytest.fixture(scope="session")
def dog_jpg():
    if not SAMPLE.exists():
        pytest.skip(f"{SAMPLE} missing (setup-local.sh downloads it)")
    return SAMPLE.read_bytes()
