"""The detection example handler, run directly (as the python-onnx runtime would import it).
Skipped unless the YOLOX model and a test image are available:
  VISIONFAAS_TEST_MODEL=/path/to/yolox_tiny.onnx VISIONFAAS_TEST_IMAGE=/path/to/dog.jpg"""
import importlib.util
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
MODEL = os.environ.get("VISIONFAAS_TEST_MODEL")
IMAGE = os.environ.get("VISIONFAAS_TEST_IMAGE")


@pytest.mark.skipif(not (MODEL and IMAGE), reason="needs VISIONFAAS_TEST_MODEL and VISIONFAAS_TEST_IMAGE")
def test_detect_handler_finds_objects(monkeypatch):
    pytest.importorskip("onnxruntime")
    monkeypatch.setenv("MODEL_DIR", str(Path(MODEL).parent))
    monkeypatch.syspath_prepend(str(ROOT / "functions" / "detect"))  # yolox.py, as in the runtime image
    spec = importlib.util.spec_from_file_location("detect_handler", ROOT / "examples" / "detect" / "handler.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = mod.handle(Path(IMAGE).read_bytes(), {"key": "dog.jpg"})
    labels = {d["label"] for d in out["detections"]}
    assert out["model"] == mod.MODEL
    assert {"dog", "bicycle"} <= labels, labels
    assert out["inference_ms"] > 0
    sys.modules.pop("yolox", None)
