"""VisionFaaS object-detection worker.

Pulls jobs from this function's Redis list, fetches the image from S3-compatible
storage (RustFS locally, S3 on AWS), runs YOLOX on the CPU with ONNX Runtime and
stores the result. Every step is timestamped so the cold start can be split into
its parts (see bench/coldstart.py).

Job (JSON pushed with RPUSH onto QUEUE):
    {"job_id": "...", "bucket": "inputs", "key": "samples/dog.jpg"}

Result:
    SET  result:<job_id>  <json>   (expires after RESULT_TTL seconds)
    RPUSH done:<job_id>   "1"      (lets a client BLPOP instead of polling)
    and, if RESULT_BUCKET is set, <RESULT_BUCKET>/<FUNCTION_NAME>/<job_id>.json
"""
import time

T_PROCESS_START = time.time()  # taken before the heavy imports on purpose

import json  # noqa: E402
import os  # noqa: E402
import signal  # noqa: E402
import socket  # noqa: E402
import sys  # noqa: E402

import boto3  # noqa: E402
import numpy as np  # noqa: E402,F401  (import cost belongs to startup)
import onnxruntime as ort  # noqa: E402
import redis  # noqa: E402
from botocore.config import Config  # noqa: E402

import yolox  # noqa: E402

T_IMPORTS_DONE = time.time()


def env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


FUNCTION_NAME = env("FUNCTION_NAME", "detect")
QUEUE = env("QUEUE", f"fn:{FUNCTION_NAME}")
POD_NAME = env("POD_NAME", socket.gethostname())
REDIS_HOST = env("REDIS_HOST", "localhost")
REDIS_PORT = int(env("REDIS_PORT", "6379"))
S3_ENDPOINT = env("S3_ENDPOINT")  # e.g. http://objectstore:9000 ; unset on AWS
RESULT_BUCKET = env("RESULT_BUCKET")
RESULT_TTL = int(env("RESULT_TTL", "3600"))
MODEL_PATH = env("MODEL_PATH", "/models/yolox_tiny.onnx")
MODEL_S3_URI = env("MODEL_S3_URI")  # s3://bucket/key -> download at startup instead
INPUT_SIZE = int(env("INPUT_SIZE", "0"))  # 0 = read it from the model (416 tiny, 640 s/m/l)
SCORE_THR = float(env("SCORE_THR", "0.3"))
NMS_THR = float(env("NMS_THR", "0.45"))
ORT_THREADS = env("ORT_INTRA_OP_THREADS")
READY_FILE = env("READY_FILE", "/tmp/ready")

_stop = False


def log(event: str, **fields) -> None:
    rec = {"ts": round(time.time(), 6), "event": event, "fn": FUNCTION_NAME, "pod": POD_NAME}
    rec.update(fields)
    print(json.dumps(rec), flush=True)


def _handle_sigterm(signum, frame):  # noqa: ARG001
    global _stop
    _stop = True
    log("sigterm")


def make_s3():
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        region_name=env("AWS_REGION", "us-east-1"),
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 3}),
    )


def load_model(s3) -> tuple[ort.InferenceSession, dict]:
    t = {}
    path = MODEL_PATH
    if MODEL_S3_URI and not os.path.exists(path):
        bucket, key = MODEL_S3_URI.removeprefix("s3://").split("/", 1)
        path = "/tmp/model.onnx"
        t0 = time.time()
        s3.download_file(bucket, key, path)
        t["model_downloaded"] = time.time()
        log("model_downloaded", ms=round((t["model_downloaded"] - t0) * 1000, 1), uri=MODEL_S3_URI)
    opts = ort.SessionOptions()
    if ORT_THREADS:
        opts.intra_op_num_threads = int(ORT_THREADS)
    session = ort.InferenceSession(path, sess_options=opts, providers=["CPUExecutionProvider"])
    t["model_loaded"] = time.time()
    return session, t


