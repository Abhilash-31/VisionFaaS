# VisionFaaS

VisionFaaS is a small serverless platform for object detection on images. You register a
Python function, and it runs when an image is uploaded or when an HTTP request arrives. When
nobody uses a function, it scales down to **zero pods**, so it uses no resources. The next
request then waits for a pod to start (a **cold start**). The project measures cold starts and
compares **keep-alive policies**, which decide how long a pod stays alive after its last request.

Course project for COSC-6352 Advanced Operating Systems, TAMU-CC, Fall 2026
(Sikharam Prudhvi Prasad and Abhilash Sathraboina).

Everything runs on your own computer, inside a small Kubernetes cluster in Docker. No cloud
account is needed (AWS is optional, see section 9).

---

## 1. What you need

| | |
|---|---|
| Computer | macOS (Apple Silicon or Intel) or Linux. On Windows, use WSL2 (Ubuntu) with Docker Desktop. |
| Docker | Docker Desktop (or Docker Engine on Linux). Give it at least **6 CPUs and 8 GB of memory** in Docker Desktop **Settings > Resources**. |
| Tools | `kind`, `kubectl`, `helm`, and Python 3.9 or newer |
| Disk | about 10 GB free |
| Internet | needed the first time, to download images, packages and the detection models |

---

## 2. Install the tools

### macOS

1. Install Docker Desktop from https://www.docker.com/products/docker-desktop/ and open it.
   Wait until it says **Engine running**.
2. Install Homebrew from https://brew.sh if you don't have it.
3. Open Terminal and install the tools:

   ```bash
   brew install kind kubectl helm python@3.12
   ```

### Linux or WSL2

1. Install Docker (Docker Desktop with WSL2 on Windows, or Docker Engine on Linux).
2. Install `kind`, `kubectl` and `helm` by following their official install pages.
3. Install Python 3 with venv support (for example `sudo apt install python3 python3-venv`).

### Check that everything works

Run these one at a time. Each one should print a version or "Docker OK", not an error.

```bash
docker info > /dev/null && echo "Docker OK"
```

```bash
kind version
```

```bash
kubectl version --client
```

```bash
helm version
```

```bash
python3 --version
```

---

## 3. Start the platform

1. Put the project folder somewhere on your computer (for example `~/Documents/VisionFaaS`).
2. Open Terminal and go into the folder:

   ```bash
   cd ~/Documents/VisionFaaS
   ```

3. Run the setup script:

   ```bash
   bash scripts/setup-local.sh
   ```

The **first run takes about 15 to 20 minutes**, because it builds all the container images.
Later runs take a minute or two. It is safe to run it again at any time; it skips what already
exists and repairs what is missing.

The script does all of this for you:

1. creates a local Kubernetes cluster (kind) and a local image registry,
2. installs KEDA, the autoscaler,
3. starts PostgreSQL, Redis and the RustFS object store,
4. builds and starts the platform: REST API, dashboard and event gateway,
5. starts the monitoring: Prometheus, Alertmanager and Grafana,
6. creates a Python environment for the test scripts (the `.venv` folder),
7. registers three example functions: `thumbnail`, `yolo-tiny` and `yolo-m`.

It is finished when you see **==> Done** and a list of addresses:

| What | Address | Login |
|---|---|---|
| **Dashboard** (start here) | http://localhost:18080 | |
| Live demo page | http://localhost:18080/#/demo | |
| Event gateway (HTTP trigger) | http://localhost:18081 | |
| **Grafana** (charts) | http://localhost:13000 | admin / visionfaas-dev-only |
| Prometheus | http://localhost:19090 | |
| Alertmanager | http://localhost:19093 | |
| Object store console (RustFS) | http://localhost:19001 | visionfaas / visionfaas-dev-only |

These passwords are only for this local setup.

To check that all pods are running at any time:

```bash
kubectl --context kind-visionfaas -n visionfaas get pods
```

All platform pods should say `Running`. Function pods (`fn-...`) only appear while a function
is in use.

---

## 4. Use the dashboard

Open **http://localhost:18080**. The top bar has four pages:

| Page | What it does |
|---|---|
| **Functions** | Lists every function with its trigger, policy and pods. `0/0 (zero)` means no pod is running. Click a name to see its pods, recent requests and cold-start breakdown. |
| **New function** | Register your own function: name, policy, runtime, trigger, memory, timeout, idle time, max pods and the Python code. |
| **Upload & test** | Upload an image into a function's bucket. The upload starts the function and the page shows the result. |
| **Live demo** | An interactive demo: detect objects, scale out and back, and a policy race (section 5). |

