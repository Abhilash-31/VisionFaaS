# O6 runbook: evaluating the keep-alive policies

Objective O6 from the proposal: the policies compared on steady and bursty traffic, with at
least 3 runs each. Measured on the AWS instance from O5, with the traffic sent from the instance
itself (O5 finding 4: from the Mac, the upload through the SSH tunnel dominated the latency).

## What was added

```
services/platform/src/policy.js     Policy C2 (adaptive-pct) next to Policy C; tests in test/policy-c2.test.js
services/dashboard                  C2 in the policy list, its idle time on the function page
bench/o6_traffic.py                 the two traffic patterns (reproducible from a seed)
bench/o6_sim.py                     the same patterns replayed through the policies' rules, offline
bench/o6_eval.py                    the experiment: 4 policies x the patterns x N runs, on the cluster
bench/o6_report.py                  tables and charts from a results folder
scripts/deploy-aws.sh               run / runlog / fetch: run a benchmark on the instance, copy results back
```

## The policies compared

| | Function | Rule | Start |
|---|---|---|---|
| A, scale to zero | `o6-a` | idle time fixed at 60 s | 0 pods |
| B, warm pool | `o6-b` | always at least 1 pod | 1 pod |
| C, adaptive (EWMA) | `o6-c` | 1.5 x the predicted gap (O5) | 0 pods, 60 s until 4 requests |
| C2, adaptive (p95) | `o6-c2` | 1.1 x the 95th percentile of the last 100 gaps (added in O6) | 0 pods, 60 s until 8 gaps |

All four run YOLOX-Tiny (the python-onnx runtime, HTTP trigger, up to 10 pods) and get exactly
the same requests at the same moments, so each run compares the policies on identical traffic.

**Why C2.** Policy C predicts the *average* gap. With random arrivals, about 22% of gaps are
longer than 1.5 x the average (for exponentially distributed gaps, e^-1.5), so C releases the pod
before roughly one request in five. C2 instead covers *most* of the gaps seen so far, the idea of
the keep-alive policy in Shahrad et al., "Serverless in the Wild" (USENIX ATC 2020), which uses a
high percentile of each application's idle times. Settings: `POLICY_C2_PERCENTILE` (0.95),
`POLICY_C2_MARGIN` (1.1), `POLICY_C2_MIN_GAPS` (8), `POLICY_C2_MAX_GAPS` (100) on the API.

## The traffic

| Pattern | Requests | Per 20-minute run |
|---|---|---|
| steady | random arrivals (Poisson), one every 20 s on average | about 60 |
| bursty | bursts of 5-15 requests about 2 s apart, then a pause of 10 to 240 s (log-uniform) | about 130 |

Run k of each pattern uses seed k, so the runs differ from each other but can be repeated
exactly. The steady average (20 s) and the pause range were chosen with the offline simulation
(`python3 bench/o6_sim.py --seeds 30`) so that the policies' differences show: many gaps fall
between C's idle time and A's 60 s.

## What is measured

Per request: latency (sent until the result came back), and whether it **waited for a pod
start** (the pod that served it became ready after the request was queued; both times from the
cluster's clock). Per policy and run: the share of requests that waited, latency p50 / p95 / p99,
and **pod-seconds** (pods existing x seconds, from the first request until 120 s after the
schedule ends), the machine time the policy used.

## 1. Start the instance and update it

In **CloudShell** (the same region tab as before, us-east-2):

```bash
cd ~/visionfaas
```

```bash
bash scripts/deploy-aws.sh start
```

It prints the instance's new address. On the **Mac** (`cd ~/Documents/VisionFaaS` first):

```bash
bash scripts/deploy-aws.sh attach <IP>
```

```bash
bash scripts/deploy-aws.sh install
```

```bash
bash scripts/deploy-aws.sh logs
```

`install` copies the project (with Policy C2) and re-runs the installation, which rebuilds the
platform image; about 10 minutes. It ends with `BOOTSTRAP-EXIT=0`.

## 2. A short trial (about 15 minutes)

```bash
bash scripts/deploy-aws.sh run '.venv/bin/python bench/o6_eval.py --quick'
```

```bash
bash scripts/deploy-aws.sh runlog
```

One 4-minute run of each pattern. It ends with a table per pattern and `RUN-EXIT=0`.

## 3. The experiment (about 2.5 hours)

```bash
bash scripts/deploy-aws.sh run '.venv/bin/python bench/o6_eval.py'
```

3 runs x 2 patterns, 20 minutes of traffic each, alternating steady and bursty. It runs on the
instance: the Mac can sleep or be closed meanwhile. `runlog` shows the progress at any time
(Ctrl-C stops following, not the run). If it stops part way (for example when the
instance is stopped), start it again with `--resume`: finished runs are skipped.

## 4. Results

On the Mac:

```bash
bash scripts/deploy-aws.sh fetch
```

The report needs matplotlib, once:

```bash
.venv/bin/pip install matplotlib
```

```bash
.venv/bin/python bench/o6_report.py bench/results/o6-eval-<time> --img docs/img
```

Then stop the instance in CloudShell:

```bash
bash scripts/deploy-aws.sh stop
```

Cost: about 3 hours at $0.58 per hour, under $2 of the AWS credits.

**Spend limit.** The account's spend limit (AWS Settings > Billing) counts usage before credits,
and its optional *early cost controls* act on the forecast, not on what was spent. With the
instance running, the forecast is $0.58 x the hours left in the month, so with a $20 limit AWS
first blocked new resources and then stopped the instance part way through the first attempt
(actual spend: under $1). Before a long run, turn the early cost controls off (keep the limit
itself as the safety net) or raise the limit above that forecast.
