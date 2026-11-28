"""O3: storage and HTTP triggers each run a function from beginning to end.

Every test goes through the real path, with the function possibly scaled to zero first:
  storage: S3 upload -> RustFS notification -> gateway -> Redis queue -> KEDA -> pod -> outputs/
  HTTP:    POST /invoke/<fn> -> gateway stores the body -> Redis queue -> KEDA -> pod -> result

Results are checked in the object store (the files the functions wrote), not just by status.
"""
from __future__ import annotations

import io
import json
import time
import uuid

import pytest
from conftest import D, http

from o1_uploads import Tracker, make_jpeg

TIMEOUT = 180  # a cold start of the ONNX runtime takes a few seconds; leave lots of room


def tag() -> str:
    return f"e2e-{uuid.uuid4().hex[:10]}"


def read_output(s3, key: str) -> bytes:
    return s3.get_object(Bucket="outputs", Key=key)["Body"].read()


def assert_thumbnail(s3, key: str):
    from PIL import Image

    img = Image.open(io.BytesIO(read_output(s3, key)))
    assert img.format == "JPEG"
    assert max(img.size) <= 256, f"thumbnail is {img.size}"
    return img


def labels(detections) -> set:
    return {d["label"] for d in detections}


def assert_detections(value: dict, model: str):
    assert value["model"] == model
    assert value["image"] == {"width": 768, "height": 576}
    assert value["inference_ms"] > 0
    for d in value["detections"]:
        assert set(d) == {"label", "class_id", "score", "box"} and 0 <= d["score"] <= 1 and len(d["box"]) == 4
    assert "dog" in labels(value["detections"]), f"no dog found: {value['detections']}"


# ---------------------------------------------------------------- storage trigger
def test_storage_trigger_thumbnail(functions, s3):
    fn = functions["thumbnail"]
    key = f"{fn['trigger']['prefix']}{tag()}.jpg"
    row = Tracker(fn, TIMEOUT).upload_and_wait(key, make_jpeg(1.0, 7))
    assert row["ok"], row.get("error")
    assert row["output"] == f"thumbnail/{key}"
    assert_thumbnail(s3, row["output"])


def test_storage_trigger_detection(functions, s3, dog_jpg):
    fn = functions["yolo-tiny"]
    key = f"{fn['trigger']['prefix']}{tag()}.jpg"
    row = Tracker(fn, TIMEOUT).upload_and_wait(key, dog_jpg)
    assert row["ok"], row.get("error")
    assert row["output"] == f"yolo-tiny/{key}.json"
    assert_detections(json.loads(read_output(s3, row["output"])), "yolox_tiny")


def test_storage_trigger_ignores_other_prefixes(functions, s3, redis_conn):
    """An upload that matches no function's prefix must not start anything."""
    key = f"not-a-trigger/{tag()}.jpg"
    s3.put_object(Bucket="uploads", Key=key, Body=make_jpeg(0.2, 3), ContentType="image/jpeg")
    time.sleep(3)  # matching uploads are queued within ~0.1 s (O1 results)
    for name in ("thumbnail", "yolo-tiny", "yolo-m"):
        assert redis_conn.get(f"job_by_object:{name}:uploads/{key}") is None, f"{name} was triggered"


# ---------------------------------------------------------------- HTTP trigger
def test_http_trigger_thumbnail_wait(functions, s3):
    status, res = http("POST", f"{D['gateway_url']}/invoke/thumbnail?wait=true", make_jpeg(1.0, 11), "image/jpeg")
    assert status == 200, res
    assert res["status"] == "ok" and res["trigger"] == "http"
    assert res["bucket"] == "http-inputs" and res["key"].startswith("invoke/")
    assert_thumbnail(s3, res["output"]["key"])


def test_http_trigger_detection_wait(functions, dog_jpg):
    status, res = http("POST", f"{D['gateway_url']}/invoke/yolo-tiny?wait=true", dog_jpg, "image/jpeg")
    assert status == 200, res
    assert res["status"] == "ok"
    assert_detections(res["value"], "yolox_tiny")


def test_http_trigger_by_reference(functions, dog_jpg):
    """JSON {bucket, key} runs the function on an object that is already stored."""
    body = json.dumps({"bucket": "inputs", "key": "samples/dog.jpg"}).encode()
    status, res = http("POST", f"{D['gateway_url']}/invoke/yolo-tiny?wait=true", body, "application/json")
    assert status == 200, res
    assert res["key"] == "samples/dog.jpg"
    assert_detections(res["value"], "yolox_tiny")


def test_http_trigger_async_then_poll(functions):
    status, res = http("POST", f"{D['gateway_url']}/invoke/thumbnail", make_jpeg(0.5, 13), "image/jpeg")
    assert status == 202, res
    job_id = res["jobId"]
    end = time.time() + TIMEOUT
    while time.time() < end:
        status, result = http("GET", f"{D['gateway_url']}/results/{job_id}", timeout=10)
        if status == 200:
            break
        assert status == 404, result
        time.sleep(0.5)
    else:
        pytest.fail(f"no result for {job_id} after {TIMEOUT}s")
    assert result["status"] == "ok"
    # The invocation also shows up in the history the dashboard reads.
    status, history = http("GET", f"{D['api_url']}/api/functions/thumbnail/invocations", timeout=10)
    assert status == 200
    assert job_id in [h["job_id"] for h in history]


# ---------------------------------------------------------------- errors
@pytest.mark.parametrize("body,ctype,expected", [
    (b"", "image/jpeg", 400),               # empty body
    (b"{not json", "application/json", 400),  # broken JSON
    (b'{"bucket": "inputs"}', "application/json", 400),  # no key
])
def test_http_trigger_rejects_bad_requests(functions, body, ctype, expected):
    status, res = http("POST", f"{D['gateway_url']}/invoke/thumbnail?wait=true", body, ctype, timeout=10)
    assert status == expected, res


def test_http_trigger_unknown_function(platform):
    status, res = http("POST", f"{D['gateway_url']}/invoke/no-such-function?wait=true", b"x", "image/jpeg", timeout=10)
    assert status == 404, res


def test_function_error_is_reported_and_pod_keeps_serving(functions):
    status, res = http("POST", f"{D['gateway_url']}/invoke/thumbnail?wait=true", b"this is not an image", "image/jpeg")
    assert status == 500, res
    assert res["status"] == "error" and "UnidentifiedImageError" in res["error"]
    status, res = http("POST", f"{D['gateway_url']}/invoke/thumbnail?wait=true", make_jpeg(0.3, 17), "image/jpeg")
    assert status == 200 and res["status"] == "ok", res
