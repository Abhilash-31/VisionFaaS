# O5 runbook: keep-alive policies A, B, C and the AWS deployment

Objective O5 from the proposal: Policies A, B and C selectable per function, and a one-script
deployment to AWS (k3s on EC2).

## What was added

```
services/platform/src/policy.js     Policy C controller (runs in the API), tests in test/policy.test.js
services/dashboard (function page)  "Idle time now" for adaptive functions, with the reason
deploy/monitoring/grafana           two panels: idle time per function, Policy C's expected gap
bench/o5_policy_check.py            A, B and C side by side on the same traffic
scripts/deploy-aws.sh               one script: EC2 instance, k3s, the whole platform (CloudShell); attach, tunnel (Mac)
scripts/aws/remote-bootstrap.sh     what runs on the instance (Docker, k3s, Helm, then setup-local.sh)
scripts/setup-local.sh              can now also install onto an existing cluster (CLUSTER_MODE=existing)
```

## The three policies

| Policy | KEDA setting | Idle pods | Cold starts |
|---|---|---|---|
| A, scale to zero | minReplicaCount 0, cooldownPeriod = the function's cooldown (fixed) | none after the cooldown | after every idle period longer than the cooldown |
| B, warm pool | minReplicaCount 1 | always at least one | none, until traffic needs more than one pod |
| C, adaptive keep-alive | minReplicaCount 0, cooldownPeriod set by the controller | as long as the next request is expected | fewer than A when requests are regular; frees the pod sooner when they are not |

### How Policy C decides

Every 15 s the controller reads each adaptive function's request times from the last hour
(the gateway already records them in Redis), and predicts the next gap with an exponentially
weighted moving average (EWMA) of the gaps between requests:

```
g = EWMA of the gaps, alpha = 0.3            (the newest gap counts 30%)
a gap over 200 s (= 300 s / 1.5) is an idle period: the EWMA starts again after it
g known                          ->  idle time = max(10 s, 1.5 * g)   the next request is expected while the pod is warm
the latest gap was an idle period ->  idle time = 10 s                 requests too far apart: free the pod at once
fewer than 4 requests in the hour ->  the function's own cooldown (start value)
```

Why the restart: a pause longer than the longest idle time ends a burst (the pod was released
during it anyway), so it says nothing about the rate of the next burst. Without the restart, the
first local check showed one 20-minute pause taking about 15 requests to fade out of the average:
the idle time came down 239, 171, 90, 51, 31, 22 s instead of going straight to 12 s.

It changes the ScaledObject's `cooldownPeriod` only when the value moves by 10% (and at least
2 s); KEDA applies the new value without a restart (checked in O0). A redeploy writes the start
value back, and the controller corrects it on its next pass. The settings can be changed with
environment variables on the API (`POLICY_C_ALPHA`, `POLICY_C_MARGIN`, `POLICY_C_MIN_S`,
`POLICY_C_MAX_S`, `POLICY_C_INTERVAL_S`).

## 1. Check the policies on the local cluster

```bash
bash scripts/setup-local.sh
```

```bash
.venv/bin/python bench/o5_policy_check.py
```

About 6 minutes. It registers `pol-a`, `pol-b` and `pol-c` (the thumbnail function with an HTTP
trigger and Policy A, B, C), sends one request every 8 s to all three for 2 minutes, then watches
for 100 s. Expected: A has one cold start and reaches 0 pods about 60 s after the last request;
B has no cold start and keeps its pod; C has one cold start, its idle time settles at 12 s
(1.5 x 8 s) within about 45 s of the first request, and it reaches 0 pods about 12 s after the last request. The check clears pol-c's request history first, so every run starts the same way. Try `--interval 20`
(C should settle at 30 s). Results: `bench/results/o5-policies-<time>/`.

## 2. AWS: who runs what

The region is CloudShell's (the region shown in its tab; the O5 instance is in us-east-2).
Run `stop`, `start` and `destroy` from a CloudShell tab of the same region.

This account was made with AWS's newer sign-up ("projects"). Its organization policy only lets
EC2 be called from inside AWS: the same `aws ec2` command is denied from the Mac and allowed in
**AWS CloudShell** (the terminal in the AWS console, top bar `>_` icon). So:

| Where | Commands | What they do |
|---|---|---|
| CloudShell | `check`, `up`, `status`, `stop`, `start`, `destroy`, `allow <IP>` | create, start, stop, delete the instance |
| Mac | `pack`, `attach <IP>`, `logs`, `tunnel`, `env`, `ssh` | reach the instance over SSH, run the benchmarks |

No AWS keys are needed on the Mac. The Mac's SSH key goes to the instance inside the bundle that
`pack` makes; only port 22 is open, and only to the Mac and CloudShell.

Checked in CloudShell before the first deploy:
`aws ec2 run-instances --instance-type c7g.4xlarge ... --dry-run` gives "Request would have
succeeded, but DryRun flag is set".

Recommended once: **Billing > Budgets**, a monthly cost budget (for example $25) with an email alert.

## 3. AWS: deploy

On the Mac:

```bash
bash scripts/deploy-aws.sh pack
```

Makes `.cache/aws/visionfaas-for-cloudshell.tgz` (about 1 MB: the project without caches,
plus this Mac's public SSH key and internet address).

In CloudShell: **Actions > Upload file**, choose that file, then:

```bash
mkdir -p visionfaas && tar xzf visionfaas-for-cloudshell.tgz -C visionfaas && cd visionfaas
```

```bash
bash scripts/deploy-aws.sh up
```

Creates a key pair, a security group that allows SSH only from the Mac and CloudShell, and one
`c7g.4xlarge` instance (16 vCPUs, 32 GiB, arm64 like the Mac; enough for 10 function pods at one
CPU each), copies the project and starts `scripts/aws/remote-bootstrap.sh` on it: Docker, k3s,
Helm, then the same `setup-local.sh` as on the Mac. The installation runs on the instance
(20-30 minutes), so it carries on if CloudShell closes. `up` ends by printing the instance's
address. Then on the Mac:

```bash
bash scripts/deploy-aws.sh attach <IP>
```

```bash
bash scripts/deploy-aws.sh logs
```

`logs` follows the installation; it ends with `BOOTSTRAP-EXIT=0`. Ctrl-C stops following, not
the installation.

On-demand price of c7g.4xlarge in us-east-1 and us-east-2: $0.58 per hour, about $14 per full day. Stop the
instance whenever it is not in use (in CloudShell, inside `visionfaas`):

```bash
bash scripts/deploy-aws.sh stop
```

```bash
bash scripts/deploy-aws.sh start
```

`start` prints the new address (it changes after every stop); run `attach <new IP>` on the Mac.
If the Mac's own address changed (another Wi-Fi), `attach` says so; then in CloudShell
`bash scripts/deploy-aws.sh allow <Mac address>` (the Mac's address: https://checkip.amazonaws.com).
CloudShell keeps its home folder (and so `visionfaas/.cache/aws`, the instance's id and key)
between sessions.

## 4. AWS: use it from the Mac

Nothing but SSH is open to the internet; the platform is reached through an SSH tunnel that
maps each service to the same port as on the local cluster plus 10000. In a second Terminal
window (`cd ~/Documents/VisionFaaS` first), leave this running:

```bash
bash scripts/deploy-aws.sh tunnel
```

Then, in the first window, point the benchmark scripts at AWS and run them as before:

```bash
eval "$(bash scripts/deploy-aws.sh env)"
```

```bash
.venv/bin/python bench/o5_policy_check.py
```

| | Local cluster | AWS (through the tunnel) |
|---|---|---|
| Dashboard + API | http://localhost:18080 | http://localhost:28080 |
| Gateway | http://localhost:18081 | http://localhost:28081 |
| Grafana | http://localhost:13000 | http://localhost:23000 |
| Prometheus | http://localhost:19090 | http://localhost:29090 |
| kubectl context | kind-visionfaas | visionfaas-aws |

Both can run at the same time. A new Terminal window talks to the local cluster again.

## 5. AWS: remove everything

In CloudShell, inside `visionfaas`:

```bash
bash scripts/deploy-aws.sh destroy
```

Deletes the instance, its disk, the security group and the key pair (asks for confirmation).
