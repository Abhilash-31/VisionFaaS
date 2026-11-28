# O2 runbook: packaged detection function, accuracy on 500 COCO images

Objective O2 from the proposal: the detection function is packaged as a container image (target:
about 800 MB or less), and its accuracy is measured as mAP@0.5 on 500 COCO images.

## What is measured

* **Image sizes** of the three function images: `fn-detect` (the O0 worker), `runtime-python` and
  `runtime-python-onnx` (the runtime of the registered `yolo-*` functions, with three models).
* **Accuracy** of YOLOX-Tiny, YOLOX-S and YOLOX-M on 500 COCO val2017 images, picked at random with
  a fixed seed (2026) so every model and every run sees the same images. Scored with pycocotools,
  the official COCO evaluation code: AP@0.5 (the O2 metric), plus AP@[.5:.95] (COCO's main
  metric, which YOLOX publishes), AP@0.75 and AP by object size.

Each model is scored with two settings, from the same model output:

| Setting | Score threshold | NMS IoU | Why |
|---|---|---|---|
| eval | 0.001 | 0.65 | how YOLOX's published COCO numbers are measured, so ours can be compared |
| deployed | 0.3 | 0.45 | what the functions actually return to users |

A low threshold keeps many weak detections, which raises AP (AP rewards finding every object,
even with a low score); the deployed threshold drops them to keep the output readable, so its AP
is lower. Both are reported because they answer different questions.

The evaluation runs **inside the python-onnx runtime image**, so it uses exactly the ONNX
Runtime version, pre/post-processing code (`yolox.py`) and model files that the functions use.
With `--platform`, the same 500 images are also sent to the registered `yolo-tiny` and `yolo-m`
functions over the HTTP trigger and scored from their JSON output: this checks the packaged
function end to end, and should give the same numbers as the local "deployed" runs.

## Run it

The cluster must be running (for the `--platform` part). One command:

```bash
bash scripts/o2-eval.sh
```

The first run downloads the COCO 2017 annotations (241 MB download; only the 25 MB val file is
kept) and the 500 images (about 80 MB) into `.cache/coco/`, then takes about 5-10 minutes.
Results are saved under `bench/results/o2-accuracy-<time>/` (table.txt, summary.json and the
detections of every run in COCO format).

Options (passed through to `bench/o2_accuracy.py`): `--models yolox_tiny yolox_m`,
`--count 500`, `--seed 2026`, `--platform yolo-tiny yolo-m`, `--threads 4`.
