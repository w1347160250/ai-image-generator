import base64
import io
import os
import logging
import re
import uuid
import time
import threading
import tempfile
import zipfile
from contextlib import ExitStack
from datetime import datetime, timezone
import requests
from flask import Flask, Response, request, jsonify, send_file, send_from_directory, session
from itsdangerous import BadSignature, URLSafeTimedSerializer
from flask_cors import CORS
from openai import OpenAI
from azure.storage.blob import BlobServiceClient, ContentSettings
from openai import BadRequestError, RateLimitError
from PIL import Image, ImageOps
from azure.core.exceptions import AzureError, ResourceExistsError, ResourceNotFoundError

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
IMAGE2_DEPLOYMENT = os.environ.get("AZURE_OPENAI_DEPLOYMENT_IMAGE2", "").strip()
MODEL_LABELS = {"flare": "Flare", "sunburst": "Sunburst", "image-2": "Image-2"}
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
ACCESS_CODE = os.environ.get("ACCESS_CODE", "").strip()
if not ACCESS_CODE:
    logger.warning("未配置 ACCESS_CODE，访问口令登录不可用")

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
image_links = URLSafeTimedSerializer(SESSION_SECRET, salt="image-download")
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


def _image_link(blob_name):
    """站内签名链接不依赖进程内任务，重启后仍可下载。"""
    return "/api/images/" + image_links.dumps(blob_name)


def _storage():
    if not AZURE_STORAGE_CONNECTION_STRING:
        raise ValueError("未配置图片存储")
    return BlobServiceClient.from_connection_string(
        AZURE_STORAGE_CONNECTION_STRING, connection_timeout=15, read_timeout=120,
        max_single_get_size=1024 * 1024,
    )


def _save_image(content, path, reference=False):
    """参考图、原图和预览共用上传逻辑。"""
    container = AZURE_STORAGE_CONTAINER_REFERENCE if reference else AZURE_STORAGE_CONTAINER_GENERATED
    if not container:
        raise ValueError("未配置图片容器")
    with _storage() as storage:
        bucket = storage.get_container_client(container)
        blob = bucket.get_blob_client(path)
        settings = ContentSettings(content_type=OUTPUT_TYPES[path.rsplit(".", 1)[1]])
        try:
            blob.upload_blob(content, timeout=120, content_settings=settings)
        except ResourceNotFoundError:
            try:
                bucket.create_container(timeout=30)
            except ResourceExistsError:
                logger.info("图片容器已由其他请求创建")
            blob.upload_blob(content, timeout=120, content_settings=settings)
    return _image_link(path)


def _thumbnail(content, path):
    """缩略图失败不影响已保存的原图。"""
    try:
        with io.BytesIO(content) as source, Image.open(source) as image, io.BytesIO() as buf:
            image.thumbnail((640, 640))
            image.save(buf, "WEBP", quality=78, method=2)
            return _save_image(buf.getvalue(), path)
    except (AzureError, OSError, ValueError, KeyError, Image.DecompressionBombError) as exc:
        logger.warning("Thumbnail unavailable: %s", type(exc).__name__)
        return None


@app.get("/api/archive/<token>")
def download_archive(token):
    """按签名清单逐张写临时 ZIP，不在内存中拼接所有原图。"""
    try:
        paths = image_links.loads(token, salt="batch", max_age=30 * 86400)
    except BadSignature:
        return jsonify(error="打包链接无效或已过期"), 404
    with ExitStack() as resources:
        try:
            archive = resources.enter_context(tempfile.TemporaryFile())
            with _storage() as storage, zipfile.ZipFile(archive, "w") as bundle:
                for path in paths:
                    blob = storage.get_blob_client(AZURE_STORAGE_CONTAINER_GENERATED, path)
                    with bundle.open(path.rsplit("/", 1)[-1], "w") as target:
                        for chunk in blob.download_blob(timeout=60).chunks():
                            target.write(chunk)
            length = archive.tell()
            archive.seek(0)
            response = send_file(archive, as_attachment=True, download_name="AI-images.zip",
                                 mimetype="application/zip", conditional=False)
            response.content_length = length
            resources.pop_all()  # 文件由 send_file 的响应迭代器关闭
            return response
        except (OSError, AzureError, ValueError) as exc:
            logger.error("Archive failed: %s", type(exc).__name__)
            return jsonify(error="打包失败，请尝试逐张下载"), 502


