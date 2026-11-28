# syntax=docker/dockerfile:1
# VisionFaaS detection function image (multi-stage, CPU-only).
#
#   default target  "full"     model baked into the image   (baseline for O0)
#   --target nomodel           no model; set MODEL_S3_URI so it downloads at startup (RQ3 comparison)
#
# Model choice (RQ1 model-size comparison): pass MODEL_NAME and MODEL_SHA256, e.g.
#   docker build --build-arg MODEL_NAME=yolox_s --build-arg MODEL_SHA256=<sha> ...
# scripts/deploy-model-variant.sh does this for yolox_s / yolox_m / yolox_l.

ARG PYTHON_IMAGE=python:3.12-slim

# ---- dependencies + code -------------------------------------------------
FROM ${PYTHON_IMAGE} AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY yolox.py worker.py ./
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin worker
USER 10001
CMD ["python", "worker.py"]

# ---- model download (kept out of the final layers except the .onnx file) --
FROM ${PYTHON_IMAGE} AS model-fetch
ARG MODEL_NAME=yolox_tiny
ARG MODEL_URL=https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/${MODEL_NAME}.onnx
ARG MODEL_SHA256=427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7
COPY fetch_model.py /tmp/fetch_model.py
RUN mkdir /models && python /tmp/fetch_model.py "${MODEL_URL}" "/models/${MODEL_NAME}.onnx" "${MODEL_SHA256}"

# ---- variant without the model (downloads it from S3 at startup) -----
FROM base AS nomodel
ENV MODEL_PATH=/tmp/model.onnx

# ---- default: model inside the image --------------------------------------
FROM base AS full
ARG MODEL_NAME=yolox_tiny
COPY --from=model-fetch /models /models
ENV MODEL_PATH=/models/${MODEL_NAME}.onnx
