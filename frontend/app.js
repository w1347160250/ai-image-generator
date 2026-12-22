const API_BASE = "";
const GENERATION_STATE_KEY = "aiImageGenerationState";

const optionsForm = document.getElementById("options");
const model = document.getElementById("model");
const count = document.getElementById("n");
const size = document.getElementById("size");
const outputFormat = document.getElementById("outputFormat");
const layerKind = document.getElementById("layerKind");
const layer = document.getElementById("layer");
const partialPreview = document.getElementById("partialPreview");

for (let i = 1; i <= 10; i++) count.add(new Option(`${i} 张`, String(i)));

async function loadModelStatus() {
    const sunburst = model.querySelector('[value="sunburst"]');
    try {
        const response = await fetch(`${API_BASE}/api/health`, {
            credentials: "same-origin",
            cache: "no-store",
        });
        if (!response.ok) throw new Error("无法读取模型配置");
        const health = await response.json();
        sunburst.disabled = health.sunburst_configured !== true;
        sunburst.textContent = sunburst.disabled
            ? "Sunburst · 精细制作（未配置）"
            : "Sunburst · 精细制作";
    } catch (err) {
        sunburst.textContent = "Sunburst · 配置检查失败，请刷新";
    }
}

model.addEventListener("change", () => {
    document.getElementById("modelTip").textContent = model.value === "sunburst"
        ? "Sunburst 更注重细节和编辑一致性，适合产品精修、复杂构图和最终交付，生成较慢。"
        : "Flare 出图快，适合海报初稿、营销配图和批量试稿。";
});
loadModelStatus();

function toggleGroup(id, visible) {
    const group = document.getElementById(id);
    group.classList.toggle("hidden", !visible);
    group.querySelectorAll("input").forEach((input) => { input.disabled = !visible; });
}

function updateOptions(event) {
    const format = outputFormat.value;
    const gif = format === "gif";
    const svg = format === "svg";
    if (svg) count.value = "1";
    count.disabled = svg;
    size.querySelector('[value="512x512"]').disabled = !gif;
    if (gif && event?.target === outputFormat) size.value = "512x512";
    if (!gif && size.value === "512x512") size.value = "1024x1024";
    const background = document.getElementById("background");
    const noAlpha = gif || format === "jpeg";
    background.querySelector('[value="transparent"]').disabled = noAlpha;
    if (noAlpha && background.value === "transparent") background.value = "auto";
    document.getElementById("partial").disabled = gif || svg || count.value !== "1";
    layerKind.querySelector('[value="mask"]').disabled = gif;
    toggleGroup("customGroup", size.value === "custom");
    toggleGroup("compressionGroup", format === "jpeg" || format === "webp");
    toggleGroup("gifGroup", gif);
    toggleGroup("layerGroup", Boolean(layerKind.value));
}

optionsForm.addEventListener("change", updateOptions);
optionsForm.addEventListener("submit", (event) => event.preventDefault());
layerKind.addEventListener("change", updateOptions);
updateOptions();
let selectedFiles = [];
let isMicrosoftAuthenticated = false;
let activePollingTaskId = null;

function loadGenerationState() {
    try {
        const value = localStorage.getItem(GENERATION_STATE_KEY);
        return value ? JSON.parse(value) : null;
    } catch (err) {
        return null;
    }
}

function saveGenerationState(state) {
    try {
        localStorage.setItem(GENERATION_STATE_KEY, JSON.stringify({
            ...state,
            updatedAt: Date.now(),
        }));
    } catch (err) {
        // Storage may be unavailable in private browsing; generation can still continue.
    }
}

function clearGenerationState() {
    try {
        localStorage.removeItem(GENERATION_STATE_KEY);
    } catch (err) {
        // Nothing else is required when browser storage is unavailable.
    }
}

function showGeneratedImages(images, error = null) {
    const grid = document.getElementById("resultArea");
    grid.replaceChildren();
    images.forEach(({ image_url: url, image_name: name }, index) => {
        const card = document.createElement("div");
        const img = document.createElement("img");
        img.src = url;
        img.alt = `生成结果 ${index + 1}`;
        img.onerror = () => showError("图片加载失败，链接可能已过期。");
        const button = document.createElement("button");
        button.type = "button";
        button.className = "download-btn";
        button.textContent = `下载图片 ${index + 1}`;
        button.onclick = () => downloadImage(url, name || `ai-image-${index + 1}.png`);
        card.append(img, button);
        grid.append(card);
    });
    showResult();
    if (error) showError(error);
    saveGenerationState({ images, error });
}