@app.get("/api/images/<token>")
def download_image(token):
    """仅从签名指定的容器路径读取，原图默认作为附件下载。"""
    try:
        path = image_links.loads(token, max_age=30 * 86400)
        reference = path.startswith("reference/")
        if reference:
            image_links.loads(token, max_age=7200)
    except BadSignature:
        return jsonify(error="图片链接无效或已过期"), 404

    container = AZURE_STORAGE_CONTAINER_REFERENCE if reference else AZURE_STORAGE_CONTAINER_GENERATED
    name = path.rsplit("/", 1)[-1]
    fmt = name.rsplit(".", 1)[-1]
    with ExitStack() as resources:
        try:
            storage = resources.enter_context(_storage())
            blob = storage.get_blob_client(container, path)
            download = blob.download_blob(timeout=60)
            response = Response(download.chunks(), mimetype=OUTPUT_TYPES[fmt])
            response.content_length = download.size
            response.call_on_close(resources.pop_all().close)
        except ResourceNotFoundError:
            return jsonify(error="图片不存在或已过期"), 404
        except (AzureError, ValueError) as exc:
            logger.error("Image download failed: %s", type(exc).__name__)
            return jsonify(error="图片读取失败，请稍后重试"), 502
    inline = request.args.get("preview") == "1" and fmt != "svg"
    response.headers.set("Content-Disposition", "inline" if inline else "attachment",
                         filename=name if name.isascii() else f"ai-image.{fmt}")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
    response.headers["Cache-Control"] = "private, no-store"
    return response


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
    deployments = {"flare": DEPLOYMENT, "sunburst": SUNBURST_DEPLOYMENT, "image-2": IMAGE2_DEPLOYMENT}
    if not isinstance(model, str) or model not in deployments:
        raise ValueError("模型仅支持 Flare、Sunburst 或 Image-2")
    if not deployments[model]:
        raise ValueError(f"尚未配置 {MODEL_LABELS[model]} 部署，请切换模型或联系管理员")
    if model == "image-2":
        if "complexity" in data:
            raise ValueError("Image-2 不支持设置构图规划复杂度")
        if data.get("background") == "transparent":
            raise ValueError("Image-2 暂未开放透明背景，请选择自动或不透明")
    options = {
        "model": deployments[model],
        "n": integer("n", 1, 1, 10),
    }
    for key, values in {
        "quality": ("low", "medium", "high", "auto") if model == "image-2" else
                   ("low", "medium", "high", "xhigh", "max", "auto"),
        "output_format": ("png", "jpeg"),
        "background": ("auto", "transparent", "opaque"),
        "complexity": ("low", "medium", "high"),
        "moderation": ("auto", "low"),
    }.items():
        if key not in data and key not in ("quality", "output_format"):
            continue
        value = data.get(key, values[0])
        if value not in values:
            if model == "image-2" and key == "quality":
                raise ValueError("Image-2 质量仅支持低、中、高或自动")
            raise ValueError(f"不支持的 {key}，可选：{', '.join(values)}")
        options[key] = value

    fmt = options["output_format"]
    size = data.get("size", "1024x1024")
    if size != "auto":
        if not isinstance(size, str) or not re.fullmatch(r"[1-9]\d{0,3}x[1-9]\d{0,3}", size):
            raise ValueError("尺寸格式应为 宽x高 或 auto")
        w, h = map(int, size.split("x"))
        if w % 16 or h % 16 or max(w, h) > 3840 or max(w, h) > 3 * min(w, h):
            raise ValueError("宽高须为 16 的倍数，最长边 3840，长短边比不超过 3:1")
        if not 655360 <= w * h <= 8294400:
            raise ValueError("静态图片总像素须在 655360–8294400 之间")
    options["size"] = size
    if fmt == "jpeg" and options.get("background") == "transparent":
        raise ValueError("透明背景请选择 PNG")
    if "output_compression" in data:
        if fmt != "jpeg":
            raise ValueError("只有 JPEG 支持压缩参数")
        options["output_compression"] = integer("output_compression", 100, 0, 100)
    if "frame_count" in data or "frame_duration_ms" in data:
        raise ValueError("动画帧设置暂未开放")
    previews = integer("partial_images", 0, 0, 3)
    if previews:
        if options["n"] != 1:
            raise ValueError("渐进预览仅支持单张 PNG 或 JPEG")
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
        error = body.get("error") or body
        code = error.get("code")
        message = error.get("message") or message
        if error.get("param") == "output_format" and code == "invalid_value":
            return "当前 Azure 模型或接口不支持所选输出格式，请改用 PNG 或 JPEG。"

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


