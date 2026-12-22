import base64
import io
import os
import logging
import re
import uuid
import time
import threading
from datetime import datetime, timedelta
import requests
from flask import Flask, request, jsonify, send_from_directory, session
from flask_cors import CORS
from openai import OpenAI
from azure.storage.blob import BlobServiceClient, ContentSettings, generate_blob_sas, BlobSasPermissions
from openai import BadRequestError, RateLimitError
from PIL import Image, ImageOps
from azure.core.exceptions import AzureError

try:
    from backend import auth as auth_module
except ModuleNotFoundError:
    import auth as auth_module

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("app")

ENDPOINT = os.environ.get("AZURE_OPENAI_ENDPOINT", "").strip()
DEPLOYMENT = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-image-2").strip()
SUNBURST_DEPLOYMENT = os.environ.get("AZURE_OPENAI_DEPLOYMENT_SUNBURST", "").strip()
API_KEY = os.environ.get("AZURE_OPENAI_API_KEY", "").strip()
SESSION_SECRET = os.environ.get("SESSION_SECRET", "").strip()
AZURE_STORAGE_CONNECTION_STRING = os.environ.get("AZURE_STORAGE_CONNECTION_STRING", "").strip()
AZURE_STORAGE_CONTAINER = os.environ.get("AZURE_STORAGE_CONTAINER", "").strip()
AZURE_STORAGE_CONTAINER_GENERATED = os.environ.get(
    "AZURE_STORAGE_CONTAINER_GENERATED",
    AZURE_STORAGE_CONTAINER,
).strip()
AZURE_STORAGE_CONTAINER_REFERENCE = os.environ.get(
    "AZURE_STORAGE_CONTAINER_REFERENCE",
    AZURE_STORAGE_CONTAINER,
).strip()

logger.info("Starting Flask app...")
logger.info(f"Using endpoint: {ENDPOINT}")
logger.info(f"Using deployment: {DEPLOYMENT}")

app = Flask(__name__, static_folder="../frontend", static_url_path="")
CORS(app)

# 口令配置（可用环境变量管理）
ACCESS_CODE = os.environ.get("ACCESS_CODE", "ai2026")

missing_settings = []
if not ENDPOINT:
    missing_settings.append("AZURE_OPENAI_ENDPOINT")
if not API_KEY:
    missing_settings.append("AZURE_OPENAI_API_KEY")
if not SESSION_SECRET:
    missing_settings.append("SESSION_SECRET")

if missing_settings:
    raise RuntimeError(
        f"请设置环境变量: {', '.join(missing_settings)}"
    )

app.secret_key = SESSION_SECRET
app.register_blueprint(auth_module.auth_bp)

client = OpenAI(
    base_url=ENDPOINT,
    api_key=API_KEY,
    timeout=300.0,
    max_retries=2,
)

MAX_UPLOAD_IMAGES = 8
MAX_IMAGE_BYTES = 10 * 1024 * 1024
OUTPUT_TYPES = {
    "png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp",
    "gif": "image/gif", "svg": "image/svg+xml",
}


class ImageRequestError(RuntimeError):
    """可直接展示给用户的图片请求错误。"""


def is_request_authorized(getf) -> bool:
    """允许 AAD 登录态或现有访问口令中的任意一种鉴权方式。"""
    if session.get("aad_user"):
        return True

    access_code = (getf("access_code", "") or "").strip()
    return bool(access_code) and access_code == ACCESS_CODE


def _extract_from_connection_string(connection_string: str):
    parts = {}
    for item in connection_string.split(";"):
        if "=" in item:
            k, v = item.split("=", 1)
            parts[k] = v
    return parts


def _extract_image_bytes(item):
    b64_data = getattr(item, "b64_json", None)
    if b64_data:
        return base64.b64decode(b64_data, validate=True)

    image_url = getattr(item, "url", None)
    if image_url:
        resp = requests.get(image_url, timeout=60)
        if not resp.ok:
            raise RuntimeError(f"下载模型图片失败: status={resp.status_code}")
        return resp.content

    raise RuntimeError("模型未返回 b64_json 或 url")


