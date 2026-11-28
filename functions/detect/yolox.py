"""YOLOX ONNX pre- and post-processing in plain NumPy + Pillow.

Matches the reference demo in the YOLOX repo (Apache-2.0):
  * input: BGR, 0-255 float32, letterboxed into a square padded with 114
  * output: (1, N, 85) raw grid predictions that must be decoded with the
    strides 8/16/32 before NMS.

No OpenCV, so the container image stays small.
"""
from __future__ import annotations

import io
from dataclasses import dataclass

import numpy as np
from PIL import Image

COCO_CLASSES = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck",
    "boat", "traffic light", "fire hydrant", "stop sign", "parking meter", "bench",
    "bird", "cat", "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra",
    "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove",
    "skateboard", "surfboard", "tennis racket", "bottle", "wine glass", "cup",
    "fork", "knife", "spoon", "bowl", "banana", "apple", "sandwich", "orange",
    "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse",
    "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink",
    "refrigerator", "book", "clock", "vase", "scissors", "teddy bear",
    "hair drier", "toothbrush",
)


@dataclass
class Detection:
    label: str
    class_id: int
    score: float
    box: tuple[float, float, float, float]  # x1, y1, x2, y2 in original pixels

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "class_id": self.class_id,
            "score": round(self.score, 4),
            "box": [round(v, 1) for v in self.box],
        }


def load_image(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    return img.convert("RGB")


def preprocess(img: Image.Image, size: int) -> tuple[np.ndarray, float]:
    """Letterbox to size x size, return NCHW float32 BGR tensor and the scale ratio."""
    w, h = img.size
    r = min(size / h, size / w)
    nw, nh = int(w * r), int(h * r)
    resized = np.asarray(img.resize((nw, nh), Image.BILINEAR), dtype=np.uint8)
    padded = np.full((size, size, 3), 114, dtype=np.uint8)
    padded[:nh, :nw] = resized
    bgr = padded[:, :, ::-1]
    tensor = np.ascontiguousarray(bgr.transpose(2, 0, 1), dtype=np.float32)[None]
    return tensor, r


def _decode(outputs: np.ndarray, size: int, strides=(8, 16, 32)) -> np.ndarray:
    grids, expanded = [], []
    for stride in strides:
        n = size // stride
        xv, yv = np.meshgrid(np.arange(n), np.arange(n))
        grid = np.stack((xv, yv), 2).reshape(1, -1, 2)
        grids.append(grid)
        expanded.append(np.full((1, grid.shape[1], 1), stride))
    grids = np.concatenate(grids, 1)
    expanded = np.concatenate(expanded, 1)
    out = outputs.copy()
    out[..., :2] = (out[..., :2] + grids) * expanded
    out[..., 2:4] = np.exp(out[..., 2:4]) * expanded
    return out


def _nms(boxes: np.ndarray, scores: np.ndarray, thr: float) -> list[int]:
    x1, y1, x2, y2 = boxes.T
    areas = (x2 - x1) * (y2 - y1)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size:
        i = int(order[0])
        keep.append(i)
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        iou = inter / (areas[i] + areas[order[1:]] - inter + 1e-9)
        order = order[1:][iou <= thr]
    return keep


def postprocess(
    outputs: np.ndarray, ratio: float, size: int, score_thr: float = 0.3, nms_thr: float = 0.45
) -> list[Detection]:
    pred = _decode(outputs, size)[0]
    cxcywh = pred[:, :4]
    scores = pred[:, 4:5] * pred[:, 5:]
    boxes = np.empty_like(cxcywh)
    boxes[:, 0] = cxcywh[:, 0] - cxcywh[:, 2] / 2
    boxes[:, 1] = cxcywh[:, 1] - cxcywh[:, 3] / 2
    boxes[:, 2] = cxcywh[:, 0] + cxcywh[:, 2] / 2
    boxes[:, 3] = cxcywh[:, 1] + cxcywh[:, 3] / 2
    boxes /= ratio

    dets: list[Detection] = []
    cls_ids = scores.argmax(1)
    cls_scores = scores[np.arange(len(scores)), cls_ids]
    for c in np.unique(cls_ids[cls_scores > score_thr]):
        mask = (cls_ids == c) & (cls_scores > score_thr)
        b, s = boxes[mask], cls_scores[mask]
        for k in _nms(b, s, nms_thr):
            dets.append(
                Detection(COCO_CLASSES[int(c)], int(c), float(s[k]), tuple(float(v) for v in b[k]))
            )
    dets.sort(key=lambda d: d.score, reverse=True)
    return dets