async function loadAuthStatus() {
    const status = document.getElementById("authStatus");
    const loginBtn = document.getElementById("loginBtn");
    const logoutBtn = document.getElementById("logoutBtn");
    const accessCodeGroup = document.getElementById("accessCodeGroup");

    try {
        const resp = await fetch(`${API_BASE}/api/auth/status`, {
            credentials: "same-origin",
        });
        if (!resp.ok) {
            throw new Error("无法读取登录状态");
        }

        const data = await resp.json();
        isMicrosoftAuthenticated = Boolean(data.authenticated);

        if (isMicrosoftAuthenticated) {
            const user = data.user || {};
            const displayName = user.name || user.username || "Microsoft 用户";
            status.textContent = `已登录：${displayName}`;
            status.classList.add("authenticated");
            loginBtn.classList.add("hidden");
            logoutBtn.classList.remove("hidden");
            accessCodeGroup.classList.add("hidden");
        } else {
            showLoggedOutState();
        }
    } catch (err) {
        isMicrosoftAuthenticated = false;
        status.textContent = "Microsoft 登录状态暂不可用，可继续使用访问口令";
        status.classList.remove("authenticated");
        loginBtn.classList.remove("hidden");
        logoutBtn.classList.add("hidden");
        accessCodeGroup.classList.remove("hidden");
    }
}

function showLoggedOutState() {
    isMicrosoftAuthenticated = false;
    const status = document.getElementById("authStatus");
    status.textContent = "尚未登录，可使用 Microsoft 登录或访问口令";
    status.classList.remove("authenticated");
    document.getElementById("loginBtn").classList.remove("hidden");
    document.getElementById("logoutBtn").classList.add("hidden");
    document.getElementById("accessCodeGroup").classList.remove("hidden");
}

async function logoutMicrosoft() {
    hideError();
    try {
        const resp = await fetch(`${API_BASE}/api/auth/logout`, {
            method: "POST",
            credentials: "same-origin",
        });
        if (!resp.ok) {
            throw new Error("退出登录失败，请稍后重试");
        }
        document.getElementById("accessCode").value = "";
        showLoggedOutState();
    } catch (err) {
        showError(err.message);
    }
}

async function generateImage() {
    const btn = document.getElementById("generateBtn");
    if (btn.disabled || !optionsForm.reportValidity()) return;
    const accessCode = document.getElementById("accessCode").value.trim();
    const prompt = document.getElementById("prompt").value.trim();
    if (!isMicrosoftAuthenticated && !accessCode) {
        showError("请先使用 Microsoft 登录，或输入访问口令");
        return;
    }
    if (!prompt) {
        showError("请输入图片描述");
        return;
    }

    if (layerKind.value && !layer.files.length) {
        showError("请上传对应的透明 PNG 编辑层");
        return;
    }
    if (layerKind.value === "mask" && outputFormat.value === "gif") {
        showError("GIF 不支持蒙版，请更改编辑方式或输出格式");
        return;
    }
    const fields = new FormData(optionsForm);
    fields.set("prompt", prompt);
    if (accessCode) fields.set("access_code", accessCode);
    if (!fields.get("complexity")) fields.delete("complexity");
    if (size.value === "custom") fields.set("size", document.getElementById("customSize").value.trim());

    hideError();
    hideResult();
    showLoading();
    btn.disabled = true;
    btn.textContent = "生成中...";

    try {
        const requestOptions = {
            method: "POST",
            credentials: "same-origin",
        };

        if (selectedFiles.length > 0) {
            selectedFiles.forEach((file) => fields.append("images", file));
            if (layerKind.value) fields.append(layerKind.value, layer.files[0]);
            requestOptions.body = fields;
        } else {
            requestOptions.headers = { "Content-Type": "application/json" };
            requestOptions.body = JSON.stringify(Object.fromEntries(fields));
        }

        const resp = await fetch(`${API_BASE}/api/generate`, requestOptions);

        let data;
        const contentType = resp.headers.get("content-type") || "";
        if (contentType.includes("application/json")) {
            data = await resp.json();
        } else {
            throw new Error(`服务器错误 (${resp.status})：可能是请求超时，请稍后重试。`);
        }

        if (!resp.ok && resp.status !== 202) {
            throw new Error(data.error || "生成失败");
        }

        if (data.task_id) {
            saveGenerationState({ taskId: data.task_id });
            await resumeTask(data.task_id);
        } else if (data.image_url) {
            showGeneratedImages(data.images?.length ? data.images : [data]);
        } else {
            throw new Error("服务器未返回任务或图片");
        }
    } catch (err) {
        showError(err.message);
    } finally {
        hideLoading();
        btn.disabled = false;
        btn.textContent = "生成图片";
    }
}