def _build_prompt_slug(prompt: str, fallback: str = "image") -> str:
    normalized = (prompt or "").strip().lower()
    normalized = re.sub(r"\s+", "-", normalized)
    normalized = re.sub(r"[^0-9a-z\u4e00-\u9fff_-]", "", normalized)
    normalized = normalized.strip("-_")
    return (normalized[:24] or fallback)


def _build_blob_filename(prompt: str, prefix: str, index: int | None = None) -> str:
    prompt_slug = _build_prompt_slug(prompt, fallback=prefix)
    timestamp = datetime.utcnow().strftime("%Y%m%d%H%M%S")
    short_id = uuid.uuid4().hex[:8]
    index_part = f"-{index}" if index is not None else ""
    return f"{prefix}-{prompt_slug}{index_part}-{timestamp}-{short_id}.png"


def _upload_to_blob(image_bytes: bytes, prompt: str, output_format: str = "png"):
    if not AZURE_STORAGE_CONNECTION_STRING or not AZURE_STORAGE_CONTAINER_GENERATED:
        raise RuntimeError(
            "请配置 AZURE_STORAGE_CONNECTION_STRING 和 AZURE_STORAGE_CONTAINER_GENERATED"
        )

    blob_service = BlobServiceClient.from_connection_string(
        AZURE_STORAGE_CONNECTION_STRING, connection_timeout=15, read_timeout=120
    )
    container_client = blob_service.get_container_client(AZURE_STORAGE_CONTAINER_GENERATED)
    if not container_client.exists():
        container_client.create_container()

    blob_filename = _build_blob_filename(prompt, prefix="gen").removesuffix(".png") + "." + output_format
    blob_name = f"generated/{datetime.utcnow().strftime('%Y%m%d')}/{blob_filename}"
    blob_client = container_client.get_blob_client(blob_name)
    blob_client.upload_blob(
        image_bytes,
        overwrite=True,
        content_settings=ContentSettings(
            content_type=OUTPUT_TYPES[output_format],
            content_disposition="attachment" if output_format == "svg" else None,
        ),
    )

    account_info = _extract_from_connection_string(AZURE_STORAGE_CONNECTION_STRING)
    account_name = account_info.get("AccountName")
    account_key = account_info.get("AccountKey")

    if account_name and account_key:
        sas = generate_blob_sas(
            account_name=account_name,
            container_name=AZURE_STORAGE_CONTAINER_GENERATED,
            blob_name=blob_name,
            account_key=account_key,
            permission=BlobSasPermissions(read=True),
            expiry=datetime.utcnow() + timedelta(days=30),
        )
        return f"{blob_client.url}?{sas}"

    return blob_client.url


def _upload_reference_to_blob(image_bytes: bytes, prompt: str, index: int):
    if not AZURE_STORAGE_CONNECTION_STRING or not AZURE_STORAGE_CONTAINER_REFERENCE:
        raise RuntimeError(
            "请配置 AZURE_STORAGE_CONNECTION_STRING 和 AZURE_STORAGE_CONTAINER_REFERENCE"
        )

    blob_service = BlobServiceClient.from_connection_string(
        AZURE_STORAGE_CONNECTION_STRING, connection_timeout=15, read_timeout=120
    )
    container_client = blob_service.get_container_client(AZURE_STORAGE_CONTAINER_REFERENCE)
    if not container_client.exists():
        container_client.create_container()

    blob_filename = _build_blob_filename(prompt, prefix="ref", index=index)
    blob_name = f"reference/{datetime.utcnow().strftime('%Y%m%d')}/{blob_filename}"
    blob_client = container_client.get_blob_client(blob_name)
    blob_client.upload_blob(
        image_bytes,
        overwrite=True,
        content_settings=ContentSettings(content_type="image/png"),
    )

    account_info = _extract_from_connection_string(AZURE_STORAGE_CONNECTION_STRING)
    account_name = account_info.get("AccountName")
    account_key = account_info.get("AccountKey")

    if account_name and account_key:
        sas = generate_blob_sas(
            account_name=account_name,
            container_name=AZURE_STORAGE_CONTAINER_REFERENCE,
            blob_name=blob_name,
            account_key=account_key,
            permission=BlobSasPermissions(read=True),
            expiry=datetime.utcnow() + timedelta(hours=2),
        )
        return f"{blob_client.url}?{sas}"

    return blob_client.url


