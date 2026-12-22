const $ = (id) => document.getElementById(id);
const options = $("options");
const files = [];
const qualityLabels = { low: "低", medium: "中", high: "高", xhigh: "超高", max: "最高", auto: "自动" };
const stateKey = "aiImageGenerationState";
let authenticated = false;
let timer;
let startTime;
let currentTask;
let lastResult;
let repeatRequest;

function visible(id, show) {
    $(id).classList.toggle("hidden", !show);
}

function showError(message) {
    $("error").textContent = message;
    visible("error", true);
    $("error").scrollIntoView({ block: "nearest" });
}

function hideError() {
    visible("error", false);
}

async function api(path, init = {}) {
    const response = await fetch(path, { credentials: "same-origin", cache: "no-store", ...init });
    if (!response.headers.get("content-type")?.includes("application/json")) {
        throw new Error(`服务器响应异常（${response.status}），请稍后重试`);
    }
    const data = await response.json();
    if (!response.ok) {
        const error = new Error(data.error || `请求失败（${response.status}）`);
        error.status = response.status;
        error.taskId = data.task_id;
        throw error;
    }
    return data;
}

for (let i = 1; i <= 10; i++) $("n").add(new Option(`${i} 张`, String(i)));

function settings() {
    const advanced = !$("advanced").disabled;
    const size = advanced && $("advancedSize").value || $("size").value;
    return {
        model: advanced && $("model").value === "sunburst" ? "Sunburst" : "Flare",
        n: advanced ? Number($("n").value) : 1,
        size: size === "custom" ? $("customSize").value.trim() : size,
        quality: advanced && $("advancedQuality").value || $("quality").value,
        output_format: $("outputFormat").value,
    };
}

function describe(config) {
    const size = config.size === "auto" ? "自动尺寸" : config.size.replace("x", "×");
    return [config.model, `${config.n} 张`, size || "待填尺寸", qualityLabels[config.quality],
        config.output_format.toUpperCase()].join(" · ");
}

function toggleField(group, input, enabled) {
    visible(group, enabled);
    $(input).disabled = !enabled;
}

function updateOptions() {
    const config = settings();
    const jpeg = config.output_format === "jpeg";
    $("quality").disabled = !$("advanced").disabled && Boolean($("advancedQuality").value);
    $("size").disabled = !$("advanced").disabled && Boolean($("advancedSize").value);
    $("background").querySelector('[value="transparent"]').disabled = jpeg;
    if (jpeg && $("background").value === "transparent") $("background").value = "auto";
    $("partial").disabled = config.n > 1;
    if (config.n > 1) $("partial").value = "0";
    toggleField("customGroup", "customSize", $("size").disabled && $("advancedSize").value === "custom");
    toggleField("compressionGroup", "compression", jpeg);
    toggleField("layerGroup", "layer", Boolean($("layerKind").value));
    $("settings").textContent = describe(config);
    $("modelTip").textContent = config.model === "Sunburst"
        ? "注重细节和编辑一致性，适合精修，耗时较长。"
        : "出图快，适合初稿和批量试稿。";
}

function setAuth(data) {
    authenticated = data.authenticated === true;
    const advanced = authenticated && data.advanced === true;
    $("authStatus").textContent = [
        data.user?.name || data.user?.username, advanced ? "企业版" : "基础版",
    ].filter(Boolean).join(" · ");
    visible("loginBtn", !authenticated);
    visible("logoutBtn", authenticated);
    visible("accessCodeGroup", !authenticated);
    visible("advancedHint", !advanced);
    $("accessBadge").textContent = advanced ? "已解锁" : "企业版专享";
    $("advanced").disabled = !advanced;
    if (!advanced) {
        $("advanced").querySelectorAll("select").forEach((select) => { select.selectedIndex = 0; });
    }
    updateOptions();
}

async function loadAuthStatus() {
    try {
        setAuth(await api("/api/auth/status"));
    } catch {
        setAuth({});
        $("authStatus").textContent = "登录状态暂不可用，可使用口令";
    }
}

$("logoutBtn").onclick = async () => {
    try {
        await api("/api/auth/logout", { method: "POST" });
        $("accessCode").value = "";
        setAuth({});
        saveState(null);
        location.reload();
    } catch (error) {
        showError(error.message);
    }
};

