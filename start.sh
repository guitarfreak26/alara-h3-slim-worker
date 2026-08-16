#!/usr/bin/env bash
# Resolve the RunPod HF cache snapshot for guitarfreak26/alara-h3-int8,
# symlink the six slim-pack files into ComfyUI/models, then start Comfy + handler.
set -euo pipefail

COMFYUI_PATH="${COMFYUI_PATH:-/comfyui}"
ALARA_H3_LINK="${ALARA_H3_LINK:-/opt/alara-h3-int8}"
HF_REPO_ID="${HF_REPO_ID:-guitarfreak26/alara-h3-int8}"
CACHE_DIR_NAME="models--${HF_REPO_ID//\//--}"
COMFY_PID_FILE="/tmp/comfyui.pid"
: "${COMFY_LOG_LEVEL:=INFO}"

REQUIRED_FILES=(
  "diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors"
  "diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors"
  "diffusion_models/10Eros_Max_H3_FL2VA-INT8-ConvRot.safetensors"
  "text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
  "vae/minimax_h3_video_vae_fp16.safetensors"
  "vae/minimax_h3_audio_vae_fp32.safetensors"
)

log() { echo "alara-h3-worker: $*"; }
err() { echo "alara-h3-worker: ERROR: $*" >&2; }

# huggingface_hub accepts either name. Never print the value.
if [ -n "${HF_TOKEN:-}" ] && [ -z "${HUGGING_FACE_HUB_TOKEN:-}" ]; then
  export HUGGING_FACE_HUB_TOKEN="$HF_TOKEN"
fi
if [ -n "${HUGGING_FACE_HUB_TOKEN:-}" ] && [ -z "${HF_TOKEN:-}" ]; then
  export HF_TOKEN="$HUGGING_FACE_HUB_TOKEN"
fi

# Prefer the RunPod HF cache mount when HF_HOME is unset.
if [ -z "${HF_HOME:-}" ] && [ -d /runpod-volume/huggingface-cache ]; then
  export HF_HOME=/runpod-volume/huggingface-cache
fi

hub_roots() {
  local roots=()
  [ -n "${HF_HUB_CACHE:-}" ] && roots+=("${HF_HUB_CACHE}")
  [ -n "${HUGGINGFACE_HUB_CACHE:-}" ] && roots+=("${HUGGINGFACE_HUB_CACHE}")
  [ -n "${HF_HOME:-}" ] && roots+=("${HF_HOME}/hub")
  roots+=(
    /runpod-volume/huggingface-cache/hub
    /runpod-volume/huggingface-cache
    /root/.cache/huggingface/hub
    "${HOME:-/root}/.cache/huggingface/hub"
  )
  local seen="" r
  for r in "${roots[@]}"; do
    case " ${seen} " in
      *" ${r} "*) continue ;;
    esac
    seen+=" ${r}"
    printf '%s\n' "$r"
  done
}

resolve_snapshot() {
  local hub repo_dir refs_file snap_dir hash newest
  for hub in $(hub_roots); do
    repo_dir="${hub}/${CACHE_DIR_NAME}"
    [ -d "$repo_dir" ] || continue

    refs_file="${repo_dir}/refs/main"
    if [ -f "$refs_file" ]; then
      hash="$(tr -d '[:space:]' < "$refs_file")"
      snap_dir="${repo_dir}/snapshots/${hash}"
      if [ -d "$snap_dir" ]; then
        printf '%s\n' "$snap_dir"
        return 0
      fi
    fi

    newest=""
    if [ -d "${repo_dir}/snapshots" ]; then
      newest="$(find "${repo_dir}/snapshots" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' 2>/dev/null | sort -nr | head -n 1 | cut -d' ' -f2- || true)"
    fi
    if [ -n "$newest" ] && [ -d "$newest" ]; then
      printf '%s\n' "$newest"
      return 0
    fi
  done
  return 1
}

missing_required() {
  local snap="$1" rel
  for rel in "${REQUIRED_FILES[@]}"; do
    if [ ! -s "${snap}/${rel}" ]; then
      printf '%s\n' "$rel"
    fi
  done
}

