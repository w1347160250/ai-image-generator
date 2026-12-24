import base64
import io
import json
import uuid
import zipfile
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import httpx2 as httpx
import pytest
from PIL import Image

from tests.conftest import VALID_ACCESS_CODE


FIELDS = {"access_code": VALID_ACCESS_CODE, "prompt": "a lighthouse"}


def png(size=(8, 8)):
    with io.BytesIO() as buf, Image.new("RGBA", size) as image:
        image.save(buf, "PNG")
        return io.BytesIO(buf.getvalue()), "layer.png"


@pytest.fixture
def batch(app_module, monkeypatch):
    """保留真实 SDK 序列化，使用本地 HTTP 替身并手动推进后台任务。"""
    pending = []
    requests = []
    saved = []
    responses = [{"b64_json": base64.b64encode(item).decode()} for item in (b"a", b"b")]

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"created": 1, "data": responses})

    def upload(content, path, reference=False):
        if not reference:
            saved.append(content)
        return app_module._image_link(path)

    def thread(target, args, daemon):
        return SimpleNamespace(start=lambda: pending.append(lambda: target(*args)))

    monkeypatch.setattr(app_module, "threading", SimpleNamespace(Thread=thread))
    monkeypatch.setattr(app_module, "_save_image", upload)
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        sdk = app_module.OpenAI(api_key="test", base_url="https://example.com/openai/v1", http_client=http)
        monkeypatch.setattr(app_module, "client", sdk)
        client = app_module.app.test_client()
        with client.session_transaction() as session:
            session["aad_user"] = {"id": "test", "username": "user@example.com"}
        yield SimpleNamespace(client=client, requests=requests,
                              saved=saved, pending=pending, responses=responses, sdk=sdk)


def finish(batch, **kwargs):
    response = batch.client.post("/api/generate", **kwargs)
    assert response.status_code == 202
    path = "/api/task/" + response.json["task_id"]
    assert batch.client.get(path).json["status"] == "processing"
    batch.pending.pop()()
    return batch.client.get(path).json


def test_batch_round_trip(batch, app_module):
    options = dict(n=2, quality="xhigh", complexity="medium", size="1536x864",
                   output_format="jpeg", output_compression=0, background="opaque")
    task = finish(batch, json={**FIELDS, **options})
    assert len(batch.requests) == 1
    body = json.loads(batch.requests[0].content)
    assert body["model"] == app_module.DEPLOYMENT
    assert options.items() <= body.items()
    assert "access_code" not in body
    assert task["status"] == "completed"
    assert batch.saved == [b"a", b"b"]
    assert [item["image_name"][-7:] for item in task["images"]] == ["01.jpeg", "02.jpeg"]
    assert task["archive_url"].startswith("/api/archive/")
    assert task["image_url"] == task["images"][0]["image_url"]
    assert task["elapsed_seconds"] >= 0
    assert "_started" not in task
    assert task["image_url"].startswith("/api/images/")


@pytest.mark.parametrize("use_code", [True, False])
@pytest.mark.parametrize("edit", [True, False])
def test_all_options_with_either_auth_method(batch, app_module, monkeypatch, use_code, edit):
    monkeypatch.setattr(app_module, "SUNBURST_DEPLOYMENT", "studio-pro")
    fields = dict(prompt="a lighthouse", model="sunburst", n=2, size="3840x2160",
                  quality="max", background="transparent", complexity="high", moderation="low")
    if use_code:
        batch.client.post("/api/auth/logout")
        fields["access_code"] = VALID_ACCESS_CODE
    payload = {"data": {**fields, "images": png()}} if edit else {"json": fields}
    task = finish(batch, **payload)
    assert task["status"] == "completed"
    assert task["model"] == "Sunburst" and len(task["images"]) == 2
    assert b"studio-pro" in batch.requests[0].content
    assert b"3840x2160" in batch.requests[0].content


def test_advanced_options_still_require_authentication(batch):
    batch.client.post("/api/auth/logout")
    fields = {"prompt": "a lighthouse", "model": "sunburst", "n": 3, "size": "3840x2160"}
    assert batch.client.post("/api/generate", json=fields).status_code == 403
    assert batch.client.post("/api/generate", data={**fields, "access_code": "wrong",
                                                    "images": png()}).status_code == 403
    assert not batch.pending