async function loadModelStatus() {
    const sunburst = $("model").querySelector('[value="sunburst"]');
    try {
        const health = await api("/api/health");
        sunburst.disabled = health.sunburst_configured !== true;
        sunburst.textContent = sunburst.disabled ? "Sunburst（未配置）" : "Sunburst · 精细制作";
    } catch {
        sunburst.textContent = "Sunburst · 配置检查失败，请刷新";
    }
}

function button(text, action) {
    const element = document.createElement("button");
    element.type = "button";
    element.textContent = text;
    element.onclick = action;
    return element;
}

let draggedIndex = null;
function moveFile(from, to) {
    if (from === to || to < 0 || to >= files.length) return;
    files.splice(to, 0, files.splice(from, 1)[0]);
    renderFiles();
}

function renderFiles() {
    const grid = $("previewGrid");
    grid.querySelectorAll("img").forEach((image) => URL.revokeObjectURL(image.src));
    grid.replaceChildren();
    $("layer").value = "";
    $("layerKind").value = "";
    $("fileCount").textContent = `${files.length} / 8`;
    files.forEach((file, index) => {
        const item = document.createElement("div");
        item.className = "preview-item";
        item.draggable = true;
        item.ondragstart = (event) => {
            draggedIndex = index;
            event.dataTransfer.setData("text/plain", String(index));
        };
        item.ondragend = () => { draggedIndex = null; };
        item.ondragover = (event) => event.preventDefault();
        item.ondrop = (event) => {
            event.preventDefault();
            if (draggedIndex !== null) moveFile(draggedIndex, index);
            draggedIndex = null;
        };
        const image = new Image();
        image.draggable = false;
        image.alt = `参考图 ${index + 1}`;
        image.src = URL.createObjectURL(file);
        const label = document.createElement("span");
        label.textContent = `${index ? index + 1 : "主图"} · ${file.name}`;
        item.append(image, label);
        if (index) item.append(button("前移", () => moveFile(index, index - 1)));
        item.append(button("移除", () => {
            files.splice(index, 1);
            renderFiles();
        }));
        grid.append(item);
    });
    visible("previewArea", files.length > 0);
    updateOptions();
}

function addFiles(incoming) {
    if (!incoming.length) return;
    if (files.length + incoming.length > 8 || incoming.some((file) => file.size > 10 * 1024 * 1024)) {
        return showError("最多上传 8 张参考图，单张不能超过 10 MB");
    }
    if (incoming.some((file) => !file.type.startsWith("image/") || !file.size)) {
        return showError("请上传非空图片");
    }
    hideError();
    files.push(...incoming);
    renderFiles();
}

$("imageInput").onchange = (event) => {
    addFiles([...event.target.files]);
    event.target.value = "";
};
$("clearImageBtn").onclick = () => {
    files.length = 0;
    renderFiles();
};
$("dropZone").ondragover = (event) => {
    event.preventDefault();
    $("dropZone").classList.add("dragging");
};
$("dropZone").ondragleave = () => $("dropZone").classList.remove("dragging");
$("dropZone").ondrop = (event) => {
    event.preventDefault();
    $("dropZone").classList.remove("dragging");
    addFiles([...event.dataTransfer.files]);
};
document.addEventListener("paste", (event) => {
    if (!event.clipboardData?.files.length) return;
    event.preventDefault();
    addFiles([...event.clipboardData.files]);
});

function saveState(state) {
    try {
        if (state) localStorage.setItem(stateKey, JSON.stringify(state));
        else localStorage.removeItem(stateKey);
    } catch {
        showError("浏览器无法保存状态，请保持当前页面打开");
    }
}

function showLoading(start) {
    startTime = start;
    hideError();
    visible("empty", false);
    visible("retry", false);
    visible("resultArea", false);
    visible("resultActions", false);
    visible("loading", true);
    $("resultStatus").textContent = "";
    $("resultMeta").textContent = "";
    $("stage").textContent = files.length ? "正在提交参考图…" : "正在提交请求…";
    $("generateBtn").disabled = true;
    $("generateBtn").textContent = "生成中…";
    const tick = () => {
        const seconds = Math.max(0, Math.floor((Date.now() - startTime) / 1000));
        $("elapsed").textContent = `已用时 ${seconds} 秒`;
    };
    tick();
    timer = setInterval(tick, 1000);
}

function hideLoading() {
    clearInterval(timer);
    visible("partialPreview", false);
    $("partialPreview").removeAttribute("src");
    visible("loading", false);
    $("generateBtn").disabled = false;
    $("generateBtn").textContent = "生成图片";
}

