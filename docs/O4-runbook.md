# O4 runbook: Prometheus metrics, cold-start view, alert rules

Objective O4 from the proposal: Prometheus metrics for the platform, a view that breaks every
cold start into its steps, and Alertmanager rules.

## What was added

```
services/platform/src/monitor.js     metrics, pod lifecycle tracking, cold-start breakdown, alert store
services/platform/src/gateway.js     /metrics: trigger requests, storage events by outcome
services/dashboard (function page)   "Cold starts": every recent cold start as a bar split into steps
services/dashboard (all pages)       banner with firing alerts; links to Grafana, Prometheus, Alertmanager
deploy/monitoring/                   Prometheus, Alertmanager, Grafana (one pod each) and their config
  prometheus/rules.yml               7 alert rules;  rules_test.yml: unit tests for them (promtool)
  grafana/make_dashboard.py          generates the Grafana dashboard (grafana/dashboards/visionfaas.json)
bench/o4_check.py                    end-to-end check: metrics, a real cold start, an alert round trip
```

Nothing changed in the function pods or their runtime images.

## How the numbers are collected

Function pods scale to zero, often seconds after they start, so Prometheus scraping them would
miss most of their data. Instead the **API** collects everything and Prometheus scrapes the API:

* **Jobs:** the runtime already writes a summary of every finished job to Redis
  (`invocations:<function>`). The API reads new entries every second and updates counters and
  histograms.
* **Pod lifecycle:** the API watches the function pods and notes, on its own clock, when each one
  is created, scheduled, started and ready (sub-second, like the O0 benchmark's pod watch; the
  Kubernetes timestamps only have whole seconds). The kind node, the API pod and the function
  pods share one clock, so these times can be compared with the runtime's own timestamps.
* **Image pull:** from the kubelet's `Pulled` event of the pod.
* **Queue lengths and pod counts** are read when Prometheus scrapes (every 5 s).

A job is a **cold start** when no pod of its function was ready when it was queued, i.e. it waited
for a scale from zero. The first job on a pod added during scale-out is counted as `new_pod`,
every other job as `warm`.

### The cold-start steps

| Step | From | To | Proposal step |
|---|---|---|---|
| activation | job queued | pod object created (KEDA noticed the queue) | (added in O0) |
| scheduling | pod created | pod bound to the node | scheduling |
| image pull | kubelet `Pulled` event (0 if the image was already on the node) | | image pull |
| container start | pod bound (minus the pull) | runtime's imports done: sandbox, container, Python start, runtime imports | container start |
| model load | runtime imports done | function's `handler.py` loaded (including any model it loads at import) | model load |
| connect | handler loaded | object-store (boto3) and Redis clients created, runtime ready | (new) |
| inference | | the function's `handle()` call | inference |
| other | | the rest: taking the job, fetching the input, storing the output, Redis | |

The steps add up to the cold start measured from "job queued" to "result stored". *Connect* is
new compared to O0: in the local tests, creating the boto3 client took 0.1-0.7 s, which would
otherwise have been hidden in "other".

## Metrics

| Metric | Type | Labels | From |
|---|---|---|---|
| `visionfaas_invocations_total` | counter | function, trigger, status, start (cold / new_pod / warm) | API |
| `visionfaas_invocation_duration_seconds` | histogram | function, start | API |
| `visionfaas_queue_wait_seconds` | histogram | function, start | API |
| `visionfaas_coldstart_seconds` | histogram | function | API |
| `visionfaas_coldstart_step_seconds` | histogram | function, step | API |
| `visionfaas_queue_length` | gauge | function | API (Redis, at scrape) |
| `visionfaas_function_replicas` | gauge | function, state (desired / ready / pods / failing) | API (Kubernetes, at scrape) |
| `visionfaas_function_info` | gauge | function, policy, runtime, trigger, status | API (database) |
| `visionfaas_function_cooldown_seconds`, `..._max_replicas` | gauge | function | API (database) |
| `visionfaas_gateway_storage_events_total` | counter | outcome (queued / duplicate / unmatched / unauthorized) | gateway |
| `visionfaas_gateway_invoke_requests_total` | counter | function, code | gateway |
| `visionfaas_gateway_invoke_wait_seconds` | histogram | function | gateway |

Plus the usual process metrics (`visionfaas_api_*`, `visionfaas_gateway_*`). The per-function
cooldown gauge is what the Policy C controller (O5) will change.

## Alert rules

| Alert | Fires when | For | Severity |
|---|---|---|---|
| FunctionErrors | more than 10% of a function's jobs failed over 2 min | 30 s | warning |
| SlowColdStarts | 90th percentile of cold starts above 10 s over 30 min | - | warning |
| BacklogAtMaxScale | more than 5 jobs per allowed pod are waiting and the function runs at its maximum pods | 1 min | warning |
| QueueNotServed | jobs waiting and no ready pod | 2 min | critical |
| FunctionPodsFailing | a function pod is in a crash loop or cannot pull its image | 1 min | warning |
| PlatformDown | Prometheus cannot scrape the API or the gateway | 1 min | critical |
| StorageEventsRejected | the gateway rejected an object-store notification (wrong token) in the last 5 min | - | warning |

Alertmanager sends every alert (and its resolution) to the API (`POST /api/alerts`), which keeps
the list the dashboard banner shows. For a real deployment, add an email or Slack receiver in
`deploy/monitoring/alertmanager/alertmanager.yml`. The O3 burst (500 uploads) would trigger
BacklogAtMaxScale, which is the intended behaviour: the function was at 10 pods with a long queue.

## 1. Deploy

```bash
bash scripts/setup-local.sh
```

Rebuilds the platform image and deploys Prometheus, Alertmanager and Grafana (their images are
pulled once, about 500 MB together). The cluster from O1 already has their host ports.

| | URL |
|---|---|
| Grafana, dashboard "VisionFaaS" | http://localhost:13000 (anonymous access; admin / visionfaas-dev-only) |
| Prometheus | http://localhost:19090 |
| Alertmanager | http://localhost:19093 |
| Cold-start view | http://localhost:18080, open a function |

## 2. End-to-end check

```bash
.venv/bin/python bench/o4_check.py --wait-resolve
```

About 6-9 minutes. It checks that Prometheus scrapes the API and gateway, the 7 rules are loaded,
Alertmanager and Grafana answer; waits until `thumbnail` is at zero pods and calls it once
(cold start), then checks the breakdown appears in the API and in Prometheus and that the steps
add up; then sends 25% broken images for 45 s and checks that FunctionErrors fires and reaches
the dashboard, and (with `--wait-resolve`) that it resolves. Results:
`bench/results/o4-check-<time>/summary.json`.

## 3. Alert rule unit tests

```bash
docker run --rm -v "$PWD/deploy/monitoring/prometheus:/rules" -w /rules --entrypoint promtool prom/prometheus:v3.5.0 test rules rules_test.yml
```

Feeds made-up metric series to each of the 7 rules and checks which alerts fire, with which
labels and text.
