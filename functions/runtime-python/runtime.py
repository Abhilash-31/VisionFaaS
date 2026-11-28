"""VisionFaaS generic Python runtime.

Runs a user function registered through the dashboard/API. The function's code is
mounted at /code/handler.py (from a ConfigMap) and must define:

    def handle(data: bytes, event: dict):
        ...

`data` is the uploaded object's bytes; `event` has job_id, function, bucket, key,
trigger and content_type. The return value decides what is stored:

    bytes        -> written to OUTPUT_BUCKET/<function>/<input key>   (e.g. a thumbnail)
    dict / list  -> written as JSON to OUTPUT_BUCKET/<function>/<input key>.json
    None         -> nothing stored

Protocol (shared with functions/detect/worker.py and the gateway):
    jobs     RPUSH fn:<name>  {"job_id", "function", "bucket", "key", "trigger", "enqueued_at", ...}
    result   SET result:<job_id> <json>, RPUSH done:<job_id> "1"
    history  LPUSH invocations:<name> <summary json>  (newest first, last 200 kept)
"""
import time

T_PROCESS_START = time.time()

import importlib.util  # noqa: E402
import json  # noqa: E402
import mimetypes  # noqa: E402
import os  # noqa: E402
import signal  # noqa: E402
import socket  # noqa: E402
import sys  # noqa: E402
import traceback  # noqa: E402

import boto3  # noqa: E402
import redis  # noqa: E402
from botocore.config import Config  # noqa: E402

T_IMPORTS_DONE = time.time()


def env(name, default=None):
    value = os.environ.get(name)
    return value if value not in (None, "") else default


FUNCTION_NAME = env("FUNCTION_NAME", "function")
QUEUE = env("QUEUE", f"fn:{FUNCTION_NAME}")
POD_NAME = env("POD_NAME", socket.gethostname())
REDIS_HOST = env("REDIS_HOST", "localhost")
REDIS_PORT = int(env("REDIS_PORT", "6379"))
S3_ENDPOINT = env("S3_ENDPOINT")
OUTPUT_BUCKET = env("OUTPUT_BUCKET", "outputs")
HANDLER_FILE = env("HANDLER_FILE", "/code/handler.py")
TIMEOUT = int(env("FUNCTION_TIMEOUT", "30"))
RESULT_TTL = int(env("RESULT_TTL", "3600"))
HISTORY = int(env("INVOCATION_HISTORY", "200"))
READY_FILE = env("READY_FILE", "/tmp/ready")

_stop = False


class FunctionTimeout(Exception):
    pass


def log(event, **fields):
    rec = {"ts": round(time.time(), 6), "event": event, "fn": FUNCTION_NAME, "pod": POD_NAME}
    rec.update(fields)
    print(json.dumps(rec), flush=True)


def _on_sigterm(signum, frame):  # noqa: ARG001
    global _stop
    _stop = True
    log("sigterm")


def _on_alarm(signum, frame):  # noqa: ARG001
    raise FunctionTimeout(f"function exceeded its {TIMEOUT}s timeout")


