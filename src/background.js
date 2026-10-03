import {
  ACTIONS,
  DEFAULT_SETTINGS,
  STARTUP_COMMAND,
  artifactKeyForFormat,
  buildPromptPackage,
  isSupportedMediaUrl,
  normalizeBackendUrl,
  normalizeCopyFormat,
  normalizeMediaUrl,
  normalizePromptPresets,
  resolvePromptPreset
} from "./shared.js";

class AssistantError extends Error {
  constructor(message, { code = "ERROR", detail = "", status = 0 } = {}) {
    super(message);
    this.name = "AssistantError";
    this.code = code;
    this.detail = detail;
    this.status = status;
  }
}

function storageAreaGet(area) {
  return new Promise((resolve, reject) => {
    area.get(null, (items) => {
      const runtimeError = chrome.runtime.lastError;
      if (runtimeError) {
        reject(new Error(runtimeError.message || "Extension storage error"));
        return;
      }
      resolve(items || {});
    });
  });
}

function storageAreaSet(area, items) {
  return new Promise((resolve, reject) => {
    area.set(items, () => {
      const runtimeError = chrome.runtime.lastError;
      if (runtimeError) {
        reject(new Error(runtimeError.message || "Extension storage error"));
        return;
      }
      resolve();
    });
  });
}

async function storageGet() {
  const synced = await storageAreaGet(chrome.storage.sync);
  const local = chrome.storage.local ? await storageAreaGet(chrome.storage.local) : {};
  return { ...synced, ...local };
}

function storageSet(items) {
  return storageAreaSet(chrome.storage.local || chrome.storage.sync, items);
}

function normalizeSettings(raw) {
  const promptPresets = normalizePromptPresets(raw?.promptPresets);
  const selectedPrompt = resolvePromptPreset(
    { promptPresets, selectedPromptId: raw?.selectedPromptId }
  );
  return {
    backendUrl: normalizeBackendUrl(raw?.backendUrl),
    copyFormat: normalizeCopyFormat(raw?.copyFormat),
    selectedPromptId: selectedPrompt.id,
    promptPresets
  };
}

function applyPromptPayload(settings, payload) {
  const promptPresets = normalizePromptPresets(payload?.promptPresets);
  const selectedPrompt = resolvePromptPreset({
    promptPresets,
    selectedPromptId: payload?.selectedPromptId
  });
  return {
    ...settings,
    selectedPromptId: selectedPrompt.id,
    promptPresets
  };
}

async function fetchPromptPresets(settings) {
  const response = await fetch(apiUrl(settings, "/api/prompt-presets"), {
    cache: "no-store",
    signal: AbortSignal.timeout(5000)
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

async function getSettings() {
  const raw = await storageGet();
  let settings = normalizeSettings(raw);
  try {
    settings = applyPromptPayload(settings, await fetchPromptPresets(settings));
    await storageSet(settings);
  } catch (_) {
    // Keep local extension prompts when the backend is offline.
  }
  return settings;
}

async function saveSettings(raw) {
  const current = normalizeSettings(await storageGet());
  const settings = normalizeSettings({
    ...current,
    ...(raw || {}),
    promptPresets: current.promptPresets,
    selectedPromptId: raw?.selectedPromptId || current.selectedPromptId
  });
  await storageSet(settings);
  return settings;
}

function apiUrl(settings, path) {
  const base = normalizeBackendUrl(settings.backendUrl);
  const suffix = String(path || "").startsWith("/") ? String(path) : `/${path}`;
  return `${base}${suffix}`;
}

async function apiFetch(settings, path, options = {}) {
  const url = apiUrl(settings, path);
  let response;
  try {
    response = await fetch(url, {
      cache: "no-store",
      ...options,
      headers: {
        ...(options.headers || {})
      }
    });
  } catch (error) {
    throw new AssistantError("SoVoice local service is unavailable.", {
      code: "OFFLINE",
      detail: error instanceof Error ? error.message : String(error)
    });
  }

  if (!response.ok) {
    let detail = `HTTP ${response.status}`;
    try {
      const payload = await response.json();
      detail = String(payload.detail || payload.error || detail);
    } catch (_) {
      try {
        detail = (await response.text()) || detail;
      } catch (_) {
        // Keep the HTTP fallback.
      }
    }
    throw new AssistantError(detail, {
      code: "HTTP_ERROR",
      status: response.status,
      detail
    });
  }

  return response;
}

async function apiJson(settings, path, options = {}) {
  const response = await apiFetch(settings, path, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {})
    }
  });
  return response.json();
}

