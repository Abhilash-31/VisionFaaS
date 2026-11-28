# syntax=docker/dockerfile:1
# Runtimes for functions registered through the VisionFaaS API. Build from functions/:
#   docker build -f runtime-python/Dockerfile --target python      -t .../runtime-python      functions
#   docker build -f runtime-python/Dockerfile --target python-onnx -t .../runtime-python-onnx functions
# A function's code is not in the image: the API mounts it at /code/handler.py from a
# ConfigMap, so registering or editing a function needs no image build.

# ---- python: Pillow, NumPy, boto3 -------------------------------------------
FROM python:3.12-slim AS python
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY runtime-python/requirements.txt .
RUN pip install -r requirements.txt
COPY runtime-python/runtime.py .
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin worker
USER 10001
CMD ["python", "/app/runtime.py"]

# ---- model files (only the .onnx files reach the final image) ---------------
FROM python:3.12-slim AS models
COPY detect/fetch_model.py /tmp/fetch_model.py
ARG BASE=https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0
RUN mkdir /models \
 && python /tmp/fetch_model.py "${BASE}/yolox_tiny.onnx" /models/yolox_tiny.onnx 427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7 \
 && python /tmp/fetch_model.py "${BASE}/yolox_s.onnx"    /models/yolox_s.onnx    c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063 \
 && python /tmp/fetch_model.py "${BASE}/yolox_m.onnx"    /models/yolox_m.onnx    21ff6cfdeb53b013bac2249599e55f00bff3cfdfdab37ed7a4620818c1d15b3f

# ---- python-onnx: + ONNX Runtime, the YOLOX helpers and three YOLOX models ---
FROM python AS python-onnx
COPY runtime-python/requirements-onnx.txt .
USER root
RUN pip install -r requirements-onnx.txt
USER 10001
COPY detect/yolox.py /app/lib/yolox.py
COPY --from=models /models /models
ENV PYTHONPATH=/app/lib MODEL_DIR=/models