log "Resolving HF cache for ${HF_REPO_ID} (${CACHE_DIR_NAME})"
SNAPSHOT=""
if SNAPSHOT="$(resolve_snapshot)"; then
  log "HF snapshot: ${SNAPSHOT}"
else
  err "Hugging Face cache snapshot not found for ${HF_REPO_ID}."
  err "Searched:"
  hub_roots | sed 's/^/  - /' >&2
  err "Expected: <hub>/${CACHE_DIR_NAME}/snapshots/<hash>/"
  err "This worker does not bake weights. RunPod must populate the HF cache"
  err "for the private repo ${HF_REPO_ID} (set HF_TOKEN on the endpoint)."
  if [ "${ALLOW_MISSING_CACHE:-false}" = "true" ]; then
    log "ALLOW_MISSING_CACHE=true — continuing without the H3 pack (local debug only)."
  else
    exit 1
  fi
fi

if [ -n "$SNAPSHOT" ]; then
  MISSING="$(missing_required "$SNAPSHOT" || true)"
  if [ -n "$MISSING" ]; then
    err "HF snapshot is present but required files are missing or empty:"
    printf '%s\n' "$MISSING" | sed 's/^/  - /' >&2
    err "Snapshot: ${SNAPSHOT}"
    if [ "${ALLOW_MISSING_CACHE:-false}" = "true" ]; then
      log "ALLOW_MISSING_CACHE=true — continuing with a partial pack."
    else
      exit 1
    fi
  fi

  ln -sfn "$SNAPSHOT" "$ALARA_H3_LINK"
  log "Linked ${ALARA_H3_LINK} -> ${SNAPSHOT}"

  for rel in "${REQUIRED_FILES[@]}"; do
    dest="${COMFYUI_PATH}/models/${rel}"
    mkdir -p "$(dirname "$dest")"
    if [ -e "${SNAPSHOT}/${rel}" ]; then
      ln -sfn "${SNAPSHOT}/${rel}" "$dest"
      log "model ${rel}"
    fi
  done
fi

if [ -d /runpod-volume/models ]; then
  log "Also mapping /runpod-volume/models via extra_model_paths.yaml"
fi

# GPU pre-flight: fail fast if this torch build cannot run a kernel here.
log "Checking GPU availability..."
if ! GPU_CHECK="$(python -c "
import torch
try:
    torch.cuda.init()
    name = torch.cuda.get_device_name(0)
    cap = torch.cuda.get_device_capability(0)
    _ = (torch.zeros(8, device='cuda') + 1).sum().item()
    torch.cuda.synchronize()
    print(f'OK: {name} (sm_{cap[0]}{cap[1]}), torch {torch.__version__}, cuda {torch.version.cuda}')
except Exception as e:
    print(f'FAIL: {e}')
    raise SystemExit(1)
" 2>&1)"; then
  err "GPU is not available or incompatible with this PyTorch build:"
  err "$GPU_CHECK"
  err "A 'no kernel image is available' error means this torch build lacks kernels for this GPU."
  exit 1
fi
log "GPU available — ${GPU_CHECK}"

if command -v ffmpeg >/dev/null 2>&1; then
  log "ffmpeg $(ffmpeg -version | head -n 1)"
else
  err "ffmpeg is not on PATH. SaveVideo/MP4 encode will fail."
  exit 1
fi

log "Starting ComfyUI ${COMFYUI_PATH}"
if [ "${SERVE_API_LOCALLY:-false}" = "true" ]; then
  python -u "${COMFYUI_PATH}/main.py" \
    --disable-auto-launch --disable-metadata --listen \
    --verbose "${COMFY_LOG_LEVEL}" --log-stdout &
else
  python -u "${COMFYUI_PATH}/main.py" \
    --disable-auto-launch --disable-metadata \
    --verbose "${COMFY_LOG_LEVEL}" --log-stdout &
fi
echo $! > "$COMFY_PID_FILE"
log "ComfyUI pid $(cat "$COMFY_PID_FILE")"

log "Starting RunPod handler"
if [ "${SERVE_API_LOCALLY:-false}" = "true" ]; then
  exec python -u /handler.py --rp_serve_api --rp_api_host=0.0.0.0
else
  exec python -u /handler.py
fi