@pytest.mark.parametrize("quality,fmt", [("low", "png"), ("medium", "jpeg"), ("high", "jpeg")])
def test_flare_with_access_code(batch, quality, fmt):
    batch.client.post("/api/auth/logout")
    batch.responses.pop()
    task = finish(batch, json={**FIELDS, "size": "1536x1024", "background": "auto",
                               "quality": quality, "output_format": fmt,
                               "moderation": "auto", "partial_images": 0})
    assert task["status"] == "completed"
    assert json.loads(batch.requests[0].content)["n"] == 1


def test_format_rejection(batch, app_module, monkeypatch):
    error = app_module.BadRequestError(
        "Invalid output format",
        response=httpx.Response(400, request=httpx.Request("POST", "https://example.com")),
        body={"param": "output_format", "code": "invalid_value"},
    )
    monkeypatch.setattr(batch.sdk.images, "generate", Mock(side_effect=error))
    task = finish(batch, json={**FIELDS, "output_format": "jpeg"})
    assert task["status"] == "failed"
    assert "PNG 或 JPEG" in task["error"]


@pytest.mark.parametrize("fmt", ["png", "svg"])
def test_same_origin_download(batch, app_module, monkeypatch, fmt):
    url = app_module._image_link(f"generated/previous.{fmt}")
    service = Mock()
    monkeypatch.setattr(app_module, "_storage", lambda: nullcontext(service))
    download = service.get_blob_client.return_value.download_blob.return_value
    download.chunks.return_value = [b"im", b"age"]
    download.size = 5
    assert batch.client.get(url + "invalid").status_code == 404
    service.get_blob_client.assert_not_called()
    response = batch.client.get(url)
    assert response.data == b"image"
    assert response.headers["Content-Disposition"].startswith("attachment;")
    assert "Location" not in response.headers
    preview = batch.client.get(url + "?preview=1")
    assert preview.headers["Content-Disposition"].startswith("inline" if fmt == "png" else "attachment")


def test_thumbnail_and_archive(batch, app_module, monkeypatch):
    original = png((1280, 960))[0].getvalue()
    batch.responses[0]["b64_json"] = base64.b64encode(original).decode()
    task = finish(batch, json={**FIELDS, "n": 2})
    assert task["images"][0]["thumbnail_url"].startswith("/api/images/")
    with Image.open(io.BytesIO(batch.saved[1])) as thumb:
        assert thumb.size == (640, 480) and thumb.format == "WEBP"
    assert task["images"][1]["thumbnail_url"] is None
    service = Mock()
    monkeypatch.setattr(app_module, "_storage", lambda: nullcontext(service))
    service.get_blob_client.return_value.download_blob.return_value.chunks.side_effect = [
        [original], [b"b"],
    ]
    assert batch.client.get(task["archive_url"] + "invalid").status_code == 404
    with batch.client.get(task["archive_url"]) as response:
        with zipfile.ZipFile(io.BytesIO(response.data)) as bundle:
            assert bundle.namelist() == [item["image_name"] for item in task["images"]]
            assert [bundle.read(name) for name in bundle.namelist()] == [original, b"b"]


@pytest.mark.parametrize("guest", [False, True])
def test_one_task_per_identity(batch, app_module, guest):
    if guest:
        batch.client.post("/api/auth/logout")
    initial = batch.client.post("/api/generate", json=FIELDS).json
    second = app_module.app.test_client()
    if not guest:
        with second.session_transaction() as session:
            session["aad_user"] = {"id": "test"}
    duplicate = (batch.client if guest else second).post("/api/generate", json=FIELDS)
    assert duplicate.status_code == 409
    assert duplicate.json["task_id"] == initial["task_id"]
    if not guest:
        with second.session_transaction() as session:
            session["aad_user"] = {"id": "another"}
    assert second.post("/api/generate", json=FIELDS).status_code == 202
    assert len(batch.pending) == 2
    batch.pending.pop(0)()
    assert batch.client.post("/api/generate", json=FIELDS).status_code == 202