function handleImageSelected(event) {
    const files = Array.from(event.target.files || []);
    if (files.length === 0) {
        clearSelectedImage();
        return;
    }

    if (files.length > 8 || files.some((file) => file.size > 10 * 1024 * 1024)) {
        showError("最多上传 8 张参考图，单张不能超过 10 MB");
        clearSelectedImage();
        return;
    }
    const invalid = files.find((file) => !file.type.startsWith("image/"));
    if (invalid) {
        showError("仅支持上传图片文件");
        clearSelectedImage();
        return;
    }

    selectedFiles = files;
    layer.value = "";
    const grid = document.getElementById("previewGrid");
    grid.replaceChildren();

    selectedFiles.forEach((file, index) => {
        const item = document.createElement("div");
        item.className = "preview-item";
        const img = document.createElement("img");
        img.alt = `参考图 ${index + 1}`;
        const label = document.createElement("span");
        label.textContent = `${index + 1}. ${file.name}`;
        item.append(img, label);
        grid.appendChild(item);
        const reader = new FileReader();
        reader.onload = () => { img.src = reader.result; };
        reader.readAsDataURL(file);
    });

    document.getElementById("previewArea").classList.remove("hidden");
}

function clearSelectedImage() {
    selectedFiles = [];
    layerKind.value = "";
    layer.value = "";
    updateOptions();
    document.getElementById("imageInput").value = "";
    document.getElementById("previewGrid").innerHTML = "";
    document.getElementById("previewArea").classList.add("hidden");
}

async function downloadImage(url, name) {
    try {
        const resp = await fetch(url);
        if (!resp.ok) throw new Error("下载失败");
        const blob = await resp.blob();
        const blobUrl = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = blobUrl;
        link.download = name;
        link.click();
        URL.revokeObjectURL(blobUrl);
    } catch (err) {
        showError("直接下载失败，请在新窗口中保存图片或检查链接是否过期。");
        window.open(url, "_blank", "noopener,noreferrer");
    }
}

function showLoading() {
    document.getElementById("loading").classList.remove("hidden");
}
function hideLoading() {
    partialPreview.classList.add("hidden");
    partialPreview.removeAttribute("src");
    document.getElementById("loading").classList.add("hidden");
}
function showError(msg) {
    const el = document.getElementById("error");
    el.textContent = msg;
    el.classList.remove("hidden");
}
function hideError() {
    document.getElementById("error").classList.add("hidden");
}
function showResult() {
    document.getElementById("resultArea").classList.remove("hidden");
}
function hideResult() {
    document.getElementById("resultArea").classList.add("hidden");
}

document.getElementById("prompt").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        generateImage();
    }
});

document.getElementById("imageInput").addEventListener("change", handleImageSelected);

async function pollTask(taskId) {
    const maxAttempts = 120;
    for (let i = 0; i < maxAttempts; i++) {
        await new Promise((r) => setTimeout(r, 5000));
        try {
            const resp = await fetch(`${API_BASE}/api/task/${taskId}`, {
                credentials: "same-origin",
            });
            const task = await resp.json();
            if (!resp.ok) {
                return { status: "failed", error: task.error || "无法恢复生成任务。" };
            }
            if (task.status === "completed" || task.status === "failed") {
                return task;
            }
            if (task.preview) {
                partialPreview.src = task.preview;
                partialPreview.classList.remove("hidden");
            }
            const elapsed = (i + 1) * 5;
            document.querySelector("#loading p").textContent = `AI 正在生成图片，已等待 ${elapsed} 秒...`;
        } catch (err) {
            // 网络短暂异常时继续轮询。
        }
    }
    return { status: "failed", error: "生成超时，请稍后重试。" };
}

async function resumeTask(taskId) {
    if (!taskId || activePollingTaskId === taskId) return;

    activePollingTaskId = taskId;
    const btn = document.getElementById("generateBtn");
    hideError();
    showLoading();
    document.querySelector("#loading p").textContent = "正在恢复图片生成进度...";
    btn.disabled = true;
    btn.textContent = "生成中...";

    try {
        const result = await pollTask(taskId);
        if (result.images?.length || result.image_url) {
            showGeneratedImages(result.images?.length ? result.images : [result], result.error);
        } else {
            clearGenerationState();
            showError(result.error || "生成失败，请重试。");
        }
    } finally {
        activePollingTaskId = null;
        hideLoading();
        btn.disabled = false;
        btn.textContent = "生成图片";
    }
}

function restoreGenerationState() {
    const state = loadGenerationState();
    if (!state) return;

    if (state.images?.length) {
        showGeneratedImages(state.images, state.error);
    } else if (state.imageUrl) {
        showGeneratedImages([{ image_url: state.imageUrl }]);
    } else if (state.taskId) {
        resumeTask(state.taskId);
    }
}

document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
        restoreGenerationState();
    }
});

window.addEventListener("pageshow", restoreGenerationState);

loadAuthStatus();
restoreGenerationState();
