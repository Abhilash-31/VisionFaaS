### Steady traffic: 3 runs, 170 requests per policy (65, 46, 59)

| Policy | Waited for a pod start | Mean latency | p50 | p95 | p99 | Pod-seconds per run | Idle pod-seconds per run | Failed |
|---|---|---|---|---|---|---|---|---|
| A  scale to zero | 10 / 170 (5.9%) | 0.340 s | 0.217 s | 1.856 s | 2.556 s | 1138 ± 119 | 1127 ± 118 | 0 |
| B  warm pool | 0 / 170 (0.0%) | 0.217 s | 0.219 s | 0.231 s | 0.260 s | 1321 ± 1 | 1310 ± 1 | 0 |
| C  adaptive (EWMA) | 48 / 170 (28.2%) | 0.798 s | 0.227 s | 2.653 s | 2.706 s | 881 ± 95 | 870 ± 93 | 0 |
| C2 adaptive (p95) | 11 / 170 (6.5%) | 0.365 s | 0.222 s | 2.299 s | 2.658 s | 1115 ± 97 | 1104 ± 95 | 0 |

Per run (waited for a pod start / pod-seconds):

| Run | Requests | A | B | C | C2 |
|---|---|---|---|---|---|
| steady-1 (seed 1) | 65 | 2 / 1205 | 0 / 1322 | 16 / 944 | 4 / 1166 |
| steady-2 (seed 2) | 46 | 5 / 1000 | 0 / 1320 | 14 / 772 | 3 / 1003 |
| steady-3 (seed 3) | 59 | 3 / 1208 | 0 / 1320 | 18 / 927 | 4 / 1175 |

### Bursty traffic: 3 runs, 388 requests per policy (119, 90, 179)

| Policy | Waited for a pod start | Mean latency | p50 | p95 | p99 | Pod-seconds per run | Idle pod-seconds per run | Failed |
|---|---|---|---|---|---|---|---|---|
| A  scale to zero | 38 / 388 (9.8%) | 0.381 s | 0.216 s | 1.995 s | 2.594 s | 790 ± 104 | 766 ± 96 | 0 |
| B  warm pool | 0 / 388 (0.0%) | 0.223 s | 0.218 s | 0.286 s | 0.390 s | 1321 ± 1 | 1297 ± 9 | 0 |
| C  adaptive (EWMA) | 76 / 388 (19.6%) | 0.570 s | 0.221 s | 2.339 s | 2.761 s | 377 ± 109 | 353 ± 100 | 0 |
| C2 adaptive (p95) | 51 / 388 (13.1%) | 0.460 s | 0.221 s | 2.278 s | 2.767 s | 646 ± 15 | 622 ± 6 | 0 |

Per run (waited for a pod start / pod-seconds):

| Run | Requests | A | B | C | C2 |
|---|---|---|---|---|---|
| bursty-1 (seed 1) | 119 | 10 / 758 | 0 / 1320 | 24 / 355 | 13 / 641 |
| bursty-2 (seed 2) | 90 | 17 / 705 | 0 / 1322 | 22 / 281 | 14 / 634 |
| bursty-3 (seed 3) | 179 | 11 / 906 | 0 / 1320 | 30 / 496 | 24 / 663 |

