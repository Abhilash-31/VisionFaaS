# O6 results: the keep-alive policies on steady and bursty traffic

Measured October 28-29, 2026 on AWS: one `c7g.4xlarge` instance in us-east-2 (16 vCPUs, 32 GiB,
arm64, k3s), the platform from O5, with the traffic sent from the instance itself. How to run
and what each measure means: [O6-runbook.md](O6-runbook.md). Raw data:
`bench/results/o6-eval-20261028-233132/` (per run: `schedule.json`, `requests.csv`,
`timeline.csv`, `summary.json`; tables: `report.md`).

## Results against the O6 target

| Target | Result | |
|---|---|---|
| Policies A, B, C compared on steady and bursty traffic, 3+ runs each | **4 policies** (A, B, C and the tuned C2 added in O6) x 2 patterns x **3 runs** of 20 minutes; every run gave all four policies the same requests at the same moments | met |
| All requests served | **2,232 of 2,232** (558 per policy), none failed | met |
| Proposal hypothesis: adaptive keep-alive lowers p95 latency by about 40% compared with scale to zero | **Not supported** against Policy A with a 60 s idle time: C's p95 was 43% *higher* on steady traffic and 17% higher on bursty traffic; C2's was 24% and 14% higher. The adaptive policies used less machine time instead (finding 5). | not met |

## Results

A request **waited for a pod start** if the pod that served it became ready after the request
arrived. **Pod-seconds** are pods existing x seconds, from the first request until 120 s after
the 20-minute schedule, i.e. the machine time the policy used (B's pod runs the whole 1,320 s).

### Steady traffic: random arrivals, one every 20 s on average (3 runs, 170 requests per policy)

| Policy | Waited for a pod start | Mean latency | p50 | p95 | p99 | Pod-seconds per run | vs A |
|---|---|---|---|---|---|---|---|
| A, scale to zero (60 s) | 10 / 170 (5.9%) | 0.340 s | 0.217 s | 1.856 s | 2.556 s | 1138 ± 119 | |
| B, warm pool | **0** (0%) | **0.217 s** | 0.219 s | 0.231 s | 0.260 s | 1321 ± 1 | +16% |
| C, adaptive (EWMA) | 48 / 170 (28.2%) | 0.798 s | 0.227 s | 2.653 s | 2.706 s | **881 ± 95** | **-23%** |
| C2, adaptive (p95) | 11 / 170 (6.5%) | 0.365 s | 0.222 s | 2.299 s | 2.658 s | 1115 ± 97 | -2% |

### Bursty traffic: bursts of 5-15 requests, pauses of 10-240 s (3 runs, 388 requests per policy)

| Policy | Waited for a pod start | Mean latency | p50 | p95 | p99 | Pod-seconds per run | vs A |
|---|---|---|---|---|---|---|---|
| A, scale to zero (60 s) | 38 / 388 (9.8%) | 0.381 s | 0.216 s | 1.995 s | 2.594 s | 790 ± 104 | |
| B, warm pool | **0** (0%) | **0.223 s** | 0.218 s | 0.286 s | 0.390 s | 1321 ± 1 | +67% |
| C, adaptive (EWMA) | 76 / 388 (19.6%) | 0.570 s | 0.221 s | 2.339 s | 2.761 s | **377 ± 109** | **-52%** |
| C2, adaptive (p95) | 51 / 388 (13.1%) | 0.460 s | 0.221 s | 2.278 s | 2.767 s | 646 ± 15 | -18% |

Latencies pool all three runs; pod-seconds are the mean ± standard deviation over the runs (the
runs differ in length of traffic: 46-65 steady and 90-179 bursty requests).

### Per run (requests that waited / pod-seconds)

| Run | Requests | A | B | C | C2 |
|---|---|---|---|---|---|
| steady-1 | 65 | 2 / 1205 | 0 / 1322 | 16 / 944 | 4 / 1166 |
| steady-2 | 46 | 5 / 1000 | 0 / 1320 | 14 / 772 | 3 / 1003 |
| steady-3 | 59 | 3 / 1208 | 0 / 1320 | 18 / 927 | 4 / 1175 |
| bursty-1 | 119 | 10 / 758 | 0 / 1320 | 24 / 355 | 13 / 641 |
| bursty-2 | 90 | 17 / 705 | 0 / 1322 | 22 / 281 | 14 / 634 |
| bursty-3 | 179 | 11 / 906 | 0 / 1320 | 30 / 496 | 24 / 663 |

The order is the same in every run: B never waits and uses the most machine time, C waits most
and uses the least, and A and C2 sit in between. Between A and C2 the order changes from run to
run; C2 used less machine time than A in five of the six runs (in steady-2 they were equal).

![Requests that waited vs machine time, per policy and run](img/o6-tradeoff.png)

![Latency p50 / p95 / p99 per policy](img/o6-latency.png)

## Findings

1. **A cold start costs about 2 seconds, ten times a warm request.** The pod that served a
   waiting request became ready 2.1 s (median; 90th percentile 2.5 s) after the request arrived,
   and those requests took 2.3 s on average on steady traffic (1.9 s on bursty traffic, where some arrived while the
   pod was already starting) against 0.22 s for the others. This matches O0
   (about 12 x warm latency for YOLOX-Tiny). So the latency differences between the policies come
   almost entirely from *how many* requests wait, and the p50 is the same for all four (0.22 s).

2. **B (warm pool) never makes a request wait, and pays for it in idle time.** Its one pod ran for
   the whole run: 16% more machine time than A on steady traffic and 67% more on bursty traffic,
   where most of the time is pauses. Nearly all of it was idle: the pod was busy for 8-33 s per run.

3. **C (EWMA) uses the least machine time but makes the most requests wait.** It needed 23% less
   machine time than A on steady traffic and 52% less on bursty traffic, but 28% and 20% of its
   requests waited. Both follow from its rule, as predicted before the runs:
   * steady: C keeps the pod for 1.5 x the average gap, and with random arrivals about 22% of the
     gaps are longer than that (e^-1.5 for exponentially distributed gaps);
   * bursty: inside a burst the gaps are about 2 s, so C's idle time falls to its 10 s floor (the
     timeline below), and the pod is gone before almost every next burst.

