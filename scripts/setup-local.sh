#!/usr/bin/env bash
# VisionFaaS - local development cluster on macOS (Docker Desktop + kind).
#
# Creates (or reuses) the whole local platform:
#   local image registry (localhost:5001) -> kind cluster "visionfaas" -> KEDA
#   -> PostgreSQL, Redis, object store (RustFS)
#   -> images: fn-detect, runtime-python, platform (API + dashboard + gateway)
#   -> fn-detect, API and gateway -> Prometheus, Alertmanager, Grafana
#   -> Python venv for the benchmarks -> buckets
#   -> registers the thumbnail example through the API.
#
# Safe to re-run: every step checks what already exists.
# Optional env vars: IMAGE_TAG (default 0.1.0), KEDA_VERSION (Helm chart version,
# default latest), OBJECTSTORE_IMAGE (override the RustFS image).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CLUSTER=visionfaas
# CLUSTER_MODE=kind (default): create/reuse the local kind cluster.
# CLUSTER_MODE=existing: use the cluster of KUBE_CONTEXT as it is (k3s on EC2, see scripts/aws/).
CLUSTER_MODE="${CLUSTER_MODE:-kind}"
CTX="${KUBE_CONTEXT:-kind-${CLUSTER}}"
NS=visionfaas
REG_NAME=kind-registry
REG_PORT=5001
IMAGE_TAG="${IMAGE_TAG:-0.1.0}"
REG="localhost:${REG_PORT}/visionfaas"
DETECT_IMAGE="${REG}/fn-detect:${IMAGE_TAG}"
KUBECTL="kubectl --context ${CTX}"

