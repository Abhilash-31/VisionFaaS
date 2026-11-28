# O0 runbook: local cluster and cold-start baseline

Objective O0 from the proposal: set up a local Kubernetes cluster with MinIO,
PostgreSQL and Redis (we use RustFS in place of MinIO, see "Things worth knowing"), measure the cold start of a first detection container over at
least 20 runs (median and 95th percentile), and check that changing a KEDA
ScaledObject's cooldown on a running system takes effect (Policy C depends on it).

## 0. One-time prerequisites

1. Docker Desktop running. In *Settings > Resources* give it at least 4 CPUs and 6 GB
   of memory if the Mac allows (the cluster idles at about 2 GB).
2. Command-line tools: `brew install kind kubectl helm`
3. Python 3.9 or newer (`python3 --version`). If it is older: `brew install python@3.12`.

## 1. Bring everything up

```bash
cd ~/Documents/VisionFaaS
./scripts/setup-local.sh
```

What it does, in order: starts a local image registry on `localhost:5001`, creates the
kind cluster `visionfaas`, installs KEDA with Helm, deploys PostgreSQL, Redis and the RustFS object store,
builds and pushes the `fn-detect` image, deploys the function (0 replicas, KEDA
ScaledObject with Policy A), creates `.venv/` with the benchmark dependencies, and
creates the buckets `inputs`, `outputs`, `models` with a sample image.

Check it: `./scripts/status.sh`. fn-detect should show `0/0` replicas.
The object store's web console (RustFS) is at http://localhost:19001 (user `visionfaas`, password `visionfaas-dev-only`).

## 2. Smoke test

```bash
.venv/bin/python bench/smoke_test.py
```

Expect a few seconds of wait (0 -> 1 pod), then detections such as bicycle, car and dog.
About 60 s later (the Policy A cooldown) `./scripts/status.sh` shows 0 pods again.

## 3. Cold-start baseline (the O0 numbers)

Two variants, 20 runs each:

```bash
# image already cached on the node (the usual case on a warm node)
.venv/bin/python bench/coldstart.py --runs 20

# image removed from the node before every run, so the pull is part of the cold start
.venv/bin/python bench/coldstart.py --runs 20 --cold-image
```

Each run waits until the function is at zero pods, pushes one job (cold), then a second
job to the same pod (warm). During the benchmark the cooldown is temporarily set to 10 s
so runs don't wait a minute each; the original value is restored at the end. Expect
roughly 10 minutes per 20 runs.

