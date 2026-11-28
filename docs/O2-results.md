# O2 results: packaged detection function, accuracy on 500 COCO images

Measured October 26, 2026 on the Mac (setup as in [O0-results.md](O0-results.md)). How to run:
[O2-runbook.md](O2-runbook.md). Raw data: `bench/results/o2-accuracy-20261026-234336/`.

## Results against the O2 targets

| Target | Result | |
|---|---|---|
| Detection function packaged, image about 800 MB or less | the YOLOX-Tiny function image is **516 MB** on disk (133 MB download); the runtime the `yolo-*` functions use, with all three models, is **780 MB** (261 MB download) | met |
| mAP@0.5 on 500 COCO images | **YOLOX-Tiny 53.0, YOLOX-S 64.3, YOLOX-M 69.9** (low threshold, as YOLOX publishes); 43.1 / 55.8 / 61.8 with the threshold the functions use | measured |
| (added) the deployed functions match the offline evaluation | `yolo-tiny` and `yolo-m` called over the HTTP trigger gave **exactly** the same scores; 1000 / 1000 requests succeeded | met |

## Image sizes

| Image | Disk usage | Download (compressed) | What is inside |
|---|---|---|---|
| fn-detect:0.1.0 (YOLOX-Tiny) | **516 MB** | 133 MB | the O0 detection worker with the Tiny model |
| fn-detect:0.1.0-yolox-s | 546 MB | 148 MB | same, YOLOX-S (36 MB model) |
| fn-detect:0.1.0-yolox-m | 672 MB | 209 MB | same, YOLOX-M (101 MB model) |
| fn-detect:0.1.0-yolox-l | 895 MB | 316 MB | same, YOLOX-L (217 MB model): the only image above 800 MB |
| runtime-python-onnx:0.1.0 | **780 MB** | 261 MB | runtime for registered functions: ONNX Runtime + Tiny, S and M models |
| runtime-python:0.1.0 | 386 MB | 90 MB | runtime for registered functions: Pillow, NumPy, boto3 |
| platform:0.1.0 | 383 MB | 80.6 MB | REST API, dashboard, event gateway |

Sizes from `docker image ls` (Docker Desktop with the containerd image store). Its "disk usage"
counts the compressed layers and the unpacked layers together: disk usage minus download size
gives the unpacked size, for example 383 MB for fn-detect (Tiny), and the differences between the
fn-detect variants then equal the differences between the model files (e.g. +196 MB for L vs
Tiny, model files 217 MB vs 20 MB). The table uses disk usage, the larger of the two, so the 800 MB
target is checked conservatively. A node only downloads the compressed size; O0 measured that a
first pull of the Tiny image adds about 1.4 s (median 1.36 s) to a cold start from the local registry.

## Accuracy

500 images drawn at random (seed 2026) from COCO val2017, with 3,727 labelled objects. Scored with
pycocotools, the official COCO evaluation code. Every run used the same images.

| Model | Input | AP@0.5 | AP@[.5:.95] | AP@0.75 | AP small | AP medium | AP large | YOLOX published AP@[.5:.95] (5000 images) |
|---|---|---|---|---|---|---|---|---|
| **Low threshold** (score > 0.001, NMS 0.65: how published COCO numbers are measured) | | | | | | | | |
| YOLOX-Tiny | 416 | **53.0** | 34.2 | 35.6 | 10.9 | 39.1 | 53.6 | 32.8 |
| YOLOX-S | 640 | **64.3** | 44.0 | 46.8 | 24.0 | 49.0 | 57.8 | 40.5 |
| YOLOX-M | 640 | **69.9** | 50.7 | 55.0 | 29.3 | 57.7 | 65.0 | 46.9 |
| **Deployed threshold** (score > 0.3, NMS 0.45: what the functions return) | | | | | | | | |
| YOLOX-Tiny | 416 | **43.1** | 29.2 | 31.5 | 5.9 | 31.9 | 49.0 | |
| YOLOX-S | 640 | **55.8** | 39.7 | 42.9 | 15.8 | 44.4 | 54.1 | |
| YOLOX-M | 640 | **61.8** | 46.1 | 50.5 | 21.2 | 52.7 | 61.5 | |
| **Through the platform** (HTTP trigger, deployed threshold) | | | | | | | | |
| function yolo-tiny | 416 | **43.1** | 29.2 | 31.5 | 5.9 | 31.9 | 49.0 | |
| function yolo-m | 640 | **61.8** | 46.1 | 50.5 | 21.2 | 52.7 | 61.5 | |

All values in %. The local runs ran inside the `runtime-python-onnx` image, i.e. with the same
ONNX Runtime, pre/post-processing code and model files as the functions.

![AP@0.5 against time per image](img/o2-accuracy-vs-speed.png)

*AP@0.5 from this run against the warm time per image (1 CPU thread) measured in O0.*

## Findings

1. **Packaging costs no accuracy.** On COCO's main metric (AP@[.5:.95]) our pipeline scores at or
   above YOLOX's published numbers (34.2 vs 32.8, 44.0 vs 40.5, 50.7 vs 46.9). The NumPy/Pillow
   pre- and post-processing that replaced OpenCV (to keep the image small) does not lose
   accuracy. The higher values should not be read as an improvement: this is a 500-image sample,
   and a different sample of 500 can shift AP by a few points either way. The published numbers
   use all 5,000 val images.

2. **The deployed functions give exactly the offline results.** Sending the same 500 images
   through the HTTP trigger to `yolo-tiny` and `yolo-m` (registered functions, scaled by KEDA) produced identical scores to running the models directly with the same
   threshold. So what O2 measures is what users of the platform get. None of the 1,000 requests
   failed.

3. **The user-facing threshold costs 8-10 AP@0.5 points, mostly on small objects.** At score >
   0.3 the functions return 5-7 detections per image instead of 95-134, which keeps the JSON
   output readable, but they miss weak detections: AP@0.5 drops by 9.9 (Tiny), 8.5 (S) and 8.1 (M)
   points, and AP on small objects roughly halves for Tiny (10.9 -> 5.9). A user who needs recall
   can lower the threshold in their handler; both numbers are reported so the report can say
   which question each answers.

4. **Accuracy vs speed (RQ1).** Going from Tiny to S adds 11 AP@0.5 points for 0.22 s more per
   image; S to M adds another 5.6 points for 0.46 s more (warm, 1 thread, O0). The cold-start
   overhead is nearly the same for all models (0.94-0.97 s, O0), so the model choice is mostly a
   trade between accuracy and per-request time, not cold-start time. YOLOX-S gives the most
   accuracy per unit of time on this hardware.

5. **Image size is not a problem up to YOLOX-M.** Every image with Tiny, S or M stays under the
   800 MB target, including the runtime that ships all three models. Only a YOLOX-L image
   (895 MB) exceeds it, which is one more reason the experiments use Tiny and M.