def _get_azure_resource_endpoint(raw_endpoint: str) -> str:
    ep = raw_endpoint.strip().rstrip("/")
    if ep.endswith("/openai/v1"):
        return ep[: -len("/openai/v1")]
    return ep


def _wrap_b64_result(b64_value: str):
    class Dummy:
        pass

    dummy = Dummy()
    dummy.data = [type("Obj", (), {"b64_json": b64_value})()]
    return dummy


def _normalize_to_png_bytes(image_bytes: bytes) -> bytes:
    """Normalize uploaded images to RGB PNG to avoid mode/format incompatibility."""
    if not image_bytes:
        raise ValueError("上传图片为空")

    try:
        with Image.open(io.BytesIO(image_bytes)) as img, io.BytesIO() as output:
            ImageOps.exif_transpose(img, in_place=True)
            with img.convert("RGB") as converted:
                converted.save(output, format="PNG")
            return output.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError("图片解析失败，请上传有效图片文件") from exc


def _edit_layer(file, kind, first_image):
    """校验并重新编码与第一张参考图对齐的透明编辑层。"""
    limit = 4 * 1024 * 1024 - 1 if kind == "mask" else MAX_IMAGE_BYTES
    raw = file.read(limit + 1)
    if file.mimetype != "image/png" or not raw or len(raw) > limit:
        raise ValueError("请上传透明 PNG，蒙版须小于 4 MB，标注层最多 10 MB")
    try:
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as layer, \
                Image.open(io.BytesIO(first_image)) as source, io.BytesIO() as output:
            ImageOps.exif_transpose(layer, in_place=True)
            if layer.size != source.size or layer.width * layer.height > 16777216:
                raise ValueError("编辑层须与第一张参考图同尺寸，且不超过 16777216 像素")
            with layer.convert("RGBA") as rgba:
                if rgba.getextrema()[3][0] != 0:
                    raise ValueError("编辑层必须包含完全透明的区域")
                rgba.save(output, format="PNG")
            if output.tell() > limit:
                raise ValueError("编辑层转换后过大，请降低分辨率")
            return (f"{kind}.png", output.getvalue(), "image/png")
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("无法解析编辑层 PNG") from exc


def _image_options(data):
    """统一校验 JSON 和 multipart 参数，只向模型发送允许的组合。"""
    def integer(key, default, minimum, maximum):
        raw = data.get(key, default)
        if not re.fullmatch(r"[0-9]{1,4}", str(raw)) or not minimum <= int(raw) <= maximum:
            raise ValueError(f"{key} 必须是 {minimum}–{maximum} 的整数")
        return int(raw)

    model = data.get("model", "flare")
    if model not in ("flare", "sunburst"):
        raise ValueError("模型仅支持 Flare 或 Sunburst")
    if model == "sunburst" and not SUNBURST_DEPLOYMENT:
        raise ValueError("尚未配置 Sunburst 部署，请选择 Flare 或联系管理员")
    options = {
        "model": SUNBURST_DEPLOYMENT if model == "sunburst" else DEPLOYMENT,
        "n": integer("n", 1, 1, 10),
    }
    for key, values in {
        "quality": ("low", "medium", "high", "xhigh", "max", "auto"),
        "output_format": tuple(OUTPUT_TYPES),
        "background": ("auto", "transparent", "opaque"),
        "complexity": ("low", "medium", "high"),
        "moderation": ("auto", "low"),
    }.items():
        if key not in data and key not in ("quality", "output_format"):
            continue
        value = data.get(key, values[0])
        if value not in values:
            raise ValueError(f"不支持的 {key}，可选：{', '.join(values)}")
        options[key] = value

    fmt = options["output_format"]
    size = data.get("size", "auto" if fmt == "gif" else "1024x1024")
    if size != "auto":
        if not isinstance(size, str) or not re.fullmatch(r"[1-9]\d{0,3}x[1-9]\d{0,3}", size):
            raise ValueError("尺寸格式应为 宽x高 或 auto")
        w, h = map(int, size.split("x"))
        if w % 16 or h % 16 or max(w, h) > 3840 or max(w, h) > 3 * min(w, h):
            raise ValueError("宽高须为 16 的倍数，最长边 3840，长短边比不超过 3:1")
        if fmt != "gif" and not 655360 <= w * h <= 8294400:
            raise ValueError("静态图片总像素须在 655360–8294400 之间")
    options["size"] = size
    if fmt in ("jpeg", "gif") and options.get("background") == "transparent":
        raise ValueError("透明背景请选择 PNG、WebP 或 SVG")
    if "output_compression" in data:
        if fmt not in ("jpeg", "webp"):
            raise ValueError("只有 JPEG 和 WebP 支持压缩参数")
        options["output_compression"] = integer("output_compression", 100, 0, 100)
    if fmt == "gif":
        options["frame_count"] = integer("frame_count", 9, 2, 16)
        options["frame_duration_ms"] = integer("frame_duration_ms", 200, 20, 2000)
    elif "frame_count" in data or "frame_duration_ms" in data:
        raise ValueError("只有 GIF 支持设置动画帧")
    if fmt == "svg" and options["n"] != 1:
        raise ValueError("SVG 每次只能生成一张")
    previews = integer("partial_images", 0, 0, 3)
    if previews:
        if fmt in ("gif", "svg") or options["n"] != 1:
            raise ValueError("渐进预览仅支持单张 PNG、JPEG 或 WebP")
        options.update(stream=True, partial_images=previews)
    return options


