import base64
import io
import json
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

    def upload(content, prompt, fmt):
        saved.append(content)
        return f"https://example.com/{len(saved)}.{fmt}?test"

    def thread(target, args, daemon):
        return SimpleNamespace(start=lambda: pending.append(lambda: target(*args)))

    monkeypatch.setattr(app_module, "threading", SimpleNamespace(Thread=thread))
    monkeypatch.setattr(app_module, "_upload_to_blob", upload)
    monkeypatch.setattr(app_module, "_upload_reference_to_blob", lambda *args: "reference")
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        sdk = app_module.OpenAI(api_key="test", base_url="https://example.com/openai/v1", http_client=http)
        monkeypatch.setattr(app_module, "client", sdk)
        yield SimpleNamespace(client=app_module.app.test_client(), requests=requests,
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
                   output_format="webp", output_compression=0, background="transparent")
    task = finish(batch, json={**FIELDS, **options})
    assert len(batch.requests) == 1
    body = json.loads(batch.requests[0].content)
    assert body["model"] == app_module.DEPLOYMENT
    assert options.items() <= body.items()
    assert "access_code" not in body
    assert task["status"] == "completed"
    assert batch.saved == [b"a", b"b"]
    assert [item["image_name"] for item in task["images"]] == ["1.webp", "2.webp"]
    assert task["image_url"] == task["images"][0]["image_url"]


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


def test_reject_unavailable_or_arbitrary_model(batch, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "SUNBURST_DEPLOYMENT", "")
    assert batch.client.get("/api/health").json["sunburst_configured"] is False
    for model in ("sunburst", "other-deployment"):
        response = batch.client.post("/api/generate", json={**FIELDS, "model": model})
        assert response.status_code == 400
    assert not batch.pending


def test_missing_output_preserves_partial_results(batch):
    task = finish(batch, json={**FIELDS, "n": 10})
    assert task["status"] == "failed"
    assert "10" in task["error"] and len(task["images"]) == 2


@pytest.mark.parametrize("options", [
    {"n": 0}, {"n": 11}, {"n": 1.5}, {"n": True}, {"size": "1025x1024"},
    {"size": "3840x3840"}, {"output_format": "svg", "n": 2},
    {"output_format": "jpeg", "background": "transparent"},
    {"output_compression": 20}, {"output_format": "gif", "frame_count": 17},
    {"partial_images": 1, "n": 2}, {"complexity": "max"},
])
def test_invalid_options(batch, options):
    assert batch.client.post("/api/generate", json={**FIELDS, **options}).status_code == 400
    assert not batch.pending


def test_gif(batch):
    task = finish(batch, json={**FIELDS, "output_format": "gif", "n": 2,
                               "size": "512x512", "frame_count": 6, "frame_duration_ms": 100})
    assert task["image_name"] == "1.gif"
    assert json.loads(batch.requests[0].content)["frame_count"] == 6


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
