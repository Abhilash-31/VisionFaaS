import numpy as np
from PIL import Image

import yolox

SIZE = 416
N = sum((SIZE // s) ** 2 for s in (8, 16, 32))  # 3549 grid cells


def test_preprocess_letterbox_shape_ratio_and_padding():
    img = Image.new("RGB", (800, 400), (10, 20, 30))
    x, r = yolox.preprocess(img, SIZE)
    assert x.shape == (1, 3, SIZE, SIZE) and x.dtype == np.float32
    assert r == SIZE / 800
    # BGR order: channel 0 is blue
    assert x[0, 0, 0, 0] == 30 and x[0, 2, 0, 0] == 10
    # bottom area is padding (114)
    assert np.all(x[0, :, SIZE - 1, :] == 114)


def test_nms_suppresses_overlap_keeps_disjoint():
    boxes = np.array([[0, 0, 10, 10], [1, 1, 11, 11], [50, 50, 60, 60]], dtype=np.float32)
    scores = np.array([0.9, 0.8, 0.7], dtype=np.float32)
    assert yolox._nms(boxes, scores, 0.45) == [0, 2]


def _raw_with_one_box(cell_index, stride_cells, cls_id, obj=0.9, cls=0.9):
    out = np.zeros((1, N, 85), dtype=np.float32)
    out[0, :, 2:4] = -10  # tiny boxes everywhere else
    out[0, cell_index, 0:2] = 0.5  # centre of the cell
    out[0, cell_index, 2:4] = np.log(4.0)  # w = h = 4 * stride
    out[0, cell_index, 4] = obj
    out[0, cell_index, 5 + cls_id] = cls
    return out


def test_postprocess_decodes_grid_and_scales_back():
    # cell (x=10, y=5) on the stride-8 grid (52 x 52) -> index 5*52 + 10
    raw = _raw_with_one_box(5 * 52 + 10, 52, cls_id=16)
    dets = yolox.postprocess(raw, ratio=0.5, size=SIZE, score_thr=0.3)
    assert len(dets) == 1
    d = dets[0]
    assert d.label == "dog" and abs(d.score - 0.81) < 1e-5
    # centre (10.5*8, 5.5*8) = (84, 44), w = h = 32 at network scale; /0.5 to original
    assert np.allclose(d.box, (136, 56, 200, 120), atol=1e-3)


def test_postprocess_respects_score_threshold():
    raw = _raw_with_one_box(0, 52, cls_id=0, obj=0.5, cls=0.5)  # score 0.25
    assert yolox.postprocess(raw, 1.0, SIZE, score_thr=0.3) == []
