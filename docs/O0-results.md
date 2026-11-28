# O0 results: cold-start baseline and cooldown check

Measured October 26, 2026. Raw data in `bench/results/`: `coldstart-20261026-152225`
(baseline), `coldstart-coldimage-20261026-152818` (image not on node),
`coldstart-detect-{s,m,l}-*` (model sizes), `coldstart-poll1s-20261026-155213` (1 s
polling) and `cooldown-check-20261026-151732`. How the measurements were taken is
described in [O0-runbook.md](O0-runbook.md).

## Setup

| Item | Value |
|---|---|
| Machine | MacBook Air, Apple silicon (arm64); Docker Desktop VM with 10 CPUs and 7.6 GB RAM |
| Cluster | kind v0.33.0, one node, Kubernetes v1.37.0, containerd 2.3.4 |
| Autoscaler | KEDA 2.21.0, Redis list trigger, `pollingInterval` 5 s, `minReplicaCount` 0 |
| Function | YOLOX-Tiny (ONNX, 416 x 416 input) on ONNX Runtime 1.31.1, CPU only, 1 thread; Python 3.12 |
| Pod limits | 1 CPU, 1 GiB memory |
| Image | 516 MB on disk, 133 MB compressed download (multi-stage build, model inside the image) |
| Supporting services | Redis 7.4, PostgreSQL 16, RustFS (S3-compatible object store) |
| Input | one 768 x 576 JPEG; each run returns 5 detections |

Each configuration was run 20 times. A run waits until the function has zero pods, waits a
random 0 to 5 s (so jobs arrive at random points in KEDA's polling cycle, like real
uploads), sends one job (cold) and then a second job to the same pod (warm). In the
"image not on node" runs the image was deleted from the node before every run, so the
download from the local registry is part of the cold start. All 40 runs were valid.

## Cold start

Median and 95th percentile of each step, in seconds:

| Step | Image on node: median | p95 | Image not on node: median | p95 |
|---|---|---|---|---|
| Activation (job queued until pod created; KEDA 0 -> 1) | 2.825 | 4.800 | 1.474 | 4.345 |
| Scheduling | 0.004 | 0.005 | 0.003 | 0.005 |
| Image pull | 0 | 0 | 1.357 | 1.388 |
| Container start | 0.400 | 0.416 | 0.415 | 0.477 |
| Python imports | 0.447 | 0.499 | 0.447 | 0.491 |
| Model load | 0.054 | 0.079 | 0.052 | 0.058 |
| Fetch image from object store | 0.003 | 0.012 | 0.003 | 0.003 |
| Inference | 0.074 | 0.078 | 0.074 | 0.077 |
| Other (pre/post-processing, Redis round trips) | 0.038 | 0.044 | 0.037 | 0.039 |
| **Cold, end to end** | **3.859** | **5.814** | **3.882** | **6.760** |
| **Pod-side cold start** (end to end minus activation) | **1.023** | **1.116** | **2.398** | **2.509** |
| **Warm, end to end** | **0.083** | **0.086** | **0.083** | **0.085** |

![Mean cold-start breakdown](img/o0-coldstart-breakdown.png)

*Figure 1. Mean time per step over 20 cold starts. Means are used here because, unlike
medians, they add up to the mean end-to-end time.*

![Activation versus cold latency](img/o0-activation-vs-latency.png)

*Figure 2. Each point is one cold start. Almost all of the run-to-run variation comes from
the activation step.*

## Model size (RQ1)

The same function was deployed with four YOLOX models, each as its own function, and
measured the same way (20 runs each). Run 1 of S, M and L downloaded the new model layer
(the rest of the image is shared with Tiny and was already on the node), so those three
runs are left out of the pod-side numbers below (19 runs each).

| Model | Model file | Model load | Inference (cold) | Pod-side cold start | Warm, end to end | Cold penalty (pod-side minus warm) |
|---|---|---|---|---|---|---|
| YOLOX-Tiny | 20 MB | 0.054 | 0.074 | 1.023 | 0.083 | 0.94 |
| YOLOX-S | 36 MB | 0.059 | 0.280 | 1.236 | 0.299 | 0.94 |
| YOLOX-M | 101 MB | 0.081 | 0.736 | 1.726 | 0.756 | 0.97 |
| YOLOX-L | 217 MB | 0.118 | 1.512 | 2.549 | 1.542 | 1.01 |

All values are medians in seconds. The first-run downloads of only the model layer took
0.20 s (S), 0.54 s (M) and 1.10 s (L).

![Pod-side cold start by model size](img/o0-model-size.png)

*Figure 3. What happens after the pod is created, for each model. Container start and
Python imports stay at about 0.86 s; model load grows only from 0.05 s to 0.12 s; the
growing green part is inference, which warm requests pay too.*

## KEDA polling interval

The YOLOX-Tiny baseline was repeated with KEDA checking the queue every 1 s instead of 5 s
(20 runs; nothing else changed).

| | pollingInterval 5 s | pollingInterval 1 s | Change |
|---|---|---|---|
| Activation, median (mean) | 2.83 s (2.63 s) | 0.60 s (0.61 s) | -79% |
| Activation, p95 | 4.80 s | 0.96 s | -80% |
| Pod-side cold start, median | 1.02 s | 1.04 s | unchanged |
| **Cold end to end, median** | **3.86 s** | **1.65 s** | **-57%** |
| **Cold end to end, p95** | **5.81 s** | **2.05 s** | **-65%** |

![Cold latency with 5 s and 1 s polling](img/o0-polling-interval.png)

*Figure 4. Each dot is one cold start of YOLOX-Tiny.*

## Cooldown patch check (Policy C prerequisite)

