export const ACTIONS = Object.freeze({
  GET_SETTINGS: "GET_SETTINGS",
  GET_CAPABILITIES: "GET_CAPABILITIES",
  START_MEDIA: "START_MEDIA",
  RETRY_MEDIA: "RETRY_MEDIA",
  GET_MEDIA_STATUS: "GET_MEDIA_STATUS",
  FETCH_ARTIFACT: "FETCH_ARTIFACT",
  COPY_MEDIA_PACKAGE: "COPY_MEDIA_PACKAGE",
  REQUEST_SUMMARY: "REQUEST_SUMMARY",
  SAVE_SETTINGS: "SAVE_SETTINGS",
  SEEK_VIDEO: "SEEK_VIDEO"
});

export const STARTUP_COMMAND =
  "cd /path/to/SoVoice && .venv/bin/python3 -m sovoice web --base-dir \"$PWD\" --host 127.0.0.1 --port 8765 --profile mlx_audio_4bit_bf16";

export const DEFAULT_PROMPT_PRESET = [
  "# 视频总结任务",
  "",
  "你将收到一份由本地 ASR 生成的视频字幕稿。请只基于字幕内容总结，不要引入外部信息。",
  "",
  "请输出：",
  "- 5-8 行高密度摘要",
  "- 核心论点和论证结构",
  "- 关键证据或案例，尽量保留时间戳",
  "- 可执行结论或后续问题",
  "",
  "要求：",
  "- 不确定的信息明确标注不确定",
  "- 不要虚构字幕里没有的事实",
  "- 如果字幕显示内容依赖画面但文字不足，请列出缺失点"
].join("\n");

export const DEFAULT_PROMPT_PRESETS = Object.freeze([
  {
    id: "summary",
    name: "通用总结",
    content: DEFAULT_PROMPT_PRESET
  },
  {
    id: "study-notes",
    name: "学习笔记",
    content: [
      "# 学习笔记整理",
      "",
      "请基于字幕生成结构化学习笔记，不要引入字幕外信息。",
      "",
      "请输出：",
      "- 主题和背景",
      "- 关键概念",
      "- 论点/步骤拆解",
      "- 可复习的问题清单",
      "- 值得回看的时间戳"
    ].join("\n")
  },
  {
    id: "action-items",
    name: "行动清单",
    content: [
      "# 行动清单提取",
      "",
      "请从字幕中提取可执行事项和决策依据。",
      "",
      "请输出：",
      "- 结论摘要",
      "- 可执行动作",
      "- 风险和依赖",
      "- 需要进一步确认的问题",
      "- 支撑每个动作的时间戳"
    ].join("\n")
  }
]);

export const DEFAULT_SETTINGS = Object.freeze({
  backendUrl: "http://127.0.0.1:8765",
  copyFormat: "md",
  selectedPromptId: "summary",
  promptPresets: DEFAULT_PROMPT_PRESETS
});

const URL_IN_TEXT_RE = /(https?:\/\/[^\s<>'"]+)/i;
const URL_TRAILING_PUNCT_RE = /[.,;:!?)\]}"']+$/g;
const TIMESTAMP_RE = /(【(?:约 )?((?:\d+:)?\d+:\d{2})】|约[ \t]+((?:\d+:)?\d+:\d{2})|(?<![\d约【\[–—-])((?:\d+:)?\d+:\d{2})(?![\d】\]–—-]))/g;

export function normalizeBackendUrl(value) {
  const raw = String(value || DEFAULT_SETTINGS.backendUrl).trim();
  try {
    const parsed = new URL(raw);
    parsed.hash = "";
    parsed.search = "";
    return parsed.toString().replace(/\/+$/g, "");
  } catch (_) {
    return DEFAULT_SETTINGS.backendUrl;
  }
}

export function extractHttpUrl(text) {
  const raw = String(text || "").trim();
  if (!raw) return "";
  const match = raw.match(URL_IN_TEXT_RE);
  if (match && match[1]) return match[1].replace(URL_TRAILING_PUNCT_RE, "");
  return raw.replace(URL_TRAILING_PUNCT_RE, "");
}

