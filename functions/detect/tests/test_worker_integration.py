"""End-to-end worker test against a real Redis server and an S3 emulator (moto).

Skipped unless redis-server and moto_server are installed and the model file is
available (set VISIONFAAS_TEST_MODEL=/path/to/yolox_tiny.onnx and
VISIONFAAS_TEST_IMAGE=/path/to/some.jpg).
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

MODEL = os.environ.get("VISIONFAAS_TEST_MODEL")
IMAGE = os.environ.get("VISIONFAAS_TEST_IMAGE")
pytestmark = pytest.mark.skipif(
    not (shutil.which("redis-server") and shutil.which("moto_server") and MODEL and IMAGE),
    reason="needs redis-server, moto_server, VISIONFAAS_TEST_MODEL and VISIONFAAS_TEST_IMAGE",
)

HERE = Path(__file__).resolve().parents[1]


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_port(port, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.1)
    raise TimeoutError(port)


@pytest.fixture()
def stack(tmp_path):
    rport, sport = _free_port(), _free_port()
    procs = [
        subprocess.Popen(["redis-server", "--port", str(rport), "--save", ""], stdout=subprocess.DEVNULL),
        subprocess.Popen(["moto_server", "-p", str(sport)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
    ]
    _wait_port(rport)
    _wait_port(sport)
    yield rport, sport
    for p in procs:
        p.terminate()
        p.wait(10)


def test_worker_processes_job_end_to_end(stack, tmp_path):
    import boto3
    import redis

    rport, sport = stack
    endpoint = f"http://127.0.0.1:{sport}"
    creds = {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test"}
    s3 = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                      aws_access_key_id="test", aws_secret_access_key="test")
    s3.create_bucket(Bucket="inputs")
    s3.create_bucket(Bucket="outputs")
    s3.upload_file(IMAGE, "inputs", "samples/test.jpg")

    env = {
        **os.environ, **creds,
        "REDIS_HOST": "127.0.0.1", "REDIS_PORT": str(rport),
        "S3_ENDPOINT": endpoint, "RESULT_BUCKET": "outputs",
        "MODEL_PATH": MODEL, "READY_FILE": str(tmp_path / "ready"), "POD_NAME": "test-pod",
    }
    worker = subprocess.Popen([sys.executable, str(HERE / "worker.py")], env=env,
                              stdout=subprocess.PIPE, text=True)
    try:
        r = redis.Redis(port=rport)
        ids = [str(uuid.uuid4()) for _ in range(2)]
        for job_id in ids:
            r.rpush("fn:detect", json.dumps({"job_id": job_id, "bucket": "inputs", "key": "samples/test.jpg"}))
        results = []
        for job_id in ids:
            assert r.blpop(f"done:{job_id}", timeout=60) is not None
            results.append(json.loads(r.get(f"result:{job_id}")))
    finally:
        worker.terminate()
        out, _ = worker.communicate(timeout=15)

    first, second = results
    assert "error" not in first, first
    assert first["first_job_on_pod"] is True and second["first_job_on_pod"] is False
    assert first["detections"], "expected at least one detection"
    st, tm = first["startup"], first["timings"]
    assert st["process_start"] <= st["imports_done"] <= st["model_loaded"] <= st["ready"]
    assert tm["dequeued"] <= tm["fetched"] <= tm["inferred"] <= tm["done"]
    stored = json.loads(s3.get_object(Bucket="outputs", Key=f"detect/{ids[0]}.json")["Body"].read())
    assert stored["job_id"] == ids[0]
    events = [json.loads(line)["event"] for line in out.splitlines() if line.startswith("{")]
    assert events[:3] == ["process_start", "model_loaded", "ready"] and "stopped" in events
