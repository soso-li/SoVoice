(function () {
  if (window.__videoAssistantInjected) return;
  window.__videoAssistantInjected = true;

  const ACTIONS = Object.freeze({
    GET_SETTINGS: "GET_SETTINGS",
    GET_CAPABILITIES: "GET_CAPABILITIES",
    START_MEDIA: "START_MEDIA",
    RETRY_MEDIA: "RETRY_MEDIA",
    GET_MEDIA_STATUS: "GET_MEDIA_STATUS",
    FETCH_ARTIFACT: "FETCH_ARTIFACT",
    COPY_MEDIA_PACKAGE: "COPY_MEDIA_PACKAGE",
    REQUEST_SUMMARY: "REQUEST_SUMMARY",
    SEEK_VIDEO: "SEEK_VIDEO"
  });

  const STEP_LABELS = {
    download: "下载",
    normalize_audio: "音频标准化",
    transcribe: "本地 ASR"
  };

  const state = {
    open: false,
    supported: false,
    canonicalUrl: "",
    lastLocation: "",
    settings: null,
    startupCommand: "",
    media: null,
    mediaId: "",
    mediaGeneration: 0,
    statusLoadingGeneration: null,
    artifactText: "",
    artifactLabel: "",
    timeline: [],
    analysisSummary: "",
    selectedPromptId: "",
    loading: false,
    pollingTimer: 0,
    pollingGeneration: 0,
    notice: "",
    error: ""
  };

  let shadow = null;
  let refs = {};

  function normalizeMediaUrl(value) {
    const raw = String(value || "").trim();
    if (!raw) return "";
    let parsed;
    try {
      parsed = new URL(raw);
    } catch (_) {
      return raw;
    }
    parsed.hash = "";
    const host = parsed.hostname.toLowerCase().replace(/^www\./, "");

    if (host === "youtu.be") {
      const videoId = parsed.pathname.split("/").filter(Boolean)[0] || "";
      if (!videoId) return raw;
      const out = new URL("https://www.youtube.com/watch");
      out.searchParams.set("v", videoId);
      const t = parsed.searchParams.get("t");
      if (t) out.searchParams.set("t", t);
      return out.toString();
    }

    if (host === "youtube.com" || host === "m.youtube.com" || host === "music.youtube.com") {
      if (parsed.pathname.startsWith("/shorts/")) {
        const videoId = parsed.pathname.split("/").filter(Boolean)[1] || "";
        if (videoId) {
          const out = new URL("https://www.youtube.com/watch");
          out.searchParams.set("v", videoId);
          return out.toString();
        }
      }
      const videoId = parsed.searchParams.get("v");
      if (videoId) {
        const out = new URL("https://www.youtube.com/watch");
        out.searchParams.set("v", videoId);
        const t = parsed.searchParams.get("t");
        if (t) out.searchParams.set("t", t);
        return out.toString();
      }
    }

    if (host === "bilibili.com" || host.endsWith(".bilibili.com")) {
      const match = parsed.pathname.match(/\/video\/((?:BV|bv)[A-Za-z0-9]+|(?:av|AV)\d+)/);
      if (match) {
        const out = new URL(`https://www.bilibili.com/video/${match[1]}/`);
        const page = parsed.searchParams.get("p");
        if (page) out.searchParams.set("p", page);
        return out.toString();
      }
    }

    return parsed.toString();
  }

  function isSupportedPage() {
    const url = normalizeMediaUrl(window.location.href);
    try {
      const parsed = new URL(url);
      const host = parsed.hostname.toLowerCase();
      if (host === "www.youtube.com" && parsed.pathname === "/watch" && parsed.searchParams.get("v")) return true;
      if ((host === "youtube.com" || host.endsWith(".youtube.com")) && parsed.pathname.startsWith("/shorts/")) return true;
      return (host === "bilibili.com" || host.endsWith(".bilibili.com"))
        && /\/video\/((?:BV|bv)[A-Za-z0-9]+|(?:av|AV)\d+)/.test(parsed.pathname);
    } catch (_) {
      return false;
    }
  }

  function send(action, payload) {
    return new Promise((resolve, reject) => {
      chrome.runtime.sendMessage({ action, payload: payload || {} }, (response) => {
        const runtimeError = chrome.runtime.lastError;
        if (runtimeError) {
          reject({ code: "RUNTIME", message: runtimeError.message || "Extension runtime error" });
          return;
        }
        if (!response || !response.ok) {
          reject(response?.error || { code: "ERROR", message: "Unknown extension error" });
          return;
        }
        resolve(response.result);
      });
    });
  }

  function createUI() {
    const host = document.createElement("div");
    host.id = "sovoice-root";
    document.documentElement.appendChild(host);
    shadow = host.attachShadow({ mode: "open" });
    shadow.innerHTML = `
      <style>
        :host { all: initial; }
        * { box-sizing: border-box; }
        .va-root {
          --va-top-offset: max(86px, calc(env(safe-area-inset-top, 0px) + 10px));
          --va-bottom-gap: max(10px, env(safe-area-inset-bottom, 0px));
          --va-surface: #ffffff;
          --va-surface-soft: #f8fafc;
          --va-surface-hover: #f1f5f9;
          --va-ink-900: #0f172a;
          --va-ink-700: #334155;
          --va-ink-500: #64748b;
          --va-line: #dbe3ee;
          --va-line-strong: #b8c5d6;
          --va-accent: #0f766e;
          --va-accent-strong: #115e59;
          --va-accent-soft: #dff4f0;
          --va-info: #2563eb;
          --va-danger: #b42318;
          --va-warning-soft: #fff3df;
          --va-danger-soft: #fff1f0;
          position: fixed;
          z-index: 2147483647;
          right: max(18px, env(safe-area-inset-right, 0px));
          top: var(--va-top-offset);
          color: var(--va-ink-900);
          font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", sans-serif;
          font-size: 14px;
          line-height: 1.45;
        }
        .va-root button,
        .va-root select,
        .va-root textarea,
        .va-root a {
          transition:
            border-color 0.16s ease,
            background-color 0.16s ease,
            color 0.16s ease,
            box-shadow 0.16s ease;
          touch-action: manipulation;
        }
        .va-launch {
          border: 1px solid var(--va-accent-strong);
          border-radius: 8px;
          background: var(--va-accent);
          color: #f7feff;
          box-shadow: 0 12px 30px rgba(15, 23, 42, 0.18);
          cursor: pointer;
          font-size: 13px;
          font-weight: 750;
          min-height: 44px;
          padding: 9px 13px;
        }
        .va-launch:hover { background: var(--va-accent-strong); box-shadow: 0 16px 36px rgba(15, 23, 42, 0.22); }
        .va-panel {
          width: min(430px, calc(100vw - 28px));
          max-height: min(720px, calc(100dvh - var(--va-top-offset) - 54px - var(--va-bottom-gap)));
          overflow: auto;
          margin-top: 10px;
          border: 1px solid var(--va-line);
          border-radius: 8px;
          background: var(--va-surface);
          box-shadow: 0 18px 50px rgba(12, 25, 32, 0.24);
        }
        .va-panel[hidden] { display: none; }
        .va-head {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 10px;
          padding: 12px;
          border-bottom: 1px solid var(--va-line);
        }
        .va-title { display: grid; gap: 1px; min-width: 0; }
        .va-title strong { font-size: 14px; color: var(--va-ink-900); }
        .va-title span { color: var(--va-ink-500); font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .va-close {
          border: 1px solid transparent;
          border-radius: 6px;
          background: transparent;
          color: var(--va-ink-500);
          cursor: pointer;
          font-size: 20px;
          line-height: 1;
          min-height: 44px;
          min-width: 44px;
          padding: 2px 4px;
        }
        .va-close:hover { border-color: var(--va-line); background: var(--va-surface-soft); }
        .va-body { display: grid; gap: 10px; padding: 12px; }
        .va-prompt-row {
          display: grid;
          gap: 6px;
        }
        .va-field {
          display: grid;
          gap: 4px;
          color: var(--va-ink-700);
          font-size: 12px;
        }
        .va-select {
          width: 100%;
          border: 1px solid var(--va-line);
          border-radius: 8px;
          background: var(--va-surface-soft);
          color: var(--va-ink-900);
          font: inherit;
          min-height: 44px;
          padding: 8px 10px;
        }
        .va-actions, .va-artifact-actions, .va-downloads {
          display: flex;
          flex-wrap: wrap;
          gap: 6px;
        }
        .va-btn, .va-link {
          border: 1px solid var(--va-line);
          border-radius: 8px;
          background: var(--va-surface);
          color: var(--va-ink-700);
          cursor: pointer;
          font: inherit;
          min-height: 44px;
          padding: 8px 10px;
          text-decoration: none;
        }
        .va-btn.primary {
          border-color: var(--va-accent-strong);
          background: var(--va-accent);
          color: #f7feff;
          font-weight: 650;
        }
        .va-btn:disabled, .va-link[aria-disabled="true"] {
          cursor: not-allowed;
          opacity: 0.55;
        }
        .va-btn:hover:not(:disabled), .va-link:hover {
          border-color: var(--va-line-strong);
          background: var(--va-surface-hover);
        }
        .va-btn.primary:hover:not(:disabled) {
          background: var(--va-accent-strong);
        }
        .va-launch:focus-visible,
        .va-close:focus-visible,
        .va-btn:focus-visible,
        .va-link:focus-visible,
        .va-select:focus-visible,
        .va-summary-input:focus-visible,
        .va-time:focus-visible,
        .va-summary-time:focus-visible {
          outline: 3px solid var(--va-accent-soft);
          outline-offset: 2px;
          border-color: var(--va-accent);
        }
        .va-notice {
          margin: 0;
          color: var(--va-ink-700);
          font-size: 12.5px;
        }
        .va-notice.error { color: var(--va-danger); }
        .va-offline {
          margin: 0;
          border: 1px solid #f0c17e;
          border-radius: 7px;
          background: var(--va-warning-soft);
          color: #463421;
          padding: 8px;
          white-space: pre-wrap;
          word-break: break-word;
          font: 12px ui-monospace, SFMono-Regular, Menlo, monospace;
        }
        .va-failure {
          margin: 0;
          border: 1px solid #f4b4ad;
          border-radius: 7px;
          background: var(--va-danger-soft);
          color: #5f241d;
          padding: 8px;
          white-space: pre-wrap;
          word-break: break-word;
          font: 12px ui-monospace, SFMono-Regular, Menlo, monospace;
        }
        .va-steps { display: grid; gap: 6px; }
        .va-step {
          display: grid;
          grid-template-columns: 74px minmax(0, 1fr) 62px;
          gap: 8px;
          align-items: center;
          color: var(--va-ink-500);
          font-size: 12px;
        }
        .va-step-name { color: var(--va-ink-700); }
        .va-step-text {
          color: var(--va-ink-500);
          text-align: right;
          font-size: 11px;
        }
        .va-step-status {
          min-height: 6px;
          border-radius: 999px;
          background: var(--va-surface-hover);
          overflow: hidden;
        }
        .va-step-status::before {
          content: "";
          display: block;
          width: 0;
          height: 100%;
          background: #9aaab2;
        }
        .va-step[data-status="completed"] .va-step-status::before { width: 100%; background: #11875d; }
        .va-step[data-status="running"] .va-step-status::before { width: 62%; background: var(--va-accent); }
        .va-step[data-status="failed"] .va-step-status::before { width: 100%; background: var(--va-danger); }
        .va-section {
          border-top: 1px solid var(--va-line);
          padding-top: 10px;
          display: grid;
          gap: 8px;
        }
        .va-section h3 {
          margin: 0;
          color: var(--va-ink-900);
          font-size: 13px;
        }
        .va-preview {
          margin: 0;
          border: 1px solid var(--va-line);
          border-radius: 7px;
          background: var(--va-surface-soft);
          color: var(--va-ink-900);
          max-height: 230px;
          overflow: auto;
          padding: 8px;
          white-space: pre-wrap;
          word-break: break-word;
          font: 12px/1.5 "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
        }
        .va-summary-input {
          width: 100%;
          min-height: 136px;
          resize: vertical;
          border: 1px solid var(--va-line);
          border-radius: 7px;
          background: var(--va-surface-soft);
          color: var(--va-ink-900);
          padding: 8px;
          font: 12px/1.5 "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
        }
        .va-summary-actions, .va-summary-times {
          display: flex;
          flex-wrap: wrap;
          gap: 6px;
        }
        .va-summary-preview {
          margin: 0;
          border: 1px solid var(--va-line);
          border-radius: 7px;
          background: var(--va-surface-soft);
          color: var(--va-ink-900);
          max-height: 260px;
          overflow: auto;
          padding: 8px;
          white-space: pre-wrap;
          word-break: break-word;
          font: 12px/1.5 "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
        }
        .va-summary-time {
          border: 1px solid var(--va-line-strong);
          border-radius: 6px;
          background: var(--va-surface);
          color: var(--va-accent);
          cursor: pointer;
          font: 12px "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
          min-height: 44px;
          padding: 5px 7px;
        }
        .va-summary-time:hover {
          border-color: var(--va-accent);
          background: var(--va-accent-soft);
        }
        .va-timeline {
          display: grid;
          gap: 5px;
          max-height: 230px;
          overflow: auto;
        }
        .va-time-row {
          display: grid;
          grid-template-columns: 62px minmax(0, 1fr);
          gap: 7px;
          align-items: start;
          border: 1px solid transparent;
          border-radius: 6px;
          padding: 5px;
        }
        .va-time-row:hover { border-color: var(--va-line); background: var(--va-surface-hover); }
        .va-time {
          border: 1px solid var(--va-line-strong);
          border-radius: 6px;
          background: var(--va-surface);
          color: var(--va-accent);
          cursor: pointer;
          font: 12px "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
          min-height: 44px;
          padding: 5px 4px;
        }
        .va-time-text {
          color: var(--va-ink-700);
          font-size: 12px;
          word-break: break-word;
        }
        @media (prefers-color-scheme: dark) {
          .va-root {
            --va-surface: #111827;
            --va-surface-soft: #172033;
            --va-surface-hover: #1f2a3d;
            --va-ink-900: #f8fafc;
            --va-ink-700: #d7dee9;
            --va-ink-500: #9aa8bb;
            --va-line: #273548;
            --va-line-strong: #3a4a60;
            --va-accent: #2dd4bf;
            --va-accent-strong: #5eead4;
            --va-accent-soft: #123d3a;
            --va-info: #93c5fd;
            --va-danger: #f87171;
            --va-warning-soft: #3a2a11;
            --va-danger-soft: #401b1b;
          }
          .va-launch,
          .va-btn.primary {
            color: #06201d;
          }
          .va-offline { color: #f5d8a8; }
          .va-failure { color: #fecaca; }
        }
        @media (prefers-reduced-motion: reduce) {
          *, *::before, *::after {
            transition-duration: 0.01ms !important;
            animation-duration: 0.01ms !important;
            animation-iteration-count: 1 !important;
          }
        }
        @media (max-width: 520px) {
          .va-root {
            --va-top-offset: max(68px, calc(env(safe-area-inset-top, 0px) + 10px));
            left: max(10px, env(safe-area-inset-left, 0px));
            right: max(10px, env(safe-area-inset-right, 0px));
          }
          .va-launch { width: 100%; min-height: 44px; }
          .va-panel { width: 100%; }
          .va-actions > *, .va-artifact-actions > *, .va-downloads > * {
            flex: 1 1 calc(50% - 6px);
            text-align: center;
          }
        }
      </style>
      <div class="va-root">
        <button class="va-launch" id="va-toggle" type="button">字幕助手</button>
        <section class="va-panel" id="va-panel" hidden>
          <header class="va-head">
            <div class="va-title">
              <strong>视频字幕助手</strong>
              <span id="va-subtitle">检测当前视频</span>
            </div>
            <button class="va-close" id="va-close" type="button" aria-label="关闭">×</button>
          </header>
          <div class="va-body">
            <div class="va-prompt-row">
              <label class="va-field">
                总结 Prompt
                <select class="va-select" id="va-prompt-select"></select>
              </label>
            </div>
            <div class="va-actions">
              <button class="va-btn primary" id="va-start" type="button">生成/查看字幕</button>
              <button class="va-btn" id="va-copy" type="button" disabled>复制 Prompt+字幕</button>
              <button class="va-btn" id="va-retry" type="button" hidden>重试媒体处理</button>
            </div>
            <p class="va-notice" id="va-notice" role="status" aria-live="polite">准备就绪。</p>
            <pre class="va-offline" id="va-offline" hidden></pre>
            <pre class="va-failure" id="va-failure" hidden></pre>
            <button class="va-btn" id="va-copy-error" type="button" hidden>复制错误详情</button>
            <div class="va-steps" id="va-steps"></div>
            <section class="va-section" id="va-artifacts" hidden>
              <h3>产物</h3>
              <a class="va-download" id="va-media-detail" href="#" target="_blank" rel="noreferrer" hidden>打开 SoVoice 媒体详情</a>
              <div class="va-artifact-actions">
                <button class="va-btn" data-preview-format="txt" type="button">预览 TXT</button>
                <button class="va-btn" data-preview-format="md" type="button">预览 MD</button>
                <button class="va-btn" data-preview-format="srt" type="button">预览 SRT</button>
              </div>
              <div class="va-downloads" id="va-downloads"></div>
              <pre class="va-preview" id="va-preview" hidden></pre>
            </section>
            <section class="va-section" id="va-chatgpt-section" hidden>
              <h3>AI 中文总结</h3>
              <p>旧的粘贴保存入口已迁移为 SoVoice 可审计总结；主文稿与引用由媒体工作流统一管理。</p>
              <div class="va-summary-actions">
                <button class="va-btn primary" id="va-chatgpt-save" type="button">生成 AI 总结</button>
              </div>
              <div class="va-summary-times" id="va-chatgpt-times" hidden></div>
              <pre class="va-summary-preview" id="va-chatgpt-preview" hidden></pre>
            </section>
            <section class="va-section" id="va-timeline-section" hidden>
              <h3>时间戳</h3>
              <div class="va-timeline" id="va-timeline"></div>
            </section>
          </div>
        </section>
      </div>
    `;

    refs = {
      toggle: shadow.getElementById("va-toggle"),
      panel: shadow.getElementById("va-panel"),
      close: shadow.getElementById("va-close"),
      subtitle: shadow.getElementById("va-subtitle"),
      start: shadow.getElementById("va-start"),
      copy: shadow.getElementById("va-copy"),
      retry: shadow.getElementById("va-retry"),
      notice: shadow.getElementById("va-notice"),
      offline: shadow.getElementById("va-offline"),
      failure: shadow.getElementById("va-failure"),
      copyError: shadow.getElementById("va-copy-error"),
      promptSelect: shadow.getElementById("va-prompt-select"),
      steps: shadow.getElementById("va-steps"),
      artifacts: shadow.getElementById("va-artifacts"),
      mediaDetail: shadow.getElementById("va-media-detail"),
      downloads: shadow.getElementById("va-downloads"),
      preview: shadow.getElementById("va-preview"),
      chatgptSection: shadow.getElementById("va-chatgpt-section"),
      chatgptSave: shadow.getElementById("va-chatgpt-save"),
      chatgptTimes: shadow.getElementById("va-chatgpt-times"),
      chatgptPreview: shadow.getElementById("va-chatgpt-preview"),
      timelineSection: shadow.getElementById("va-timeline-section"),
      timeline: shadow.getElementById("va-timeline")
    };

    refs.toggle.addEventListener("click", togglePanel);
    refs.close.addEventListener("click", () => {
      state.open = false;
      render();
    });
    refs.start.addEventListener("click", startMedia);
    refs.copy.addEventListener("click", copyPackage);
    refs.chatgptSave.addEventListener("click", requestAnalysisSummary);
    refs.copyError.addEventListener("click", copyErrorDetail);
    refs.promptSelect.addEventListener("change", () => {
      state.selectedPromptId = refs.promptSelect.value;
      render();
    });
    refs.retry.addEventListener("click", retryMedia);
    shadow.querySelectorAll("[data-preview-format]").forEach((button) => {
      button.addEventListener("click", () => previewArtifact(button.getAttribute("data-preview-format")));
    });
  }

  async function init() {
    createUI();
    refreshPageState();
    render();
    try {
      const result = await send(ACTIONS.GET_SETTINGS);
      state.settings = result.settings;
      state.selectedPromptId = String(result.settings?.selectedPromptId || "");
      state.startupCommand = result.startupCommand || "";
    } catch (_) {
      // The panel still works enough to show runtime errors on user action.
    }
    window.setInterval(checkLocationChange, 1000);
    chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
      if (message?.action === ACTIONS.SEEK_VIDEO) {
        const ok = seekVideo(Number(message?.payload?.seconds || 0));
        sendResponse({ ok });
      }
      return false;
    });
  }

  function refreshPageState() {
    state.supported = isSupportedPage();
    state.canonicalUrl = normalizeMediaUrl(window.location.href);
    state.lastLocation = window.location.href;
  }

  function checkLocationChange() {
    if (state.lastLocation === window.location.href) return;
    const oldUrl = state.canonicalUrl;
    refreshPageState();
    if (oldUrl !== state.canonicalUrl) {
      stopPolling();
      state.mediaGeneration += 1;
      state.loading = false;
      state.media = null;
      state.mediaId = "";
      state.artifactText = "";
      state.artifactLabel = "";
      state.timeline = [];
      state.analysisSummary = "";
      state.notice = state.supported ? "检测到新视频，可生成字幕。" : "当前页面不是支持的视频页。";
      state.error = "";
      render();
    }
  }

  function togglePanel() {
    state.open = !state.open;
    if (state.open) {
      checkLocationChange();
      refreshPageState();
      state.notice = state.supported ? "准备就绪。" : "当前页面不是支持的视频页。";
    }
    render();
  }

  function setBusy(isBusy) {
    state.loading = !!isBusy;
    render();
  }

  function showError(error) {
    const message = String(error?.message || error || "未知错误");
    state.error = message;
    state.notice = "";
    if (error?.code === "OFFLINE") {
      state.startupCommand = error.startupCommand || state.startupCommand;
    }
    render();
  }

  async function startMedia() {
    checkLocationChange();
    refreshPageState();
    if (!state.supported) {
      state.error = "当前页面不是支持的 YouTube/Bilibili 视频页。";
      render();
      return;
    }
    stopPolling();
    state.mediaGeneration += 1;
    const isCurrent = mediaRequestGuard();
    setBusy(true);
    state.error = "";
    state.notice = "正在连接本地 SoVoice 服务...";
    render();
    try {
      const result = await send(ACTIONS.START_MEDIA, { url: state.canonicalUrl });
      if (!isCurrent()) return;
      state.settings = result.settings || state.settings;
      state.selectedPromptId = state.selectedPromptId || String(state.settings?.selectedPromptId || "");
      state.media = result.media;
      state.mediaId = String(result.media?.media_id || "");
      state.notice = result.reused ? "已找到现有媒体。" : "媒体已入队。";
      state.artifactText = "";
      state.artifactLabel = "";
      state.analysisSummary = "";
      state.timeline = [];
      await loadStatus({ silent: true });
      if (isCurrent()) startPollingIfNeeded();
    } catch (error) {
      if (isCurrent()) showError(error);
    } finally {
      if (isCurrent()) setBusy(false);
    }
  }

  async function retryMedia() {
    if (!state.mediaId) return;
    const isCurrent = mediaRequestGuard();
    setBusy(true);
    state.error = "";
    state.notice = "正在重新提交失败的媒体处理...";
    render();
    try {
      const result = await send(ACTIONS.RETRY_MEDIA, { mediaId: state.mediaId });
      if (!isCurrent()) return;
      state.settings = result.settings || state.settings;
      state.selectedPromptId = state.selectedPromptId || String(state.settings?.selectedPromptId || "");
      state.media = result.media;
      state.notice = "媒体处理已重新开始。";
      startPollingIfNeeded({ force: true });
    } catch (error) {
      if (isCurrent()) showError(error);
    } finally {
      if (isCurrent()) setBusy(false);
    }
  }

  async function loadStatus({ silent } = { silent: false }) {
    if (!state.mediaId) return;
    const generation = state.mediaGeneration;
    if (state.statusLoadingGeneration === generation) return;
    const isCurrent = mediaRequestGuard();
    state.statusLoadingGeneration = generation;
    try {
      const result = await send(ACTIONS.GET_MEDIA_STATUS, { mediaId: state.mediaId });
      if (!isCurrent()) return;
      state.settings = result.settings || state.settings;
      state.selectedPromptId = state.selectedPromptId || String(state.settings?.selectedPromptId || "");
      state.media = result.media;
      state.error = "";
      if (!silent) state.notice = "媒体状态已更新。";
      if (state.media?.transcript?.available) {
        await loadTimeline();
      }
      if (!isCurrent()) return;
      if (state.media?.summary?.available) {
        await loadAnalysisSummary();
      }
      if (isCurrent()) render();
    } catch (error) {
      if (isCurrent() && !silent) showError(error);
    } finally {
      if (state.statusLoadingGeneration === generation) state.statusLoadingGeneration = null;
    }
  }

  function mediaRequestGuard() {
    const generation = state.mediaGeneration;
    const url = state.canonicalUrl;
    return () => generation === state.mediaGeneration
      && url === state.canonicalUrl
      && url === normalizeMediaUrl(window.location.href);
  }

  function startPollingIfNeeded({ force } = { force: false }) {
    stopPolling();
    if (!force && !mediaNeedsPolling()) {
      render();
      return;
    }
    const generation = state.pollingGeneration;
    const isCurrent = mediaRequestGuard();
    state.pollingTimer = window.setTimeout(async () => {
      await loadStatus({ silent: true });
      if (isCurrent() && generation === state.pollingGeneration) startPollingIfNeeded();
    }, 5000);
  }

  function stopPolling() {
    state.pollingGeneration += 1;
    if (state.pollingTimer) {
      window.clearTimeout(state.pollingTimer);
      state.pollingTimer = 0;
    }
  }

  function mediaNeedsPolling() {
    const transcribe = String(state.media?.transcribe?.status || state.media?.status || "");
    const summary = String(state.media?.summary?.status || "");
    return [transcribe, summary].some((status) => ["queued", "pending", "running"].includes(status));
  }

  async function loadTimeline() {
    if (!state.mediaId || state.timeline.length > 0 || !state.media?.transcript?.timeline_available) return;
    state.timeline = Array.isArray(state.media?.transcript_segments)
      ? state.media.transcript_segments
      : [];
  }

  async function loadAnalysisSummary() {
    if (!state.mediaId || state.analysisSummary || !state.media?.summary?.available) return;
    state.analysisSummary = String(state.media?.current_summary_markdown || "");
  }

  function timestampToSeconds(value) {
    const match = String(value || "").match(/((?:\d+:)?\d+:\d{2})(?!\d)/);
    if (!match) return null;
    const parts = match[1].split(":").map((part) => Number.parseInt(part, 10));
    if (parts.some((part) => !Number.isFinite(part) || part < 0)) return null;
    if (parts.length === 2) {
      const [minutes, seconds] = parts;
      if (seconds >= 60) return null;
      return minutes * 60 + seconds;
    }
    if (parts.length === 3) {
      const [hours, minutes, seconds] = parts;
      if (minutes >= 60 || seconds >= 60) return null;
      return hours * 3600 + minutes * 60 + seconds;
    }
    return null;
  }

  function extractTimestampRefs(text) {
    const refs = [];
    const seen = new Set();
    const input = String(text || "");
    const re = /(【(?:约 )?((?:\d+:)?\d+:\d{2})】|约[ \t]+((?:\d+:)?\d+:\d{2})|(?<![\d约【\[–—-])((?:\d+:)?\d+:\d{2})(?![\d】\]–—-]))/g;
    for (const match of input.matchAll(re)) {
      const label = String(match[1] || "");
      const seconds = timestampToSeconds(match[2] || match[3] || match[4]);
      if (seconds === null) continue;
      const key = `${label}:${seconds}`;
      if (seen.has(key)) continue;
      seen.add(key);
      refs.push({ label, seconds });
    }
    return refs;
  }

  function timelineSupportsSeconds(timeline, seconds) {
    if (!Array.isArray(timeline) || !Number.isFinite(seconds)) return false;
    return timeline.some((segment) => {
      const start = Number(segment?.start);
      const end = Number(segment?.end);
      return Number.isFinite(start)
        && (Math.floor(start) === seconds || (start <= seconds && seconds < end));
    });
  }

  function renderAnalysisTimestamps(text) {
    if (!refs.chatgptTimes) return;
    const timestamps = extractTimestampRefs(text).filter((item) =>
      timelineSupportsSeconds(state.timeline, item.seconds)
    );
    refs.chatgptTimes.textContent = "";
    refs.chatgptTimes.hidden = timestamps.length === 0;
    timestamps.forEach((item) => {
      const button = document.createElement("button");
      button.className = "va-summary-time";
      button.type = "button";
      button.textContent = item.label;
      button.addEventListener("click", () => seekVideo(item.seconds));
      refs.chatgptTimes.appendChild(button);
    });
  }

  async function requestAnalysisSummary() {
    if (!state.mediaId) return;
    const isCurrent = mediaRequestGuard();
    setBusy(true);
    state.error = "";
    state.notice = "正在请求 SoVoice AI 总结...";
    render();
    try {
      const result = await send(ACTIONS.REQUEST_SUMMARY, {
        mediaId: state.mediaId
      });
      if (!isCurrent()) return;
      state.settings = result.settings || state.settings;
      state.media = result.media || state.media;
      state.analysisSummary = "";
      state.notice = "AI 总结已进入处理队列。";
      state.error = "";
      startPollingIfNeeded({ force: true });
      render();
    } catch (error) {
      if (isCurrent()) showError(error);
    } finally {
      if (isCurrent()) setBusy(false);
    }
  }

  async function previewArtifact(format) {
    if (!state.mediaId) return;
    const isCurrent = mediaRequestGuard();
    const keys = {
      txt: "main_transcript",
      md: "main_transcript",
      srt: "srt"
    };
    const key = keys[String(format || "md").toLowerCase()] || "main_transcript";
    setBusy(true);
    state.error = "";
    state.notice = `正在读取 ${String(format || "").toUpperCase()}...`;
    render();
    try {
      const result = await send(ACTIONS.FETCH_ARTIFACT, {
        mediaId: state.mediaId,
        artifactKey: key
      });
      if (!isCurrent()) return;
      state.artifactText = result.text || "";
      state.artifactLabel = String(format || "md").toUpperCase();
      state.notice = `${state.artifactLabel} 已加载。`;
    } catch (error) {
      if (isCurrent()) showError(error);
    } finally {
      if (isCurrent()) setBusy(false);
    }
  }

  async function copyPackage() {
    if (!state.mediaId) return;
    const isCurrent = mediaRequestGuard();
    setBusy(true);
    state.error = "";
    state.notice = "正在组装复制内容...";
    render();
    try {
      const result = await send(ACTIONS.COPY_MEDIA_PACKAGE, {
        mediaId: state.mediaId,
        format: state.settings?.copyFormat || "md",
        promptId: state.selectedPromptId || state.settings?.selectedPromptId || ""
      });
      if (!isCurrent()) return;
      await writeClipboard(result.text || "");
      if (!isCurrent()) return;
      state.notice = `已复制 ${result.promptName || "Prompt"} + ${String(result.format || "md").toUpperCase()} 字幕。`;
      state.error = "";
      render();
    } catch (error) {
      if (isCurrent()) showError(error);
    } finally {
      if (isCurrent()) setBusy(false);
    }
  }

  async function copyErrorDetail() {
    const failure = state.media?.transcribe?.failure || state.media?.summary?.failure || {};
    const payload = {
      media_id: state.media?.media_id || state.mediaId,
      transcribe_status: state.media?.transcribe?.status || state.media?.status || "",
      summary_status: state.media?.summary?.status || "",
      current_stage: state.media?.transcribe?.current_stage || state.media?.summary?.current_stage || "",
      failure,
    };
    try {
      await writeClipboard(JSON.stringify(payload, null, 2));
      state.notice = "错误详情已复制。";
      state.error = "";
      render();
    } catch (error) {
      showError(error);
    }
  }

  async function writeClipboard(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      return;
    }
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.style.position = "fixed";
    textarea.style.left = "-9999px";
    textarea.style.top = "0";
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();
    const ok = document.execCommand("copy");
    textarea.remove();
    if (!ok) throw new Error("剪贴板写入失败");
  }

  function seekVideo(seconds) {
    const value = Number(seconds);
    const video = document.querySelector("video");
    if (!video || !Number.isFinite(value) || value < 0) {
      state.error = "未找到可跳转的视频播放器。";
      render();
      return false;
    }
    video.currentTime = value;
    video.dispatchEvent(new Event("timeupdate", { bubbles: true }));
    state.notice = `已跳转到 ${formatTimestamp(value)}。`;
    state.error = "";
    render();
    return true;
  }

  function render() {
    if (!refs.panel) return;
    refs.panel.hidden = !state.open;
    refs.subtitle.textContent = state.supported ? compactUrl(state.canonicalUrl) : "当前页面不支持";
    refs.start.disabled = state.loading || !state.supported;
    const transcriptReady = Boolean(state.media?.transcript?.available);
    refs.copy.disabled = state.loading || !transcriptReady;
    refs.retry.hidden = !state.media?.transcribe?.retry_available;
    refs.retry.disabled = state.loading;
    const mediaDetailUrl = String(state.media?.detail_url || "");
    refs.mediaDetail.hidden = !mediaDetailUrl;
    refs.mediaDetail.href = mediaDetailUrl || "#";
    refs.chatgptSave.disabled = state.loading || !transcriptReady || ["queued", "running"].includes(String(state.media?.summary?.status || ""));
    const transcribeFailure = state.media?.transcribe?.failure;
    const summaryFailure = state.media?.summary?.failure;
    refs.copyError.hidden = !transcribeFailure && !summaryFailure;
    refs.copyError.disabled = state.loading;
    renderPromptSelect();

    const status = String(state.media?.status || "");
    const sourceTitle = String(state.media?.title || "");
    const summaryStatus = String(state.media?.summary?.status || "not_requested");
    const statusText = status
      ? `转写 ${status} · 总结 ${summaryStatus}${sourceTitle ? ` · ${sourceTitle}` : ""}`
      : state.notice || "准备就绪。";
    refs.notice.textContent = state.error || statusText;
    refs.notice.classList.toggle("error", !!state.error);

    const shouldShowOffline = !!state.error && state.startupCommand && /unavailable|连接|服务|SoVoice/i.test(state.error);
    refs.offline.hidden = !shouldShowOffline;
    refs.offline.textContent = shouldShowOffline
      ? `本地服务未启动或未连接，先启动：\n${state.startupCommand}`
      : "";

    const failure = transcribeFailure || summaryFailure;
    refs.failure.hidden = !failure;
    refs.failure.textContent = failure
      ? [
          `${summaryFailure ? "总结" : "转写"}失败`,
          `失败阶段: ${failure.stage || "unknown"}`,
          `分类: ${failure.category || "unknown"}`,
          `原因: ${failure.message || "未知错误"}`,
          `建议: ${failure.hint || "查看完整错误后重试。"}`
        ].join("\n")
      : "";

    renderSteps();
    renderArtifacts();
    renderAnalysisSummary();
    renderTimeline();
  }

  function getPromptPresets() {
    return Array.isArray(state.settings?.promptPresets) ? state.settings.promptPresets : [];
  }

  function currentPromptPreset() {
    const presets = getPromptPresets();
    const selected = String(state.selectedPromptId || state.settings?.selectedPromptId || "").trim();
    return presets.find((item) => String(item.id || "") === selected) || presets[0] || null;
  }

  function renderPromptSelect() {
    if (!refs.promptSelect) return;
    const presets = getPromptPresets();
    refs.promptSelect.textContent = "";
    for (const item of presets) {
      const option = document.createElement("option");
      option.value = String(item.id || "");
      option.textContent = String(item.name || "Prompt");
      refs.promptSelect.appendChild(option);
    }
    const selected = state.selectedPromptId || state.settings?.selectedPromptId || presets[0]?.id || "";
    refs.promptSelect.value = selected;
    refs.promptSelect.disabled = presets.length === 0;
  }

  function renderSteps() {
    refs.steps.textContent = "";
    const steps = state.media?.transcribe?.stages || {};
    Object.keys(STEP_LABELS).forEach((step) => {
      const row = document.createElement("div");
      row.className = "va-step";
      row.dataset.status = String(steps[step] || "pending");

      const name = document.createElement("span");
      name.className = "va-step-name";
      name.textContent = STEP_LABELS[step];

      const bar = document.createElement("span");
      bar.className = "va-step-status";
      bar.title = String(steps[step] || "pending");
      bar.setAttribute("aria-hidden", "true");

      const statusText = document.createElement("span");
      statusText.className = "va-step-text";
      statusText.textContent = String(steps[step] || "pending");

      row.setAttribute("aria-label", `${name.textContent}: ${statusText.textContent}`);
      row.append(name, bar, statusText);
      refs.steps.appendChild(row);
    });
  }

  function renderArtifacts() {
    const transcriptReady = Boolean(state.media?.transcript?.available);
    refs.artifacts.hidden = !transcriptReady;
    refs.downloads.textContent = "";
    refs.preview.hidden = !state.artifactText;
    refs.preview.textContent = state.artifactText
      ? `# ${state.artifactLabel}\n\n${state.artifactText}`
      : "";

    if (!transcriptReady) return;
    const urls = state.media?.artifact_urls || {};
    [
      ["txt", "下载 TXT"],
      ["md", "下载 MD"],
      ["srt", "下载 SRT"]
    ].forEach(([key, label]) => {
      const link = document.createElement("a");
      link.className = "va-link";
      link.textContent = label;
      link.href = urls[key] || "#";
      link.target = "_blank";
      link.rel = "noreferrer";
      if (!urls[key]) link.setAttribute("aria-disabled", "true");
      refs.downloads.appendChild(link);
    });
  }

  function renderTimeline() {
    const timelineReady = Boolean(state.media?.transcript?.timeline_available);
    refs.timelineSection.hidden = !timelineReady || state.timeline.length === 0;
    refs.timeline.textContent = "";
    if (!timelineReady || state.timeline.length === 0) return;

    state.timeline.forEach((segment) => {
      const start = Number(segment.start || 0);
      const row = document.createElement("div");
      row.className = "va-time-row";

      const button = document.createElement("button");
      button.className = "va-time";
      button.type = "button";
      button.textContent = formatTimestamp(start);
      button.addEventListener("click", () => seekVideo(start));

      const text = document.createElement("span");
      text.className = "va-time-text";
      text.textContent = String(segment.text || "").trim() || "(空内容)";

      row.append(button, text);
      refs.timeline.appendChild(row);
    });
  }

  function renderAnalysisSummary() {
    const transcriptReady = Boolean(state.media?.transcript?.available);
    refs.chatgptSection.hidden = !transcriptReady;
    if (!transcriptReady) return;

    const saved = String(state.analysisSummary || "").trim();
    refs.chatgptPreview.hidden = !saved;
    refs.chatgptPreview.textContent = saved;
    renderAnalysisTimestamps(saved);
  }

  function formatTimestamp(seconds) {
    const total = Math.max(0, Math.floor(Number(seconds) || 0));
    const hh = Math.floor(total / 3600);
    const mm = Math.floor((total % 3600) / 60);
    const ss = total % 60;
    if (hh > 0) return `${hh}:${String(mm).padStart(2, "0")}:${String(ss).padStart(2, "0")}`;
    return `${mm}:${String(ss).padStart(2, "0")}`;
  }

  function compactUrl(url) {
    const value = String(url || "");
    if (value.length <= 54) return value || "检测当前视频";
    return `${value.slice(0, 28)}...${value.slice(-22)}`;
  }

  init();
})();