def handle(job: dict, session, input_name: str, size: int, s3, r, state: dict) -> None:
    ts = {"dequeued": time.time()}
    job_id = job["job_id"]
    obj = s3.get_object(Bucket=job["bucket"], Key=job["key"])
    data = obj["Body"].read()
    ts["fetched"] = time.time()

    img = yolox.load_image(data)
    tensor, ratio = yolox.preprocess(img, size)
    ts["preprocessed"] = time.time()
    raw = session.run(None, {input_name: tensor})[0]
    ts["inferred"] = time.time()
    dets = yolox.postprocess(raw, ratio, size, SCORE_THR, NMS_THR)
    ts["postprocessed"] = time.time()

    result = {
        "job_id": job_id,
        "function": FUNCTION_NAME,
        "pod": POD_NAME,
        "image": {"bucket": job["bucket"], "key": job["key"], "width": img.width, "height": img.height},
        "detections": [d.to_dict() for d in dets],
        "first_job_on_pod": state["jobs"] == 0,
        "jobs_on_pod": state["jobs"] + 1,
        "startup": state["startup"],
        "timings": ts,
    }
    if RESULT_BUCKET:
        s3.put_object(
            Bucket=RESULT_BUCKET,
            Key=f"{FUNCTION_NAME}/{job_id}.json",
            Body=json.dumps(result).encode(),
            ContentType="application/json",
        )
        ts["stored"] = time.time()
    ts["done"] = time.time()

    payload = json.dumps(result)
    pipe = r.pipeline()
    pipe.set(f"result:{job_id}", payload, ex=RESULT_TTL)
    pipe.rpush(f"done:{job_id}", "1")
    pipe.expire(f"done:{job_id}", RESULT_TTL)
    pipe.execute()
    state["jobs"] += 1
    log(
        "job_done",
        job_id=job_id,
        first_job_on_pod=result["first_job_on_pod"],
        detections=len(dets),
        fetch_ms=round((ts["fetched"] - ts["dequeued"]) * 1000, 1),
        infer_ms=round((ts["inferred"] - ts["preprocessed"]) * 1000, 1),
        total_ms=round((ts["done"] - ts["dequeued"]) * 1000, 1),
    )


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_sigterm)
    signal.signal(signal.SIGINT, _handle_sigterm)
    log("process_start", imports_ms=round((T_IMPORTS_DONE - T_PROCESS_START) * 1000, 1))

    s3 = make_s3()
    session, model_t = load_model(s3)
    model_input = session.get_inputs()[0]
    input_name = model_input.name
    size = INPUT_SIZE or int(model_input.shape[2])
    startup = {"process_start": T_PROCESS_START, "imports_done": T_IMPORTS_DONE, **model_t}
    log("model_loaded", ms=round((model_t["model_loaded"] - T_IMPORTS_DONE) * 1000, 1), model=MODEL_S3_URI or MODEL_PATH, input_size=size)

    r = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, socket_keepalive=True)
    r.ping()
    with open(READY_FILE, "w") as fh:
        fh.write(str(time.time()))
    startup["ready"] = time.time()
    log("ready", queue=QUEUE, startup_ms=round((startup["ready"] - T_PROCESS_START) * 1000, 1))

    state = {"jobs": 0, "startup": startup}
    while not _stop:
        item = r.blpop([QUEUE], timeout=2)
        if item is None:
            continue
        try:
            job = json.loads(item[1])
        except (ValueError, TypeError) as exc:
            log("bad_job", error=str(exc), raw=item[1][:200].decode(errors="replace"))
            continue
        try:
            handle(job, session, input_name, size, s3, r, state)
        except Exception as exc:  # keep the worker alive; report the failure to the caller
            job_id = job.get("job_id", "unknown")
            log("job_failed", job_id=job_id, error=repr(exc))
            err = json.dumps({"job_id": job_id, "pod": POD_NAME, "error": repr(exc)})
            r.set(f"result:{job_id}", err, ex=RESULT_TTL)
            r.rpush(f"done:{job_id}", "1")
            r.expire(f"done:{job_id}", RESULT_TTL)
    log("stopped", jobs=state["jobs"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
