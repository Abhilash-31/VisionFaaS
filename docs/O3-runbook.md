# O3 runbook: storage and HTTP triggers, 0 -> N -> 0 autoscaling

Objective O3 from the proposal: storage-upload and HTTP triggers each start a function from
beginning to end, with an automated test for each. Function pods scale from zero to several
replicas (initial target: 10) based on queue length, and back to zero after a configurable
idle time (initial target: 60 seconds).

## What was added

```
functions/runtime-python/Dockerfile   now two runtimes from one file (build context functions/):
                                        python       Pillow, NumPy, boto3 (as in O1)
                                        python-onnx  + ONNX Runtime, the YOLOX helpers, and the
                                                     yolox_tiny / yolox_s / yolox_m models in /models
examples/detect/handler.py            object detection as a registered function (python-onnx runtime)
services/platform                     functions have a "runtime" field (API, database, dashboard)
bench/seed_functions.py               registers thumbnail, yolo-tiny and yolo-m (updates them if present)
tests/e2e/                            end-to-end tests against the running cluster (pytest)
bench/o3_scaling.py                   the 0 -> N -> 0 scaling check, with a per-second timeline
```

The detection function is now a normal registered function: its code is in a ConfigMap like
any other, so it gets the same triggers, KEDA settings and dashboard view. The model loads
when the module is imported, so the load time is part of the cold start, not of each request.
`yolo-tiny` (YOLOX-Tiny) is used by the trigger tests; `yolo-m` (YOLOX-M, about 0.7 s per image
on one CPU) is heavy enough that a burst of uploads builds a long queue, which is what the
scaling check needs. The O1 thumbnail function (0.07 s per image) never needed a second pod.

| Function | Runtime | Trigger | Memory | Policy |
|---|---|---|---|---|
| thumbnail | python | uploads/photos/ | 256 MB | A, cooldown 60 s, up to 10 pods |
| yolo-tiny | python-onnx | uploads/detect-tiny/ | 1024 MB | A, cooldown 60 s, up to 10 pods |
| yolo-m | python-onnx | uploads/detect-m/ | 1024 MB | A, cooldown 60 s, up to 10 pods |

Every function can also be called over HTTP: `POST http://localhost:18081/invoke/<name>`
with the image as the body (`?wait=true` waits for the result), or with JSON
`{"bucket": ..., "key": ...}` for an object that is already stored.

## 1. Update the cluster

The cluster from O1 can stay. Re-running setup builds the new runtime image (it downloads
the three YOLOX models, about 160 MB, the first time), rebuilds the platform image and
registers the three functions:

```bash
bash scripts/setup-local.sh
```

## 2. Trigger tests (storage + HTTP)

```bash
.venv/bin/python -m pytest tests/e2e -v
```

12 tests, about a minute (longer if the functions are at zero and need a cold start):

| Test | Checks |
|---|---|
| storage trigger -> thumbnail | upload to uploads/photos/ creates outputs/thumbnail/<key>, a JPEG of at most 256 px |
| storage trigger -> detection | upload of the sample photo to uploads/detect-tiny/ creates outputs/yolo-tiny/<key>.json with a "dog" detection |
| storage trigger, other prefix | an upload that matches no function starts nothing |
| HTTP trigger, wait (thumbnail, detection) | 200 with the result; the output exists |
| HTTP trigger by reference | JSON {bucket, key} runs the function on a stored object |
| HTTP trigger, async | 202 with a job id, the result appears at /results/<job id>, and in the dashboard history |
| bad requests | empty body, broken JSON, missing key -> 400; unknown function -> 404 |
| function error | a non-image -> 500 with the Python error; the next request still succeeds |

## 3. Scaling check (0 -> 10 -> 0)

```bash
.venv/bin/python bench/o3_scaling.py
```

It waits until `yolo-m` has no pods, uploads 500 images at 50 per second, and records once a
second how many pods are wanted and ready, the queue length and the results so far, until the
function is back at zero. About 3 minutes. It ends with four checks:

* started from 0 pods
* reached 10 ready pods
* every upload produced a result
* back to 0 pods 55-75 s after the last result (cooldown 60 s)

To show that the idle time is configurable, run it again with another cooldown (this changes
the function's setting, like editing it in the dashboard):

```bash
.venv/bin/python bench/o3_scaling.py --cooldown 30
```

Set it back afterwards with `--cooldown 60` on the next run, or in the dashboard. Other options:
`--count`, `--rate`, `--target`, `--trigger http` (the same burst as HTTP requests). The same
check as a pytest test: `VF_E2E_SCALING=1 .venv/bin/python -m pytest tests/e2e/test_scaling.py -v -s`.

Results are saved under `bench/results/o3-scaling-<function>-<time>/`: `timeline.csv` (one row
per second), `uploads.csv` (one row per upload) and `summary.json`.

## How the scaling works

```
queue fn:<name> grows ──> KEDA "backlog" trigger (redis list, 5 jobs per pod, checked every 1 s)
                          desired pods = ceil(queue length / 5), at most maxReplicas (10)
0 -> 1 pod:   KEDA itself, as soon as the queue is not empty
1 -> N pods:  the HPA KEDA creates; by default it can add up to 4 pods or double every 15 s
N -> 1 pod:   the HPA, 30 s after the queue is empty (scale-down stabilization window)
1 -> 0 pods:  KEDA, once the function has been idle for cooldownPeriod: no queued jobs and no
              request in the last 2 s (the "recent requests" trigger from O1)
```

So after a burst the expected timeline is: 10 pods while the queue is long, 1 pod about 30 s
after the last result, 0 pods about 60 s after the last result.

## Design decisions

* **Runtimes instead of per-function images.** A function picks a runtime (`python` or
  `python-onnx`); both images are built once by setup. This keeps registering a function
  instant and keeps the pull out of the cold start, at the cost of a fixed set of libraries.
  The models are baked into the python-onnx image (about 160 MB together), so a cold start
  never downloads a model.
* **One CPU and one inference thread per pod.** `yolo-*` set ONNX Runtime to one thread and the
  pod limit is one CPU, so throughput comes from more pods, which is what KEDA controls.
* **The scaling check uses a burst.** KEDA scales on the queue *backlog*: it only asks for 10
  pods when about 50 jobs are waiting. A steady stream that the pods keep up with never builds
  that backlog, so the check sends uploads faster than one pod can process them.