@app.route("/")
def index():
    if "guest_id" not in session:
        session["guest_id"] = uuid.uuid4().hex
    return send_from_directory(app.static_folder, "index.html")


@app.route("/api/health", methods=["GET"])
def health_check():
    logger.info("Health check endpoint called.")
    return jsonify({"status": "ok", "deployment": DEPLOYMENT,
                    "sunburst_configured": bool(SUNBURST_DEPLOYMENT),
                    "image2_configured": bool(IMAGE2_DEPLOYMENT)})


_tasks = {}
_tasks_lock = threading.Lock()


def _task_owner():
    """创建与找回任务使用相同的登录身份或访客会话。"""
    user_id = session.get("aad_user", {}).get("id")
    if user_id:
        return ("aad", user_id)
    return ("guest", session.setdefault("guest_id", uuid.uuid4().hex))


def _prune_tasks():
    """调用方持锁，只回收结束超过一天的任务。"""
    cutoff = time.monotonic() - 86400
    for key in [key for key, task in _tasks.items() if task.get("_finished", float("inf")) < cutoff]:
        del _tasks[key]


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
    paths = []
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    folder = f"{stamp[:8]}/{task_id}"
    try:
        references = [
            _save_image(content, f"reference/{folder}/ref-{index}.png", reference=True)
            for index, content in enumerate(uploaded_image_bytes_list, 1)
        ]
        with _tasks_lock:
            task = _tasks[task_id]
            task.update(stage="generating", reference_urls=references or None,
                        reference_url=references[0] if references else None)
            model_name = task["model"]
        result = _generate_with_uploaded_images(prompt, options, uploaded_image_bytes_list)
        items = _stream_results(task_id, result) if options.get("stream") else result.data
        with _tasks_lock:
            task["stage"] = "saving"
            task.pop("preview", None)
        for index, item in enumerate(items or [], 1):
            content = _extract_image_bytes(item)
            name = f"AI-{model_name}-{stamp}-{index:02d}.{options['output_format']}"
            path = f"generated/{folder}/{name}"
            url = _save_image(content, path)
            paths.append(path)
            images.append({"image_url": url, "image_name": name})
            images[-1]["thumbnail_url"] = _thumbnail(content, f"thumbnails/{folder}/{index}.webp")
            with _tasks_lock:
                task["saved"] = index
        if len(images) != options["n"]:
            raise ImageRequestError(f"请求 {options['n']} 张，模型实际返回 {len(images)} 张。")
        error = None
    except Exception as exc:
        # 线程边界必须结束任务，不能把 SDK 异常中的凭据或请求内容返回给浏览器。
        logger.error("Task %s failed: %s", task_id, type(exc).__name__)
        error = str(exc) if isinstance(exc, ImageRequestError) else "生成或保存图片失败，请稍后重试。"
    with _tasks_lock:
        task = _tasks[task_id]
        task["_finished"] = time.monotonic()
        task["elapsed_seconds"] = round(task["_finished"] - task.pop("_started"))
        task.pop("stage")
        if len(paths) > 1:
            task["archive_url"] = "/api/archive/" + image_links.dumps(paths, salt="batch")
        task.pop("preview", None)
        task.update(status="failed" if error else "completed", images=images, error=error)
        if images:
            task.update(images[0])


