"""Shared helpers for the VisionFaaS benchmarks (runs on the Mac, Python >= 3.9).

Talks to the cluster through kubectl (no Kubernetes Python client needed), to
Redis through the NodePort on localhost:16379 and to the S3 object store on localhost:19000.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
DEFAULTS = {
    "context": os.environ.get("VF_CONTEXT", "kind-visionfaas"),
    "namespace": os.environ.get("VF_NAMESPACE", "visionfaas"),
    "redis_host": os.environ.get("VF_REDIS_HOST", "localhost"),
    "redis_port": int(os.environ.get("VF_REDIS_PORT", "16379")),
    "s3_endpoint": os.environ.get("VF_S3_ENDPOINT", "http://localhost:19000"),
    "s3_access_key": os.environ.get("VF_S3_ACCESS_KEY", "visionfaas"),
    "s3_secret_key": os.environ.get("VF_S3_SECRET_KEY", "visionfaas-dev-only"),
    "kind_node": os.environ.get("VF_KIND_NODE", "visionfaas-control-plane"),
    "api_url": os.environ.get("VF_API_URL", "http://localhost:18080"),
    "gateway_url": os.environ.get("VF_GATEWAY_URL", "http://localhost:18081"),
}


# --------------------------------------------------------------------- parsing
def parse_k8s_time(value: Optional[str]) -> Optional[float]:
    """RFC 3339 timestamp from the Kubernetes API -> epoch seconds (works on 3.9)."""
    if not value:
        return None
    v = value.strip().replace("Z", "+00:00")
    m = re.match(r"^(.*T\d\d:\d\d:\d\d)(\.\d+)?([+-]\d\d:\d\d)$", v)
    if not m:
        raise ValueError(f"unrecognised timestamp: {value}")
    base, frac, tz = m.groups()
    frac = (frac or "")[:7]  # python handles at most 6 fractional digits
    return datetime.fromisoformat(f"{base}{frac}{tz}").timestamp()


_GO_UNITS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 1e-3, "us": 1e-6, "µs": 1e-6, "ns": 1e-9}


def parse_go_duration(text: str) -> float:
    """Go duration string ('1.234s', '850ms', '1m2.5s') -> seconds."""
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|us|µs|ns|h|m|s)", text)
    if not parts or "".join(n + u for n, u in parts) != text:
        raise ValueError(f"not a Go duration: {text!r}")
    return sum(float(n) * _GO_UNITS[u] for n, u in parts)


def pull_seconds_from_events(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Read the kubelet 'Pulled' event of a pod.

    Returns {"pulled": bool, "pull_s": float, "image_bytes": int|None}.
    'already present on machine' means no pull happened (pull_s = 0).
    """
    info: Dict[str, Any] = {"pulled": False, "pull_s": 0.0, "image_bytes": None}
    for ev in events:
        if ev.get("reason") != "Pulled":
            continue
        msg = ev.get("message") or ev.get("note") or ""
        if "already present" in msg:
            return info
        m = re.search(r"Successfully pulled image .*? in (\S+?)(?: \(|\.? |$)", msg)
        if m:
            info["pulled"] = True
            info["pull_s"] = parse_go_duration(m.group(1).rstrip("."))
        size = re.search(r"Image size: (\d+) bytes", msg)
        if size:
            info["image_bytes"] = int(size.group(1))
        return info
    return info


def percentile(values: List[float], p: float) -> float:
    """Linear-interpolated percentile (same as numpy's default)."""
    vals = sorted(v for v in values if v is not None and not math.isnan(v))
    if not vals:
        return float("nan")
    k = (len(vals) - 1) * p / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def summarize(rows: List[Dict[str, Any]], columns: List[str]) -> Dict[str, Dict[str, float]]:
    out = {}
    for c in columns:
        vals = [r[c] for r in rows if isinstance(r.get(c), (int, float))]
        if vals:
            out[c] = {
                "n": len(vals),
                "median": percentile(vals, 50),
                "p95": percentile(vals, 95),
                "min": min(vals),
                "max": max(vals),
            }
    return out


def format_table(summary: Dict[str, Dict[str, float]], labels: Dict[str, str]) -> str:
    lines = [f"{'step':<34}{'median':>9}{'p95':>9}{'min':>9}{'max':>9}  (seconds)"]
    for col, label in labels.items():
        s = summary.get(col)
        if s:
            lines.append(f"{label:<34}{s['median']:>9.3f}{s['p95']:>9.3f}{s['min']:>9.3f}{s['max']:>9.3f}")
    return "\n".join(lines)


class JsonStream:
    """Incrementally decode concatenated (pretty-printed) JSON objects, as printed by
    `kubectl get --watch -o json`."""

    def __init__(self) -> None:
        self._buf = ""
        self._dec = json.JSONDecoder()

    def feed(self, text: str) -> List[Any]:
        self._buf += text
        out = []
        while True:
            stripped = self._buf.lstrip()
            if not stripped:
                self._buf = ""
                break
            try:
                obj, end = self._dec.raw_decode(stripped)
            except ValueError:
                self._buf = stripped
                break
            out.append(obj)
            self._buf = stripped[end:]
        return out


