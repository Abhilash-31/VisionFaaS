"""Runtime tests: unit tests for output handling, and an end-to-end run of the runtime
with the thumbnail example against a real redis-server and an S3 emulator (moto).
The end-to-end test is skipped when redis-server / moto_server are not installed."""
import io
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

HERE = Path(__file__).resolve().parents[1]
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import runtime  # noqa: E402


def test_output_for_bytes_dict_none_and_bad_type():
    assert runtime.output_for(None, "a.jpg") is None
    key, body, ctype = runtime.output_for(b"xx", "photos/a.jpg")
    assert key == f"{runtime.FUNCTION_NAME}/photos/a.jpg" and body == b"xx" and ctype == "image/jpeg"
    key, body, ctype = runtime.output_for({"n": 1}, "a.png")
    assert key.endswith("a.png.json") and json.loads(body) == {"n": 1} and ctype == "application/json"
    with pytest.raises(TypeError):
        runtime.output_for(42, "a.jpg")


def test_load_handler_requires_handle(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("x = 1\n")
    with pytest.raises(RuntimeError):
        runtime.load_handler(str(bad))
    good = tmp_path / "good.py"
    good.write_text("def handle(data, event):\n    return {'len': len(data)}\n")
    assert runtime.load_handler(str(good))(b"abc", {}) == {"len": 3}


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


@pytest.mark.skipif(not (shutil.which("redis-server") and shutil.which("moto_server")),
                    reason="needs redis-server and moto_server")
def test_runtime_end_to_end_with_thumbnail_and_failures(tmp_path):
    import boto3
    import redis
    from PIL import Image

    rport, sport = _free_port(), _free_port()
    procs = [subprocess.Popen(["redis-server", "--port", str(rport), "--save", ""], stdout=subprocess.DEVNULL),
             subprocess.Popen(["moto_server", "-p", str(sport)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)]
    worker = None
    try:
        _wait_port(rport)
        _wait_port(sport)
        endpoint = f"http://127.0.0.1:{sport}"
        s3 = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                          aws_access_key_id="t", aws_secret_access_key="t")
        for b in ("uploads", "outputs"):
            s3.create_bucket(Bucket=b)
        buf = io.BytesIO()
        Image.new("RGB", (1600, 1200), (200, 30, 30)).save(buf, "JPEG")
        s3.put_object(Bucket="uploads", Key="photos/big.jpg", Body=buf.getvalue(), ContentType="image/jpeg")
        s3.put_object(Bucket="uploads", Key="photos/broken.jpg", Body=b"not an image")

        env = {**os.environ, "AWS_ACCESS_KEY_ID": "t", "AWS_SECRET_ACCESS_KEY": "t",
               "REDIS_HOST": "127.0.0.1", "REDIS_PORT": str(rport), "S3_ENDPOINT": endpoint,
               "FUNCTION_NAME": "thumbnail", "HANDLER_FILE": str(ROOT / "examples/thumbnail/handler.py"),
               "READY_FILE": str(tmp_path / "ready"), "POD_NAME": "test-pod"}
        worker = subprocess.Popen([sys.executable, str(HERE / "runtime.py")], env=env,
                                  stdout=subprocess.PIPE, text=True)
        r = redis.Redis(port=rport)
        jobs = [(str(uuid.uuid4()), "photos/big.jpg"), (str(uuid.uuid4()), "photos/broken.jpg"),
                (str(uuid.uuid4()), "photos/missing.jpg")]
        for job_id, key in jobs:
            r.rpush("fn:thumbnail", json.dumps({"job_id": job_id, "function": "thumbnail", "bucket": "uploads",
                                                "key": key, "trigger": "storage", "enqueued_at": time.time()}))
        results = []
        for job_id, _ in jobs:
            assert r.blpop(f"done:{job_id}", timeout=60) is not None
            results.append(json.loads(r.get(f"result:{job_id}")))
    finally:
        if worker:
            worker.terminate()
            worker.communicate(timeout=15)
        for p in procs:
            p.terminate()
            p.wait(10)

    ok, broken, missing = results
    assert ok["status"] == "ok" and ok["cold"] is True and ok["output"]["key"] == "thumbnail/photos/big.jpg"
    assert broken["status"] == "error" and "UnidentifiedImageError" in broken["error"] and broken["cold"] is False
    assert missing["status"] == "error" and "NoSuchKey" in missing["error"]
    assert ok["queue_wait_ms"] >= 0 and ok["timings"]["dequeued"] <= ok["timings"]["done"]