def _build_image_files_for_edit(image_bytes_list):
    image_files = []
    for index, image_bytes in enumerate(image_bytes_list, start=1):
        image_file = io.BytesIO(image_bytes)
        image_file.name = f"source_image_{index}.png"
        image_files.append(image_file)
    return image_files


def _format_bad_request_error(err: BadRequestError) -> str:
    body = getattr(err, "body", None)
    message = getattr(err, "message", None) or str(err)
    code = None
    request_id = None

    if isinstance(body, dict):
        error = body.get("error") or {}
        code = error.get("code")
        message = error.get("message") or message

    response = getattr(err, "response", None)
    if response is not None:
        request_id = response.headers.get("x-request-id") or response.headers.get("apim-request-id")

    lowered = (message or "").lower()
    if code == "moderation_blocked" or "rejected by the safety system" in lowered:
        suffix = f"（request_id: {request_id}）" if request_id else ""
        return (
            "请求被安全系统拦截，请调整提示词或更换参考图后重试。"
            "建议避免涉及敏感人物改造、未成年人、暴力、成人化等高风险描述。"
            f"{suffix}"
        )

    return "Azure 拒绝了请求，请检查模型权限、参数组合或减少张数和尺寸。"


def _generate_with_uploaded_images(prompt, options, image_bytes_list):
    if not image_bytes_list:
        try:
            return client.images.generate(
                prompt=prompt,
                **options,
            )
        except BadRequestError as err:
            logger.warning("images.generate rejected: %s", err.code)
            raise ImageRequestError(_format_bad_request_error(err)) from err

    retries = 3
    delay_seconds = 2
    last_error = None
    for attempt in range(1, retries + 1):
        image_files = _build_image_files_for_edit(image_bytes_list)
        try:
            image_arg = image_files[0] if len(image_files) == 1 else image_files
            return client.images.edit(
                image=image_arg,
                prompt=prompt,
                **options,
            )
        except RateLimitError as err:
            last_error = err
            if attempt == retries:
                raise ImageRequestError("服务当前较忙，请稍后重试。") from err
            time.sleep(delay_seconds * attempt)
        except BadRequestError as err:
            logger.warning("images.edit rejected: %s", err.code)
            raise ImageRequestError(_format_bad_request_error(err)) from err
        finally:
            for image_file in image_files:
                image_file.close()

    raise RuntimeError(f"图片生成失败: {last_error}")


