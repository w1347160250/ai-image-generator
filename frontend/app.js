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

function isConnectionError(error) {
    return error instanceof TypeError || ["TimeoutError", "AbortError", "NetworkError"].includes(error.name)
        || [408, 502, 503, 504].includes(error.status);
}

async function retryRead(read, delays, retryNotFound = false) {
    for (const delay of delays) {
        try {
            return await read();
        } catch (error) {
            if (!isConnectionError(error) && !(retryNotFound && error.status === 404)) throw error;
        }
        await new Promise((resolve) => setTimeout(resolve, delay));
    }
    return read();
}

async function api(path, init = {}) {
    const response = await fetch(path, { credentials: "same-origin", cache: "no-store", ...init });
    if (!response.headers.get("content-type")?.includes("application/json")) {
        const error = new Error(`服务器响应异常（${response.status}），请稍后重试`);
        error.status = response.status;
        throw error;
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

const sizes = {
    standard: { "1:1": "1024x1024", "2:3": "1024x1536", "3:2": "1536x1024", "16:9": "1536x864", "9:16": "864x1536" },
    "2k": { "1:1": "2048x2048", "2:3": "1344x2016", "3:2": "2016x1344", "16:9": "2048x1152", "9:16": "1152x2048" },
    "4k": { "16:9": "3840x2160", "9:16": "2160x3840" },
};
const modes = {
    fast: { model: "flare", resolution: "standard", quality: "low", complexity: "low" },
    balanced: { model: "flare", resolution: "standard", quality: "medium", complexity: "" },
    fine: { model: "sunburst", resolution: "2k", quality: "high", complexity: "high" },
};
const controls = options.elements;

function applyMode(name, ratio = controls.ratio.value || "auto", count = $("n").value) {
    const preset = modes[name];
    options.reset();
    controls.mode.value = name;
    controls.model.value = preset.model;
    controls.quality.value = preset.quality;
    controls.complexity.value = preset.complexity;
    $("n").value = count;
    // The API accepts either automatic sizing or explicit dimensions, never both.
    if (ratio === "auto" && preset.resolution === "2k") ratio = "1:1";
    controls.ratio.value = ratio;
    controls.resolution.value = ratio === "auto" ? "auto" : preset.resolution;
    updateOptions();
}

function settings() {
    const resolution = controls.resolution.value;
    const size = resolution === "custom" ? $("customSize").value.trim()
        : resolution === "auto" ? "auto" : sizes[resolution][controls.ratio.value];
    return {
        model: controls.model.value,
        n: Number($("n").value),
        size,
        quality: controls.quality.value,
        output_format: $("outputFormat").value,
    };
}

function describe(config) {
    const size = config.size === "auto" ? "自动尺寸" : config.size.replace("x", "×");
    const model = { flare: "Flare", sunburst: "Sunburst", "image-2": "Image-2" }[config.model] || config.model;
    return [model, `${config.n} 张`, size || "待填尺寸", qualityLabels[config.quality],
        config.output_format.toUpperCase()].join(" · ");
}

function toggleField(group, input, enabled) {
    visible(group, enabled);
    $(input).disabled = !enabled;
}

function updateModelOptions() {
    const image2 = controls.model.value === "image-2";
    visible("image2Hint", image2);
    for (const choice of controls.quality) {
        if (choice.value !== "xhigh" && choice.value !== "max") continue;
        if (image2 && choice.checked) controls.quality.value = "high";
        choice.disabled = image2;
        choice.closest("label").hidden = image2;
    }
    toggleField("complexityGroup", "complexity", !image2);
    if (image2) controls.complexity.value = "";

    const transparent = $("background").querySelector('[value="transparent"]');
    transparent.hidden = image2;
    transparent.disabled = image2 || $("outputFormat").value === "jpeg";
    if (transparent.disabled && transparent.selected) $("background").value = "auto";

    const markup = $("layerKind").querySelector('[value="markup"]');
    markup.hidden = image2;
    markup.disabled = image2;
    visible("markupHint", !image2);
    if (image2 && markup.selected) {
        $("layerKind").value = "";
        $("layer").value = "";
    }
}

function updateOptions() {
    updateModelOptions();
    const resolution = controls.resolution.value;
    const presets = sizes[resolution];
    const ratio = controls.ratio;
    if (resolution === "auto") {
        ratio.value = "auto";
    } else if (resolution === "custom") {
        for (const choice of ratio) choice.checked = false;
    } else if (!presets[ratio.value]) {
        ratio.value = resolution === "4k" ? (ratio.value === "2:3" ? "9:16" : "16:9") : "1:1";
    }
    for (const choice of ratio) {
        choice.disabled = resolution === "4k" && choice.value !== "auto" && !presets[choice.value];
    }
    const config = settings();
    const jpeg = config.output_format === "jpeg";
    $("minus").disabled = config.n <= 1;
    $("plus").disabled = config.n >= 10;
    $("partial").disabled = config.n > 1;
    if (config.n > 1) $("partial").value = "0";
    toggleField("customGroup", "customSize", resolution === "custom");
    toggleField("compressionGroup", "compression", jpeg);
    toggleField("layerGroup", "layer", Boolean($("layerKind").value));
    $("dimensions").textContent = presets ? `${ratio.value} · ${config.size.replace("x", " × ")}`
        : resolution === "auto" ? "由模型决定" : "自定义尺寸";
    const mode = options.querySelector(".modes input:checked + span strong");
    visible("customMode", !mode);
    const aspect = options.querySelector(".ratios input:checked + span");
    $("settings").textContent = mode
        ? `${mode.textContent} · ${ratio.value === "auto" ? "自动比例" : aspect.textContent} · ${config.n} 张`
        : `自定义 · ${describe(config)}`;
}

$("minus").onclick = () => changeCount(-1);
$("plus").onclick = () => changeCount(1);
function changeCount(delta) {
    $("n").value = Math.min(10, Math.max(1, Number($("n").value) + delta));
    updateOptions();
}

function setAuth(data) {
    authenticated = data.authenticated === true;
    $("authStatus").textContent = authenticated
        ? data.user?.name || data.user?.username || "已登录"
        : "";
    visible("loginBtn", !authenticated);
    visible("logoutBtn", authenticated);
    visible("accessCodeGroup", !authenticated);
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
    const sunburst = $("sunburst");
    const image2 = $("image2");
    try {
        const health = await api("/api/health");
        sunburst.disabled = health.sunburst_configured !== true;
        image2.disabled = health.image2_configured !== true;
        $("modelTip").textContent = sunburst.disabled ? "未配置" : "精细制作";
        $("image2Tip").textContent = image2.disabled ? "未配置" : "通用创作";
        $("fineTip").textContent = sunburst.disabled ? "暂不可用" : "细节优先";
    } catch {
        $("modelTip").textContent = "检查失败";
        $("image2Tip").textContent = "检查失败";
        $("fineTip").textContent = "检查失败";
    }
    $("fine").disabled = sunburst.disabled;
    document.querySelectorAll(".refine").forEach((btn) => { btn.disabled = sunburst.disabled; });
}

if (document.fullscreenEnabled) {
    visible("expand", true);
    $("expand").onclick = async () => {
        try {
            if (document.fullscreenElement) await document.exitFullscreen();
            else await $("workspace").requestFullscreen();
        } catch (error) {
            showError(`全屏切换失败：${error.message}`);
        }
    };
    document.addEventListener("fullscreenchange", () => {
        const label = document.fullscreenElement ? "退出全屏" : "全屏查看画布";
        $("expand").title = label;
        $("expand").setAttribute("aria-label", label);
    });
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
    $("generateText").textContent = "生成中…";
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
    $("generateText").textContent = "开始创作";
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

async function refineImage(file) {
    const { model, resolution, quality, complexity } = modes.fine;
    const bitmap = await createImageBitmap(file);
    const aspect = bitmap.width / bitmap.height;
    bitmap.close();
    const size = Object.values(sizes[resolution]).find((value) => {
        const [width, height] = value.split("x").map(Number);
        return Math.abs(width / height - aspect) < 0.001;
    });
    const fields = new FormData();
    fields.set("prompt", "请精细重绘参考图，保留主体、构图、比例、色彩和文字内容，提升纹理和细节表现。");
    fields.set("images", file);
    fields.set("model", model);
    fields.set("quality", quality);
    fields.set("complexity", complexity);
    fields.set("size", size || "auto");
    fields.set("n", "1");
    fields.set("output_format", "png");
    submitGeneration(fields);
}

async function readOriginal(url) {
    const response = await fetch(url, { credentials: "same-origin", signal: AbortSignal.timeout(60000) });
    if (!response.ok) {
        const error = new Error(response.status === 404
            ? "原图不存在或链接已过期，请重新上传图片" : "无法读取原图，请稍后重试");
        error.status = response.status;
        throw error;
    }
    const blob = await response.blob();
    if (!blob.size || !blob.type.startsWith("image/")) throw new Error("原图内容无效，请重新上传图片");
    return blob;
}

async function reuseImage(url, name, action, refine = false) {
    if (refine && !confirm("将只用这张图作为参考，重新生成 1 张精细版。细节可能改变，会产生新的生成费用。继续？")) return;
    const label = action.textContent;
    action.disabled = true;
    action.textContent = "读取中…";
    hideError();
    try {
        const blob = await retryRead(() => readOriginal(url), [1000]);
        const file = new File([blob], name, { type: blob.type });
        if (refine) {
            if (file.size > 10 * 1024 * 1024) return showError("原图超过 10 MB，请压缩后作为参考图上传");
            await refineImage(file);
            return;
        }
        addFiles([file]);
        $("dropZone").scrollIntoView({ block: "center" });
    } catch (error) {
        if (isConnectionError(error)) showError("原图读取中断，请检查网络后重试，或下载原图后上传。");
        else showError(error instanceof DOMException ? "读取原图失败，请重试" : error.message);
    } finally {
        action.disabled = false;
        action.textContent = label;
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
            const refine = button("精细重绘", (event) => reuseImage(url, name, event.currentTarget, true));
            refine.className = "refine";
            refine.disabled = $("fine").disabled;
            actions.append(refine, button("继续编辑", (event) => reuseImage(url, name, event.currentTarget)));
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
            saveState(null);
            if (!task.images?.length) {
                throw new Error(task.error || "生成失败，请重试");
            }
            const result = {
                images: task.images, error: task.error, archive: task.archive_url,
                elapsed: task.elapsed_seconds, summary: task.model ? describe(task) : state.summary,
            };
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
        if (lastResult) showGeneratedImages(lastResult);
        else visible("empty", true);
        showError(error.message);
    } finally {
        hideLoading();
        if (currentTask) $("generateText").textContent = "继续查询";
    }
}

function generateImage() {
    if ($("generateBtn").disabled) return;
    if (currentTask) return resumeTask(currentTask);
    const prompt = $("prompt").value.trim();
    if (!prompt) {
        $("prompt").focus();
        return showError("请输入图片描述");
    }
    if ($("layerKind").value && !$("layer").files.length) return showError("请上传对应的透明 PNG 编辑层");
    if (!options.reportValidity()) return;

    const fields = new FormData(options);
    fields.delete("mode");
    fields.delete("resolution");
    fields.delete("ratio");
    fields.set("prompt", prompt);
    fields.set("size", settings().size);
    if (!fields.get("complexity")) fields.delete("complexity");
    files.forEach((file) => fields.append("images", file));
    if ($("layerKind").value) fields.append($("layerKind").value, $("layer").files[0]);
    submitGeneration(fields);
}

async function recoverSubmission(submissionId) {
    $("stage").textContent = "提交响应中断，正在找回本次任务…";
    if (matchMedia("(max-width: 850px)").matches) $("workspace").scrollIntoView();
    try {
        // The original POST may still be reaching the server when the first lookup runs.
        return await retryRead(() => api(`/api/task/by-submission/${submissionId}`, {
            signal: AbortSignal.timeout(4000),
        }), [800, 2000], true);
    } catch (error) {
        if (!isConnectionError(error) && error.status !== 404) throw error;
        throw new Error("未能确认本次任务是否已提交。为避免重复扣费，未自动重发，请检查网络后稍候手动重试。");
    }
}

function submitGeneration(fields) {
    if ($("generateBtn").disabled) return;
    const code = $("accessCode").value.trim();
    if (!authenticated && !code) {
        $("accessCode").focus();
        return showError("请先使用 Microsoft 登录，或输入访问口令");
    }
    const config = Object.fromEntries(fields);
    const summary = describe(config);
    const is4K = config.size.split("x").some((side) => Number(side) >= 3840);
    if ((is4K || config.n >= 3) && !confirm(`${summary}\n本次生成可能产生较高费用，等待时间也会更长。确认生成？`)) return;
    const body = new FormData();
    fields.forEach((value, key) => body.append(key, value));
    if (!authenticated) body.set("access_code", code);
    const submissionId = Array.from(crypto.getRandomValues(new Uint8Array(16)),
        (byte) => byte.toString(16).padStart(2, "0")).join("");
    body.set("submission_id", submissionId);
    const init = { method: "POST", signal: AbortSignal.timeout(body.has("images") ? 180000 : 30000) };
    if (body.has("images")) {
        init.body = body;
    } else {
        init.headers = { "Content-Type": "application/json" };
        init.body = JSON.stringify(Object.fromEntries(body));
    }
    const startedAt = Date.now();
    run(startedAt, async () => {
        let data;
        try {
            data = await api("/api/generate", init);
        } catch (error) {
            if (error.status === 409 && error.taskId) {
                showError("已切换到已有任务，未重复提交。");
                return { taskId: error.taskId, startedAt };
            }
            if (!isConnectionError(error) && !(error instanceof SyntaxError) && error.status !== 202) throw error;
        }
        if (!data?.task_id) data = await recoverSubmission(submissionId);
        if (!data?.task_id) throw new Error("服务器未返回任务编号，请稍后手动重试。");
        repeatRequest = { taskId: data.task_id, fields };
        return { taskId: data.task_id, startedAt, summary };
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
    else if (state) saveState(null); // Discard results cached by older versions.
}

options.oninput = ({ target }) => {
    if (target.name === "mode") return applyMode(target.value);
    if (target.name === "ratio") {
        if (target.value === "auto") controls.resolution.value = "auto";
        else if (!sizes[controls.resolution.value]) {
            controls.resolution.value = modes[controls.mode.value]?.resolution || "standard";
        }
    } else if ($("moreOptions").contains(target)) {
        for (const choice of controls.mode) choice.checked = false;
    }
    updateOptions();
};
$("moreOptions").addEventListener("invalid", () => { $("moreOptions").open = true; }, true);
$("resetOptions").onclick = () => applyMode("balanced", "auto", 1);
$("layerKind").onchange = updateOptions;
options.onsubmit = (event) => event.preventDefault();
$("generateBtn").onclick = generateImage;
$("again").onclick = () => {
    if (repeatRequest) submitGeneration(repeatRequest.fields);
    else generateImage();
};
$("retry").onclick = () => resumeTask(currentTask);
$("prompt").oninput = () => {
    $("promptCount").textContent = `${$("prompt").value.length} / ${$("prompt").maxLength}`;
};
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