def load_handler(path):
    spec = importlib.util.spec_from_file_location("handler", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fn = getattr(module, "handle", None)
    if not callable(fn):
        raise RuntimeError(f"{path} does not define handle(data, event)")
    return fn


def output_for(result, key):
    """Turn the handler's return value into (output key, body, content type) or None."""
    if result is None:
        return None
    if isinstance(result, (bytes, bytearray)):
        ctype = mimetypes.guess_type(key)[0] or "application/octet-stream"
        return f"{FUNCTION_NAME}/{key}", bytes(result), ctype
    if isinstance(result, (dict, list)):
        return f"{FUNCTION_NAME}/{key}.json", json.dumps(result).encode(), "application/json"
    raise TypeError(f"handle() returned {type(result).__name__}; expected bytes, dict, list or None")


def run_job(job, handler, s3, r, state):
    ts = {"dequeued": time.time()}
    event = {
        "job_id": job["job_id"],
        "function": FUNCTION_NAME,
        "bucket": job["bucket"],
        "key": job["key"],
        "trigger": job.get("trigger", "storage"),
    }
    summary = {
        "job_id": job["job_id"], "function": FUNCTION_NAME, "pod": POD_NAME,
        "bucket": job["bucket"], "key": job["key"], "trigger": event["trigger"],
        "cold": state["jobs"] == 0, "output": None,
    }
    if "enqueued_at" in job:
        summary["queue_wait_ms"] = round((ts["dequeued"] - float(job["enqueued_at"])) * 1000, 1)
    try:
        obj = s3.get_object(Bucket=job["bucket"], Key=job["key"])
        data = obj["Body"].read()
        event["content_type"] = obj.get("ContentType")
        event["size"] = len(data)
        ts["fetched"] = time.time()

        signal.alarm(TIMEOUT)
        try:
            value = handler(data, event)
        finally:
            signal.alarm(0)
        ts["handled"] = time.time()

        out = output_for(value, job["key"])
        if out:
            out_key, body, ctype = out
            s3.put_object(Bucket=OUTPUT_BUCKET, Key=out_key, Body=body, ContentType=ctype)
            summary["output"] = {"bucket": OUTPUT_BUCKET, "key": out_key, "bytes": len(body)}
        ts["stored"] = time.time()
        summary["status"] = "ok"
        if isinstance(value, (dict, list)):
            summary["value"] = value
    except Exception as exc:  # report failures to the caller, keep the worker alive
        summary["status"] = "error"
        summary["error"] = f"{type(exc).__name__}: {exc}"
        log("job_failed", job_id=job["job_id"], error=summary["error"],
            trace=traceback.format_exc(limit=3))
    ts["done"] = time.time()

    summary["duration_ms"] = round((ts["done"] - ts["dequeued"]) * 1000, 1)
    summary["ts"] = ts["done"]
    result = dict(summary, timings=ts, startup=state["startup"], first_job_on_pod=summary["cold"])
    pipe = r.pipeline()
    pipe.set(f"result:{job['job_id']}", json.dumps(result), ex=RESULT_TTL)
    pipe.rpush(f"done:{job['job_id']}", "1")
    pipe.expire(f"done:{job['job_id']}", RESULT_TTL)
    pipe.lpush(f"invocations:{FUNCTION_NAME}", json.dumps({k: v for k, v in summary.items() if k != "value"}))
    pipe.ltrim(f"invocations:{FUNCTION_NAME}", 0, HISTORY - 1)
    pipe.execute()
    state["jobs"] += 1
    if summary["status"] == "ok":
        log("job_done", job_id=job["job_id"], cold=summary["cold"], duration_ms=summary["duration_ms"],
            output=summary["output"]["key"] if summary["output"] else None)
    return result


def make_s3():
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        region_name=env("AWS_REGION", "us-east-1"),
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 3}),
    )


def main():
    signal.signal(signal.SIGTERM, _on_sigterm)
    signal.signal(signal.SIGINT, _on_sigterm)
    signal.signal(signal.SIGALRM, _on_alarm)
    log("process_start", imports_ms=round((T_IMPORTS_DONE - T_PROCESS_START) * 1000, 1))
    handler = load_handler(HANDLER_FILE)
    t_loaded = time.time()
    log("handler_loaded", ms=round((t_loaded - T_IMPORTS_DONE) * 1000, 1), file=HANDLER_FILE)

    s3 = make_s3()
    r = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, socket_keepalive=True)
    r.ping()
    with open(READY_FILE, "w") as fh:
        fh.write(str(time.time()))
    startup = {"process_start": T_PROCESS_START, "imports_done": T_IMPORTS_DONE,
               "model_loaded": t_loaded, "ready": time.time()}
    log("ready", queue=QUEUE, startup_ms=round((startup["ready"] - T_PROCESS_START) * 1000, 1))

    state = {"jobs": 0, "startup": startup}
    while not _stop:
        item = r.blpop([QUEUE], timeout=2)
        if item is None:
            continue
        try:
            job = json.loads(item[1])
            job["job_id"], job["bucket"], job["key"]
        except (ValueError, TypeError, KeyError) as exc:
            log("bad_job", error=str(exc))
            continue
        run_job(job, handler, s3, r, state)
    log("stopped", jobs=state["jobs"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
