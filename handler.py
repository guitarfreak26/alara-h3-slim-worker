"""ALARA slim ComfyUI RunPod serverless handler.

Based on runpod-workers/worker-comfyui: accept input.workflow + optional
images, run Comfy over websocket, return images AND videos (SaveVideo/MP4).

Webhook delivery is platform-side (POST /run with a webhook URL). This
process only returns the job payload.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import socket
import tempfile
import time
import traceback
import urllib.parse
import uuid
from io import BytesIO

import requests
import runpod
import websocket
from runpod.serverless.utils import rp_upload

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("alara-h3-worker")

COMFY_HOST = os.environ.get("COMFY_HOST", "127.0.0.1:8188")
COMFY_PID_FILE = "/tmp/comfyui.pid"
COMFY_OUTPUT_DIR = os.environ.get("COMFY_OUTPUT_DIR", "/comfyui/output")

COMFY_API_AVAILABLE_INTERVAL_MS = int(os.environ.get("COMFY_API_AVAILABLE_INTERVAL_MS", "50"))
COMFY_API_AVAILABLE_MAX_RETRIES = int(os.environ.get("COMFY_API_AVAILABLE_MAX_RETRIES", "0"))
COMFY_API_FALLBACK_MAX_RETRIES = 500

WEBSOCKET_RECONNECT_ATTEMPTS = int(os.environ.get("WEBSOCKET_RECONNECT_ATTEMPTS", "5"))
WEBSOCKET_RECONNECT_DELAY_S = int(os.environ.get("WEBSOCKET_RECONNECT_DELAY_S", "3"))
REFRESH_WORKER = os.environ.get("REFRESH_WORKER", "false").lower() == "true"

if os.environ.get("WEBSOCKET_TRACE", "false").lower() == "true":
    websocket.enableTrace(True)

VIDEO_EXTS = {".mp4", ".webm", ".mov", ".mkv", ".avi", ".gif", ".webp"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".tif"}
VIDEO_CONTENT_TYPE = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
MEDIA_KEYS = ("images", "gifs", "videos", "video", "files")


def _log(msg: str) -> None:
    print(f"alara-h3-worker - {msg}", flush=True)


def _comfy_server_status() -> dict:
    try:
        resp = requests.get(f"http://{COMFY_HOST}/", timeout=5)
        return {"reachable": resp.status_code == 200, "status_code": resp.status_code}
    except Exception as exc:
        return {"reachable": False, "error": str(exc)}


def _get_comfyui_pid() -> int | None:
    try:
        with open(COMFY_PID_FILE, "r", encoding="utf-8") as handle:
            return int(handle.read().strip())
    except (FileNotFoundError, ValueError):
        return None


def _is_comfyui_process_alive() -> bool | None:
    pid = _get_comfyui_pid()
    if pid is None:
        return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_video_name(filename: str) -> bool:
    ext = os.path.splitext(filename)[1].lower()
    if ext in VIDEO_EXTS:
        return True
    return False


def _is_image_name(filename: str) -> bool:
    return os.path.splitext(filename)[1].lower() in IMAGE_EXTS


def validate_input(job_input):
    if job_input is None:
        return None, "Please provide input"

    if isinstance(job_input, str):
        try:
            job_input = json.loads(job_input)
        except json.JSONDecodeError:
            return None, "Invalid JSON format in input"

    workflow = job_input.get("workflow")
    if workflow is None:
        return None, "Missing 'workflow' parameter"

    images = job_input.get("images")
    if images is not None:
        if not isinstance(images, list) or not all(
            isinstance(image, dict) and "name" in image and "image" in image
            for image in images
        ):
            return None, "'images' must be a list of objects with 'name' and 'image' keys"

    return {
        "workflow": workflow,
        "images": images,
        "comfy_org_api_key": job_input.get("comfy_org_api_key"),
    }, None


def check_server(url: str, retries: int = 0, delay: int = 50) -> bool:
    _log(f"Checking API server at {url}...")
    delay = max(1, delay)
    log_every = max(1, int(10_000 / delay))
    attempt = 0

    while True:
        process_status = _is_comfyui_process_alive()
        if process_status is False:
            _log("ComfyUI process has exited. Server will not become reachable.")
            return False

        try:
            response = requests.get(url, timeout=5)
            if response.status_code == 200:
                _log("API is reachable")
                return True
        except requests.RequestException:
            pass

        attempt += 1
        fallback = retries if retries > 0 else COMFY_API_FALLBACK_MAX_RETRIES
        if process_status is None and attempt >= fallback:
            _log(
                f"Failed to connect to server at {url} after {fallback} attempts "
                "(no PID file found)."
            )
            return False

        if attempt % log_every == 0:
            elapsed_s = (attempt * delay) / 1000
            _log(f"Still waiting for API server... ({elapsed_s:.0f}s elapsed, attempt {attempt})")

        time.sleep(delay / 1000)


def upload_images(images: list[dict]) -> dict:
    if not images:
        return {"status": "success", "message": "No images to upload", "details": []}

    responses = []
    upload_errors = []
    _log(f"Uploading {len(images)} image(s)...")

    for image in images:
        name = image.get("name", "unknown")
        try:
            image_data_uri = image["image"]
            base64_data = image_data_uri.split(",", 1)[1] if "," in image_data_uri else image_data_uri
            blob = base64.b64decode(base64_data)
            files = {
                "image": (name, BytesIO(blob), "image/png"),
                "overwrite": (None, "true"),
            }
            response = requests.post(f"http://{COMFY_HOST}/upload/image", files=files, timeout=60)
            response.raise_for_status()
            responses.append(f"Successfully uploaded {name}")
            _log(f"Successfully uploaded {name}")
        except Exception as exc:
            error_msg = f"Error uploading {name}: {exc}"
            _log(error_msg)
            upload_errors.append(error_msg)

    if upload_errors:
        return {"status": "error", "message": "Some images failed to upload", "details": upload_errors}
    return {"status": "success", "message": "All images uploaded successfully", "details": responses}


def queue_workflow(workflow: dict, client_id: str, comfy_org_api_key=None) -> dict:
    payload = {"prompt": workflow, "client_id": client_id}
    key_from_env = os.environ.get("COMFY_ORG_API_KEY")
    effective_key = comfy_org_api_key or key_from_env
    if effective_key:
        payload["extra_data"] = {"api_key_comfy_org": effective_key}

    response = requests.post(
        f"http://{COMFY_HOST}/prompt",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        timeout=30,
    )

    if response.status_code == 400:
        _log(f"ComfyUI returned 400: {response.text}")
        try:
            error_data = response.json()
            error_message = "Workflow validation failed"
            if isinstance(error_data.get("error"), dict):
                error_message = error_data["error"].get("message", error_message)
            elif "error" in error_data:
                error_message = str(error_data["error"])
            node_errors = error_data.get("node_errors") or {}
            details = []
            for node_id, node_error in node_errors.items():
                details.append(f"Node {node_id}: {node_error}")
            if details:
                raise ValueError(error_message + "\n" + "\n".join(details))
            raise ValueError(f"{error_message}. Raw response: {response.text}")
        except ValueError:
            raise
        except Exception:
            raise ValueError(f"ComfyUI validation failed: {response.text}") from None

    response.raise_for_status()
    return response.json()


def get_history(prompt_id: str) -> dict:
    response = requests.get(f"http://{COMFY_HOST}/history/{prompt_id}", timeout=30)
    response.raise_for_status()
    return response.json()


def get_view_bytes(filename: str, subfolder: str, file_type: str) -> bytes | None:
    params = {"filename": filename, "subfolder": subfolder, "type": file_type}
    url = f"http://{COMFY_HOST}/view?{urllib.parse.urlencode(params)}"
    try:
        response = requests.get(url, timeout=180)
        response.raise_for_status()
        return response.content
    except Exception as exc:
        _log(f"Error fetching {filename} from /view: {exc}")
        return None


def _attempt_websocket_reconnect(ws_url, max_attempts, delay_s, initial_error):
    _log(f"Websocket closed: {initial_error}. Reconnecting...")
    last_error = initial_error
    for attempt in range(max_attempts):
        status = _comfy_server_status()
        if not status.get("reachable"):
            raise websocket.WebSocketConnectionClosedException(
                "ComfyUI HTTP unreachable during websocket reconnect"
            )
        try:
            new_ws = websocket.WebSocket()
            new_ws.connect(ws_url, timeout=10)
            new_ws.settimeout(None)
            _log("Websocket reconnected")
            return new_ws
        except (websocket.WebSocketException, ConnectionRefusedError, socket.timeout, OSError) as exc:
            last_error = exc
            _log(f"Reconnect attempt {attempt + 1}/{max_attempts} failed: {exc}")
            if attempt < max_attempts - 1:
                time.sleep(delay_s)
    raise websocket.WebSocketConnectionClosedException(
        f"Connection closed and failed to reconnect. Last error: {last_error}"
    )


def _iter_media_dicts(node_output: dict):
    """Yield (filename, subfolder, type) from Comfy history node outputs.

    Native SaveVideo (Comfy 0.30+) stores MP4s under ui.PreviewVideo, which
    serializes as node_output['images'] with a .mp4 filename. VHS uses 'gifs'.
    """
    for key in MEDIA_KEYS:
        items = node_output.get(key)
        if not items:
            continue
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            filename = item.get("filename")
            if not filename:
                continue
            yield {
                "filename": filename,
                "subfolder": item.get("subfolder", "") or "",
                "type": item.get("type") or "output",
            }


def _package_bytes(job_id: str, filename: str, data: bytes, kind: str) -> dict:
    ext = os.path.splitext(filename)[1].lower() or (".mp4" if kind == "video" else ".png")
    if os.environ.get("BUCKET_ENDPOINT_URL"):
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
                tmp.write(data)
                tmp_path = tmp.name
            if kind == "video":
                try:
                    url = rp_upload.upload_file_to_bucket(
                        file_name=f"{job_id}/{os.path.basename(filename)}",
                        file_location=tmp_path,
                        extra_args={"ContentType": VIDEO_CONTENT_TYPE.get(ext, "video/mp4")},
                    )
                except Exception as exc:
                    _log(f"upload_file_to_bucket failed ({exc}); falling back to upload_image")
                    url = rp_upload.upload_image(job_id, tmp_path)
            else:
                url = rp_upload.upload_image(job_id, tmp_path)
            return {"filename": filename, "type": "s3_url", "data": url}
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
    encoded = base64.b64encode(data).decode("utf-8")
    return {"filename": filename, "type": "base64", "data": encoded}


def _scan_output_videos(since: float) -> list[dict]:
    found = []
    root = COMFY_OUTPUT_DIR
    if not os.path.isdir(root):
        return found
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if not _is_video_name(name):
                continue
            path = os.path.join(dirpath, name)
            try:
                if os.path.getmtime(path) + 1 < since:
                    continue
            except OSError:
                continue
            rel = os.path.relpath(path, root)
            subfolder = os.path.dirname(rel)
            if subfolder == ".":
                subfolder = ""
            found.append({"filename": os.path.basename(rel), "subfolder": subfolder, "type": "output"})
    return found


def _maybe_refresh(result: dict) -> dict:
    if REFRESH_WORKER:
        result["refresh_worker"] = True
    return result


def handler(job: dict) -> dict:
    job_input = job.get("input")
    job_id = str(job.get("id") or uuid.uuid4())
    started = time.time()

    validated, error_message = validate_input(job_input)
    if error_message:
        return _maybe_refresh({"error": error_message})

    workflow = validated["workflow"]
    input_images = validated.get("images")

    if not check_server(
        f"http://{COMFY_HOST}/",
        COMFY_API_AVAILABLE_MAX_RETRIES,
        COMFY_API_AVAILABLE_INTERVAL_MS,
    ):
        return _maybe_refresh(
            {"error": f"ComfyUI server ({COMFY_HOST}) not reachable after multiple retries."}
        )

    if input_images:
        upload_result = upload_images(input_images)
        if upload_result["status"] == "error":
            return _maybe_refresh(
                {"error": "Failed to upload one or more input images", "details": upload_result["details"]}
            )

    ws = None
    client_id = str(uuid.uuid4())
    prompt_id = None
    images_out: list[dict] = []
    videos_out: list[dict] = []
    errors: list[str] = []
    seen: set[tuple[str, str]] = set()

    try:
        ws_url = f"ws://{COMFY_HOST}/ws?clientId={client_id}"
        _log(f"Connecting to websocket: {ws_url}")
        ws = websocket.WebSocket()
        ws.connect(ws_url, timeout=10)
        ws.settimeout(None)
        _log("Websocket connected")

        queued = queue_workflow(
            workflow,
            client_id,
            comfy_org_api_key=validated.get("comfy_org_api_key"),
        )
        prompt_id = queued.get("prompt_id")
        if not prompt_id:
            raise ValueError(f"Missing 'prompt_id' in queue response: {queued}")
        _log(f"Queued workflow with ID: {prompt_id}")

        execution_done = False
        while True:
            try:
                raw = ws.recv()
                if not isinstance(raw, str):
                    continue
                message = json.loads(raw)
                msg_type = message.get("type")
                data = message.get("data") or {}
                if msg_type == "executing":
                    if data.get("node") is None and data.get("prompt_id") == prompt_id:
                        _log(f"Execution finished for prompt {prompt_id}")
                        execution_done = True
                        break
                elif msg_type == "execution_error" and data.get("prompt_id") == prompt_id:
                    detail = (
                        f"Node Type: {data.get('node_type')}, "
                        f"Node ID: {data.get('node_id')}, "
                        f"Message: {data.get('exception_message')}"
                    )
                    _log(f"Execution error: {detail}")
                    errors.append(f"Workflow execution error: {detail}")
                    break
            except websocket.WebSocketTimeoutException:
                _log("Websocket receive timed out. Still waiting...")
                continue
            except websocket.WebSocketConnectionClosedException as closed_err:
                ws = _attempt_websocket_reconnect(
                    ws_url,
                    WEBSOCKET_RECONNECT_ATTEMPTS,
                    WEBSOCKET_RECONNECT_DELAY_S,
                    closed_err,
                )
                continue
            except json.JSONDecodeError:
                _log("Received invalid JSON via websocket.")

        if not execution_done and not errors:
            raise ValueError("Workflow monitoring loop exited without completion or error.")

        _log(f"Fetching history for prompt {prompt_id}...")
        history = get_history(prompt_id)
        if prompt_id not in history:
            msg = f"Prompt ID {prompt_id} not found in history after execution."
            if not errors:
                return _maybe_refresh({"error": msg})
            errors.append(msg)
            return _maybe_refresh({"error": "Job processing failed, prompt ID not found in history.", "details": errors})

        outputs = (history.get(prompt_id) or {}).get("outputs") or {}
        _log(f"Processing {len(outputs)} output nodes...")

        for node_id, node_output in outputs.items():
            if not isinstance(node_output, dict):
                continue
            for item in _iter_media_dicts(node_output):
                filename = item["filename"]
                if item["type"] == "temp":
                    _log(f"Skipping temp file {filename}")
                    continue
                key = (item["subfolder"], filename)
                if key in seen:
                    continue
                seen.add(key)

                payload = get_view_bytes(filename, item["subfolder"], item["type"])
                if payload is None:
                    errors.append(f"Failed to fetch {filename} from /view")
                    continue

                kind = "video" if _is_video_name(filename) else "image"
                packaged = _package_bytes(job_id, filename, payload, kind)
                if kind == "video":
                    videos_out.append(packaged)
                    _log(f"Collected video {filename} ({packaged['type']})")
                else:
                    images_out.append(packaged)
                    _log(f"Collected image {filename} ({packaged['type']})")

            leftover = [k for k in node_output.keys() if k not in MEDIA_KEYS and k != "animated"]
            if leftover:
                _log(f"Node {node_id} also produced keys: {leftover}")

        if not videos_out:
            for item in _scan_output_videos(started):
                key = (item["subfolder"], item["filename"])
                if key in seen:
                    continue
                seen.add(key)
                payload = get_view_bytes(item["filename"], item["subfolder"], item["type"])
                if payload is None:
                    path = os.path.join(COMFY_OUTPUT_DIR, item["subfolder"], item["filename"])
                    try:
                        with open(path, "rb") as handle:
                            payload = handle.read()
                    except OSError as exc:
                        errors.append(f"Failed to read output video {path}: {exc}")
                        continue
                videos_out.append(_package_bytes(job_id, item["filename"], payload, "video"))
                _log(f"Collected video from output dir {item['filename']}")

    except websocket.WebSocketException as exc:
        _log(f"WebSocket Error: {exc}")
        _log(traceback.format_exc())
        return _maybe_refresh({"error": f"WebSocket communication error: {exc}"})
    except requests.RequestException as exc:
        _log(f"HTTP Request Error: {exc}")
        _log(traceback.format_exc())
        return _maybe_refresh({"error": f"HTTP communication error with ComfyUI: {exc}"})
    except ValueError as exc:
        _log(f"Value Error: {exc}")
        _log(traceback.format_exc())
        return _maybe_refresh({"error": str(exc)})
    except Exception as exc:
        _log(f"Unexpected Handler Error: {exc}")
        _log(traceback.format_exc())
        return _maybe_refresh({"error": f"An unexpected error occurred: {exc}"})
    finally:
        if ws is not None:
            try:
                if getattr(ws, "connected", False):
                    ws.close()
            except Exception:
                pass

    result: dict = {}
    if images_out:
        result["images"] = images_out
    if videos_out:
        result["videos"] = videos_out
    if errors:
        result["errors"] = errors

    if not images_out and not videos_out:
        if errors:
            return _maybe_refresh({"error": "Job processing failed", "details": errors})
        result["status"] = "success_no_media"
        result["images"] = []
        result["videos"] = []
        _log("Job completed with no images or videos.")
    else:
        _log(f"Job completed. {len(images_out)} image(s), {len(videos_out)} video(s).")

    return _maybe_refresh(result)


if __name__ == "__main__":
    _log("Starting handler...")
    runpod.serverless.start({"handler": handler})
