# O1 runbook: dashboard, REST API, upload trigger

Objective O1 from the proposal: a dashboard form and REST API for registering a Python
function, and a pipeline where uploading an image to the object store triggers a registered
function that creates a thumbnail. Targets: at least 95% of 200 test uploads finish
successfully, and a warm container processes a 5 MB image in roughly 1 second or less.

## What was added

```
services/platform/      Node.js (Express 5): REST API + event gateway, one image, two commands
services/dashboard/     React (Vite) dashboard, built into the platform image, served by the API
functions/runtime-python/  generic Python runtime that runs registered functions
examples/thumbnail/     the thumbnail function (Pillow)
deploy/platform/        RBAC for the API, api + gateway Deployments and Services
bench/o1_uploads.py     the O1 checks (smoke, 200 uploads, warm 5 MB)
bench/seed_functions.py registers the thumbnail example through the API
```

How an upload becomes a thumbnail:

```
upload to uploads/photos/x.jpg (any S3 client, or the dashboard)
  -> RustFS bucket notification (webhook, bearer token)
  -> gateway: finds every ready function whose trigger matches bucket + prefix + suffix,
     drops duplicate deliveries, RPUSH job onto fn:<name>, records the arrival time
  -> KEDA sees fn:<name> > 0, scales fn-<name> 0 -> 1 (polling every 1 s)
  -> runtime pod: loads /code/handler.py, BLPOPs the job, downloads the image,
     calls handle(data, event), writes outputs/<name>/photos/x.jpg
  -> result:<job_id>, done:<job_id>, and a summary in invocations:<name> (dashboard)
```

Registering a function in the dashboard (or `POST /api/functions`) stores it in PostgreSQL
and applies three objects with server-side apply: a ConfigMap with the code, a Deployment of
the runtime image that mounts it, and a KEDA ScaledObject set from the chosen policy. The
bucket gets an event notification rule pointing at the gateway.

## 1. One-time: recreate the cluster

The dashboard (18080) and gateway (18081) need two new host ports, and kind can only add
port mappings when a cluster is created. Recreate it once. Images stay in the local registry
and the O0 results are files on the Mac, so nothing is lost.

```bash
bash scripts/teardown-local.sh
bash scripts/setup-local.sh
```

The first run builds two new images (runtime and platform), so allow about 15 minutes. It
ends by registering the thumbnail function. If `setup-local.sh` prints a warning about
ports, the teardown was skipped.

## 2. Use the dashboard

Open http://localhost:18080.

* **Functions** lists every function with its status, trigger, policy and live pod count.
* **New function** registers one. "Load thumbnail example" fills in the thumbnail code.
* **Upload & test** uploads images into a function's trigger bucket and shows, per image,
  whether it was a cold or warm start, how long it ran, and the thumbnail it produced.
* A function's page shows its pods, recent invocations (cold/warm, queue wait, duration,
  output link), lets you edit, redeploy or delete it, and shows the error if its pod crashes.

## 3. O1 checks

Run these one at a time:

```bash
.venv/bin/python bench/o1_uploads.py smoke
```

One upload straight to the object store (S3 API) and one HTTP-trigger call. If the upload
says "the gateway never received an event", see Troubleshooting.

```bash
.venv/bin/python bench/o1_uploads.py uploads
```

200 uploads of about 5 MB each, 5 per second (`--count`, `--rate`, `--size-mb` to change).
Reports the success rate (target at least 95%), latency from upload to result, how many
were cold starts and the peak number of pods.

```bash
.venv/bin/python bench/o1_uploads.py warm
```

20 uploads of about 5 MB, one at a time, after warming the function up. Reports the
processing time inside the pod (target about 1 s or less) and the end-to-end time.

Results are saved under `bench/results/o1-<mode>-<time>/`.

## 4. Writing a function

```python
def handle(data: bytes, event: dict):
    # data: the uploaded file; event: job_id, function, bucket, key, trigger, content_type, size
    return ...
```