### Try a cold start and a warm request

1. Click **Upload & test** and choose `yolo-tiny`.
2. Upload any photo (for example `bench/data/dog.jpg`, which the setup downloads).
3. The first request is a **cold start**: a pod has to start, so it takes about 1 to 3 seconds.
4. Upload again right away. This is a **warm** request and it is much faster.
5. Wait about 60 seconds without requests. The function goes back to **0 pods**.

### Call a function over HTTP

```bash
curl -X POST --data-binary @bench/data/dog.jpg -H 'content-type: image/jpeg' 'http://localhost:18081/invoke/yolo-tiny?wait=true'
```

You get back JSON with the detected objects, the timings, and `"cold": true` or `false`.

### Write your own function

Your code needs one function, `handle(data, event)`. `data` is the uploaded file's bytes.
Return bytes (saved as a file), a dict or list (saved as JSON), or `None`. Two examples are in
`examples/thumbnail/handler.py` and `examples/detect/handler.py`. Choose the runtime `python`
for normal code, or `python-onnx` for object detection with the YOLOX models.

### Watch it in Grafana

Open **http://localhost:13000**, log in with admin / visionfaas-dev-only, and open the
**VisionFaaS** dashboard. It shows jobs per second, pods per function, cold starts and their
steps, latency, the policies' idle times, and alerts. Use the **Function** filter at the top to
show one function at a time.

---

## 5. Run the live demo

Everything happens in the browser on **http://localhost:18080/#/demo**.

**Before the demo (about 15 minutes before):**

1. Start Docker Desktop and run `bash scripts/setup-local.sh` once.
2. Open the **3 · Policy race** tab and press **1. Prepare race**. This creates three copies of
   the thumbnail function: `demo-a` (policy A), `demo-b` (policy B) and `demo-c` (policy C).
3. Open **1 · Detect objects** and send the sample photo once, so the images are loaded.
4. Wait about a minute, until `yolo-tiny` shows no pods and the race banner says **Ready**.

**During the demo:**

| Step | Where | Click | What happens |
|---|---|---|---|
| 1 | 1 · Detect objects | **Use sample photo** (or **Use camera**) | Cold start: a pod starts, about 2 s. Boxes and a COLD badge appear. |
| 2 | 1 · Detect objects | **Use sample photo** again | Warm request, about 0.2 s. The bars compare the two. |
| 3 | 2 · Scale out and back | **Send 150 requests** | The queue fills and pods go 0, 1, 5, 10, then back to 0 after the idle time. |
| 4 | 3 · Policy race | **2. Start race** | The same requests go to A, B and C. B never has a cold start but keeps a pod. C's idle time drops from 30 s to 10 s and it frees its pod first. |
| 5 | Grafana | | Show the bursts, pods per function, and demo-c's idle time dropping. |

If the **Start race** button stays grey, A or C still has a pod from an earlier request. Wait
until their cards show no pods.

---

## 6. Keep-alive policies

Each function has one policy, chosen when you create or edit it:

| Policy | What it does |
|---|---|
| **A · Scale to zero** | Removes the pod after a fixed idle time (60 s by default). |
| **B · Warm pool** | Always keeps one pod running. No cold starts, but it uses resources all the time. |
| **C · Adaptive keep-alive** | Sets the idle time to 1.5 × the expected gap between requests (between 10 and 300 s), updated every 15 s. |
| **C2 · Adaptive, covers most gaps** | Sets the idle time to cover 95% of the recent gaps between requests, plus 10%. |

---

## 7. Stop, restart and clean up

**After restarting your computer:** open Docker Desktop, wait for **Engine running**, then run
the setup again. It takes a minute or two and brings back anything that stopped.

```bash
bash scripts/setup-local.sh
```

**To delete the cluster** (the images are kept, so the next setup is fast):

```bash
bash scripts/teardown-local.sh
```

**To delete everything, including the local image registry:**

```bash
bash scripts/teardown-local.sh --all
```

You can also just quit Docker Desktop when you are done.

---

## 8. Run the tests and experiments

All commands run from the project folder, with the platform running.

**End-to-end tests** against the running platform (about 1 minute):

```bash
.venv/bin/python -m pytest tests/e2e -v
```