function viewOriginal(url) {
    $("original").onerror = () => {
        $("viewer").close();
        showError("原图加载失败，请检查链接是否已过期");
    };
    $("original").src = `${url}?preview=1`;
    $("viewer").showModal();
}
$("closeViewer").onclick = () => $("viewer").close();
$("viewer").onclose = () => $("original").removeAttribute("src");

async function reuseImage(url, name) {
    try {
        const response = await fetch(url, { credentials: "same-origin" });
        if (!response.ok) throw new Error("无法读取原图，请重新下载后上传");
        const blob = await response.blob();
        addFiles([new File([blob], name, { type: blob.type })]);
        $("dropZone").scrollIntoView({ block: "center" });
    } catch (error) {
        showError(error.message);
    }
}

function showGeneratedImages(result) {
    const grid = $("resultArea");
    const valid = (url) => /^\/api\/images\/[A-Za-z0-9_.-]+$/.test(url);
    if (!result.images.every((image) => valid(image.image_url))) {
        showError("旧版图片链接已停用，请重新生成。");
        return;
    }
    lastResult = result;
    visible("empty", false);
    $("resultStatus").textContent = [
        result.error ? "部分完成" : "已完成",
        Number.isFinite(result.elapsed) ? `用时 ${result.elapsed} 秒` : "",
        `${result.images.length} 张`,
    ].filter(Boolean).join(" · ");
    $("resultMeta").textContent = result.summary || "";
    grid.replaceChildren();
    result.images.forEach(({ image_url: url, image_name: name, thumbnail_url: thumb }, index) => {
        const card = document.createElement("article");
        const actions = document.createElement("div");
        actions.className = "card-actions";
        const download = document.createElement("a");
        download.href = url;
        download.download = name;
        download.className = "download-btn";
        download.textContent = `下载原图 ${index + 1}`;
        actions.append(download);
        if (!name.endsWith(".svg")) {
            const zoom = button("查看原图", () => viewOriginal(url));
            zoom.className = "zoom";
            if (valid(thumb)) {
                const image = new Image();
                image.alt = `放大查看图片 ${index + 1}`;
                image.loading = "lazy";
                image.onerror = () => { zoom.textContent = "缩略图不可用 · 查看原图"; };
                zoom.replaceChildren(image);
                image.src = `${thumb}?preview=1`;
            }
            card.append(zoom);
            actions.append(button("继续编辑", () => reuseImage(url, name)));
        }
        card.append(actions);
        grid.append(card);
    });
    const archive = /^\/api\/archive\/[A-Za-z0-9_.-]+$/.test(result.archive);
    visible("archive", archive);
    if (archive) $("archive").href = result.archive;
    visible("resultArea", true);
    visible("resultActions", true);
    $("again").textContent = repeatRequest ? "按原参数再生成" : "按当前设置生成";
    if (result.error) showError(result.error);
}

async function pollTask(state) {
    currentTask = state;
    if (repeatRequest?.taskId !== state.taskId) repeatRequest = null;
    saveState(state);
    const deadline = Date.now() + 600000;
    while (Date.now() < deadline) {
        let task;
        try {
            task = await api(`/api/task/${state.taskId}`, { signal: AbortSignal.timeout(20000) });
        } catch (error) {
            if (error.status === 404) {
                saveState(null);
                currentTask = null;
                throw new Error("任务不存在或服务已重启，请重新生成。");
            }
            $("stage").textContent = "暂时无法查询，正在重试…";
        }
        if (task?.status === "completed" || task?.status === "failed") {
            currentTask = null;
            if (!task.images?.length) {
                saveState(null);
                throw new Error(task.error || "生成失败，请重试");
            }
            const result = {
                images: task.images, error: task.error, archive: task.archive_url,
                elapsed: task.elapsed_seconds, summary: task.model ? describe(task) : state.summary,
            };
            saveState(result);
            showGeneratedImages(result);
            return;
        }
        if (task) {
            if (Number.isFinite(task.elapsed_seconds)) startTime = Date.now() - task.elapsed_seconds * 1000;
            $("stage").textContent = {
                references: "正在保存参考图…", generating: "AI 正在生成图片…",
                saving: `正在保存图片 ${task.saved || 0} / ${task.n}`,
            }[task.stage] || "生成中…";
            visible("partialPreview", Boolean(task.preview));
            if (task.preview) $("partialPreview").src = task.preview;
        }
        await new Promise((resolve) => setTimeout(resolve, 2000));
    }
    visible("retry", true);
    showError("等待时间较长，任务可能仍在运行。可继续查询，无需重新生成。");
}

