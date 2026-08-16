# ALARA MiniMax H3 slim RunPod serverless worker

New stack for ALARA Studios (Alan). This is **not** the old H3 farm, not
`alara-comfy-worker` (Z-Image), and not the persistent pod template
"ALARA MiniMax H3 Comfy 0.30 Persistent".

Agents call it like stock [worker-comfyui](https://github.com/runpod-workers/worker-comfyui):
POST a Comfy **API-format** workflow JSON to RunPod `/run` (async + webhook)
or `/runsync`. The worker runs ComfyUI and returns **images and videos**.

No model weights are baked into the image. Weights come from the RunPod
Hugging Face cache of the private pack `guitarfreak26/alara-h3-int8`.

## Pins

| Piece | Value | Why |
| --- | --- | --- |
| Base image | `nvidia/cuda:12.8.1-cudnn-runtime-ubuntu24.04` | Same family as worker-comfyui 5.8.7; published |
| ComfyUI | **v0.33.1** | Confirmed tag (2026-08-13). H3 native nodes need **0.30.0+**. 0.33.1 is current and includes H3 fixes |
| Torch | `2.11.0+cu128` | Runs on driver >= 570 (CUDA 12.8–13.3 pools). INT8 ConvRot *prefers* CUDA 13.0; rebuild with `TORCH_INDEX_URL=https://download.pytorch.org/whl/cu130` only if every pool has driver >= 580 |
| ffmpeg | distro package | Required for SaveVideo / MP4 |

Official `runpod/worker-comfyui:5.8.6-base` is the latest Hub tag but its
Comfy is too old for MiniMax H3. `5.8.7` pins Comfy **0.29.0** and is **not**
on Docker Hub. This image is a slim rebuild, not an in-place upgrade of 5.8.6.

## Existing pod image — not a serverless base

`ghcr.io/guitarfreak26/alara-comfy-pod:cu128-runtime-v1` is the **persistent
pod** image for template "ALARA MiniMax H3 Comfy 0.30 Persistent".

- Repo is not public; GHCR listing requires auth. Do not treat it as a
  published serverless base.
- Pod entrypoint / Manager / workspace layout, not `runpod.serverless.start`.
- Not FlashBoot-slim. Do **not** `FROM` it for this worker.

Alan's other serverless repos (`alara-comfy-worker`, `alara-krea2-runpod-serverless`)
already build from `pytorch/pytorch:2.11.0-cuda12.8-*` plus their own handler.
This H3 worker follows the same idea: a dedicated slim image.

## Expected model filenames

From private HF pack `guitarfreak26/alara-h3-int8` (still uploading). Cache
layout on the worker:

```text
/runpod-volume/huggingface-cache/hub/models--guitarfreak26--alara-h3-int8/snapshots/<hash>/
```

`start.sh` resolves that snapshot (or `HF_HUB_CACHE` / `HF_HOME`), links it
to `/opt/alara-h3-int8`, and symlinks these six files into
`/comfyui/models/{diffusion_models,text_encoders,vae}`:

```text
diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors
diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors
diffusion_models/10Eros_Max_H3_FL2VA-INT8-ConvRot.safetensors
text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors
vae/minimax_h3_video_vae_fp16.safetensors
vae/minimax_h3_audio_vae_fp32.safetensors
```

`extra_model_paths.yaml` also maps `/runpod-volume/models/*` (including
`diffusion_models` and `text_encoders`, which stock worker-comfyui omitted)
and the `/opt/alara-h3-int8` snapshot (`diffusion_models`, `text_encoders`,
`vae`, `loras`). There is **no** network volume in the planned endpoints;
the volume mapping is there if one is attached later.

If the cache is missing or a required file is empty, `start.sh` exits with
a clear error. It does not download 80GB of weights at boot.

Workflows should reference those **filenames** on native nodes
`MiniMaxH3ImageToVideo` / `MiniMaxH3ReferenceToVideo` (Comfy 0.30.0+).

## Required / useful env

Set these on the RunPod **endpoint**. Do not put tokens in this repo.

| Variable | Required | Purpose |
| --- | --- | --- |
| `HF_TOKEN` or `HUGGING_FACE_HUB_TOKEN` | Yes, for the private pack | Lets the worker (and RunPod HF cache) read `guitarfreak26/alara-h3-int8` |
| `HF_REPO_ID` | No (default `guitarfreak26/alara-h3-int8`) | Override pack repo |
| `HF_HOME` / `HF_HUB_CACHE` | No | Override cache root. Default search includes `/runpod-volume/huggingface-cache/hub` |
| `BUCKET_ENDPOINT_URL` | Recommended for MP4 | S3/R2-compatible upload. Without it, videos are returned as base64 (large) |
| `BUCKET_ACCESS_KEY_ID` | With bucket | S3 access key |
| `BUCKET_SECRET_ACCESS_KEY` | With bucket | S3 secret |
| `RUNPOD_INIT_TIMEOUT` | Recommended `800` | Cold start + cache attach |
| `COMFY_LOG_LEVEL` | No (default `INFO`) | Comfy verbosity |
| `REFRESH_WORKER` | No | Restart worker after each job |
| `ALLOW_MISSING_CACHE` | Debug only | Boot without the H3 pack |
| `SERVE_API_LOCALLY` | Dev only | Local handler HTTP |

Webhook URLs are **not** an env var. Pass `webhook` on the `/run` request;
RunPod POSTs the job result when the handler returns.

## How agents call it

Export an **API-format** workflow from ComfyUI (not the UI graph). POST:

```http
POST https://api.runpod.ai/v2/<ENDPOINT_ID>/run
Authorization: Bearer <RUNPOD_API_KEY>
Content-Type: application/json
```

```json
{
  "input": {
    "workflow": {
      "1": {
        "class_type": "MiniMaxH3ImageToVideo",
        "inputs": {}
      }
    },
    "images": [
      {
        "name": "ref.png",
        "image": "<base64 or data:image/png;base64,...>"
      }
    ]
  },
  "webhook": "https://your.agent/runpod-webhook"
}
```

- `input.workflow` is required (Comfy prompt dict, node-id keys).
- `input.images` is optional. Each item needs `name` + `image` (base64).
  Files land in Comfy's input folder for LoadImage / H3 I2V.
- `/run` returns a job id immediately. With `webhook`, RunPod POSTs the
  completed payload to that URL. Poll `/status/<id>` if you skip the webhook.
- `/runsync` waits. H3 jobs can run 30–60 minutes — prefer `/run` + webhook.
- Suggested endpoint: workers min 0, idle timeout in minutes, execution
  timeout 30–60 min, FlashBoot, several 24GB+ GPU pools.

### Response

```json
{
  "id": "job-id",
  "status": "COMPLETED",
  "output": {
    "images": [
      {"filename": "ComfyUI_00001_.png", "type": "base64", "data": "..."}
    ],
    "videos": [
      {"filename": "ComfyUI_00001_.mp4", "type": "s3_url", "data": "https://..."}
    ]
  }
}
```

`type` is `s3_url` when `BUCKET_ENDPOINT_URL` is set, otherwise `base64`.
Stock worker-comfyui only harvested `node_output["images"]` and treated
everything as stills. Native SaveVideo stores MP4s under that same `images`
key (PreviewVideo). This handler splits by extension and also reads `gifs` /
`videos` (VHS and similar). Prefer S3 for MP4s.

## Build

From this directory. Do not copy weights. Do not pass HF tokens as build args.

```bash
docker build -t ghcr.io/guitarfreak26/alara-h3-slim-worker:0.33.1-cu128 .
```

Optional CUDA 13.0 torch (driver >= 580 on every pool):

```bash
docker build \
  --build-arg TORCH_INDEX_URL=https://download.pytorch.org/whl/cu130 \
  -t ghcr.io/guitarfreak26/alara-h3-slim-worker:0.33.1-cu130 .
```

This directory only contains the worker sources. Creating RunPod endpoints
or spending is out of scope here.