@pytest.mark.parametrize("guest", [False, True])
def test_recover_only_the_submitted_task(batch, app_module, guest):
    batch.responses.pop()
    if guest:
        batch.client.post("/api/auth/logout")
        batch.client.get("/")
    other = app_module.app.test_client()
    if not guest:
        with other.session_transaction() as session:
            session["aad_user"] = {"id": "another"}

    submission_id = uuid.uuid4().hex
    path = f"/api/task/by-submission/{submission_id}"
    fields = {**FIELDS, "submission_id": submission_id}
    payload = {"data": {**fields, "images": png()}} if guest else {"json": fields}
    response = batch.client.post("/api/generate", **payload)
    assert response.status_code == 202
    task_id = response.json["task_id"]
    assert batch.client.get(path).json == {"task_id": task_id}
    assert other.get(path).status_code == 404
    assert batch.client.get(f"/api/task/by-submission/{uuid.uuid4().hex}").status_code == 404
    assert len(batch.pending) == 1
    batch.pending.pop()()
    assert len(batch.requests) == 1 and submission_id.encode() not in batch.requests[0].content

    assert batch.client.get(path).json == {"task_id": task_id}
    assert other.get(path).status_code == 404
    duplicate = batch.client.post("/api/generate", json=fields)
    assert duplicate.status_code == 409 and duplicate.json["task_id"] == task_id
    assert not batch.pending
    result = batch.client.get(f"/api/task/{task_id}")
    assert result.json["status"] == "completed"
    assert submission_id.encode() not in result.data
    with app_module._tasks_lock:
        app_module._tasks[task_id]["_finished"] -= 86401
    assert batch.client.get(path).status_code == 404


def test_expiry_keeps_active_task(batch, app_module):
    completed = finish(batch, json={**FIELDS, "n": 2})
    running = batch.client.post("/api/generate", json=FIELDS).json
    with app_module._tasks_lock:
        app_module._tasks[completed["task_id"]]["_finished"] -= 86401
        app_module._tasks[running["task_id"]]["_started"] -= 86401
    assert batch.client.post("/api/generate", json=FIELDS).status_code == 409
    assert batch.client.get("/api/task/" + completed["task_id"]).status_code == 404
    task = batch.client.get("/api/task/" + running["task_id"]).json
    assert task["status"] == "processing"
    assert "_owner" not in task and "_started" not in task


@pytest.mark.parametrize("kind,count", [("markup", 1), ("mask", 2)])
def test_batch_edit(batch, kind, count, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "SUNBURST_DEPLOYMENT", "studio-pro")
    task = finish(batch, data={**FIELDS, "images": [png() for _ in range(count)],
                               kind: png(), "n": "2", "quality": "max", "model": "sunburst"})
    assert task["status"] == "completed"
    assert task["input_image_count"] == count
    req, = batch.requests
    assert req.url.path.endswith("/images/edits")
    assert b'name="model"\r\n\r\nstudio-pro' in req.content
    assert f'name="{kind}"'.encode() in req.content
    assert b'name="quality"\r\n\r\nmax' in req.content
    assert b'name="n"\r\n\r\n2' in req.content


def test_select_model_per_request(batch, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "SUNBURST_DEPLOYMENT", "studio-pro")
    assert batch.client.get("/api/health").json["sunburst_configured"] is True
    for model in ("sunburst", "flare"):
        task = finish(batch, json={**FIELDS, "model": model, "n": 2})
        assert task["status"] == "completed"
    assert [json.loads(req.content)["model"] for req in batch.requests] == [
        "studio-pro", app_module.DEPLOYMENT,
    ]