async function run(start, submit) {
    const previousRequest = repeatRequest;
    showLoading(start);
    try {
        const state = await submit();
        if (matchMedia("(max-width: 850px)").matches) $("workspace").scrollIntoView();
        await pollTask(state);
    } catch (error) {
        repeatRequest = previousRequest;
        showError(error.message);
        if (lastResult) showGeneratedImages(lastResult);
        else visible("empty", true);
    } finally {
        hideLoading();
        if (currentTask) $("generateBtn").textContent = "继续查询";
    }
}

function generateImage() {
    if ($("generateBtn").disabled) return;
    if (currentTask) return resumeTask(currentTask);
    const prompt = $("prompt").value.trim();
    if (!prompt) return showError("请输入图片描述");
    if ($("layerKind").value && !$("layer").files.length) return showError("请上传对应的透明 PNG 编辑层");
    if ($("advanced").querySelector(":invalid")) $("advancedPanel").open = true;
    if (!options.reportValidity()) return;

    const config = settings();
    const fields = new FormData(options);
    fields.set("prompt", prompt);
    fields.set("model", config.model.toLowerCase());
    fields.set("size", config.size);
    fields.set("quality", config.quality);
    if (!fields.get("complexity")) fields.delete("complexity");
    files.forEach((file) => fields.append("images", file));
    if ($("layerKind").value) fields.append($("layerKind").value, $("layer").files[0]);
    submitGeneration(config, fields);
}

function submitGeneration(config, fields) {
    if ($("generateBtn").disabled) return;
    const code = $("accessCode").value.trim();
    if (!authenticated && !code) return showError("请先使用 Microsoft 登录，或输入访问口令");
    const summary = describe(config);
    const is4K = config.size.split("x").some((side) => Number(side) >= 3840);
    if ((is4K || config.n >= 3) && !confirm(`${summary}\n本次生成可能产生较高费用，等待时间也会更长。确认生成？`)) return;
    const body = new FormData();
    fields.forEach((value, key) => body.append(key, value));
    if (!authenticated) body.set("access_code", code);
    const init = { method: "POST" };
    if (body.has("images")) {
        init.body = body;
    } else {
        init.headers = { "Content-Type": "application/json" };
        init.body = JSON.stringify(Object.fromEntries(body));
    }
    const startedAt = Date.now();
    run(startedAt, async () => {
        try {
            const data = await api("/api/generate", init);
            if (!data.task_id) throw new Error("服务器未返回任务");
            repeatRequest = { taskId: data.task_id, config, fields };
            return { taskId: data.task_id, startedAt, summary };
        } catch (error) {
            if (error.status !== 409 || !error.taskId) throw error;
            showError("已有任务正在生成，已切换到该任务，未重复提交。");
            return { taskId: error.taskId, startedAt };
        }
    });
}

function resumeTask(state) {
    if (!$("generateBtn").disabled) run(state.startedAt || Date.now(), () => state);
}

function restoreGenerationState() {
    if ($("generateBtn").disabled) return;
    let state;
    try {
        state = JSON.parse(localStorage.getItem(stateKey));
    } catch {
        showError("无法读取上次生成状态");
        return;
    }
    if (state?.taskId) resumeTask(state);
    else if (state?.images?.length && lastResult?.images[0].image_url !== state.images[0].image_url) {
        repeatRequest = null;
        showGeneratedImages(state);
    }
}

options.onchange = updateOptions;
$("customSize").oninput = updateOptions;
$("layerKind").onchange = updateOptions;
options.onsubmit = (event) => event.preventDefault();
$("generateBtn").onclick = generateImage;
$("again").onclick = () => {
    if (repeatRequest) submitGeneration(repeatRequest.config, repeatRequest.fields);
    else generateImage();
};
$("retry").onclick = () => resumeTask(currentTask);
$("prompt").onkeydown = (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        generateImage();
    }
};
document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") restoreGenerationState();
});
window.addEventListener("pageshow", restoreGenerationState);
updateOptions();
loadAuthStatus();
loadModelStatus();
restoreGenerationState();