say()  { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33mWARN: %s\033[0m\n' "$*" >&2; }
die()  { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

cd "${ROOT}"

# ---------------------------------------------------------------- 1. preflight
say "Checking tools"
missing=""
tools="docker kubectl helm python3"
[ "${CLUSTER_MODE}" = kind ] && tools="${tools} kind"
for bin in ${tools}; do
  command -v "${bin}" >/dev/null 2>&1 || missing="${missing} ${bin}"
done
if [ -n "${missing}" ]; then
  die "missing:${missing}
  Install with Homebrew:  brew install kind kubectl helm python@3.12
  (docker comes with Docker Desktop: https://www.docker.com/products/docker-desktop/)"
fi
docker info >/dev/null 2>&1 || die "Docker is not running. Open Docker Desktop, wait until it says 'Engine running', then re-run."
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
  || die "python3 is older than 3.9. Install a newer one: brew install python@3.12"
mem_bytes="$(docker info --format '{{.MemTotal}}' 2>/dev/null || echo 0)"
if [ "${mem_bytes}" -lt 4000000000 ] 2>/dev/null; then
  warn "Docker Desktop has less than 4 GB of memory. Raise it in Settings > Resources if pods stay Pending."
fi
echo "docker $(docker version --format '{{.Server.Version}}'), helm $(helm version --short), cluster mode ${CLUSTER_MODE}"

# ---------------------------------------------------------- 2. local registry
say "Local image registry on localhost:${REG_PORT}"
state="$(docker inspect -f '{{.State.Running}}' "${REG_NAME}" 2>/dev/null || true)"
if [ "${state}" = "true" ]; then
  echo "already running"
elif [ "${state}" = "false" ]; then
  docker start "${REG_NAME}" >/dev/null && echo "started existing container"
else
  docker run -d --restart=always -p "127.0.0.1:${REG_PORT}:5000" --network bridge \
    --name "${REG_NAME}" registry:3 >/dev/null && echo "created"
fi

# --------------------------------------------------------------- 3. cluster
if [ "${CLUSTER_MODE}" != kind ]; then
  say "Existing cluster (context ${CTX})"
  ${KUBECTL} get nodes -o wide || die "cannot reach the cluster of context ${CTX}"
else
say "kind cluster '${CLUSTER}'"
if kind get clusters 2>/dev/null | grep -qx "${CLUSTER}"; then
  echo "already exists"
  # Clusters created before O1 lack the dashboard/gateway ports; kind cannot add ports later.
  if ! docker port "${CLUSTER}-control-plane" 30080/tcp >/dev/null 2>&1; then
    die "this cluster was created before O1 and has no port for the dashboard (18080).
  Recreate it (images in the local registry are kept, results on the Mac are untouched):
    ./scripts/teardown-local.sh && ./scripts/setup-local.sh"
  fi
else
  kind create cluster --config deploy/kind/kind-config.yaml
fi

# Teach containerd on each node that localhost:5001 means the registry container.
for node in $(kind get nodes --name "${CLUSTER}"); do
  docker exec "${node}" mkdir -p "/etc/containerd/certs.d/localhost:${REG_PORT}"
  printf '[host."http://%s:5000"]\n' "${REG_NAME}" \
    | docker exec -i "${node}" cp /dev/stdin "/etc/containerd/certs.d/localhost:${REG_PORT}/hosts.toml"
done
if [ "$(docker inspect -f '{{json .NetworkSettings.Networks.kind}}' "${REG_NAME}")" = "null" ]; then
  docker network connect kind "${REG_NAME}"
fi
cat <<YAML | ${KUBECTL} apply -f - >/dev/null
apiVersion: v1
kind: ConfigMap
metadata:
  name: local-registry-hosting
  namespace: kube-public
data:
  localRegistryHosting.v1: |
    host: "localhost:${REG_PORT}"
    help: "https://kind.sigs.k8s.io/docs/user/local-registry/"
YAML
fi  # CLUSTER_MODE

# ------------------------------------------------------------------ 4. KEDA
say "KEDA (Helm)"
helm repo add kedacore https://kedacore.github.io/charts --force-update >/dev/null
helm repo update kedacore >/dev/null
keda_args=()
if [ -n "${KEDA_VERSION:-}" ]; then keda_args=(--version "${KEDA_VERSION}"); fi
helm upgrade --install keda kedacore/keda --kube-context "${CTX}" \
  --namespace keda --create-namespace --wait --timeout 5m ${keda_args[@]+"${keda_args[@]}"}
helm list --kube-context "${CTX}" -n keda

# ------------------------------------------- 5. Postgres/Redis/object store
say "Infrastructure: PostgreSQL, Redis, object store (RustFS)"
# Earlier versions of this repo used MinIO, whose images are no longer published.
# Remove its leftovers (they also hold NodePort 30900) before applying the new store.
${KUBECTL} -n "${NS}" delete deployment/minio service/minio pvc/minio-data secret/minio-root \
  --ignore-not-found >/dev/null 2>&1 || true
${KUBECTL} apply -f deploy/base/
if [ -n "${OBJECTSTORE_IMAGE:-}" ]; then
  ${KUBECTL} -n "${NS}" set image deployment/objectstore rustfs="${OBJECTSTORE_IMAGE}"
fi
for d in postgres redis objectstore; do
  if ! ${KUBECTL} -n "${NS}" rollout status "deployment/${d}" --timeout=300s; then
    ${KUBECTL} -n "${NS}" get pods
    ${KUBECTL} -n "${NS}" describe pod -l "app.kubernetes.io/name=${d}" | tail -15
    die "${d} did not become ready (details above)"
  fi
done
# Record exactly which images ran, for the report (rustfs is pulled as :latest).
${KUBECTL} -n "${NS}" get pods -o jsonpath='{range .items[*]}{.status.containerStatuses[0].imageID}{"\n"}{end}'

# ------------------------------------------------------ 6. build + push images
build_push() {  # build_push <image> <docker build args...>
  local image="$1"; shift
  say "Building ${image}"
  docker build -t "${image}" "$@"
  docker push "${image}"
  docker image ls "${image}" --format 'image size: {{.Size}}'
}
build_push "${DETECT_IMAGE}" functions/detect
# Two runtimes for registered functions, built from one Dockerfile (context: functions/):
#   python       Pillow, NumPy, boto3
#   python-onnx  + ONNX Runtime and the YOLOX models (tiny, s, m) in /models
build_push "${REG}/runtime-python:${IMAGE_TAG}" -f functions/runtime-python/Dockerfile --target python functions
build_push "${REG}/runtime-python-onnx:${IMAGE_TAG}" -f functions/runtime-python/Dockerfile --target python-onnx functions
build_push "${REG}/platform:${IMAGE_TAG}" -f services/platform/Dockerfile .

say "Deploying fn-detect (Deployment + KEDA ScaledObject)"
sed "s#localhost:5001/visionfaas/fn-detect:0.1.0#${DETECT_IMAGE}#" deploy/functions/fn-detect.yaml \
  | ${KUBECTL} apply -f -

# ------------------------------------------- 7. REST API + dashboard, event gateway
say "Deploying the API (with the dashboard) and the event gateway"
mkdir -p .cache
sed -e "s#localhost:5001/visionfaas/platform:0.1.0#${REG}/platform:${IMAGE_TAG}#" \
    -e "s#localhost:5001/visionfaas/runtime-python:0.1.0#${REG}/runtime-python:${IMAGE_TAG}#" \
    -e "s#localhost:5001/visionfaas/runtime-python-onnx:0.1.0#${REG}/runtime-python-onnx:${IMAGE_TAG}#" \
    deploy/platform/10-platform.yaml > .cache/platform.yaml
${KUBECTL} apply -f deploy/platform/00-rbac.yaml -f .cache/platform.yaml
${KUBECTL} -n "${NS}" rollout restart deployment/api deployment/gateway >/dev/null  # pick up a rebuilt image
for d in api gateway; do
  if ! ${KUBECTL} -n "${NS}" rollout status "deployment/${d}" --timeout=300s; then
    ${KUBECTL} -n "${NS}" logs "deployment/${d}" --tail=30 || true
    die "${d} did not become ready (logs above)"
  fi
done
# The object store checks its webhook target at startup; restart it now that the gateway
# is up so upload events are delivered straight away.
${KUBECTL} -n "${NS}" rollout restart deployment/objectstore >/dev/null
${KUBECTL} -n "${NS}" rollout status deployment/objectstore --timeout=300s

ports_ok=true
if [ "${CLUSTER_MODE}" = kind ]; then
  docker port "${CLUSTER}-control-plane" 30080/tcp >/dev/null 2>&1 || ports_ok=false
fi

# ------------------------------------------- 7b. monitoring (O4): Prometheus, Alertmanager, Grafana
say "Deploying monitoring: Prometheus, Alertmanager, Grafana"
M=deploy/monitoring
cm() {  # cm <name> <--from-file args...> : create or update a ConfigMap from files
  local name="$1"; shift
  ${KUBECTL} -n "${NS}" create configmap "${name}" "$@" --dry-run=client -o yaml | ${KUBECTL} apply -f - >/dev/null
}
cm prometheus-config --from-file=${M}/prometheus/prometheus.yml --from-file=${M}/prometheus/rules.yml
cm alertmanager-config --from-file=${M}/alertmanager/alertmanager.yml
cm grafana-provisioning --from-file=${M}/grafana/provisioning/datasources.yml --from-file=${M}/grafana/provisioning/dashboards.yml
cm grafana-dashboards --from-file=${M}/grafana/dashboards/visionfaas.json
# A hash of the configuration in the pod template restarts the pods when it changes.
MON_HASH="$(cat ${M}/prometheus/*.yml ${M}/alertmanager/*.yml ${M}/grafana/provisioning/*.yml ${M}/grafana/dashboards/*.json | shasum | cut -c1-16)"
sed "s#CONFIG_HASH#${MON_HASH}#" ${M}/monitoring.yaml | ${KUBECTL} apply -f -
for d in prometheus alertmanager grafana; do
  if ! ${KUBECTL} -n "${NS}" rollout status "deployment/${d}" --timeout=300s; then
    ${KUBECTL} -n "${NS}" describe pod -l "app.kubernetes.io/name=${d}" | tail -20 || true
    die "${d} did not become ready (details above)"
  fi
done
mon_ports_ok=true
if [ "${CLUSTER_MODE}" = kind ]; then
  docker port "${CLUSTER}-control-plane" 30090/tcp >/dev/null 2>&1 || mon_ports_ok=false
fi

# ------------------------------------------- 8. benchmark venv + storage init
say "Python environment for the benchmarks (.venv)"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r bench/requirements.txt

say "Creating buckets and uploading the sample image + model"
mkdir -p .cache
if [ ! -f .cache/yolox_tiny.onnx ]; then
  cid="$(docker create "${DETECT_IMAGE}")"
  docker cp "${cid}:/models/yolox_tiny.onnx" .cache/yolox_tiny.onnx
  docker rm "${cid}" >/dev/null
fi
.venv/bin/python bench/init_storage.py --model .cache/yolox_tiny.onnx

if [ "${ports_ok}" = true ]; then
  say "Registering the example functions through the API (thumbnail, yolo-tiny, yolo-m)"
  .venv/bin/python bench/seed_functions.py
fi

say "Done"
if [ "${CLUSTER_MODE}" != kind ]; then
  echo "  kubectl context ${CTX}. The services are on the node's NodePorts (API 30080, gateway 30081, Grafana 30300);"
  echo "  from the Mac, reach them through the SSH tunnel: bash scripts/deploy-aws.sh tunnel"
  exit 0
fi
cat <<TXT
  kubectl context : ${CTX}   (kubectl config use-context ${CTX})
  Dashboard + API : http://localhost:18080
  Event gateway   : http://localhost:18081   (POST /invoke/<function>?wait=true)
  Object store UI : http://localhost:19001   user visionfaas / visionfaas-dev-only  (RustFS console)
  S3 API          : http://localhost:19000
  Redis           : localhost:16379
  PostgreSQL      : localhost:15432  db/user visionfaas / visionfaas-dev-only
  Grafana         : http://localhost:13000   (dashboard "VisionFaaS"; admin / visionfaas-dev-only)
  Prometheus      : http://localhost:19090
  Alertmanager    : http://localhost:19093

Next (O5, see docs/O5-runbook.md):
  .venv/bin/python bench/o5_policy_check.py
TXT
if [ "${mon_ports_ok}" != true ]; then
  warn "This cluster has no host ports for Prometheus/Alertmanager/Grafana (19090/19093/13000).
  They still run inside the cluster. To reach them, recreate the cluster once:
      bash scripts/teardown-local.sh
      bash scripts/setup-local.sh"
fi
if [ "${ports_ok}" != true ]; then
  warn "This cluster was created before the dashboard ports existed, so localhost:18080/18081 are not mapped.
  Recreate it once (about 10 minutes; images stay in the local registry):
      bash scripts/teardown-local.sh
      bash scripts/setup-local.sh"
fi