def _generate_with_optional_reference(prompt, size, quality, reference_bytes, reference_url=None):
    if not reference_bytes:
        return client.images.generate(
            model=DEPLOYMENT,
            prompt=prompt,
            n=1,
            size=size,
            quality=quality,
        )

    if reference_url:
        resource_endpoint = _get_azure_resource_endpoint(ENDPOINT)
        headers = {
            "api-key": API_KEY,
            "Content-Type": "application/json",
        }
        api_versions = ["2025-04-01-preview", "2024-02-01"]
        url_attempt_errors = []
        payload_candidates = [
            {
                "prompt": prompt,
                "size": size,
                "quality": quality,
                "n": 1,
                "image_url": reference_url,
            },
            {
                "prompt": prompt,
                "size": size,
                "quality": quality,
                "n": 1,
                "image": reference_url,
            },
        ]
        for api_version in api_versions:
            gen_url = (
                f"{resource_endpoint}/openai/deployments/{DEPLOYMENT}/images/generations"
                f"?api-version={api_version}"
            )
            for payload in payload_candidates:
                resp = requests.post(gen_url, headers=headers, json=payload, timeout=60)
                if resp.ok:
                    body = resp.json()
                    if body.get("data"):
                        if body["data"][0].get("b64_json"):
                            return _wrap_b64_result(body["data"][0]["b64_json"])
                        if body["data"][0].get("url"):
                            image_resp = requests.get(body["data"][0]["url"], timeout=60)
                            if image_resp.ok:
                                return _wrap_b64_result(base64.b64encode(image_resp.content).decode("utf-8"))
                else:
                    attempt_error = {
                        "api_version": api_version,
                        "payload_keys": list(payload.keys()),
                        "status": resp.status_code,
                        "response": resp.text,
                    }
                    url_attempt_errors.append(attempt_error)
                    logger.warning(
                        "URL-based generation attempt failed. "
                        f"deployment={DEPLOYMENT}, attempt={attempt_error}"
                    )
        if url_attempt_errors:
            logger.warning(
                "All URL-based attempts failed; switching to edit fallback. "
                f"deployment={DEPLOYMENT}, reference_url={reference_url}, attempts={url_attempt_errors}"
            )

    try:
        return client.images.edit(
            model=DEPLOYMENT,
            image=reference_bytes,
            prompt=prompt,
            n=1,
            size=size,
        )
    except Exception as sdk_error:
        logger.warning(f"images.edit via SDK failed. deployment={DEPLOYMENT}, error={sdk_error}")

    resource_endpoint = _get_azure_resource_endpoint(ENDPOINT)
    edit_url = (
        f"{resource_endpoint}/openai/deployments/{DEPLOYMENT}/images/edits"
        f"?api-version=2024-02-01"
    )
    headers = {"api-key": API_KEY}
    files = {
        "image": ("reference.png", reference_bytes, "image/png"),
    }
    data = {
        "prompt": prompt,
        "size": size,
        "n": "1",
    }

    resp = requests.post(edit_url, headers=headers, data=data, files=files, timeout=60)
    if resp.ok:
        body = resp.json()
        if body.get("data") and body["data"][0].get("b64_json"):
            return _wrap_b64_result(body["data"][0]["b64_json"])

    try:
        err_text = resp.json()
    except Exception:
        err_text = resp.text

    logger.error(
        "images.edit fallback failed. "
        f"deployment={DEPLOYMENT}, status={resp.status_code}, error={err_text}"
    )
    raise RuntimeError(
        "参考图生图失败：URL 参考方式和编辑方式均失败。"
        f"（deployment={DEPLOYMENT}, status={resp.status_code}, reference_url={reference_url}）"
    )


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/api/health", methods=["GET"])
def health_check():
    logger.info("Health check endpoint called.")
    return jsonify({"status": "ok", "deployment": DEPLOYMENT,
                    "sunburst_configured": bool(SUNBURST_DEPLOYMENT)})


_tasks = {}
_tasks_lock = threading.Lock()


def _stream_results(task_id, stream):
    """仅在生成期间保留最新预览，最终结果与非流式响应共用上传逻辑。"""
    completed = []
    with stream as events:
        for event in events:
            if event.type.endswith(".partial_image"):
                with _tasks_lock:
                    _tasks[task_id]["preview"] = f"data:image/{event.output_format};base64,{event.b64_json}"
            elif event.type.endswith(".completed"):
                completed.append(event)
    return completed