**Unit tests of the platform code** (needs Node.js 22 from https://nodejs.org):

```bash
cd services/platform
```

```bash
npm install
```

```bash
npm test
```

```bash
cd ../..
```

**Experiments.** Each one saves its results in `bench/results/<name>-<date>/`.

| What it measures | Command | Time |
|---|---|---|
| Cold-start breakdown (20 cold starts) | `.venv/bin/python bench/coldstart.py --runs 20` | ~15 min |
| 200 uploads to the thumbnail function | `.venv/bin/python bench/o1_uploads.py uploads` | ~5 min |
| Detection accuracy on 500 COCO images | `bash scripts/o2-eval.sh` | ~15 min |
| Scaling 0 to 10 pods and back (500 uploads) | `.venv/bin/python bench/o3_scaling.py` | ~4 min |
| Metrics, cold-start view and alerts (12 checks) | `.venv/bin/python bench/o4_check.py` | ~5 min |
| Policies A, B and C side by side (9 checks) | `.venv/bin/python bench/o5_policy_check.py` | ~6 min |
| Short policy evaluation (A, B, C, C2) | `.venv/bin/python bench/o6_eval.py --quick` | ~15 min |
| Policy simulator (no cluster needed) | `python3 bench/o6_sim.py` | seconds |

---

## 9. Optional: run it on AWS

The main evaluation was run on one AWS EC2 instance (`c7g.4xlarge`, about $0.58 per hour). This
needs **your own AWS account** and costs money while the instance runs.

Some AWS accounts only allow EC2 commands from inside AWS, so the instance is created from
**AWS CloudShell** (in the AWS console), and your computer only connects to it over SSH.

1. On your computer, in the project folder, make a bundle for CloudShell:

   ```bash
   bash scripts/deploy-aws.sh pack
   ```

   This makes `.cache/aws/visionfaas-for-cloudshell.tgz`.

2. Open CloudShell, choose **Actions > Upload file**, upload that file, then run:

   ```bash
   mkdir -p visionfaas && tar xzf visionfaas-for-cloudshell.tgz -C visionfaas && cd visionfaas
   ```

   ```bash
   bash scripts/deploy-aws.sh up
   ```

   This creates the instance and starts the installation on it (20 to 30 minutes). At the end
   it prints the instance's IP address.

3. Back on your computer, connect to that address and follow the installation until it prints
   `BOOTSTRAP-EXIT=0`:

   ```bash
   bash scripts/deploy-aws.sh attach <IP>
   ```

   ```bash
   bash scripts/deploy-aws.sh logs
   ```

4. In a second Terminal window, open the tunnel and leave it running:

   ```bash
   bash scripts/deploy-aws.sh tunnel
   ```

   The AWS dashboard is then at http://localhost:28080 and Grafana at http://localhost:23000.

5. **Always stop the instance when you are done** (in CloudShell, inside the `visionfaas` folder):

   ```bash
   bash scripts/deploy-aws.sh stop
   ```

   `bash scripts/deploy-aws.sh start` starts it again; it prints a new IP address, so run
   `attach <new IP>` on your computer. `bash scripts/deploy-aws.sh destroy` deletes everything.

**Never share the `.cache/aws` folder**: it holds the SSH key for the instance.

---

## 10. If something goes wrong

| Problem | What to do |
|---|---|
| `Docker is not running` | Start Docker Desktop, wait for **Engine running**, then run the setup again. |
| `missing: kind kubectl ...` | Install the tools from section 2. |
| Pods stay `Pending`, or the setup is very slow | Give Docker more CPUs and memory (Settings > Resources), then run the setup again. |
| A pod crashes with `EACCES` or `permission denied` | The project files lost their read permission (this can happen after copying or unzipping). Run `chmod -R a+rX services examples functions deploy scripts bench` in the project folder, then run the setup again. |
| A port (18080, 13000, ...) is already in use | Close the program that uses it, run `bash scripts/teardown-local.sh`, then run the setup again. |
| The dashboard does not open | Check the pods with the `kubectl ... get pods` command in section 3, then run the setup again. |
| The first request takes very long | The image was not on the node yet. Send it again. |
| You want a completely fresh start | Run `bash scripts/teardown-local.sh --all`, then `bash scripts/setup-local.sh`. |

---

## 11. What is in the folder

```
VisionFaaS_Final_Presentation.pptx   final presentation slides
services/platform/          Node.js REST API, event gateway and policy controller
services/dashboard/         React dashboard, including the Live demo page
functions/runtime-python/   runtimes that run registered functions (python, python-onnx)
functions/detect/           YOLOX helper code and the standalone detection worker
examples/                   example functions: thumbnail and detect
deploy/                     Kubernetes files: cluster, databases, platform, monitoring
scripts/                    setup-local.sh, teardown-local.sh, deploy-aws.sh, o2-eval.sh
bench/                      experiment scripts and the policy simulator
bench/results/              the results we measured
tests/e2e/                  end-to-end tests
```
