# O4 results: Prometheus metrics, cold-start view, alert rules

Checked October 27, 2026 on the local kind cluster (setup as in [O0-results.md](O0-results.md)).
How it works and how to run it: [O4-runbook.md](O4-runbook.md). Raw data:
`bench/results/o4-check-20261027-003409/summary.json`.

## Results against the O4 targets

| Target | Result | |
|---|---|---|
| Prometheus metrics | Prometheus scrapes the API and the gateway every 5 s; 82 `visionfaas_*` metric names (jobs, failures, cold / new pod / warm starts, timings, queue lengths, pod counts, function settings, trigger traffic) | met |
| Five-step cold-start view | every cold start is broken into the proposal's five steps plus activation, connect and other, shown per cold start on the function's page and as means in Grafana; the steps add up to the measured total (1.278 s vs 1.277 s) | met |
| Alertmanager rules | 7 rules loaded and unit-tested; a real failure burst fired FunctionErrors, which reached the dashboard banner and resolved by itself | met |

`bench/o4_check.py --wait-resolve`: **12 / 12 checks passed.** Alert rule unit tests
(`promtool test rules rules_test.yml` in the prom/prometheus:v3.5.0 image): **SUCCESS**.

## The cold start the check measured

`thumbnail`, scaled to zero, one image over the HTTP trigger:

| Step | Seconds |
|---|---|
| Activation (job queued until KEDA created the pod) | 0.393 |
| Scheduling | 0.007 |
| Image pull (image already on the node) | 0.000 |
| Container start (sandbox, container, Python, runtime imports) | 0.788 |
| Model load (the function's code; thumbnail has no model) | 0.006 |
| Connect (object-store and Redis clients) | 0.060 |
| Inference (`handle()`) | 0.013 |
| Other (fetch input, store output, Redis) | 0.011 |
| **Cold start, job queued until result stored** | **1.277** |
| Client: request sent until response received | 1.330 |

The client's time is 0.053 s longer: the HTTP round trip and the gateway's wait for the result.
This is one cold start, so it is an example rather than a measurement; the monitoring now
records every cold start, which is what the policy experiments (O6) will use. It agrees with the
O0 baseline: there, with KEDA polling every 1 s, activation had a median of 0.60 s, and container
start plus Python imports took 0.85 s.

![Grafana dashboard, overview](img/o4-grafana-overview.jpg)

![Grafana dashboard, cold-start breakdown](img/o4-grafana-coldstart.jpg)

*The Grafana dashboard after the check (time range 1 h): the overview row, and the cold-start
breakdown with the latency panels below it.*

## The alert round trip

The check sent 123 good and 41 broken images (25% failures) to `thumbnail` within 45 s.

| Event | Seconds after the first request |
|---|---|
| FunctionErrors firing in the platform dashboard ("thumbnail: 24.8% of jobs failed (last 2 min)") | 45 or less (it was there at the first check after the burst) |
| Resolved in the platform dashboard | 166, i.e. about 2 minutes after the last failure |

The path: Prometheus evaluates the rule every 5 s; the failure share has to stay above 10% for
30 s; Alertmanager waits 10 s to group alerts and then calls the platform API, which shows the
banner. The resolution follows once the 2-minute failure rate has dropped below 10%.

## Findings

1. **The cold-start breakdown can be measured live, without changing the functions.** The API
   combines the runtime's own timestamps (already in every result), a watch on the function
   pods and the kubelet's events. On the cluster the steps added up to the total within 1 ms,
   and the total was within 0.05 s of what the client saw.

2. **"Connect" is a step of its own.** Creating the boto3 (S3) client and the Redis connection
   took 0.06 s here, but 0.1-0.7 s in the local tests, where it would have been hidden in
   "other". It is a candidate for optimization (e.g. creating the clients while the model loads).

3. **Counting from zero matters.** Prometheus's `rate()` and `increase()` only see changes
   between two samples, so a counter that appears with its first event hides that event: the
   first cold start of a function would not have shown up in Grafana. The API now creates every
   series at zero as soon as a function exists. (Found in the local test run before the cluster
   check.)

4. **Alerts are tested twice.** `rules_test.yml` feeds made-up series to each of the 7 rules and
   checks which alerts fire with which labels and text (`promtool test rules`); the end-to-end
   check proves the delivery path on the real cluster for one of them.

## Changes from the proposal

* **Timing:** O4 was due November 1 and was completed on October 27.
* **Where the metrics come from:** the proposal assumed each function pod would expose metrics.
  Pods that scale to zero within seconds of starting are scraped rarely or never, so the API
  collects job, pod and cold-start data instead, and Prometheus scrapes the API and gateway.
* **Alert receiver:** alerts go to the platform's own API (shown in the dashboard) rather than
  email or Slack, since the local cluster has neither; a receiver for those is a one-line change
  in `alertmanager.yml`.
* **Extra steps in the cold-start view:** activation (from O0), connect and other, in addition to
  the proposal's five.