Before each job the script waits a random 0-5 s (one KEDA polling interval). Without
that, every job would arrive at the same point in KEDA's polling cycle, because the
previous run ended on a KEDA poll, and the activation step would look much more stable
than it is for real uploads. Runs that are not clean measurements (job went to a warm
pod, or `--cold-image` didn't really remove the image) are marked `valid=False` in
`runs.csv` and left out of the summary.

Output goes to `bench/results/coldstart-<timestamp>/`:

* `runs.csv`: one row per run with every step
* `summary.json`: median, p95, min, max per step, plus tool versions and settings

Printed summary columns:

| Step | Meaning | Clock |
|---|---|---|
| activation | job queued until the pod object exists: KEDA noticing the queue (up to `pollingInterval`, 5 s here) and scaling 0 -> 1 | Mac (pod watch) |
| scheduling | pod created until bound to a node | Mac (pod watch) |
| image pull | from the kubelet's `Pulled` event; 0 when the image was already on the node | kubelet |
| container start | bound until the worker process starts, minus the pull (sandbox, container, interpreter) | Mac, worker start mapped via clock offset |
| python imports | numpy, onnxruntime, boto3, redis imported | worker |
| model load | ONNX file to ready `InferenceSession` | worker |
| fetch image | download the input from the object store | worker |
| inference | `session.run()` only | worker |
| other | the remainder (pre/post-processing, Redis round trips, result notification) | derived |

The steps add up to the end-to-end cold time. The proposal's five steps map to:
scheduling, image pull, container start (= container start + python imports), model
load and inference. Activation is an extra step that the proposal didn't list; it is
caused by KEDA's polling and matters for all three policies, so we report it.

## 4. Cooldown patch check (Policy C prerequisite)

```bash
.venv/bin/python bench/cooldown_check.py
```

* **static**: sets cooldownPeriod to 20 s and then 60 s, runs one job each, and measures
  how long after the queue emptied the Deployment went to 0 replicas.
* **live**: sets 120 s, runs a job, and *while the pod is idle* patches it to 20 s. PASS
  means KEDA used the new value without a restart, which is what the Policy C controller
  relies on.

Each check passes if the observed delay is within `cooldown ± pollingInterval` (plus a
few seconds of slack). Takes about 4 minutes. Results: `bench/results/cooldown-check-<timestamp>/`.

## 5. What to record for the O0 write-up

* median and p95 of every step, for both the cached-image and the cold-image runs
* image size (printed by `setup-local.sh`, also in `runs.csv` as `image_bytes` for cold-image runs)
* the cooldown check table
* tool versions (in `summary.json`)

## 6. Model-size comparison (RQ1, added after the first baseline)

The first baseline showed that YOLOX-Tiny loads in about 0.05 s, so model loading is
only ~1% of its cold start. To see how that changes with model size, the same function
is deployed with three bigger YOLOX models, each as its own function (own Deployment,
ScaledObject and queue, all at zero pods when idle):

| Function | Model | Model file | Input |
|---|---|---|---|
| `fn-detect` | YOLOX-Tiny | 20 MB | 416 |
| `fn-detect-s` | YOLOX-S | 36 MB | 640 |
| `fn-detect-m` | YOLOX-M | 101 MB | 640 |
| `fn-detect-l` | YOLOX-L | 217 MB | 640 |

```bash
./scripts/deploy-model-variant.sh s m l        # builds + deploys all three (~5-10 min)

.venv/bin/python bench/coldstart.py --function detect-s --runs 20
.venv/bin/python bench/coldstart.py --function detect-m --runs 20
.venv/bin/python bench/coldstart.py --function detect-l --runs 20
```

Add `--cold-image` to any of them to include the image download. Compare `model load`,
`inference` and `END-TO-END cold` across the four summaries; the result folders are
named `coldstart-detect-s-...` and so on.

## 7. Polling-interval comparison (how much of the cold start is KEDA polling)

```bash
.venv/bin/python bench/coldstart.py --runs 20 --polling-interval 1
```

Same as section 3 but KEDA checks the queue every 1 s instead of 5 s during the run (the
original value is restored afterwards). The difference in `activation` between this run
and the 5 s run is the cost of polling.



* **The model may be smaller than the rest of the cold start.** In a quick test outside
  Kubernetes, YOLOX-Tiny (20 MB) loaded in about 0.1-0.2 s while the Python imports took
  about 0.3 s. If the O0 numbers confirm that, RQ1's answer for YOLOX-Tiny is "container
  and runtime startup dominate". A bigger model (for example YOLOX-S or YOLOX-M) would show the model-load effect more clearly. That's a team decision for
  O2, and `MODEL_URL` / `MODEL_SHA256` in `functions/detect/Dockerfile` make it a
  one-line change.
* **Redis lists and cooldown.** KEDA sees only the jobs still waiting in the list. Once a
  worker takes a job, the list can be empty while the job is still running, so the
  cooldown clock starts at dequeue time, not at completion. Fine for short jobs; keep it
  in mind if a function ever runs longer than its cooldown.
* **N -> 1 is not KEDA's cooldown.** Scaling between 1 and N is done by the HPA KEDA
  creates; its scale-down window is set to 30 s in `fn-detect.yaml` (HPA default 300 s).
  Relevant for O3.
* **Why RustFS instead of MinIO.** The proposal names MinIO, but MinIO deleted its
  community images from Docker Hub (Sep 2026) and quay.io stopped serving them, so they
  can no longer be pulled. RustFS is an Apache-2.0, MinIO-compatible S3 server that is
  still maintained and also supports bucket event webhooks. The worker and benchmarks only
  use the standard S3 API (boto3), so this is a swap of one manifest; on AWS we use S3
  itself. Worth one sentence in the report. RustFS is pulled as `:latest`; `setup-local.sh`
  prints the exact image digest so we can pin it for the final experiments.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Docker is not running` | open Docker Desktop and wait for "Engine running" |
| pods `Pending` | give Docker Desktop more memory/CPU |
| `ErrImagePull` for fn-detect | `docker ps` should show `kind-registry`; re-run `setup-local.sh` |
| `bind: address already in use` on 15432/16379/19000 | something else uses that port; stop it or change `deploy/kind/kind-config.yaml` and the `VF_*` env vars |
| smoke test times out | `kubectl --context kind-visionfaas -n visionfaas logs deploy/fn-detect`, and `-n keda logs deploy/keda-operator` |
| start over | `./scripts/teardown-local.sh --all` then `./scripts/setup-local.sh` |