@app.route("/api/generate", methods=["POST"])
def generate_image():
    started = time.monotonic()

    is_multipart = (request.content_type or "").startswith("multipart/form-data")
    if is_multipart:
        data = request.form
    else:
        data = request.get_json()
        if not isinstance(data, dict) or not data:
            return jsonify({"error": "请求格式错误"}), 400

    if not is_request_authorized(data.get):
        return jsonify({"error": "访问口令错误"}), 403

    submission_id = data.get("submission_id")
    if "submission_id" in data and (
        not isinstance(submission_id, str) or not re.fullmatch(r"[0-9a-f]{32}", submission_id)
    ):
        return jsonify(error="提交编号格式错误"), 400

    if data.get("output_format") in ("gif", "svg", "webp"):
        return jsonify(error="WebP、GIF 和 SVG 暂未开放（coming soon），请选择 PNG 或 JPEG"), 400
    if data.get("model") == "image-2" and ("markup" in data or "markup" in request.files):
        return jsonify(error="Image-2 不支持标注层，请使用蒙版"), 400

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
            raw_bytes = image_file.read(MAX_IMAGE_BYTES + 1)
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
            try:
                options[kind] = _edit_layer(file, kind, uploaded_image_bytes_list[0])
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400

    owner = _task_owner()
    task_id = uuid.uuid4().hex
    with _tasks_lock:
        _prune_tasks()
        for current_id, task in _tasks.items():
            if task.get("_owner") != owner:
                continue
            if submission_id and task.get("_submission_id") == submission_id:
                return jsonify(error="该请求已提交，已返回原任务", task_id=current_id), 409
            if task["status"] == "processing":
                return jsonify(error="已有任务正在生成，请等待完成", task_id=current_id), 409
        _tasks[task_id] = {
            "_owner": owner,
            "_submission_id": submission_id,
            "_started": started,
            "status": "processing",
            "stage": "references" if uploaded_image_bytes_list else "generating",
            "model": MODEL_LABELS[data.get("model", "flare")],
            "size": options["size"], "quality": options["quality"], "n": options["n"],
            "output_format": options["output_format"],
            "reference_url": None,
            "reference_urls": None,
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
    try:
        thread.start()
    except RuntimeError:
        with _tasks_lock:
            del _tasks[task_id]
        logger.error("无法启动生成线程")
        return jsonify(error="当前服务繁忙，请稍后重试"), 503

    return jsonify({"task_id": task_id, "status": "processing"}), 202


@app.get("/api/task/by-submission/<submission_id>")
def find_submitted_task(submission_id):
    """提交响应丢失时，只找回当前用户这一次提交对应的任务编号。"""
    owner = _task_owner()
    with _tasks_lock:
        _prune_tasks()
        for task_id, task in _tasks.items():
            if task.get("_submission_id") == submission_id and task.get("_owner") == owner:
                return jsonify(task_id=task_id), 200, {"Cache-Control": "no-store"}
    return jsonify(error="未找到本次提交的任务"), 404


@app.route("/api/task/<task_id>", methods=["GET"])
def get_task_status(task_id):
    with _tasks_lock:
        current = _tasks.get(task_id, {})
        if current.get("_finished", float("inf")) < time.monotonic() - 86400:
            del _tasks[task_id]
            current = {}
        task = {key: value for key, value in current.items() if not key.startswith("_")}
        if "_started" in current:
            task["elapsed_seconds"] = round(time.monotonic() - current["_started"])
    if not task:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify({"task_id": task_id, **task})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001, debug=True)
