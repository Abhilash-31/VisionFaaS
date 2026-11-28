"""Object detection with YOLOX on the CPU (python-onnx runtime).

The model is loaded when the module is imported, i.e. while the pod starts, so the load
time is part of the cold start and not of each request. Change MODEL to switch between
the models that ship with the runtime: yolox_tiny (20 MB), yolox_s (36 MB), yolox_m (101 MB).

Returns a dict, so the result is stored as JSON in outputs/<function>/<key>.json.
"""
import os
import time

import onnxruntime as ort

import yolox  # helper shipped with the python-onnx runtime (functions/detect/yolox.py)

MODEL = "yolox_tiny"

_opts = ort.SessionOptions()
_opts.intra_op_num_threads = 1  # one thread per pod: pods get 1 CPU, scale out instead
_session = ort.InferenceSession(os.path.join(os.environ.get("MODEL_DIR", "/models"), f"{MODEL}.onnx"),
                                sess_options=_opts, providers=["CPUExecutionProvider"])
_input = _session.get_inputs()[0]
_size = int(_input.shape[2])


def handle(data: bytes, event: dict) -> dict:
    img = yolox.load_image(data)
    tensor, ratio = yolox.preprocess(img, _size)
    t0 = time.time()
    raw = _session.run(None, {_input.name: tensor})[0]
    inference_ms = (time.time() - t0) * 1000
    detections = yolox.postprocess(raw, ratio, _size)
    return {
        "model": MODEL,
        "image": {"width": img.width, "height": img.height},
        "inference_ms": round(inference_ms, 1),
        "detections": [d.to_dict() for d in detections],
    }