The return value decides what is stored in the `outputs` bucket: `bytes` are written to
`outputs/<function>/<input key>`, a `dict` or `list` to `outputs/<function>/<input key>.json`,
`None` stores nothing. An exception marks the invocation as failed (shown in the dashboard)
and the pod keeps running. The runtime has Pillow, NumPy and boto3; there is no way to add
packages per function yet.

HTTP trigger, for any registered function:

```bash
curl -X POST --data-binary @photo.jpg -H 'content-type: image/jpeg' 'http://localhost:18081/invoke/thumbnail?wait=true'
```

## Design decisions and changes from the proposal

* **No image build per function.** The proposal had the API build a Docker image for every
  registered function. Instead, one runtime image is built once, and each function's code is
  mounted from a ConfigMap. Registering or editing a function takes about a second instead
  of a minute, there is no image builder or registry access inside the cluster to secure, and
  every function shares the same cached image, so cold starts don't include a per-function
  pull. The cost: functions can't bring their own Python packages. Per-function images are a
  possible stretch goal.
* **KEDA polls every 1 s for registered functions** (the API's `DEFAULT_POLLING_INTERVAL`).
  O0 showed this cuts the median cold start from 3.9 s to 1.7 s. `fn-detect` keeps its 5 s
  setting so the O0 measurements stay comparable.
* **The gateway does the matching, not the object store.** Each bucket gets one notification
  rule that sends every new object to the gateway, which then checks each function's prefix
  and suffix. S3-style notification rules can't overlap, so per-function rules would break as
  soon as two functions share a bucket.
* **Duplicate deliveries are dropped.** The gateway ignores an event for the same object and
  ETag seen in the last 60 s, because webhooks can be delivered more than once.
* **Dashboard uploads also notify the gateway directly** (deduplicated), so the dashboard
  works even if the object store's notifications are slow or misconfigured. The O1 benchmark
  uploads with the S3 API only, so it tests the real notification path.
* **Policy C (adaptive)** can already be selected; it behaves like Policy A until the policy
  controller is added in O5. The gateway already records every arrival time in Redis
  (`arrivals:<name>`), which is the input that controller needs.
* **Two KEDA triggers per function.** The Redis-list trigger (queue backlog) wakes functions
  from zero and scales them out. A second `metrics-api` trigger asks the gateway how many
  requests arrived in the last `pollingInterval + 1` seconds, so a busy function whose pod
  empties the queue instantly still counts as active and `cooldownPeriod` is measured from the
  last request (see O1-results.md, finding 3). `bench/keepalive_check.py` checks this.
* **RustFS sends events immediately (no queue).** With its webhook queue directory, RustFS
  sends events in batches every 5 s or 16 events, which made upload-triggered requests take
  about 5 s instead of 0.06 s (see O1-results.md). The queue directory is set to an empty
  value, which turns the queue off. `scripts/notify-mode.sh queued|direct` switches modes.
* **No authentication on the API or dashboard.** The proposal assumes trusted users; the
  webhook from the object store is the only call that needs a token.

## Troubleshooting

| Symptom | Check |
|---|---|
| http://localhost:18080 doesn't load | `./scripts/status.sh`; if setup warned about ports, recreate the cluster (section 1) |
| Function stuck at "error in pod" | the function page shows the pod's last error (usually a Python exception while loading `handler.py`) |
| smoke: "the gateway never received an event" | `kubectl --context kind-visionfaas -n visionfaas logs deploy/objectstore --tail=50` (webhook errors), and the function page's notice. If the object store rejects the notification target, its ARN may use another region: set `NOTIFY_QUEUE_ARN` in `deploy/platform/10-platform.yaml` and re-run setup. Dashboard uploads still work meanwhile. |
| Changed the runtime code, but pods run the old version | functions use `imagePullPolicy: IfNotPresent`; rebuild with a new tag, e.g. `IMAGE_TAG=0.1.1 bash scripts/setup-local.sh` |
| API or gateway logs | `kubectl --context kind-visionfaas -n visionfaas logs deploy/api` (or `deploy/gateway`) |