async function apiText(settings, path) {
  const response = await apiFetch(settings, path);
  return response.text();
}

function workflowStatus(value) {
  const raw = String(value || "not_requested");
  if (["waiting_transcript", "waiting_classification", "generation_queued"].includes(raw)) return "queued";
  if (["leased", "processing"].includes(raw)) return "running";
  return raw;
}

function summaryMarkdown(summary) {
  return String(summary?.summary || "");
}

function selectDisplayedSummary(detail) {
  const summaries = Array.isArray(detail?.summaries) ? detail.summaries : [];
  const boundSummaryId = String(
    detail?.displayed_transcript_version?.bound_summary_id || ""
  );
  if (boundSummaryId) {
    return summaries.find(
      (summary) => String(summary?.summary_id || "") === boundSummaryId
    ) || null;
  }
  return [...summaries].reverse().find(
    (summary) => summary?.is_current === true && summary?.summary_kind === "retelling"
  ) || [...summaries].reverse().find((summary) => summary?.is_current === true) || null;
}

function mediaView(settings, detail) {
  const media = detail?.media;
  if (!media?.media_id) {
    throw new AssistantError("Hub response has no media entry.", { code: "BAD_RESPONSE" });
  }
  const stages = Array.isArray(detail.stages) ? detail.stages : [];
  const statuses = media.target_statuses || {};
  const latestFailed = [...stages].reverse().find((stage) => stage?.status === "failed");
  const activeStage = [...stages].reverse().find((stage) =>
    ["queued", "leased", "processing"].includes(String(stage?.status || ""))
  );
  const artifactKinds = new Set(Array.isArray(media.artifact_kinds) ? media.artifact_kinds : []);
  const currentSummary = selectDisplayedSummary(detail);
  const stageStatuses = Object.fromEntries(
    stages.map((stage) => [String(stage?.kind || ""), workflowStatus(stage?.status)])
  );
  const encodedId = encodeURIComponent(media.media_id);
  const failure = latestFailed ? {
    category: latestFailed.error_code || "processing_failed",
    stage: latestFailed.kind,
    message: latestFailed.error_message || "处理失败",
    retryable: latestFailed.retryable === true
  } : null;
  return {
    ...media,
    status: workflowStatus(statuses.transcribe || media.status),
    current_stage: activeStage?.kind || null,
    artifact_urls: {
      txt: apiUrl(settings, `/api/media/${encodedId}/artifacts/main_transcript`),
      md: apiUrl(settings, `/api/media/${encodedId}/artifacts/main_transcript`),
      srt: apiUrl(settings, `/api/media/${encodedId}/artifacts/srt`)
    },
    detail_url: apiUrl(settings, `/?media_id=${encodedId}`),
    transcribe: {
      status: workflowStatus(statuses.transcribe),
      current_stage: activeStage?.kind || null,
      failure,
      retry_available: media.retry_available === true,
      stages: stageStatuses
    },
    transcript: {
      available: artifactKinds.has("main_transcript"),
      timeline_available: Array.isArray(detail.transcript_segments) && detail.transcript_segments.length > 0,
      language: media.subtitle_language || "auto"
    },
    summary: {
      status: workflowStatus(statuses.summarize),
      available: currentSummary !== null,
      failure: statuses.summarize === "failed" ? failure : null,
      retry_available: media.retry_available === true,
      stages: stageStatuses
    },
    transcript_segments: Array.isArray(detail.transcript_segments)
      ? detail.transcript_segments.map((segment) => ({
          start: Number(segment.start_ms || 0) / 1000,
          end: Number(segment.end_ms || 0) / 1000,
          text: String(segment.text || "")
        }))
      : [],
    current_summary_markdown: currentSummary ? summaryMarkdown(currentSummary) : ""
  };
}

async function getMediaStatus(mediaId) {
  const settings = await getSettings();
  const detail = await apiJson(settings, `/api/media/${encodeURIComponent(mediaId)}`);
  return {
    settings,
    media: mediaView(settings, detail)
  };
}

async function getCapabilities() {
  const settings = await getSettings();
  return {
    settings,
    capabilities: await apiJson(settings, "/api/capabilities")
  };
}

async function startMedia(rawUrl) {
  const settings = await getSettings();
  const url = normalizeMediaUrl(rawUrl);
  if (!isSupportedMediaUrl(url)) {
    throw new AssistantError("Current page is not a supported YouTube or Bilibili video.", {
      code: "UNSUPPORTED_URL"
    });
  }

  const created = await apiJson(settings, "/api/media", {
    method: "POST",
    body: JSON.stringify({
      url,
      discovery: {
        kind: "manual",
        id: "browser-extension",
        label: "浏览器扩展"
      }
    })
  });
  const mediaId = String(created.media?.media_id || "");
  const detail = await apiJson(settings, `/api/media/${encodeURIComponent(mediaId)}`);
  return {
    settings,
    reused: Boolean(created.reused),
    media: mediaView(settings, detail)
  };
}

