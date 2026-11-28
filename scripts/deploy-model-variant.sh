#!/usr/bin/env bash
# Build and deploy a bigger YOLOX model as its own function, next to fn-detect (YOLOX-Tiny),
# for the RQ1 model-size comparison. Each variant gets its own Deployment, KEDA
# ScaledObject and Redis queue, and sits at zero pods until you send it a job.
#
#   ./scripts/deploy-model-variant.sh s          # fn-detect-s  (YOLOX-S,  36 MB model)
#   ./scripts/deploy-model-variant.sh s m l      # also fn-detect-m (101 MB) and fn-detect-l (217 MB)
#
# Then benchmark it like the original:  .venv/bin/python bench/coldstart.py --function detect-s
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CTX=kind-visionfaas
REG=localhost:5001
IMAGE_TAG="${IMAGE_TAG:-0.1.0}"
die() { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
say() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }

[ $# -gt 0 ] || die "usage: $0 s|m|l [s|m|l ...]"
cd "${ROOT}"
kubectl --context "${CTX}" -n visionfaas get deployment fn-detect >/dev/null 2>&1 \
  || die "fn-detect is not deployed; run scripts/setup-local.sh first"

for v in "$@"; do
  case "${v}" in
    s) sha=c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063; mem=1Gi ;;
    m) sha=21ff6cfdeb53b013bac2249599e55f00bff3cfdfdab37ed7a4620818c1d15b3f; mem=1536Mi ;;
    l) sha=7860ae79de6c89a3c1eb72ae9a2756c0ccfbe04b7791bb5880afabd97855a411; mem=2Gi ;;
    *) die "unknown variant '${v}' (use s, m or l)" ;;
  esac
  model="yolox_${v}"
  image="${REG}/visionfaas/fn-detect:${IMAGE_TAG}-yolox-${v}"

  say "Building ${image} (${model})"
  docker build --build-arg "MODEL_NAME=${model}" --build-arg "MODEL_SHA256=${sha}" -t "${image}" functions/detect
  docker push "${image}"
  docker image ls "${image}" --format 'image size: {{.Size}}'

  say "Deploying fn-detect-${v}"
  sed -e "s#name: fn-detect\$#name: fn-detect-${v}#" \
      -e "s#visionfaas.io/function: detect}#visionfaas.io/function: detect-${v}}#" \
      -e "s#visionfaas.io/function: detect\$#visionfaas.io/function: detect-${v}#" \
      -e "s#{name: FUNCTION_NAME, value: detect}#{name: FUNCTION_NAME, value: detect-${v}}#" \
      -e "s#\"fn:detect\"#\"fn:detect-${v}\"#g" \
      -e "s#image: localhost:5001/visionfaas/fn-detect:0.1.0\$#image: ${image}#" \
      -e "s#limits: {cpu: \"1\", memory: 1Gi}#limits: {cpu: \"1\", memory: ${mem}}#" \
      deploy/functions/fn-detect.yaml \
    | kubectl --context "${CTX}" apply -f -
done

say "Done"
kubectl --context "${CTX}" -n visionfaas get scaledobject