4. **C2 (p95 of the gaps) waits about as often as A, with less machine time.** On steady traffic
   its idle time stayed mostly between 40 and 90 s and it behaved like A (6.5% vs 5.9% of requests waited, 2% less machine
   time). On bursty traffic its idle time moved between 10 s and 130 s as bursts and pauses
   entered its window of recent gaps; it used 18% less machine time than A, and 13.1% of its
   requests waited against A's 9.8%.

   ![One bursty run: pods per policy and the idle times](img/o6-timeline.png)

5. **The adaptive policies did not beat a well-chosen fixed idle time; they chose one
   automatically.** To see this, Policy A was replayed with other idle times on exactly the same
   request schedules by the simulator (`bench/o6_sim.py`, which matched the measured runs, see
   finding 7). The grey curve is what a fixed idle time can achieve; the measured policies lie on
   it:

   ![The measured policies against fixed idle times](img/o6-frontier.png)

   | | Steady traffic | Bursty traffic |
   |---|---|---|
   | C behaves like a fixed idle time of | about 30 s | about 10 s |
   | C2 behaves like a fixed idle time of | about 60 s | about 30 s |

   So for one known traffic pattern, setting A's idle time well does as well as either adaptive
   policy (on bursty traffic C2 even needed 9% more machine time than a fixed 30 s for the same
   number of pod starts). What the adaptive policies add is that the choice is made per function from its own
   traffic, without knowing the pattern in advance: C2 picked a long idle time for the steady
   function and a shorter one for the bursty function with the same settings. A single fixed value
   cannot do that: 60 s, for example, needs 22% more machine time than C2 on the bursty traffic,
   and 30 s makes almost four times as many steady requests start a pod (24% against C2's 6.5%).

6. **Why the proposal's hypothesis did not hold.** It expected adaptive keep-alive to lower p95
   latency by about 40% compared with scale to zero. That depends on what the scale-to-zero policy
   is compared with: against A's 60 s idle time (the platform's default since O1), C and C2 keep
   pods *shorter* on this traffic, so they trade latency for machine time. Against a short fixed
   idle time the comparison turns around: in the simulation, A with 20 s makes 38% of the
   steady requests start a pod, against C2's 6.5%. A further caution about p95 as the measure:
   when 5-15% of the requests wait, the 95th percentile falls between the warm (0.22 s) and the
   waiting (about 2.3 s) requests, so it jumps between the two with small changes; the share of
   requests that waited and the mean latency describe the policies more steadily.

7. **The simulator reproduces the measurements.** Replaying the 24 policy-runs, it predicted 132
   pod starts where the platform had 130, and the machine time of A, C and C2 within 1% in every
   run. The platform therefore does what the policies' rules say (KEDA's 1 s polling, the 15 s
   controller passes and the 60 s start value included), which is what makes finding 5's
   comparison with other idle times trustworthy. B's machine time is about 2.5% higher than
   simulated, because its pod also existed before the first request.

8. **This traffic never needed more than one pod.** No policy scaled beyond one pod, so the
   results show keep-alive alone, not scale-out. (B showed two pods for about 2 s at the start of
   two runs: the previous pod stopping after the functions were re-registered.)

## Notes on the runs

* The experiment was interrupted once. The account's spend-limit "early cost controls" act on the
  *forecast* spend (the instance's hourly price x the hours left in the month) and stopped the
  instance after the first three runs, although under $1 had been spent. After the controls were
  turned off, the instance was started again and the experiment resumed with `--resume`; each run
  starts from the same state (A, C and C2 at zero pods, B with its pod, C's and C2's request history
  cleared), so the interruption does not affect the results. The runbook now warns about this.
* All four policies shared the instance during each run. With at most four pods, each limited
  to one CPU, on 16 vCPUs, they did not compete for CPU: the warm latency was 0.22 s for all of them.
* Cost: about 3.5 instance-hours in total, roughly $2 before credits.

## What this means for the report (O7)

* Main result: on this platform a cold start costs about 2 s (10 x a warm request), and the
  policies trade waits against idle machine time along one curve. Warm pool: no waits, highest
  cost. EWMA keep-alive: lowest cost, most waits. Percentile keep-alive (C2): close to the best
  fixed idle time for each traffic pattern without being told the pattern.
* The hypothesis as stated in the proposal is not supported; finding 6 explains why, and it
  should be reported that way.
* Natural next steps, outside O6: pre-warming before an expected request (the other half of the
  "Serverless in the Wild" policy), and choosing the percentile from the cost of a cold start
  versus a second of idle pod.
