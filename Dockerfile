# ALARA Studios — slim MiniMax H3 RunPod serverless worker
# New stack (not the old H3 farm). No model weights are copied into this image.
#
# Pins (confirmed 2026-08-16):
#   Base:  nvidia/cuda:12.8.1-cudnn-runtime-ubuntu24.04
#   Comfy: v0.33.1  (https://github.com/Comfy-Org/ComfyUI/releases/tag/v0.33.1)
#          H3 native nodes landed in 0.30.0; 0.33.1 is current and includes H3 fixes.
#   Torch: 2.11.0+cu128  (driver >= 570; works on RunPod CUDA 12.8–13.3 pools)
#
# Why not FROM runpod/worker-comfyui:5.8.6-base:
#   5.8.6-base is the latest Hub tag but its Comfy is older than 0.30.0 (no H3 nodes).
#   5.8.7 pins Comfy 0.29.0 and is not on Docker Hub. In-place upgrade is messier
#   than a slim rebuild.
#
# Why not FROM ghcr.io/guitarfreak26/alara-comfy-pod:cu128-runtime-v1:
#   That image is the persistent pod template ("ALARA MiniMax H3 Comfy 0.30 Persistent").
#   Wrong entrypoint, not FlashBoot-slim, not a serverless handler. See README.
#
# INT8 ConvRot prefers CUDA 13.0. Rebuild with:
#   --build-arg TORCH_INDEX_URL=https://download.pytorch.org/whl/cu130
# only if every GPU pool on the endpoint has driver >= 580.

ARG BASE_IMAGE=nvidia/cuda:12.8.1-cudnn-runtime-ubuntu24.04
FROM ${BASE_IMAGE}

ARG COMFYUI_VERSION=0.33.1
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cu128

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_PREFER_BINARY=1 \
    PYTHONUNBUFFERED=1 \
    CMAKE_BUILD_PARALLEL_LEVEL=8 \
    PIP_NO_INPUT=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    COMFYUI_PATH=/comfyui \
    ALARA_H3_LINK=/opt/alara-h3-int8 \
    HF_REPO_ID=guitarfreak26/alara-h3-int8

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3.12 \
        python3.12-venv \
        python3.12-dev \
        git \
        wget \
        ca-certificates \
        ffmpeg \
        libgl1 \
        libglib2.0-0 \
        libsm6 \
        libxext6 \
        libxrender1 \
        libgomp1 \
    && ln -sf /usr/bin/python3.12 /usr/bin/python \
    && ln -sf /usr/bin/python3.12 /usr/bin/python3 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

RUN wget -qO- https://astral.sh/uv/install.sh | sh \
    && ln -sf /root/.local/bin/uv /usr/local/bin/uv \
    && ln -sf /root/.local/bin/uvx /usr/local/bin/uvx \
    && uv venv /opt/venv

ENV PATH="/opt/venv/bin:${PATH}"

# Pin cu128 wheels first so ComfyUI's bare `torch` requirement does not pull
# default PyPI cu13 builds (need driver >= 580).
RUN uv pip install --no-cache \
        torch==2.11.0 torchvision==0.26.0 torchaudio==2.11.0 \
        --index-url ${TORCH_INDEX_URL}

# Official ComfyUI repo (same tree as Comfy-Org/ComfyUI). Tag v0.33.1 exists.
RUN git clone --depth 1 --branch "v${COMFYUI_VERSION}" \
        https://github.com/comfyanonymous/ComfyUI.git /comfyui \
    && uv pip install --no-cache -r /comfyui/requirements.txt \
    && uv pip install --no-cache \
        "transformers>=4.50.3,<5" \
        "huggingface-hub<1.0" \
        runpod \
        requests \
        websocket-client

# Catch missing runtime deps at build time (CPU import graph, no GPU needed).
RUN cd /comfyui && timeout 300 python main.py --quick-test-for-ci --cpu

RUN mkdir -p \
        /comfyui/models/checkpoints \
        /comfyui/models/clip \
        /comfyui/models/clip_vision \
        /comfyui/models/controlnet \
        /comfyui/models/diffusion_models \
        /comfyui/models/embeddings \
        /comfyui/models/loras \
        /comfyui/models/text_encoders \
        /comfyui/models/unet \
        /comfyui/models/upscale_models \
        /comfyui/models/vae \
        /comfyui/input \
        /comfyui/output \
        /comfyui/temp

WORKDIR /

COPY extra_model_paths.yaml /comfyui/extra_model_paths.yaml
COPY handler.py /handler.py
COPY start.sh /start.sh
RUN chmod +x /start.sh

# No model weights. Models come from the RunPod HF cache of guitarfreak26/alara-h3-int8.
CMD ["/start.sh"]