async function retryMedia(mediaId) {
  const settings = await getSettings();
  await apiJson(settings, `/api/media/${encodeURIComponent(mediaId)}/retry`, {
    method: "POST",
    body: JSON.stringify({})
  });
  const detail = await apiJson(settings, `/api/media/${encodeURIComponent(mediaId)}`);
  return {
    settings,
    media: mediaView(settings, detail)
  };
}

async function fetchArtifact(mediaId, artifactKey) {
  const settings = await getSettings();
  const allowed = new Set(["main_transcript", "srt"]);
  const key = String(artifactKey || "").trim();
  if (!allowed.has(key)) {
    throw new AssistantError(`Unsupported artifact: ${key}`, { code: "BAD_ARTIFACT" });
  }
  const text = await apiText(settings, `/api/media/${encodeURIComponent(mediaId)}/artifacts/${encodeURIComponent(key)}`);
  return { settings, artifactKey: key, text };
}

async function requestSummary(mediaId) {
  const settings = await getSettings();
  const result = await apiJson(settings, `/api/media/${encodeURIComponent(mediaId)}/summarize`, {
    method: "POST",
    body: JSON.stringify({})
  });
  const detail = await apiJson(settings, `/api/media/${encodeURIComponent(mediaId)}`);
  return {
    settings,
    result,
    media: mediaView(settings, detail)
  };
}

async function copyMediaPackage(mediaId, format, promptId = "") {
  const settings = await getSettings();
  const copyFormat = normalizeCopyFormat(format || settings.copyFormat);
  const prompt = resolvePromptPreset(settings, promptId);
  const artifactKey = artifactKeyForFormat(copyFormat);
  const detail = await apiJson(settings, `/api/media/${encodeURIComponent(mediaId)}`);
  const artifactText = await apiText(
    settings,
    `/api/media/${encodeURIComponent(mediaId)}/artifacts/${encodeURIComponent(artifactKey)}`
  );
  const media = mediaView(settings, detail);
  return {
    settings,
    artifactKey,
    format: copyFormat,
    text: buildPromptPackage({
      promptPreset: prompt.content,
      media,
      artifactText,
      format: copyFormat
    }),
    promptId: prompt.id,
    promptName: prompt.name
  };
}

function serializeError(error) {
  if (error instanceof AssistantError) {
    return {
      code: error.code,
      message: error.message,
      detail: error.detail,
      status: error.status,
      startupCommand: error.code === "OFFLINE" ? STARTUP_COMMAND : ""
    };
  }
  return {
    code: "ERROR",
    message: error instanceof Error ? error.message : String(error),
    detail: "",
    status: 0,
    startupCommand: ""
  };
}

async function handleMessage(message) {
  const action = String(message?.action || "");
  const payload = message?.payload || {};

  if (action === ACTIONS.GET_SETTINGS) {
    return { settings: await getSettings(), startupCommand: STARTUP_COMMAND };
  }
  if (action === ACTIONS.GET_CAPABILITIES) {
    return getCapabilities();
  }
  if (action === ACTIONS.START_MEDIA) {
    return startMedia(payload.url);
  }
  if (action === ACTIONS.RETRY_MEDIA) {
    return retryMedia(payload.mediaId);
  }
  if (action === ACTIONS.GET_MEDIA_STATUS) {
    return getMediaStatus(payload.mediaId);
  }
  if (action === ACTIONS.FETCH_ARTIFACT) {
    return fetchArtifact(payload.mediaId, payload.artifactKey);
  }
  if (action === ACTIONS.REQUEST_SUMMARY) {
    return requestSummary(payload.mediaId);
  }
  if (action === ACTIONS.COPY_MEDIA_PACKAGE) {
    return copyMediaPackage(payload.mediaId, payload.format, payload.promptId);
  }
  if (action === ACTIONS.SAVE_SETTINGS) {
    return { settings: await saveSettings(payload.settings || {}) };
  }

  throw new AssistantError(`Unknown action: ${action}`, { code: "UNKNOWN_ACTION" });
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  handleMessage(message)
    .then((result) => sendResponse({ ok: true, result }))
    .catch((error) => sendResponse({ ok: false, error: serializeError(error) }));
  return true;
});