def _run_generate_task(task_id, prompt, options, uploaded_image_bytes_list):
    """每个任务发起一次批量生成，按模型返回顺序保存图片。"""
    images = []
    try:
        result = _generate_with_uploaded_images(prompt, options, uploaded_image_bytes_list)
        items = _stream_results(task_id, result) if options.get("stream") else result.data
        for item in items or []:
            url = _upload_to_blob(_extract_image_bytes(item), prompt, options["output_format"])
            images.append({"image_url": url, "image_name": url.split("?")[0].rsplit("/", 1)[-1]})
        if len(images) != options["n"]:
            raise ImageRequestError(f"请求 {options['n']} 张，模型实际返回 {len(images)} 张。")
        error = None
    except Exception as exc:
        # 线程边界必须结束任务，不能把 SDK 异常中的凭据或请求内容返回给浏览器。
        logger.error("Task %s failed: %s", task_id, type(exc).__name__)
        error = str(exc) if isinstance(exc, ImageRequestError) else "生成或保存图片失败，请稍后重试。"
    with _tasks_lock:
        task = _tasks[task_id]
        task.pop("preview", None)
        task.update(status="failed" if error else "completed", images=images, error=error)
        if images:
            task.update(images[0])


@app.route("/api/generate", methods=["POST"])
def generate_image():

    is_multipart = (request.content_type or "").startswith("multipart/form-data")
    if is_multipart:
        data = request.form
    else:
        data = request.get_json()
        if not isinstance(data, dict) or not data:
            return jsonify({"error": "请求格式错误"}), 400

    if not is_request_authorized(data.get):
        return jsonify({"error": "访问口令错误"}), 403

    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return jsonify({"error": "请输入图片描述"}), 400
    prompt = prompt.strip()
    if len(prompt) > 32000:
        return jsonify({"error": "描述最多 32000 个字符"}), 400
    try:
        options = _image_options(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    uploaded_image_bytes_list = []
    reference_url = None
    reference_urls = []
    if is_multipart:
        files = request.files.getlist("images")
        if not files and "image" in request.files:
            files = [request.files["image"]]

        if len(files) > MAX_UPLOAD_IMAGES:
            return jsonify({"error": f"最多上传 {MAX_UPLOAD_IMAGES} 张参考图"}), 400

        for image_file in files:
            if not image_file or not image_file.filename:
                continue
            if not (image_file.mimetype or "").startswith("image/"):
                return jsonify({"error": "上传文件中包含非图片内容"}), 400
            raw_bytes = image_file.read()
            if not raw_bytes:
                return jsonify({"error": "上传的图片为空"}), 400
            if len(raw_bytes) > MAX_IMAGE_BYTES:
                return jsonify({"error": "单张参考图不能超过 10MB"}), 400

            try:
                normalized = _normalize_to_png_bytes(raw_bytes)
            except ValueError as ve:
                return jsonify({"error": str(ve)}), 400
            uploaded_image_bytes_list.append(normalized)

        layers = [(key, file) for key in ("mask", "markup") for file in request.files.getlist(key)]
        if layers:
            if len(layers) != 1 or not uploaded_image_bytes_list:
                return jsonify({"error": "请选择参考图，并仅提供一个蒙版或标注层"}), 400
            kind, file = layers[0]
            if kind == "mask" and options["output_format"] == "gif":
                return jsonify({"error": "GIF 不支持蒙版"}), 400
            try:
                options[kind] = _edit_layer(file, kind, uploaded_image_bytes_list[0])
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400

        try:
            for index, img_bytes in enumerate(uploaded_image_bytes_list, start=1):
                ref_url = _upload_reference_to_blob(img_bytes, prompt, index)
                reference_urls.append(ref_url)
        except (AzureError, RuntimeError, ValueError) as exc:
            logger.error("Reference upload failed: %s", type(exc).__name__)
            return jsonify({"error": "参考图保存失败，请稍后重试"}), 502
        if reference_urls:
            reference_url = reference_urls[0]

    task_id = uuid.uuid4().hex
    with _tasks_lock:
        _tasks[task_id] = {
            "status": "processing",
            "reference_url": reference_url,
            "reference_urls": reference_urls or None,
            "input_image_count": len(uploaded_image_bytes_list),
            "images": [],
            "image_url": None,
            "image_name": None,
            "error": None,
        }

    thread = threading.Thread(
        target=_run_generate_task,
        args=(task_id, prompt, options, uploaded_image_bytes_list),
        daemon=True,
    )
    thread.start()

    return jsonify({"task_id": task_id, "status": "processing"}), 202


@app.route("/api/task/<task_id>", methods=["GET"])
def get_task_status(task_id):
    with _tasks_lock:
        task = _tasks.get(task_id, {}).copy()
    if not task:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify({"task_id": task_id, **task})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001, debug=True)
