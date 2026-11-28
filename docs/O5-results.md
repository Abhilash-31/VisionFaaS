# O5 results: keep-alive policies A, B, C and the AWS deployment

Measured October 27-28, 2026: on the local kind cluster (same setup as O0-O4, see
[O0-results.md](O0-results.md)), and on AWS (one `c7g.4xlarge` EC2 instance in us-east-2, 16 vCPUs,
32 GiB, arm64, k3s). How to run: [O5-runbook.md](O5-runbook.md). Raw data:
`bench/results/o5-policies-20261027-214610/` (local), `o5-policies-20261027-234617/` and
`o5-policies-20261028-000004/` (AWS).

## Results against the O5 targets

| Target | Result | |
|---|---|---|
| Policies A (scale to zero), B (warm pool), C (adaptive keep-alive), selectable per function | All three run side by side as separate functions (`policy` field of the function, set through the API or the dashboard). Policy C's controller sets each adaptive function's idle time from its traffic; 9 unit tests. | met |
| The policies behave as designed | Policy check (`bench/o5_policy_check.py`): **9 / 9 checks pass** on the local cluster and on AWS | met |
| One-script deployment to AWS (k3s on EC2) | `scripts/deploy-aws.sh up` creates the instance and installs k3s, KEDA, the platform and monitoring (`BOOTSTRAP-EXIT=0`); the same `setup-local.sh` as on the Mac runs on the instance | met |

## The policy check

Three copies of the thumbnail function, one per policy, all with a start idle time of 60 s. Each
gets one HTTP request every 8 s for 2 minutes (16 requests), starting from zero pods for A and C
and one warm pod for B, then 100 s without requests.

![Pods and idle time per policy on AWS](img/o5-policies-aws.png)

| | A, scale to zero | B, warm pool | C, adaptive |
|---|---|---|---|
| Cold starts (local / AWS run 1 / AWS run 2) | 1 / 1 / 1 | 0 / 0 / 0 | 1 / 1* / 1 |
| Idle time at the last request | 60 s | (never scales to 0) | 12 s / 12 s / 13 s |
| 0 pods after the last request | 61 s / 63 s / 64 s | never | 14 s / 15 s / 17 s |
| Ready pod-seconds in the 100 s after the last request | 61 / 62 / 63 | 101 / 101 / 101 | 14 / 14 / 16 |
| C reached its new idle time, after the first request | | | 38 s / 30 s / 29 s |
| Median request latency (local / AWS run 2) | 0.039 s / 1.39 s | 0.036 s / 1.39 s | 0.037 s / 1.44 s |
| Requests that succeeded | 16 / 16 in every run | 16 / 16 | 16 / 16 |

\* counted as warm by the first AWS run's check; see finding 5.

The sampling is once a second, so each time is accurate to about 1 s.

## Findings

1. **The three policies behave the same on the laptop and on AWS.** A scaled to zero 61-64 s
   after the last request (its 60 s idle time plus KEDA's polling), B never did, and C scaled to
   zero 14-17 s after the last request. The numbers differ by 1-3 s between the three runs, the
   accuracy of the 1 s sampling plus KEDA's 1 s polling.

2. **Policy C learns the request rate within half a minute.** It needs 4 requests (24 s at one
   every 8 s) before it predicts anything, and the controller looks every 15 s, so the idle time
   went from 60 s to 12-13 s (1.5 x the 8 s gap) 29-38 s after the first request. It changed
   KEDA's setting once and then left it, because later predictions moved by less than 10%.

3. **On regular traffic, C gives A's cold starts at a quarter of A's idle cost.** Both had exactly
   one cold start (the first request, which found no pod), because a request arrived every 8 s,
   well inside both idle times. After the traffic stopped, C held its pod for 14-16 pod-seconds,
   A for 61-63, and B for the whole 101 s window (and indefinitely afterwards). B avoided the one
   cold start by paying for a pod that never goes away. The trade-off shows when the gaps between
   requests fall between C's idle time and A's (here 12-60 s): there C releases the pod and pays a
   cold start that A avoids. That is the case the O6 evaluation's bursty traffic will measure.

4. **Request latency on AWS was mostly the trip from the Mac.** The median was 1.4 s on AWS
   against 0.04 s locally, for all three policies alike, including B's always-warm pod. The
   requests went from the Mac in Texas through the SSH tunnel to Ohio, and each carried the
   image. The platform's own timestamps show where the time went: the time from sending a request to
   its job reaching the queue varied by up to 1.7 s between requests sent exactly 8 s apart,
   so the delay happened before the job was queued, in the upload. Inside the cluster a cold start
   took about 1 s: C's and A's pods started 0.9-1.0 s after the first job was queued. For O6, the
   traffic generator should run on the instance itself, so that the measurements show the
   platform and the policies rather than the home internet connection.

5. **A correction to the check.** The first AWS run counted C's first request as warm (8 / 9
   checks). The timeline shows C at 0 pods until after that request was sent, so it was a cold
   start that the check missed. The old rule compared the pod's start time (the instance's clock)
   with the time the Mac sent the request (the Mac's clock). The check now compares the pod's start
   with the time the platform queued the job, both from the instance's clock, and records the
   difference per request (`pod_age_s` in `requests.csv`). The second AWS run counted it
   correctly. The exact cause of the miss was not established: the measured gap between the two
   clocks (the instance up to about 1 s ahead) would not by itself explain it. The new rule does
   not depend on either clock agreeing.

## The AWS deployment

* **Instance:** one `c7g.4xlarge` (16 vCPUs, 32 GiB, arm64 like the Mac, so the same images),
  Ubuntu 24.04, 40 GB gp3 disk, in us-east-2. On-demand price $0.58 per hour while it runs; while
  stopped, only the disk is billed (about $3.20 a month). The instance was stopped after the runs.
* **Access:** only SSH (port 22) is open, and only to the Mac's and CloudShell's addresses. The
  dashboard, Grafana, the gateway and kubectl are reached through an SSH tunnel on the local
  ports + 10000 (dashboard `localhost:28080`, Grafana `localhost:23000`).
* **Account restriction:** the AWS account was created with AWS's newer sign-up ("projects"),
  whose organization policy denies EC2 calls made from outside AWS, even with full
  administrator rights. The same `run-instances` call that was denied from the Mac succeeded in
  AWS CloudShell. So `deploy-aws.sh` is split: the commands that create, stop, start and delete the
  instance run in CloudShell, and the ones that use it (`attach`, `logs`, `tunnel`, `env`) run on
  the Mac, which needs no AWS keys. The installation itself runs on the instance (about 20
  minutes), so it does not depend on the CloudShell session staying open.
* **Fixed during deployment:** k3s's built-in `kubectl` reads its own configuration file unless
  `KUBECONFIG` is set, so the first installation could not find the `visionfaas-aws` context. The
  bootstrap now sets it, and `deploy-aws.sh install` re-runs the installation on an existing
  instance.

## What this means for the next milestones

* O6 (evaluation, Nov 9-18): three policies x steady and bursty traffic x 3+ runs, on AWS, with
  the traffic generator running on the instance (finding 4). Bursty traffic with gaps between 12
  and 60 s is where A and C should differ in cold starts, and where C's restart after idle periods
  matters.
* Cost: about $0.58 per running hour. The O6 runs should be scripted to run back to back, with
  the instance stopped in between.