export function normalizeMediaUrl(value) {
  const extracted = extractHttpUrl(value);
  if (!extracted) return "";

  let parsed;
  try {
    parsed = new URL(extracted);
  } catch (_) {
    return extracted;
  }

  parsed.hash = "";
  const host = parsed.hostname.toLowerCase().replace(/^www\./, "");

  if (host === "youtu.be") {
    const videoId = parsed.pathname.split("/").filter(Boolean)[0] || "";
    if (!videoId) return extracted;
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

export function isSupportedMediaUrl(value) {
  const normalized = normalizeMediaUrl(value);
  try {
    const parsed = new URL(normalized);
    const host = parsed.hostname.toLowerCase();
    if (host === "youtu.be") return true;
    if (host === "www.youtube.com" && parsed.pathname === "/watch" && parsed.searchParams.get("v")) {
      return true;
    }
    if ((host === "youtube.com" || host.endsWith(".youtube.com")) && parsed.pathname.startsWith("/shorts/")) {
      return true;
    }
    return (host === "bilibili.com" || host.endsWith(".bilibili.com"))
      && /\/video\/((?:BV|bv)[A-Za-z0-9]+|(?:av|AV)\d+)/.test(parsed.pathname);
  } catch (_) {
    return false;
  }
}

export function artifactKeyForFormat(format) {
  const key = String(format || "").trim().toLowerCase();
  if (key === "txt" || key === "text" || key === "md") return "main_transcript";
  if (key === "srt") return "srt";
  return "main_transcript";
}

export function normalizeCopyFormat(format) {
  const key = String(format || "").trim().toLowerCase();
  return ["txt", "md", "srt"].includes(key) ? key : DEFAULT_SETTINGS.copyFormat;
}

export function normalizePromptPresets(value) {
  const rawItems = Array.isArray(value) ? value : [];
  const items = rawItems
    .map((item, index) => ({
      id: String(item?.id || `prompt-${index + 1}`).trim(),
      name: String(item?.name || `Prompt ${index + 1}`).trim(),
      content: String(item?.content || "").trim()
    }))
    .filter((item) => item.id && item.name && item.content);

  if (items.length > 0) {
    return dedupePromptPresets(items);
  }
  return [...DEFAULT_PROMPT_PRESETS];
}

export function resolvePromptPreset(settings, promptId = "") {
  const presets = normalizePromptPresets(settings?.promptPresets);
  const selected = String(promptId || settings?.selectedPromptId || "").trim();
  return presets.find((item) => item.id === selected) || presets[0];
}

function dedupePromptPresets(items) {
  const seen = new Set();
  return items.map((item, index) => {
    let id = item.id || `prompt-${index + 1}`;
    if (seen.has(id)) id = `${id}-${index + 1}`;
    seen.add(id);
    return { ...item, id };
  });
}

export function formatDuration(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value <= 0) return "unknown";
  const total = Math.round(value);
  const hh = Math.floor(total / 3600);
  const mm = Math.floor((total % 3600) / 60);
  const ss = total % 60;
  if (hh > 0) return `${hh}:${String(mm).padStart(2, "0")}:${String(ss).padStart(2, "0")}`;
  return `${mm}:${String(ss).padStart(2, "0")}`;
}

export function timestampToSeconds(value) {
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

export function extractTimestampRefs(text) {
  const refs = [];
  const seen = new Set();
  const input = String(text || "");
  for (const match of input.matchAll(TIMESTAMP_RE)) {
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

export function buildPromptPackage({ promptPreset, media, artifactText, format }) {
  const safeMedia = media || {};
  const sourceUrl = String(safeMedia.normalized_url || "").trim();
  const title = String(safeMedia.title || sourceUrl || "Untitled").trim();
  const durationText = formatDuration(safeMedia.duration_seconds);
  const normalizedFormat = normalizeCopyFormat(format).toUpperCase();
  const prompt = interpolatePrompt(extractMarkdownPromptBody(String(promptPreset || DEFAULT_PROMPT_PRESET)), {
    source_title: title,
    title,
    source_url: sourceUrl,
    url: sourceUrl,
    duration_text: durationText,
    format: normalizedFormat
  }).trim();
  return applyTranscriptToPrompt(prompt, String(artifactText || "").trim() || "(空字幕)");
}

function extractMarkdownPromptBody(template) {
  const match = String(template || "").match(/```markdown[^\S\r\n]*(?:\r?\n)?([\s\S]*?)```/i);
  return (match ? match[1] : template).trim();
}

function applyTranscriptToPrompt(prompt, transcript) {
  const text = String(transcript || "").trim() || "(空字幕)";
  const body = String(prompt || "").trim();
  const marker = "{{字幕}}";
  const index = body.lastIndexOf(marker);
  if (index !== -1) {
    return `${body.slice(0, index + 2)}${text}${body.slice(index + marker.length - 2)}`;
  }
  return [body, "", "字幕如下：", text].join("\n").trim();
}

function interpolatePrompt(template, values) {
  return String(template || "").replace(/\{([a-zA-Z0-9_]+)\}/g, (match, name) => {
    if (Object.prototype.hasOwnProperty.call(values, name)) {
      return String(values[name] ?? "");
    }
    return match;
  });
}
