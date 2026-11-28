# O1 results: upload -> thumbnail pipeline

Measured October 26, 2026 on the local kind cluster (same setup as O0, see
[O0-results.md](O0-results.md)). Raw data: `bench/results/o1-uploads-20261026-170955/` and
`bench/results/o1-warm-20261026-171217/`. How to run: [O1-runbook.md](O1-runbook.md).

Function under test: `thumbnail` (examples/thumbnail/handler.py), registered through the
REST API, Policy A (scale to zero, 60 s cooldown, KEDA polling 1 s), storage trigger
`uploads/photos/`. Uploads were made with the S3 API directly against the object store, so
every job went through the real path: RustFS event notification -> gateway -> Redis queue ->
function pod.

## Results against the O1 targets

| Check | Result | Target | |
|---|---|---|---|
| 200 uploads of ~5 MB, 5 per second | **200 / 200 succeeded (100%)** | at least 95% | met |
| Warm processing of a ~5 MB image | **0.094 s median** (p95 0.103 s, 20 requests) | about 1 s or less | met |
| Storage trigger end to end (smoke test) | thumbnail written; cold start, 3.36 s after upload | works | met |
| HTTP trigger (smoke test) | ok, 0.05 s (warm) | works | met |

## Where the time went (200-upload run)

| Step | Median | p95 | Max |
|---|---|---|---|
| Upload finished -> job queued by the gateway | 1.67 s | 3.11 s | 5.00 s |
| Waiting in the Redis queue | 0.49 s | 1.01 s | 1.06 s |
| Processing in the pod (download, thumbnail, upload) | 0.068 s | 0.079 s | 0.117 s |
| **Upload finished -> result available** | **2.20 s** | **3.18 s** | **5.06 s** |

Peak pods: 1. Total time for 200 uploads: 44 s.

In the warm run (one upload at a time), *upload -> job queued* was almost exactly 5 s for
every request (median 4.98 s, max 5.04 s), so end-to-end was about 5.05 s even though the
pod only worked for 0.09 s.

## Findings

1. **Both O1 targets are met with a wide margin.** Every upload produced a thumbnail, and a
   warm pod handles a 5 MB image in under 0.1 s, about a tenth of the 1 s target.

2. **The object store's event delivery, not the function, dominates latency.** The time
   from upload to the gateway receiving the event behaves like a 5-second timer: it is
   spread between 0 and 5 s when uploads arrive continuously, and it sits at exactly 5 s
   when each upload follows the previous result (the uploads then always land just after a
   delivery). Queue waits of up to 1 s in the 200-upload run fit the same picture: events
   arrive in batches of about 25 (5 s x 5 uploads/s), which one pod works through one by one.
   The likely cause is that RustFS, when given a queue directory for webhook events
   (`RUSTFS_NOTIFY_WEBHOOK_QUEUE_DIR_PRIMARY`), stores events first and sends them from that
   store on a timer. Without the queue directory events should be sent immediately, at the
   cost of losing events that arrive while the gateway is down. This needs one experiment to
   confirm.

3. **KEDA does not see a busy function as active.** The warm run had two cold starts
   (requests 4 and 17, about 65 s apart) although a request arrived every 5 s. KEDA's
   Redis-list trigger only counts jobs still *waiting* in the queue. A warm pod takes each job
   within milliseconds, so KEDA's once-a-second check almost always finds the queue empty,
   decides the function has been idle for the whole cooldown, and scales it to zero while it
   is still serving traffic. In other words, KEDA's cooldown currently means "time since the
   queue last had a backlog", not "time since the last request". This affects Policies A and C
   directly and must be fixed before the policy experiments (O5/O6).

4. **No scale-out happened** (peak 1 pod): at 5 uploads/s with 0.07 s of work each, one pod is
   only about 35% busy. Testing 0 -> N -> 0 (O3) needs a heavier load, for example the
   detection function or a higher upload rate.

## Final measurements (after both fixes)

Same checks, re-run on October 26 with direct event delivery and the KEDA "recent requests"
trigger in place:

| 200 uploads of ~5 MB, 5 per second | First run | **After fixes** |
|---|---|---|
| Succeeded | 200 / 200 | **200 / 200** |
| Upload finished -> job queued, median (p95) | 1.67 s (3.11 s) | **0.001 s (0.056 s)** |
| Upload finished -> result, median (p95) | 2.20 s (3.18 s) | **0.066 s (0.075 s)** |
| Processing in the pod, median | 0.068 s | 0.065 s |
| Cold starts | 0 (pod already warm) | 1 (the first upload; max latency 1.14 s) |

Keep-alive check (`bench/keepalive_check.py`, a request every 5 s for 95 s, cooldown 60 s):
**1 cold start (the first), one pod throughout, scaled to zero 61.0 s after the last
request** (expected 59-66 s): both checks PASS.

Raw data: `bench/results/o1-uploads-20261026-173250`, `bench/results/keepalive-thumbnail-20261026-173630`.

With both fixes, the end-to-end latency of an upload-triggered warm request is now the
function's own processing time plus about 1 ms.

## Fixes made after these measurements

* **KEDA now sees recent requests (confirmed).** Every function's ScaledObject has a second trigger, a
  `metrics-api` trigger that asks the gateway how many requests arrived in the last
  `pollingInterval + 1` seconds (`GET /keda/activity/<name>`, counted from `arrivals:<name>`).
  The function stays active while requests keep coming, so `cooldownPeriod` now counts idle
  time from the last request, as the proposal intends. Scale-out is still driven by queue
  length, and Policy C still works by patching `cooldownPeriod`. Checked with
  `bench/keepalive_check.py`: 20 requests, one every 5 s for 95 s with a 60 s cooldown, gave
  **1 cold start (the first) and a single pod for the whole run**, where the same pattern
  had a cold start roughly every 65 s before the fix. The function scaled to zero about
  62 s after the last request (cooldown 60 s + activity window 2 s), as intended.
  (`bench/results/keepalive-thumbnail-20261026-172512`; that run printed 56.9 s and FAIL
  because the first version of the script started its clock about 5 s after the last
  request. Fixed.)
* **Event delivery delay: cause found and fixed.** RustFS's source code (`crates/notify`,
  `crates/targets`, replay worker) shows that webhook events written to a queue directory are
  sent in batches **every 5 seconds or every 16 events** (hard-coded `batch_timeout = 5 s`,
  batch size 16). That matches the measurements exactly: one-at-a-time uploads waited the
  full 5 s; a steady stream got batches. Leaving the queue-directory setting out does not
  help (RustFS then falls back to `/opt/rustfs/events`, which is not writable, and the webhook
  target fails); setting it to an empty string turns the queue off and RustFS sends each event
  while handling the upload. Same test, 10 warm requests with ~5 MB images, back to back:

  | | queued (before) | direct (now the default) |
  |---|---|---|
  | Upload finished -> job queued, median | 4.979 s | **0.001 s** |
  | Upload finished -> result, median (p95) | 5.055 s (5.077 s) | **0.064 s (0.067 s)** |
  | Processing in the pod, median | 0.092 s | 0.063 s |

  Upload-triggered requests became about **79 times faster** end to end. Trade-off: with no
  queue, an event that arrives while the gateway is down is lost (rare here; dashboard uploads
  also notify the gateway directly). `scripts/notify-mode.sh direct|queued` switches modes.
  Raw data: `bench/results/o1-warm-20261026-172856` (queued) and `o1-warm-20261026-173010` (direct).