@pytest.fixture
def image2_env(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT_IMAGE2", "studio-image-2")


@pytest.mark.usefixtures("image2_env")
def test_image2_generation_and_mask_edit(batch):
    health = batch.client.get("/api/health").json
    assert health["image2_configured"] is True
    assert "studio-image-2" not in health.values()
    fields = {"model": "image-2", "prompt": "a lighthouse", "n": 2}
    task = finish(batch, json={**fields, "quality": "high", "size": "3840x2160",
                               "output_format": "jpeg", "output_compression": 80})
    assert task["status"] == "completed" and task["model"] == "Image-2"
    assert task["image_name"].startswith("AI-Image-2-")
    body = json.loads(batch.requests[0].content)
    assert body == {**fields, "model": "studio-image-2", "quality": "high", "size": "3840x2160",
                    "output_format": "jpeg", "output_compression": 80}

    batch.client.post("/api/auth/logout")
    edit = finish(batch, data={**fields, "access_code": VALID_ACCESS_CODE, "images": png(),
                               "mask": png(), "quality": "auto", "size": "auto"})
    assert edit["status"] == "completed" and edit["model"] == "Image-2"
    request = batch.requests[1]
    assert request.url.path.endswith("/images/edits")
    assert b'name="model"\r\n\r\nstudio-image-2' in request.content
    assert b'name="mask"' in request.content
    assert b'name="complexity"' not in request.content


@pytest.mark.usefixtures("image2_env")
@pytest.mark.parametrize("unsupported", [
    {"quality": "xhigh"}, {"quality": "max"}, {"complexity": "low"},
    {"background": "transparent"}, {"markup": True},
])
def test_image2_rejects_incompatible_options_before_submission(batch, unsupported):
    fields = {**FIELDS, "model": "image-2", **unsupported}
    if "markup" in unsupported:
        response = batch.client.post("/api/generate", data={**fields, "images": png(), "markup": png()})
    else:
        response = batch.client.post("/api/generate", json=fields)
    assert response.status_code == 400 and "Image-2" in response.json["error"]
    assert not batch.pending and not batch.requests


def test_reject_unavailable_or_arbitrary_model(batch, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "SUNBURST_DEPLOYMENT", "")
    monkeypatch.setattr(app_module, "IMAGE2_DEPLOYMENT", "")
    health = batch.client.get("/api/health").json
    assert health["sunburst_configured"] is False and health["image2_configured"] is False
    for model in ("sunburst", "image-2", "other-deployment"):
        response = batch.client.post("/api/generate", json={**FIELDS, "model": model})
        assert response.status_code == 400
    assert not batch.pending


def test_missing_output_preserves_partial_results(batch):
    task = finish(batch, json={**FIELDS, "n": 10})
    assert task["status"] == "failed"
    assert "10" in task["error"] and len(task["images"]) == 2


@pytest.mark.parametrize("options", [
    {"submission_id": "invalid"}, {"submission_id": []},
    {"n": 0}, {"n": 11}, {"n": 1.5}, {"n": True}, {"size": "1025x1024"},
    {"size": "3840x3840"}, {"output_format": "svg", "n": 2},
    {"output_format": "jpeg", "background": "transparent"},
    {"output_compression": 20}, {"output_format": "gif", "frame_count": 17},
    {"partial_images": 1, "n": 2}, {"complexity": "max"},
])
def test_invalid_options(batch, options):
    assert batch.client.post("/api/generate", json={**FIELDS, **options}).status_code == 400
    assert not batch.pending


@pytest.mark.parametrize("fmt", ["gif", "svg", "webp"])
@pytest.mark.parametrize("multipart", [False, True])
def test_unreleased_formats_blocked(batch, fmt, multipart):
    fields = {**FIELDS, "output_format": fmt}
    payload = {"data": {**fields, "images": png()}} if multipart else {"json": fields}
    response = batch.client.post("/api/generate", **payload)
    assert response.status_code == 400
    assert "coming soon" in response.json["error"]
    assert not batch.pending and not batch.requests


def test_stream_preview(batch, monkeypatch, app_module):
    def events():
        yield SimpleNamespace(type="image_generation.partial_image", output_format="png", b64_json="YQ==")
        with app_module._tasks_lock:
            assert next(iter(app_module._tasks.values()))["preview"] == "data:image/png;base64,YQ=="
        yield SimpleNamespace(type="image_generation.completed", b64_json="Yg==")

    generate = Mock(return_value=nullcontext(events()))
    monkeypatch.setattr(batch.sdk.images, "generate", generate)
    task = finish(batch, json={**FIELDS, "partial_images": 2})
    assert generate.call_args.kwargs["stream"] is True
    assert task["status"] == "completed" and "preview" not in task
    assert batch.saved == [b"b"]


@pytest.mark.parametrize("case", ["empty", "invalid", "mime", "oversize", "many", "mismatch", "both"])
def test_invalid_upload(batch, case):
    data = {**FIELDS, "images": png()}
    if case in ("empty", "invalid", "mime", "oversize"):
        content = {"empty": b"", "invalid": b"invalid", "mime": b"text"}.get(case)
        data["images"] = (io.BytesIO(content if content is not None else b"x" * 10485761),
                          "file.txt" if case == "mime" else "file.png")
    elif case == "many":
        data["images"] = [png() for _ in range(9)]
    elif case == "mismatch":
        data["markup"] = png((2, 2))
    else:
        data.update(mask=png(), markup=png())
    assert batch.client.post("/api/generate", data=data).status_code == 400
    assert not batch.pending
