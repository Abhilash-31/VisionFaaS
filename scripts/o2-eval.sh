#!/usr/bin/env bash
# O2: image sizes + detection accuracy (mAP@0.5) on 500 COCO val2017 images.
# The evaluation runs inside the python-onnx runtime image, so it uses exactly the ONNX Runtime,
# yolox.py and model files the detection functions use.
#
#   bash scripts/o2-eval.sh                       all three models locally + yolo-tiny and yolo-m through the platform
#   bash scripts/o2-eval.sh --models yolox_tiny   any options of bench/o2_accuracy.py
#
# The first run downloads the COCO annotations (241 MB, only one 25 MB file is kept) and 500 images (~80 MB)
# into .cache/coco/.
set -euo pipefail
cd "$(dirname "$0")/.."
REG="${REGISTRY:-localhost:5001}/visionfaas"
TAG="${IMAGE_TAG:-0.1.0}"
IMG="${REG}/runtime-python-onnx:${TAG}"

echo "== Image sizes (O2 target: about 800 MB or less)"
for name in fn-detect runtime-python runtime-python-onnx; do
  docker image ls "${REG}/${name}:${TAG}" --format "  {{.Repository}}:{{.Tag}}  {{.Size}}"
done
docker image inspect "${IMG}" --format '  runtime-python-onnx exact size: {{.Size}} bytes' 2>/dev/null || {
  echo "image ${IMG} not found: run  bash scripts/setup-local.sh  first"; exit 1; }

ARGS=("$@")
[ ${#ARGS[@]} -eq 0 ] && ARGS=(--platform yolo-tiny yolo-m)

echo "== Accuracy (inside ${IMG})"
docker run --rm --user root -v "${PWD}:/work" -w /work \
  -e VF_GATEWAY_URL=http://host.docker.internal:18081 -e PIP_DISABLE_PIP_VERSION_CHECK=1 \
  "${IMG}" sh -c 'pip install -q --root-user-action=ignore pycocotools && python bench/o2_accuracy.py "$@"' o2 "${ARGS[@]}"