# --------------------------------------------------------------------- kubectl
class Kube:
    def __init__(self, context: str, namespace: str) -> None:
        self.base = ["kubectl", "--context", context, "-n", namespace]
        self.context, self.namespace = context, namespace

    def run(self, *args: str, check: bool = True) -> str:
        p = subprocess.run([*self.base, *args], capture_output=True, text=True)
        if check and p.returncode != 0:
            raise RuntimeError(f"kubectl {' '.join(args)} failed: {p.stderr.strip()}")
        return p.stdout

    def json(self, *args: str) -> Any:
        return json.loads(self.run(*args, "-o", "json"))

    def pods(self, selector: str) -> List[Dict[str, Any]]:
        return self.json("get", "pods", "-l", selector)["items"]

    def pod(self, name: str) -> Dict[str, Any]:
        return self.json("get", "pod", name)

    def events_for(self, pod_name: str) -> List[Dict[str, Any]]:
        return self.json("get", "events", "--field-selector", f"involvedObject.name={pod_name}")["items"]

    def scaledobject(self, name: str) -> Dict[str, Any]:
        return self.json("get", "scaledobject", name)

    def patch_scaledobject(self, name: str, spec: Dict[str, Any]) -> None:
        self.run("patch", "scaledobject", name, "--type", "merge", "-p", json.dumps({"spec": spec}))

    def deployment_replicas(self, name: str) -> int:
        d = self.json("get", "deployment", name)
        return int(d["spec"].get("replicas") or 0)

    def wait_for_zero(self, selector: str, timeout: float = 600, poll: float = 0.5) -> float:
        """Block until no pod matches selector. Returns the client time when that was seen."""
        end = time.time() + timeout
        while time.time() < end:
            if not self.pods(selector):
                return time.time()
            time.sleep(poll)
        raise TimeoutError(f"pods with {selector} still present after {timeout}s")


class PodWatcher:
    """Records, on the Mac's clock, when a pod first appears, gets a node, has its
    container running and becomes Ready. Sub-second, unlike the API timestamps
    (which only have 1 s resolution)."""

    def __init__(self, kube: Kube, selector: str) -> None:
        self.kube, self.selector = kube, selector
        self.seen: Dict[str, Dict[str, float]] = {}
        self._proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def start(self) -> "PodWatcher":
        cmd = [*self.kube.base, "get", "pods", "-l", self.selector, "--watch", "--output-watch-events", "-o", "json"]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        time.sleep(0.3)  # let the watch connect before the trial starts
        return self

    def _loop(self) -> None:
        stream = JsonStream()
        assert self._proc and self._proc.stdout
        for line in self._proc.stdout:
            now = time.time()
            for ev in stream.feed(line):
                obj = ev.get("object", ev)
                self.observe(obj, now)

    def observe(self, pod: Dict[str, Any], now: float) -> None:
        name = pod.get("metadata", {}).get("name")
        if not name:
            return
        with self._lock:
            rec = self.seen.setdefault(name, {"created": now})
            if pod.get("spec", {}).get("nodeName") and "scheduled" not in rec:
                rec["scheduled"] = now
            for cs in pod.get("status", {}).get("containerStatuses") or []:
                if "running" in (cs.get("state") or {}) and "running" not in rec:
                    rec["running"] = now
            for cond in pod.get("status", {}).get("conditions") or []:
                if cond.get("type") == "Ready" and cond.get("status") == "True" and "ready" not in rec:
                    rec["ready"] = now

    def get(self, name: str) -> Dict[str, float]:
        with self._lock:
            return dict(self.seen.get(name, {}))

    def stop(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(5)
            except subprocess.TimeoutExpired:
                self._proc.kill()


# --------------------------------------------------------------- redis / s3
def redis_client(host: str, port: int):
    import redis

    r = redis.Redis(host=host, port=port, socket_connect_timeout=5)
    r.ping()
    return r


def s3_client(endpoint: str, key: str, secret: str):
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=key,
        aws_secret_access_key=secret,
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}),
    )


def submit_and_wait(r, queue: str, bucket: str, key: str, timeout: float) -> Dict[str, Any]:
    """Push one job and block until its result arrives. Times are on the Mac's clock."""
    job_id = str(uuid.uuid4())
    t0 = time.time()
    r.rpush(queue, json.dumps({"job_id": job_id, "bucket": bucket, "key": key}))
    got = r.blpop([f"done:{job_id}"], timeout=int(math.ceil(timeout)))
    t1 = time.time()
    if got is None:
        raise TimeoutError(f"job {job_id} got no result within {timeout}s")
    result = json.loads(r.get(f"result:{job_id}"))
    if "error" in result:
        raise RuntimeError(f"job {job_id} failed in pod {result.get('pod')}: {result['error']}")
    return {"job_id": job_id, "enqueued": t0, "received": t1, "e2e_s": t1 - t0, "result": result}


def tool_versions(kube: Kube) -> Dict[str, Any]:
    def sh(*cmd: str) -> str:
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception as exc:  # pragma: no cover - informational only
            return f"unavailable: {exc}"

    keda = sh("kubectl", "--context", kube.context, "-n", "keda", "get", "deploy", "-o",
              "jsonpath={range .items[*]}{.metadata.name}={.spec.template.spec.containers[0].image}{\"\\n\"}{end}")
    return {
        "kubectl": sh("kubectl", "version", "--client", "-o", "json"),
        "server": sh("kubectl", "--context", kube.context, "version", "-o", "json"),
        "kind": sh("kind", "version"),
        "docker": sh("docker", "version", "--format", "{{.Server.Version}}"),
        "keda": keda,
        "node": sh("kubectl", "--context", kube.context, "get", "nodes", "-o", "wide"),
    }


def results_dir(name: str) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    d = ROOT / "bench" / "results" / f"{name}-{stamp}"
    d.mkdir(parents=True, exist_ok=True)
    return d
