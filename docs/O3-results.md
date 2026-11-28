# O3 results: storage and HTTP triggers, 0 -> N -> 0 autoscaling

Measured October 26, 2026 on the local kind cluster (same setup as O0 and O1, see
[O0-results.md](O0-results.md)). How to run: [O3-runbook.md](O3-runbook.md). Raw data:
`bench/results/o3-scaling-yolo-m-20261026-181313/` (cooldown 60 s) and
`bench/results/o3-scaling-yolo-m-20261026-181715/` (cooldown 30 s).

## Results against the O3 targets

| Target | Result | |
|---|---|---|
| Storage-upload trigger runs a function end to end, with an automated test | 3 tests pass (thumbnail, detection, upload outside every prefix starts nothing) | met |
| HTTP trigger runs a function end to end, with an automated test | 9 tests pass (wait, async + poll, by reference, bad requests, unknown function, function error) | met |
| Pods scale from zero to several replicas on queue length (initial target: 10) | **0 -> 10 ready pods** in both runs, 23 s and 29 s after the first upload | met |
| Back to zero after a configurable idle time (initial target: 60 s) | **0 pods 59 s** after the last result with cooldown 60 s, **27 s** with cooldown 30 s | met |

Trigger tests (`pytest tests/e2e`): **12 passed** in 9.1 s; the scaling test in the same suite is
opt-in and was run as the script instead. Scaling check (`bench/o3_scaling.py`): **all four
checks PASS** in both runs, and **500 / 500** uploads produced a result each time.

## The scaling runs

Function `yolo-m` (YOLOX-M, python-onnx runtime, Policy A, at most 10 pods, KEDA polling 1 s).
Each run: 500 uploads of the 164 kB sample photo to `uploads/detect-m/` in 10 s (50 per second),
through the real storage-trigger path, starting from zero pods.

![Pods and queue length over time in both runs](img/o3-scaling-timeline.png)

| | Cooldown 60 s | Cooldown 30 s |
|---|---|---|
| First pod ready | +2.1 s | +3.0 s |
| 1 -> 5 pods wanted / ready | +5.1 s / +6.1 s | +11.1 s / +13.1 s |
| 5 -> 10 pods wanted / ready | +20.1 s / +23.1 s | +26.1 s / +29.1 s |
| Longest queue | 473 jobs | 489 jobs |
| Last result | +99.9 s | +110.7 s |
| First scale-down step (after the last result) | 10 -> 5 pods, +10 s | 10 -> 8 pods, +5 s |
| Down to 1 pod (after the last result) | +25 s | +20 s |
| **Down to 0 pods (after the last result)** | **+59.2 s** | **+27.4 s** |
| All pods gone (after the last result) | +61.1 s | +29.4 s |
| Uploads with a result | 500 / 500 | 500 / 500 |

Times are from the first upload unless stated. The sampling is once a second, so each time is
accurate to about 1 s.

## Findings

1. **Scale from zero and back works as designed, and the idle time is a working setting.**
   Both runs started at zero pods, reached the 10-pod maximum while the queue was long, and went
   back to zero once the function had been idle for its cooldown. Changing the cooldown from 60 s
   to 30 s (through the API, like the dashboard does) moved the scale-to-zero point from 59 s to
   27 s after the last result. Both are 1-3 s short of the cooldown because the idle time starts
   when the queue empties, which is when the last jobs are *taken*, about one processing time
   (~1.8 s) before the last result is written.

2. **Scale-up comes in steps 15 s apart.** KEDA itself takes the function from 0 to 1 pod within
   about a second of the first upload. Beyond one pod the Kubernetes HPA that KEDA creates is in
   charge, and with its default settings it adds at most 4 pods or doubles the count every 15 s.
   So 1 -> 5 -> 10 took two steps, and the 10th pod was ready 23-29 s after the burst began,
   even though the queue asked for 10 pods from the 5th second on. When the first step lands
   depends on where the HPA's 15-second cycle happens to be (5 s vs 11 s here). A faster scale-up
   is one setting away (`advanced.horizontalPodAutoscalerConfig.behavior.scaleUp` in the
   ScaledObject) and is worth comparing in the policy experiments (O5/O6).

3. **Scale-down: the HPA steps down first, KEDA removes the last pod.** The HPA keeps the highest
   pod count recommended in the last 30 s (the stabilization window set by the platform). The
   queue was already shrinking during the last half-minute of work, so the HPA came down to 5 or 8
   pods 5-10 s after the last result and to 1 pod after 20-25 s. KEDA then scaled 1 -> 0 at the
   cooldown. The pods that were removed early were idle; no job was lost or retried.

4. **Ten pods did not mean ten times the throughput on the laptop.** The time to process one
   image grew with the number of pods running at once:

   ![Time per image by number of running pods](img/o3-processing-vs-pods.png)

   | Running pods | Median time per image | Throughput (from the timeline) |
   |---|---|---|
   | 1 | 0.80 s | about 1.2 images/s |
   | 5 | 1.14 s | 4.2-4.3 images/s |
   | 10 | 1.85 s | 5.2-5.6 images/s |

   Each pod runs inference on one thread with a 1-CPU limit, but the 10 CPUs Docker Desktop is
   given are the Mac's own cores, shared with the object store, Redis, PostgreSQL, KEDA, the
   gateway and macOS itself. Going from 5 to 10 pods added only about 25% throughput. This is a
   property of the single test machine, not of the scaling logic (Kubernetes ran exactly the pods
   it was asked to run), but it matters for the evaluation: on AWS (O5/O6) the node size should
   match `maxReplicas`, otherwise extra pods mostly share the same CPUs.

5. **The latency in these runs is queueing, by design.** The median time from upload to result
   was 50 s (cooldown 60 s run) and 58 s (cooldown 30 s run) because 500 jobs arrived in 10 s,
   far faster than even 10 pods can process them. These runs test scaling, not response time;
   warm per-request latency was measured in O1 (0.066 s median for the thumbnail function).

## What this means for the next milestones

* O4 (metrics): the timeline the scaling script records (pods wanted / ready, queue length,
  results) is what the Prometheus dashboard should show live.
* O5/O6 (policies): the HPA's 15-second scale-up steps and the 30-second scale-down window are
  now measured, so their effect can be kept separate from the keep-alive policies being compared.