| Test | Cooldown | Scaled to zero after the queue emptied | Accepted range | Result |
|---|---|---|---|---|
| Fixed value | 20 s | 19.6 s | 14-28 s | PASS |
| Fixed value | 60 s | 59.3 s | 54-68 s | PASS |
| Changed while idle, 0.2 s after the queue emptied | 120 s -> 20 s | 20.6 s | 14-28 s | PASS |

## Findings

1. **A cold request is about 46 times slower than a warm one.** The median cold latency is
   3.86 s, against 0.083 s warm on the same pod. This is the cost that the keep-alive
   policies in O5 trade against idle resources.

2. **KEDA's polling is the largest part of the cold start, and almost all of its
   variation.** With a 5 s polling interval, a job waits anywhere from 0.04 s to 4.9 s
   before KEDA notices it and creates a pod (mean 2.6 s, 72% of the mean cold start).
   End-to-end latency is almost exactly activation plus a constant: plus 1.07 s with the
   image cached (R² = 0.999) and plus 2.40 s without it (R² = 0.997).

3. **Once the pod exists, the cold start is short and very stable.** The pod-side cold
   start is 1.02 s (p95 1.12 s, standard deviation 0.04 s) with the image cached. Of that,
   container start (0.40 s) and Python imports (0.45 s) are 83%. **Loading the YOLOX-Tiny
   model takes only 0.05 s, about 5% of the pod-side cold start and under 2% of the total.** For
   this small model, the answer to RQ1 is that container and runtime startup dominate, not
   the model.

4. **Downloading the image adds 1.36 s** (133 MB compressed, from a registry on the same
   machine; very consistent, 1.34-1.41 s). This is a lower bound: on AWS the image comes
   from Amazon ECR over the network, so the pull will take longer, which makes RQ3's
   smaller-image comparison more relevant there than locally.

5. **Changing KEDA's cooldown on a running system works.** Scale-down followed the
   configured cooldown within about 1 s, and a cooldown changed during an idle period took
   effect immediately, without restarting anything. The Policy C controller can rely on
   this.

6. **Model loading does not become the bottleneck, even for a 217 MB model (RQ1).** Going
   from YOLOX-Tiny to YOLOX-L (about 11 times larger), model load grows from 0.05 s to 0.12 s
   and stays at about 5% of the pod-side cold start. Container start and Python imports
   stay at about 0.86 s for every model. As a result, the extra latency a cold request pays
   compared with a warm one is almost constant, 0.94 s to 1.01 s, whatever the model size.
   Bigger models are slower in every request because inference grows (0.07 s to 1.5 s), but
   that cost is paid warm or cold. There was also no first-inference penalty: cold and warm
   inference times match to within about 3%. One caveat: in these runs the model file was
   probably in the node's page cache, because the same image ran just before; a node that
   has to read it from disk would show a longer model load.

7. **The polling interval is the cheapest lever on cold latency.** Changing KEDA's
   `pollingInterval` from 5 s to 1 s cut the median cold latency from 3.86 s to 1.65 s (-57%)
   and the p95 from 5.81 s to 2.05 s (-65%), with no code change. Activation behaves like a
   uniform wait over the interval plus about 0.1 s: its mean was 2.63 s at 5 s and 0.61 s at
   1 s. The pod-side cold start did not change (1.02 s vs. 1.04 s).

## What this means for the rest of the project

* **Compare configurations by pod-side cold start, and report activation separately.**
  Activation is spread uniformly over the polling interval, so with 20 runs its median moves
  by chance: it came out at 2.8 s in one series and 1.5 s in the other. That is why both
  series have nearly the same end-to-end median (3.86 s and 3.88 s) even though one of them
  includes a 1.36 s download. The pod-side numbers (1.02 s vs. 2.40 s) show the real
  difference.
* **Fix `pollingInterval` before the policy experiments, and use the same value for all
  three policies.** It sets both the expected activation delay (about half the interval)
  and how precisely Policy C can control the cooldown. 1 s looks like the right default for
  this platform. The proposal's starting hypothesis (adaptive keep-alive lowering p95 by
  about 40% compared with scale-to-zero) should be tested at that fixed interval, and the
  report should state it, since the interval alone moved p95 by 65% here.
* **Model choice for the evaluation.** Because the cold penalty is about 1 s for every model
  size, model size changes how much a cold start hurts *relative* to a warm request (about
  12 times warm latency for Tiny but only 1.7 times for L), not the absolute penalty.
  YOLOX-Tiny is the case where avoiding cold starts matters most; YOLOX-M is a sensible
  second case if there is time.
* **Future-work idea:** because activation is the biggest single cost, the event gateway
  could start the first pod itself when a job arrives for a function at zero, instead of
  waiting for KEDA's next poll. This is outside the proposal's scope and needs care,
  because KEDA's own idle timer would not know about that pod.

## Changes from the proposal

* **Timing:** O0 was planned for September 27 and was completed on October 26.
* **Object store:** RustFS instead of MinIO. MinIO removed its community images from
  Docker Hub (September 2026) and from quay.io, so they can no longer be pulled. RustFS is
  an Apache-2.0, MinIO-compatible S3 server; the function only uses the standard S3 API.
* **Model:** YOLOX-Tiny was picked from the proposal's candidates (YOLOv8n, YOLO11n,
  YOLOX-Tiny). It is Apache-2.0 licensed and published as a ready ONNX file, so no export
  step is needed.
* **Extra step:** the breakdown has a sixth step, *activation*, in addition to the five in
  the proposal (scheduling, image pull, container start, model load, inference), because
  it turned out to be the largest one.
* **Image size:** 516 MB, inside the O2 target of about 800 MB or less.
