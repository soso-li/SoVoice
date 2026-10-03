import assert from "node:assert/strict";
import vm from "node:vm";
import { readFile, readdir } from "node:fs/promises";
import * as sharedExports from "../src/shared.js";
import {
  DEFAULT_SETTINGS,
  artifactKeyForFormat,
  buildPromptPackage,
  extractHttpUrl,
  extractTimestampRefs,
  isSupportedMediaUrl,
  normalizeMediaUrl,
  normalizePromptPresets,
  resolvePromptPreset,
  timestampToSeconds
} from "../src/shared.js";
import {
  activateMediaSelection,
  buildMediaInboxView,
  clearMediaSelection,
  isCurrentMediaRequest,
  loadBoundMediaTranscript,
  loadMediaTextArtifact,
  loadSelectedMediaDetail,
  mediaContentTypeLabel,
  mediaCardState,
  mediaHue,
  mediaPlatformLabel,
  mediaQueueStatus,
  parseAcceptedUrls,
  refreshMediaState,
  transcriptSegmentAnchorId
} from "../src/sovoice/web/static/media-ui.js";

const manifest = JSON.parse(await readFile(new URL("../manifest.json", import.meta.url), "utf8"));
const background = await readFile(new URL("../src/background.js", import.meta.url), "utf8");
const content = await readFile(new URL("../src/content.js", import.meta.url), "utf8");
const shared = await readFile(new URL("../src/shared.js", import.meta.url), "utf8");
const optionsHtml = await readFile(new URL("../src/options.html", import.meta.url), "utf8");
const optionsJs = await readFile(new URL("../src/options.js", import.meta.url), "utf8");
const browserHarness = await readFile(new URL("./browser_cdp_harness.mjs", import.meta.url), "utf8");
const mediaBrowserJourney = await readFile(new URL("./media_inbox_browser.mjs", import.meta.url), "utf8");
const extensionBrowserJourney = await readFile(new URL("./extension_media_browser.mjs", import.meta.url), "utf8");
const webIndex = await readFile(new URL("../src/sovoice/web/static/index.html", import.meta.url), "utf8");
const webApp = await readFile(new URL("../src/sovoice/web/static/app.js", import.meta.url), "utf8");
const webStyles = await readFile(new URL("../src/sovoice/web/static/styles.css", import.meta.url), "utf8");

// Execute the actual closure functions without booting the application or a live Hub.
function appFunction(source, name) {
  const start = source.search(new RegExp(`^  (?:async )?function ${name}\\(`, 'm'));
  assert.ok(start >= 0, name);
  const end = source.indexOf('\n  }', start);
  return source.slice(start, end + 4);
}

async function checkBoundedUpload() {
  const size = 1200000;
  const reads = [];
  const requests = [];
  const file = {
    name: 'synthetic.wav', size,
    arrayBuffer() { throw new Error('must not read the entire file'); },
    slice(start, end) {
      reads.push([start, end]);
      return { arrayBuffer: async () => new ArrayBuffer(end - start) };
    },
  };
  const context = vm.createContext({
    document: { querySelector: () => ({}) }, crypto: { subtle: {} },
    setRunButtonsDisabled() {}, setStatus() {},
    sha256Hex: async () => '0'.repeat(64), arrayBufferBase64: () => 'chunk',
    postJson: async (url, payload) => {
      requests.push({ url, payload });
      return { upload: { session_id: 'upload-test' }, media: { media_id: 'media-test' } };
    },
    loadMedia: async () => {}, selectMedia: async () => {},
  });
  vm.runInContext(appFunction(webApp, 'uploadLocalMedia'), context);
  assert.equal(await context.uploadLocalMedia(file), true);
  assert.equal(requests[0].payload.total_size, size);
  assert.deepEqual(reads, [[0, 524288], [524288, 1048576], [1048576, size]]);
  assert.equal(requests.at(-1).url.endsWith('/finalize'), true);
}
await checkBoundedUpload();

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

async function checkSummaryRenderRace() {
  const a = deferred();
  const b = deferred();
  const nodes = new Map();
  const state = { selectedMediaId: 'A', selectedMediaDetail: {}, mediaDetailGeneration: 1, selectedView: 'chatgpt' };
  const context = vm.createContext({
    state, isCurrentMediaRequest,
    document: { querySelector: (selector) => {
      if (!nodes.has(selector)) nodes.set(selector, { classList: { toggle() {} } });
      return nodes.get(selector);
    } },
    resolveArtifactKey: () => 'chatgpt_summary', fetchArtifactText: (id) => id === 'A' ? a.promise : b.promise,
    setChatGptStatus() {}, renderSummaryNarrations() {},
    renderSummaryPreview: (node, text) => { node.textContent = text; },
    canSummarizeMedia: () => true, renderSummaryEmptyState() {}, ACTIVE_SUMMARY_STATUSES: new Set(),
  });
  if (webApp.includes('function mediaRenderGuard(')) vm.runInContext(appFunction(webApp, 'mediaRenderGuard'), context);
  vm.runInContext(appFunction(webApp, 'renderChatGptPanel'), context);
  const first = context.renderChatGptPanel({ artifacts: {} });
  state.selectedMediaId = 'B'; state.mediaDetailGeneration += 1; state.selectedMediaDetail = {};
  const second = context.renderChatGptPanel({ artifacts: {} });
  b.resolve('summary B'); await second;
  a.resolve('summary A'); await first;
  assert.equal(state.selectedArtifactText, 'summary B');
  assert.equal(nodes.get('#media-summary-preview').textContent, 'summary B');
}
await checkSummaryRenderRace();

async function checkExtensionNavigationRace() {
  const reply = deferred();
  const state = { lastLocation: 'https://www.youtube.com/watch?v=A', canonicalUrl: 'A', supported: true, mediaId: '', mediaGeneration: 0 };
  const window = { location: { href: state.lastLocation } };
  const context = vm.createContext({
    state, window, isSupportedPage: () => true, normalizeMediaUrl: (url) => url.split('v=')[1],
    render() {}, stopPolling() {}, setBusy: (busy) => { state.loading = busy; },
    send: () => reply.promise, ACTIONS: { START_MEDIA: 'start' },
    loadStatus: async () => {}, startPollingIfNeeded() {}, showError(error) { throw error; },
  });
  for (const name of ['refreshPageState', 'checkLocationChange', 'startMedia']) {
    vm.runInContext(appFunction(content, name), context);
  }
  if (content.includes('function mediaRequestGuard(')) vm.runInContext(appFunction(content, 'mediaRequestGuard'), context);
  const pending = context.startMedia();
  window.location.href = 'https://www.youtube.com/watch?v=B';
  context.checkLocationChange();
  reply.resolve({ media: { media_id: 'A' } }); await pending;
  assert.equal(state.canonicalUrl, 'B');
  assert.equal(state.mediaId, '');
  assert.equal(state.loading, false);
}
await checkExtensionNavigationRace();

async function checkExtensionStaleResults() {
  for (const name of ['retryMedia', 'loadStatus', 'requestAnalysisSummary', 'previewArtifact', 'copyPackage']) {
    const reply = deferred();
    const state = { canonicalUrl: 'A', mediaId: 'A', mediaGeneration: 1, media: { media_id: 'A' }, timeline: [] };
    const window = { location: { href: 'A' } };
    let copied = false;
    let requests = 0;
    const context = vm.createContext({
      state, window, normalizeMediaUrl: (url) => url,
      render() {}, setBusy: (busy) => { state.loading = busy; },
      send: () => { requests += 1; return reply.promise; }, ACTIONS: {},
      startPollingIfNeeded() {}, loadTimeline() {}, loadAnalysisSummary() {},
      writeClipboard: async () => { copied = true; }, showError(error) { throw error; },
    });
    for (const fn of ['mediaRequestGuard', name]) vm.runInContext(appFunction(content, fn), context);
    const pending = context[name]();
    if (name === 'loadStatus') {
      await context.loadStatus();
      assert.equal(requests, 1, 'status requests must not overlap');
    }
    // Even before the navigation timer runs, the current location invalidates A.
    window.location.href = 'B';
    reply.resolve({ media: { media_id: 'stale' }, text: 'stale' }); await pending;
    assert.equal(state.media.media_id, 'A', name);
    assert.equal(state.artifactText, undefined, name);
    assert.equal(copied, false, name);
  }
}
await checkExtensionStaleResults();

async function checkUploadCleanup() {
  for (const failAt of ['chunks', 'finalize', 'refresh', 'cleanup']) {
    const deleted = [];
    const controls = {};
    const context = vm.createContext({
      document: { querySelector: () => controls }, crypto: { subtle: {} },
      setRunButtonsDisabled() {}, setStatus() {},
      sha256Hex: async () => '0'.repeat(64), arrayBufferBase64: () => 'chunk',
      postJson: async (url) => {
        if (url.endsWith(`/${failAt}`) || (failAt === 'cleanup' && url.endsWith('/chunks'))) throw new Error('injected failure');
        return { upload: { session_id: 'upload-test' }, media: { media_id: 'media-test' } };
      },
      deleteJson: async (url) => { deleted.push(url); if (failAt === 'cleanup') throw new Error('offline'); },
      loadMedia: async () => { if (failAt === 'refresh') throw new Error('refresh failed'); }, selectMedia: async () => {},
    });
    vm.runInContext(appFunction(webApp, 'uploadLocalMedia'), context);
    assert.equal(await context.uploadLocalMedia({ name: 'test.wav', size: 1, slice: () => ({ arrayBuffer: async () => new ArrayBuffer(1) }) }), false);
    assert.deepEqual(deleted, failAt === 'refresh' ? [] : ['/api/relay/uploads/upload-test'], failAt);
    assert.equal(controls.disabled, false, failAt);
  }
}
await checkUploadCleanup();

assert.ok(!webApp.includes("loadBaseStreamVad()"));

assert.deepEqual(
  parseAcceptedUrls(
    [
      "YouTube https://www.youtube.com/live/abc123?feature=share",
      "Bilibili b23.tv/known-video",
      "unsupported https://example.com/video/abc123"
    ].join("\n")
  ),
  [
    "https://www.youtube.com/live/abc123?feature=share",
    "https://b23.tv/known-video",
    "https://example.com/video/abc123"
  ]
);
assert.deepEqual(
  parseAcceptedUrls("https://example.com/video/abc123"),
  ["https://example.com/video/abc123"]
);

const mediaState = {
  selectedMediaId: "A",
  selectedMediaDetail: { media: { media_id: "A" } },
  mediaDetailGeneration: 7
};
assert.equal(isCurrentMediaRequest(mediaState, 7, "A"), true);
clearMediaSelection(mediaState);
assert.equal(mediaState.selectedMediaId, "");
assert.equal(mediaState.selectedMediaDetail, null);
assert.equal(mediaState.mediaDetailGeneration, 8);
assert.equal(isCurrentMediaRequest(mediaState, 7, "A"), false);

const pendingMediaResponses = new Map();
mediaState.selectedMediaId = "A";
const loadDetail = (mediaId) => loadSelectedMediaDetail({
  state: mediaState,
  mediaId,
  fetchDetail: (id) => new Promise((resolve) => pendingMediaResponses.set(id, resolve)),
  renderDetail: async () => {},
  showError: () => {}
});
const firstDetail = loadDetail("A");
mediaState.selectedMediaId = "B";
const secondDetail = loadDetail("B");
pendingMediaResponses.get("B")({
  ok: true,
  json: async () => ({ media: { media_id: "B" } })
});
await secondDetail;
pendingMediaResponses.get("A")({
  ok: true,
  json: async () => ({ media: { media_id: "A" } })
});
await firstDetail;
assert.equal(mediaState.selectedMediaDetail.media.media_id, "B");

const slowDetailState = {
  selectedMediaId: "slow-media",
  selectedMediaDetail: null,
  mediaDetailGeneration: 0,
  mediaDetailLoadingId: "",
  mediaDetailLoadingGeneration: 0
};
let slowDetailFetchCount = 0;
let slowDetailRenderCount = 0;
let finishSlowRender;
const loadSlowDetail = () => loadSelectedMediaDetail({
  state: slowDetailState,
  mediaId: "slow-media",
  fetchDetail: async () => {
    slowDetailFetchCount += 1;
    return {
      ok: true,
      json: async () => ({ media: { media_id: "slow-media" } })
    };
  },
  renderDetail: async () => {
    slowDetailRenderCount += 1;
    if (slowDetailRenderCount === 1) {
      await new Promise((resolve) => {
        finishSlowRender = resolve;
      });
    }
  },
  showError: () => {}
});
const slowDetail = loadSlowDetail();
while (slowDetailRenderCount === 0) await Promise.resolve();
const slowGeneration = slowDetailState.mediaDetailGeneration;
await loadSlowDetail();
assert.equal(slowDetailFetchCount, 1);
assert.equal(slowDetailState.mediaDetailGeneration, slowGeneration);
finishSlowRender();
await slowDetail;

const heartbeatDetailState = {
  selectedMediaId: "heartbeat-media",
  selectedMediaDetail: null,
  mediaDetailGeneration: 0,
  mediaDetailLoadingId: "",
  mediaDetailLoadingGeneration: 0
};
let heartbeatDetail = {
  media: { media_id: "heartbeat-media", status: "processing" },
  stages: [{
    status: "leased",
    updated_at: "2026-07-24T03:17:31Z",
    expires_at: "2026-07-24T03:18:31Z"
  }]
};
let heartbeatRenderCount = 0;
const loadHeartbeatDetail = () => loadSelectedMediaDetail({
  state: heartbeatDetailState,
  mediaId: "heartbeat-media",
  fetchDetail: async () => ({
    ok: true,
    json: async () => structuredClone(heartbeatDetail)
  }),
  renderDetail: async () => {
    heartbeatRenderCount += 1;
  },
  showError: () => {}
});
await loadHeartbeatDetail();
heartbeatDetail.stages[0].updated_at = "2026-07-24T03:17:36Z";
heartbeatDetail.stages[0].expires_at = "2026-07-24T03:18:36Z";
await loadHeartbeatDetail();
assert.equal(heartbeatRenderCount, 1);
assert.equal(
  heartbeatDetailState.selectedMediaDetail.stages[0].updated_at,
  "2026-07-24T03:17:36Z"
);
heartbeatDetail.stages[0].status = "completed";
await loadHeartbeatDetail();
assert.equal(heartbeatRenderCount, 2);

const navigationState = {
  currentPage: "rss",
  selectedMediaId: "old-media",
  selectedMediaDetail: { media: { media_id: "old-media" } },
  mediaDetailGeneration: 0,
  mediaItems: []
};
activateMediaSelection(navigationState, "media-1");
assert.equal(navigationState.selectedMediaId, "media-1");
activateMediaSelection(navigationState, "media-2");
assert.equal(navigationState.selectedMediaId, "media-2");

const transcriptState = {
  selectedMediaId: "B",
  selectedMediaDetail: { media: { media_id: "B" } },
  mediaDetailGeneration: 1
};
const artifactResponses = [];
let renderedTranscript = "current";
const loadTranscript = (generation) => loadMediaTextArtifact({
  state: transcriptState,
  generation,
  mediaId: "B",
  detail: transcriptState.selectedMediaDetail,
  fetchArtifact: () => new Promise((resolve) => artifactResponses.push(resolve)),
  showLoading: () => {
    renderedTranscript = "loading";
  },
  showArtifact: (text) => {
    renderedTranscript = text;
  },
  showError: () => {}
});
const staleTranscript = loadTranscript(1);
assert.equal(renderedTranscript, "loading");
transcriptState.mediaDetailGeneration = 2;
artifactResponses[0]({ ok: true, text: async () => "stale transcript" });
await staleTranscript;
assert.equal(renderedTranscript, "loading");

const currentTranscript = loadTranscript(2);
artifactResponses[1]({ ok: true, text: async () => "current transcript" });
await currentTranscript;
assert.equal(renderedTranscript, "current transcript");

let boundTranscriptSegments = [];
let transcriptArtifactFallbacks = 0;
await loadBoundMediaTranscript({
  detail: {
    transcript_segments: [
      { segment_id: "segment-1", start_ms: 0, text: "bound V1 transcript" }
    ]
  },
  showSegments: (segments) => {
    boundTranscriptSegments = segments;
  },
  loadArtifact: async () => {
    transcriptArtifactFallbacks += 1;
  }
});
assert.equal(boundTranscriptSegments[0].text, "bound V1 transcript");
assert.equal(transcriptArtifactFallbacks, 0);
assert.equal(
  `#${transcriptSegmentAnchorId(boundTranscriptSegments[0])}`,
  "#transcript-segment-1"
);
assert.ok(!webApp.includes("currentSummary.claims"));
assert.ok(!background.includes("summary?.claims"));

const selectDisplayedSummaryStart = background.indexOf("function selectDisplayedSummary");
const selectDisplayedSummaryEnd = background.indexOf("\nfunction mediaView", selectDisplayedSummaryStart);
assert.notEqual(selectDisplayedSummaryStart, -1);
assert.notEqual(selectDisplayedSummaryEnd, -1);
const selectDisplayedSummary = Function(
  `${background.slice(selectDisplayedSummaryStart, selectDisplayedSummaryEnd)}\nreturn selectDisplayedSummary;`
)();
const extensionBoundSummary = selectDisplayedSummary({
  displayed_transcript_version: { bound_summary_id: "summary-retelling" },
  summaries: [
    {
      summary_id: "summary-retelling",
      summary_kind: "retelling",
      is_current: true,
      summary: "Bound retelling"
    },
    {
      summary_id: "summary-newer",
      summary_kind: "summary",
      is_current: true,
      summary: "Newer ordinary summary"
    }
  ]
});
assert.equal(extensionBoundSummary.summary_id, "summary-retelling");
assert.equal(
  selectDisplayedSummary({
    displayed_transcript_version: { bound_summary_id: "missing-summary" },
    summaries: [{ summary_id: "summary-newer", is_current: true }]
  }),
  null
);

await loadBoundMediaTranscript({
  detail: { transcript_segments: [] },
  showSegments: () => {
    throw new Error("empty transcript segments must use artifact fallback");
  },
  loadArtifact: async () => {
    transcriptArtifactFallbacks += 1;
  }
});
assert.equal(transcriptArtifactFallbacks, 1);

let boundTranscriptError = null;
let unavailableSegmentRenders = 0;
await loadBoundMediaTranscript({
  detail: {
    displayed_transcript_version: {
      version_id: "transcript-v1",
      version: 1,
      is_current: false,
      bound_summary_id: "summary-v1"
    },
    displayed_transcript_error: {
      code: "artifact_integrity_unavailable",
      detail: "displayed transcript integrity is unavailable"
    },
    transcript_segments: []
  },
  showSegments: () => {
    unavailableSegmentRenders += 1;
  },
  showBoundError: (error) => {
    boundTranscriptError = error;
  },
  loadArtifact: async () => {
    transcriptArtifactFallbacks += 1;
  }
});
assert.equal(boundTranscriptError.code, "artifact_integrity_unavailable");
assert.equal(unavailableSegmentRenders, 0);
assert.equal(transcriptArtifactFallbacks, 1);
assert.ok(webApp.includes("绑定文稿完整性不可用。"));

const inboxState = {
  mediaItems: [],
  mediaListGeneration: 0,
  selectedMediaId: "new-media"
};
const pendingInboxResponses = [];
const loadedMediaDetails = [];
let clearedMediaCount = 0;
const renderedResults = [];
const loadInbox = () => refreshMediaState({
  state: inboxState,
  fetchMedia: () => new Promise((resolve) => pendingInboxResponses.push(resolve)),
  loadDetail: async (mediaId) => loadedMediaDetails.push(mediaId),
  clearMedia: async () => {
    clearedMediaCount += 1;
    inboxState.selectedMediaId = "";
  },
  renderInbox: () => {},
  renderResults: (items) => renderedResults.push(items)
});
const staleInbox = loadInbox();
const currentInbox = loadInbox();
pendingInboxResponses[1]({
  ok: true,
  json: async () => ({ media: [{ media_id: "new-media" }] })
});
await currentInbox;
pendingInboxResponses[0]({ ok: true, json: async () => ({ media: [] }) });
await staleInbox;
assert.deepEqual(inboxState.mediaItems, [{ media_id: "new-media" }]);
assert.equal(inboxState.selectedMediaId, "new-media");
assert.deepEqual(loadedMediaDetails, ["new-media"]);
assert.equal(clearedMediaCount, 0);
assert.deepEqual(renderedResults, [[{ media_id: "new-media" }]]);

assert.deepEqual(mediaQueueStatus("processing"), {
  status: "processing",
  label: "处理中",
  active: true,
  retryDisabled: true
});
assert.deepEqual(mediaQueueStatus("leased"), {
  status: "processing",
  label: "处理中",
  active: true,
  retryDisabled: true
});
assert.equal(mediaQueueStatus("future_internal_state").label, "未知状态");
assert.equal(mediaPlatformLabel("bilibili"), "哔哩哔哩");
assert.equal(mediaPlatformLabel("local_upload"), "本地上传");
assert.equal(mediaContentTypeLabel("study_notes"), "学习笔记");
assert.equal(mediaContentTypeLabel("future_type"), "其他类型");
assert.equal(mediaHue("stable-media"), mediaHue("stable-media"));
assert.notEqual(mediaHue("stable-media"), mediaHue("other-media"));
assert.deepEqual(
  mediaCardState({
    inbox_status: "readable",
    target_statuses: { transcribe: "completed", summarize: "not_requested" }
  }),
  { status: "ready_summary", label: "可生成摘要", active: false, progress: 0 }
);
assert.deepEqual(
  buildMediaInboxView(
    [{
      media_id: "transcript-ready",
      inbox_status: "readable",
      target_statuses: { transcribe: "completed", summarize: "not_requested" }
    }],
    { status: "readable" }
  ).items.map((item) => item.mediaId),
  ["transcript-ready"]
);
assert.deepEqual(
  mediaCardState({
    inbox_status: "readable",
    target_statuses: { transcribe: "completed", summarize: "processing" },
    client_projection: { summary: { current_stage: "analysis_generate" } }
  }),
  { status: "processing", label: "正在生成摘要", active: true, progress: 84 }
);
assert.ok(webApp.includes("media?.target_statuses?.transcribe || media?.status"));
assert.ok(webApp.includes("retryBtn.disabled = mediaQueueStatus("));
assert.ok(!webApp.includes("return status;"));

const inboxView = buildMediaInboxView(
  [
    {
      media_id: "readable-media",
      platform: "youtube",
      content_id: "readable",
      title: "Readable item",
      creator: "Creator One",
      created_at: "2026-07-12T08:00:00+00:00",
      published_at: "2026-07-10T08:00:00+00:00",
      duration_seconds: 75,
      summary_preview: "Readable summary preview",
      inbox_status: "readable",
      target_statuses: { transcribe: "completed", summarize: "not_requested" },
      discoveries: [
        { kind: "subscription", id: "sub-one", label: "Creator One subscription" }
      ],
      retry_available: false,
      attention: null
    },
    {
      media_id: "attention-media",
      platform: "bilibili",
      content_id: "BVattention",
      title: "Needs attention",
      thumbnail_url: "https://i0.hdslb.com/bfs/archive/reliable.jpg",
      creator: "Creator Two",
      published_at: "2026-07-11T08:00:00+00:00",
      inbox_status: "needs_attention",
      target_statuses: { transcribe: "failed", summarize: "not_requested" },
      discoveries: [
        { kind: "watchlater", id: "bilibili:watchlater", label: "Bilibili Watch Later" }
      ],
      retry_available: true,
      attention: {
        reason: "selection_required",
        message: "请选择目标内容",
        retryable: false
      }
    }
  ],
  {
    status: "needs_attention",
    platform: "bilibili",
    creator: "Creator Two",
    subscription: "",
    dateFrom: "2026-07-11",
    dateTo: "2026-07-11"
  }
);
assert.equal(inboxView.totalCount, 2);
assert.equal(inboxView.filteredCount, 1);
assert.equal(inboxView.items[0].mediaId, "attention-media");
assert.equal(
  inboxView.items[0].thumbnailUrl,
  "https://i0.hdslb.com/bfs/archive/reliable.jpg"
);
assert.equal(inboxView.items[0].statusLabel, "需关注");
assert.equal(inboxView.items[0].transcribeLabel, "失败");
assert.equal(inboxView.items[0].summarizeLabel, "未请求");
assert.deepEqual(inboxView.options.platforms, ["bilibili", "youtube"]);
assert.deepEqual(inboxView.options.creators, ["Creator One", "Creator Two"]);
assert.deepEqual(inboxView.options.subscriptions, [
  { id: "sub-one", label: "Creator One subscription" }
]);
const readableInboxItem = buildMediaInboxView([
  {
    media_id: "readable-media",
    platform: "youtube",
    title: "Readable item",
    created_at: "2026-07-12T08:00:00+00:00",
    duration_seconds: 75,
    summary_preview: "Readable summary preview",
  },
]).items[0];
assert.equal(readableInboxItem.createdAt, "2026-07-12T08:00:00+00:00");
assert.equal(readableInboxItem.durationSeconds, 75);
assert.equal(readableInboxItem.summaryPreview, "Readable summary preview");

const completionView = buildMediaInboxView(
  [
    { media_id: "open", inbox_status: "readable" },
    { media_id: "done", inbox_status: "readable", completed_at: "2026-07-20T08:00:00+00:00" }
  ],
  { completion: "incomplete" }
);
assert.deepEqual(completionView.items.map((item) => item.mediaId), ["open"]);
// Completion and processing state filter separately; each switch side and chip carries its count.
const countedView = buildMediaInboxView(
  [
    { media_id: "open-readable", inbox_status: "readable", summary_available: true, target_statuses: { transcribe: "completed", summarize: "completed" } },
    { media_id: "open-attention", inbox_status: "needs_attention" },
    { media_id: "open-processing", inbox_status: "processing", target_statuses: { transcribe: "processing" } },
    { media_id: "done-readable", inbox_status: "readable", summary_available: true, completed_at: "2026-07-20T08:00:00+00:00", target_statuses: { transcribe: "completed", summarize: "completed" } },
  ],
  { completion: "incomplete", status: "needs_attention" }
);
assert.deepEqual(countedView.items.map((item) => item.mediaId), ["open-attention"]);
assert.deepEqual(countedView.counts, {
  completion: { incomplete: 3, completed: 1 },
  status: { "": 3, needs_attention: 1, processing: 1, readable: 1, unprocessed: 0 },
});
assert.deepEqual(
  buildMediaInboxView([
    { media_id: "plain", inbox_status: "readable", summary_available: true, target_statuses: { transcribe: "completed", summarize: "completed" } },
    { media_id: "done", inbox_status: "readable", summary_available: true, completed_at: "2026-07-20T08:00:00+00:00", target_statuses: { transcribe: "completed", summarize: "completed" } },
    { media_id: "done-attention", inbox_status: "needs_attention", completed_at: "2026-07-20T08:00:00+00:00", target_statuses: { transcribe: "failed" } },
    { media_id: "partial", inbox_status: "readable", summary_available: true, target_statuses: { transcribe: "completed", summarize: "completed" }, summary_target_statuses: { chapter: "failed" } },
  ]).items.map((card) => [card.mediaId, card.chipStatus, card.chipLabel]),
  [
    ["plain", "readable", ""],
    ["done", "readable", ""],
    ["done-attention", "needs_attention", "需关注"],
    ["partial", "needs_attention", "部分摘要失败"],
  ],
  "card chips should only name states that still need a look"
);
assert.deepEqual(
  buildMediaInboxView(
    [
      { media_id: "open", inbox_status: "readable" },
      { media_id: "done", inbox_status: "readable", completed_at: "2026-07-20T08:00:00+00:00" }
    ],
    { completion: "completed" }
  ).items.map((item) => item.mediaId),
  ["done"]
);

assert.ok(webIndex.includes('<script type="module" src="/static/app.js"></script>'));
for (const id of [
  "media-filter-status",
  "media-filter-platform",
  "media-filter-creator",
  "media-filter-subscription",
  "media-filter-date-from",
  "media-filter-date-to",
  "media-filter-reset",
  "media-inbox-loading",
  "media-inbox-error",
  "media-inbox-count",
  "media-detail-targets",
  "media-detail-facts",
  "media-detail-analysis-egress-note",
  "media-detail-analysis-provider",
  "media-detail-analysis-model",
  "media-detail-analysis-meta",
  "media-detail-summary",
  "media-detail-stages",
  "media-detail-srt-content",
  "media-detail-attention",
  "media-detail-resolution",
  "media-detail-retry",
  "settings-watchlater-health-status",
  "settings-watchlater-action-status"
]) {
  assert.ok(webIndex.includes(`id="${id}"`), `missing media inbox element ${id}`);
}
assert.ok(webIndex.includes('id="new-summary-btn" href="/" class="rail-main-item active" aria-current="page"'));
assert.ok(webIndex.includes('<span>资料库</span>'));
assert.ok(webIndex.includes('id="rss-nav-btn" href="/?page=rss"'));
assert.ok(webIndex.includes('id="settings-nav-btn" data-settings-nav href="/?page=settings"'));
assert.ok(webApp.includes("buildMediaInboxView"));
assert.ok(webApp.includes("/retry"));
assert.ok(webApp.includes("/complete"));
assert.ok(webIndex.includes('id="media-complete-btn"'));
assert.ok(webIndex.includes('data-media-completion="completed"'));
assert.ok(webIndex.includes('data-media-status="needs_attention"'));
assert.ok(webStyles.includes('body[data-page="desktop"]'));
assert.ok(webStyles.includes('--accent: #e5a00d;'));
assert.ok(webStyles.includes('.media-card-progress'));
assert.ok(webStyles.includes('.media-card-play'));
assert.ok(mediaBrowserJourney.includes('complete-and-next did not persist'));
assert.ok(webApp.includes("const retryAvailable = media.retry_available === true"));
assert.ok(webApp.includes("retry.hidden = !retryAvailable"));
assert.ok(webApp.includes("setWatchlaterHealthStatus"));
assert.ok(webApp.includes("detail.analysis_runs"));
assert.ok(webApp.includes("内容类型："));
assert.ok(webApp.includes("模板 ID："));
assert.ok(webApp.includes("模板版本："));
assert.ok(webApp.includes("detail.displayed_transcript_version"));
assert.ok(webApp.includes("总结绑定文稿：v"));
assert.ok(webApp.includes("summarize.hidden = !hasTranscript;"));
assert.ok(webApp.includes("completed: '重新分析中文总结'"));
assert.ok(webApp.includes("heading.textContent = '中文总结';"));
assert.ok(!webApp.includes("currentSummary.title ||"));
assert.ok(webIndex.includes('aria-describedby="media-detail-analysis-egress-note"'));
assert.ok(webApp.includes("analysisEgressNote.textContent ="));
assert.ok(webApp.includes("分析提供方："));
assert.ok(webApp.includes("分析模型："));
assert.ok(webApp.includes("执行时间："));
assert.ok(webApp.includes("文本外发："));
assert.ok(webApp.includes("媒体外发："));
assert.ok(webApp.includes("总结外发文本仅含冻结模板与由 SRT 转换的带时间戳正文。"));
assert.ok(webApp.includes("/api/analysis/providers"));
assert.ok(webApp.includes("{ provider, model }"));
assert.ok(webApp.includes("item.run_id === currentSummary.run_id"));
assert.ok(webApp.includes("最新分析尝试"));
assert.ok(webApp.includes("音频和视频绝不外发"));
assert.ok(!webApp.includes("analysisEgressNote.innerHTML"));

assert.equal(manifest.manifest_version, 3);
assert.equal(manifest.background.service_worker, "src/background.js");
assert.equal(manifest.background.type, "module");
assert.ok(manifest.host_permissions.some((item) => item.includes("youtube.com")));
assert.ok(manifest.host_permissions.some((item) => item.includes("bilibili.com")));
assert.ok(shared.includes(".venv/bin/python3 -m sovoice web"));

const oldPythonPackage = ["video", "learn"].join("");
for (const text of [background, content, shared]) {
  assert.ok(!text.includes("api.openai.com"));
  assert.ok(!text.includes("anthropic.com"));
  assert.ok(!text.includes("generativelanguage.googleapis.com"));
  assert.ok(!text.includes(oldPythonPackage));
}
assert.ok(background.includes('/api/media'));
assert.ok(background.includes('detail_url'));
assert.ok(webApp.includes('/api/relay/uploads'));
assert.ok(webApp.includes("params.get('media_id')"));
assert.ok(webApp.includes("window.history[replace ? 'replaceState' : 'pushState']"));
assert.ok(webIndex.indexOf('id="queue-toggle"') > webIndex.indexOf('</nav>'));
assert.ok(webIndex.includes('强制本地重转写'));
// The middle column reads title, status overview, then the on-demand panels; attention sits above the tabs.
assert.ok(
  webIndex.indexOf('id="workbench-media-description"')
    < webIndex.indexOf('id="media-result-overview"')
  && webIndex.indexOf('id="media-result-overview"')
    < webIndex.indexOf('class="workbench-panel-toggles"')
  && webIndex.indexOf('class="workbench-panel-toggles"')
    < webIndex.indexOf('class="processing-card"')
  && webIndex.indexOf('id="media-workflow-attention"')
    < webIndex.indexOf('class="detail-tabs"'),
);
assert.ok(content.includes('va-media-detail'));
assert.ok(background.includes('return requestSummary(payload.mediaId)'));
const summaryRequestHandler = content.slice(
  content.indexOf('async function requestAnalysisSummary'),
  content.indexOf('async function previewArtifact'),
);
assert.ok(!summaryRequestHandler.includes('promptId'));
assert.ok(content.includes('【(?:约 )?((?:\\d+:)?\\d+:\\d{2})】'));

assert.equal(
  normalizeMediaUrl("https://www.youtube.com/watch?v=abc123&list=WL&index=7"),
  "https://www.youtube.com/watch?v=abc123"
);
assert.equal(
  normalizeMediaUrl("https://youtu.be/abc123?t=42"),
  "https://www.youtube.com/watch?v=abc123&t=42"
);
assert.equal(
  normalizeMediaUrl("https://www.bilibili.com/video/BV1PubFixtBB/?spm_id_from=333.788&p=2"),
  "https://www.bilibili.com/video/BV1PubFixtBB/?p=2"
);
assert.equal("urlsEquivalent" in sharedExports, false);
assert.ok(isSupportedMediaUrl("https://www.youtube.com/watch?v=abc123"));
assert.ok(isSupportedMediaUrl("https://www.bilibili.com/video/BV1PubFixtBB/"));
assert.ok(isSupportedMediaUrl("https://m.bilibili.com/video/BV1PubFixtBB/"));
assert.equal(isSupportedMediaUrl("https://evil-youtube.com/shorts/abc12345678"), false);
assert.equal(isSupportedMediaUrl("https://notbilibili.com/video/BV1PubFixtBB/"), false);
assert.equal(
  extractHttpUrl("(https://www.youtube.com/watch?v=abc)"),
  "https://www.youtube.com/watch?v=abc",
);
assert.equal(
  extractHttpUrl("链接 https://www.bilibili.com/video/BV1PubFixtBB/]"),
  "https://www.bilibili.com/video/BV1PubFixtBB/",
);
assert.equal(artifactKeyForFormat("md"), "main_transcript");
assert.equal(artifactKeyForFormat("txt"), "main_transcript");
assert.equal(artifactKeyForFormat("srt"), "srt");
assert.equal(timestampToSeconds("00:12"), 12);
assert.equal(timestampToSeconds("1:02:03"), 3723);
assert.equal(timestampToSeconds("【12:30】"), 750);
assert.equal(timestampToSeconds("【约 12:30】"), 750);
assert.equal(timestampToSeconds("123:45"), 7425);
assert.equal(timestampToSeconds("100:00"), 6000);
assert.deepEqual(
  extractTimestampRefs("裸时间 12:30；近似约 12:30；精确【12:30】"),
  [
    { label: "12:30", seconds: 750 },
    { label: "约 12:30", seconds: 750 },
    { label: "【12:30】", seconds: 750 },
  ],
);
assert.deepEqual(
  extractTimestampRefs("精确【12:30】；近似【约 12:30】；裸时间 12:30"),
  [
    { label: "【12:30】", seconds: 750 },
    { label: "【约 12:30】", seconds: 750 },
    { label: "12:30", seconds: 750 },
  ],
);
const contentTimestampHelpers = content.slice(
  content.indexOf('function timestampToSeconds'),
  content.indexOf('function renderAnalysisTimestamps'),
);
const contentTimestampApi = Function(
  `${contentTimestampHelpers}; return { extractTimestampRefs, timelineSupportsSeconds };`,
)();
assert.deepEqual(
  contentTimestampApi.extractTimestampRefs("精确【12:30】；近似【约 12:30】；补充约 13:00；裸时间 12:30"),
  [
    { label: "【12:30】", seconds: 750 },
    { label: "【约 12:30】", seconds: 750 },
    { label: "约 13:00", seconds: 780 },
    { label: "12:30", seconds: 750 },
  ],
);
assert.deepEqual(
  contentTimestampApi.extractTimestampRefs("长视频定位【123:45】，兜底 100:00"),
  [
    { label: "【123:45】", seconds: 7425 },
    { label: "100:00", seconds: 6000 },
  ],
);
assert.equal(
  contentTimestampApi.timelineSupportsSeconds([{ start: 0, end: 20 }], 12),
  true,
);
assert.equal(
  contentTimestampApi.timelineSupportsSeconds([{ start: 0, end: 20 }], 750),
  false,
);
const webTimestampHelpers = webApp.slice(
  webApp.indexOf('function timestampToSeconds'),
  webApp.indexOf('function mediaExtensionFromPath'),
);
const webTimestampApi = Function(
  'state',
  `${webTimestampHelpers}; return { summaryTimestampIsSupported };`,
)({
  selectedMediaDetail: {
    displayed_transcript_version: { version_id: 'transcript-v1' },
    transcript_segments: [{ start_ms: 0, end_ms: 20_000 }],
  },
});
assert.equal(
  webTimestampApi.summaryTimestampIsSupported(12, 'transcript-v1'),
  true,
);
assert.equal(
  webTimestampApi.summaryTimestampIsSupported(12, 'transcript-v2'),
  false,
);
assert.ok(!webIndex.includes('media-summary-timestamps'));
assert.ok(!webIndex.includes('摘要中的时间戳可直接控制左侧播放器。'));
assert.ok(!webApp.includes('renderTimestampChips'));
assert.equal(
  webTimestampApi.summaryTimestampIsSupported(30, 'transcript-v1'),
  false,
);

assert.ok(DEFAULT_SETTINGS.promptPresets.length >= 2);
assert.equal(resolvePromptPreset(DEFAULT_SETTINGS).id, DEFAULT_SETTINGS.selectedPromptId);
assert.equal(normalizePromptPresets([])[0].id, DEFAULT_SETTINGS.promptPresets[0].id);
assert.equal(resolvePromptPreset({
  promptPresets: [{ id: "custom", name: "Custom", content: "custom prompt" }],
  selectedPromptId: "custom"
}).id, "custom");
assert.ok(webIndex.includes("rss-nav-btn"));
assert.ok(webIndex.includes('id="rss-page"'));
assert.ok(webIndex.includes("home-rss-url"));
assert.ok(webIndex.includes("home-rss-feed-url"));
assert.ok(webIndex.includes("home-rss-start-date"));
assert.ok(webIndex.includes('id="home-rss-start-date-field"'));
assert.ok(webIndex.includes('id="mobile-home-nav"'));
assert.ok(webIndex.includes('id="mobile-rss-nav"'));
assert.ok(webIndex.includes('id="mobile-voice-nav"'));
assert.ok(webIndex.includes('id="mobile-library-query"'));
assert.ok(webIndex.includes('data-mobile-detail-view="summary"'));
assert.ok(webIndex.includes('data-mobile-detail-view="standard"'));
assert.ok(webIndex.includes('data-mobile-detail-view="chapter"'));
assert.ok(webIndex.includes('data-mobile-detail-view="transcript"'));
assert.ok(!webIndex.includes('data-mobile-detail-view="mindmap"'));
assert.ok(webIndex.includes('id="home-media-library-file"'));
assert.ok(webApp.includes("/api/rss/subscriptions"));
assert.ok(webApp.includes("field.hidden = startsNow"));
assert.ok(webApp.includes("scrollIntoView({ block: 'start' })"));
assert.ok(webApp.includes("mobileLibraryQuery"));
assert.ok(webApp.includes("mobileDetailReturnPage"));
assert.ok(webApp.includes("navigator.share"));
assert.ok(webApp.includes("image.referrerPolicy = 'no-referrer'"));
assert.ok(!webIndex.includes('class="rail-route-menu"'));
const bilibiliEmbedUrlSource = webApp.slice(
  webApp.indexOf("function bilibiliEmbedUrl"),
  webApp.indexOf("function resolvePlayerSource"),
);
const bilibiliEmbedUrl = Function(`${bilibiliEmbedUrlSource}\nreturn bilibiliEmbedUrl;`)();
const bilibiliPlayerUrl = new URL(bilibiliEmbedUrl({
  bvid: "BV1PubFixtBB",
  cid: "12345",
  page: "2",
}, 42.8));
const bilibiliSeekUrl = new URL(bilibiliEmbedUrl({
  bvid: "BV1PubFixtBB",
  cid: "12345",
  page: "2",
}, 42.8, true));
assert.equal(bilibiliPlayerUrl.origin, "https://player.bilibili.com");
assert.deepEqual(
  Object.fromEntries(bilibiliPlayerUrl.searchParams),
  {
    cid: "12345",
    bvid: "BV1PubFixtBB",
    p: "2",
    t: "42",
    as_wide: "1",
    high_quality: "1",
    danmaku: "0",
    autoplay: "0",
  },
);
assert.equal(bilibiliSeekUrl.searchParams.get("autoplay"), "1");
assert.equal(bilibiliSeekUrl.searchParams.has("muted"), false);
assert.ok(webApp.includes("if (mediaSection) mediaSection.hidden = false;"));
assert.ok(webApp.includes("if (!focused) stopWorkbenchPlayback();"));
assert.ok(webApp.includes("iframe.setAttribute('sandbox', 'allow-same-origin allow-forms allow-scripts')"));
assert.ok(!webApp.includes("allow-top-navigation"));
assert.ok(!webApp.includes("setStatus('未检测到有效 URL。', true);\n      showToast('未检测到有效 URL')"));
const homeImportStart = webIndex.indexOf('class="tab-panel active home-import-panel"');
const homeImportEnd = webIndex.indexOf('</section>\n        </section>', homeImportStart);
const homeStatusIndex = webIndex.indexOf('id="home-status"');
assert.ok(homeImportStart < homeStatusIndex && homeStatusIndex < homeImportEnd);
assert.ok(webApp.includes('window.clearTimeout(showToast.timer)'));
assert.ok(webApp.includes('isError ? 6000 : 2500'));
assert.ok(!webApp.includes('章节摘要已进入处理队列'));
assert.ok(!webApp.includes('转述摘要已进入处理队列'));
assert.ok(!webApp.includes('已加载转述摘要'));
assert.ok(!webStyles.includes('top: calc(62% + 142px)'));
assert.ok(!webStyles.includes('top: calc(22dvh + 128px)'));
assert.ok(webStyles.includes('top: calc(12px + env(safe-area-inset-top))'));
assert.ok(webStyles.includes("[hidden] {\n  display: none !important;"));
assert.ok(webStyles.includes("grid-template-columns: repeat(2, minmax(0, 1fr));\n    overflow-x: visible;"));
assert.ok(webStyles.includes(".mobile-tab-bar"));
assert.ok(webStyles.includes('body[data-app-page="library"] .media-card-thumbnail'));
assert.ok(webStyles.includes(".mobile-detail-tabs"));
assert.ok(webApp.includes("source_url: sourceUrl"));
assert.ok(!webApp.includes("...buildCommonPayload(),\n      source_url: sourceUrl"));
assert.ok(webApp.includes("feedSummary.textContent = '详情';"));
assert.ok(webApp.includes("替换订阅源"));
assert.ok(webApp.includes("高级覆盖订阅源"));
assert.ok(webApp.includes("advanced_feed_override"));
assert.ok(webApp.includes("automatic_feed_resolution_failed"));
assert.ok(webApp.includes("['pause', 'resume']"));
assert.ok(webApp.includes("/${encodeURIComponent(id)}/${action}"));
assert.ok(webApp.includes("sub.creator_name"));
assert.ok(webApp.includes("sub.feed_kind"));
assert.ok(webApp.includes("sub.feed_health"));
assert.ok(webApp.includes("sub.backlog_count"));
const createRssSubscriptionSource = webApp.slice(
  webApp.indexOf("async function createRssSubscription()"),
  webApp.indexOf("async function refreshRssSubscription(id)"),
);
assert.ok(createRssSubscriptionSource.includes("await loadMedia();"));
assert.ok(!createRssSubscriptionSource.includes("await loadJobs();"));
const refreshRssSubscriptionSource = webApp.slice(
  webApp.indexOf("async function refreshRssSubscription(id)"),
  webApp.indexOf("async function deleteRssSubscription(id)"),
);
assert.ok(refreshRssSubscriptionSource.includes("await loadMedia();"));
assert.ok(!refreshRssSubscriptionSource.includes("await loadJobs();"));
assert.ok(webIndex.includes("settings-tab-auto"));
assert.ok(webIndex.includes("settings-watchlater-youtube-playlist-url"));
assert.ok(webIndex.includes("settings-watchlater-youtube-filters-since"));
assert.ok(webIndex.includes("settings-watchlater-bilibili-filters-since"));
assert.ok(webIndex.includes('id="settings-watchlater-youtube-filters-since" type="date"'));
assert.ok(webIndex.includes('id="settings-watchlater-bilibili-filters-since" type="date"'));
assert.ok(webIndex.includes("settings-watchlater-ignore-current-btn"));
assert.ok(webIndex.includes("跳过当前积压"));
assert.ok(webApp.includes("window.confirm"));
assert.ok(webIndex.includes("watchlater-filter-field"));
assert.ok(webIndex.includes("settings-analysis-retelling-enabled"));
assert.ok(!webIndex.includes("settings-analysis-classification-enabled"));
assert.ok(!webIndex.includes("settings-analysis-summary-enabled"));
assert.ok(!webIndex.includes("settings-analysis-classification-platform"));
assert.ok(!webIndex.includes("settings-analysis-classification-model"));
assert.ok(webIndex.includes("settings-analysis-summary-platform"));
assert.ok(webIndex.includes("settings-analysis-provider-list"));
assert.match(webIndex, /id="settings-analysis-summary-model"[^>]*disabled/);
assert.ok(webIndex.includes('id="settings-tab-integrations"'));
assert.ok(webIndex.includes('id="settings-panel-integrations"'));
assert.ok(!webIndex.includes('<details class="settings-reference">'));
assert.ok(webIndex.includes('id="settings-reset-btn" type="button" class="ghost-btn">重置当前页'));
assert.ok(webApp.includes("state.settingsTab === 'prompt'"));
assert.ok(webApp.includes("提示词页已恢复默认模板"));
assert.ok(webApp.includes("analysis: collectAnalysisProviderSettings()"));
assert.ok(webApp.includes("SecretStore 密钥也会删除"));
assert.ok(!webApp.includes("postJson('/api/settings/reset'"));
assert.ok(webApp.includes("function openMediaMenu(button, menu)"));
assert.ok(webStyles.includes("position: fixed;"));
assert.ok(webStyles.includes(".media-detail-card[hidden]"));
assert.ok(webApp.includes("/api/watchlater/refresh"));
assert.ok(webApp.includes("/api/watchlater/ignore-current"));
assert.ok(webApp.includes("/api/media/${encodeURIComponent(mediaId)}/summarize"));
assert.ok(webApp.includes("重新生成转述摘要"));
assert.ok(webApp.includes("/summarize"));
assert.ok(webApp.includes("watchlater.youtube?.filters?.since"));
assert.ok(webApp.includes("watchlater.bilibili?.filters?.since"));
assert.ok(webApp.includes("settings-watchlater-youtube-filters-since"));
assert.ok(webApp.includes("settings-watchlater-bilibili-filters-since"));
assert.ok(webApp.includes("待首次接管"));
assert.ok(webApp.includes("首次按发布时间跳过"));
assert.ok(webApp.includes("自动总结等待自动重试"));
assert.ok(webApp.includes("自动总结需要人工处理"));
assert.ok(webApp.includes("自动总结需要配置"));
assert.ok(webApp.includes("configuration_required"));
assert.ok(webApp.includes("item.retryable === true"));
assert.ok(webApp.includes("item.needs_attention === true"));
const watchlaterCountsStart = webApp.indexOf("function watchlaterSummaryCounts");
const watchlaterCountsEnd = webApp.indexOf("\n  function renderWatchlaterStatus", watchlaterCountsStart);
const watchlaterSummaryCounts = Function(
  `${webApp.slice(watchlaterCountsStart, watchlaterCountsEnd)}\nreturn watchlaterSummaryCounts;`
)();
const watchlaterCounts = watchlaterSummaryCounts(
  {
    summary_intents_total: 102,
    summary_intents_counts: {
      total: 102,
      configuration_required: 1,
      attention_required: 100,
      retryable_failed: 1
    }
  },
  [{ error_message: "visible retry", retryable: true, needs_attention: false }]
);
assert.deepEqual(
  {
    total: watchlaterCounts.total,
    configuration: watchlaterCounts.configuration,
    attention: watchlaterCounts.attention,
    retryable: watchlaterCounts.retryable
  },
  { total: 102, configuration: 1, attention: 100, retryable: 1 }
);
assert.equal(watchlaterCounts.retryableItems[0].error_message, "visible retry");
assert.ok(!webApp.includes("自动总结等待重试"));
assert.ok(webApp.includes("删除并忽略"));
assert.ok(webApp.includes("ignored_count"));
assert.ok(webApp.includes("重试"));
for (const journey of [mediaBrowserJourney, extensionBrowserJourney]) {
  assert.ok(journey.includes("./browser_cdp_harness.mjs"));
  assert.ok(!journey.includes("function devtoolsUrl"));
  assert.ok(!journey.includes("function cdpClient"));
}
assert.ok(browserHarness.includes("export function cdpClient"));
assert.ok(optionsJs.includes("/api/media"));
assert.ok(webIndex.includes("转述摘要"));
assert.ok(!webIndex.includes("job-chatgpt-input"));
assert.ok(!webIndex.includes("粘贴 / 更新 ChatGPT 结果"));
assert.ok(!webIndex.includes("保存 ChatGPT 结果"));
assert.ok(!webApp.includes("job-chatgpt-input"));
assert.ok(!webApp.includes("ChatGPT 结果不能为空"));
const summaryRenderer = await readFile(new URL('../src/sovoice/web/static/summary-markdown.js', import.meta.url), 'utf8');
assert.ok(webApp.includes("import './summary-markdown.js'"));
assert.ok(webApp.includes("globalThis.SoVoiceMarkdown.render"));
for (const marker of ['appendSummaryInline', 'safeSummaryLinkUrl', 'summary-code-block', 'summary-quote', 'summary-list', 'summary-table', 'parseMarkdownTableRow']) {
  assert.ok(summaryRenderer.includes(marker));
}
assert.ok(!summaryRenderer.includes("innerHTML"));
assert.ok(webStyles.includes(".summary-code-block"));
assert.ok(webStyles.includes(".summary-inline-code"));
assert.ok(webStyles.includes(".summary-table"));
assert.ok(webApp.includes("function extractMarkdownPromptBody"));
assert.ok(webIndex.includes('id="prompt-template-summary"'));
assert.ok(webIndex.includes('id="prompt-template-summary-core"'));
assert.ok(webIndex.includes('id="prompt-template-summary-boundary"'));
assert.ok(webApp.includes("setPromptTemplateSummary(parsePromptTemplateSummary"));

const summaryStart = webApp.indexOf("function parsePromptTemplateSummary");
const summaryEnd = webApp.indexOf("\n  function setWorkbenchPromptPreview", summaryStart);
assert.notEqual(summaryStart, -1);
assert.notEqual(summaryEnd, -1);
const parsePromptTemplateSummary = Function(`${webApp.slice(summaryStart, summaryEnd)}\nreturn parsePromptTemplateSummary;`)();
assert.deepEqual(
  parsePromptTemplateSummary(
    [
      "**核心问题：**",
      "这条视频讲什么？",
      "",
      "**事实边界：**",
      "只基于字幕。",
      "",
      "```markdown",
      "请总结",
      "```"
    ].join("\n"),
    "测试模板"
  ),
  {
    title: "测试模板",
    coreQuestion: "这条视频讲什么？",
    factBoundary: "只基于字幕。"
  }
);
assert.deepEqual(parsePromptTemplateSummary("```markdown\n请总结\n```", ""), {
  title: "未命名模板",
  coreQuestion: "未提供",
  factBoundary: "未提供"
});

const templateDir = new URL("../templates/archive/categories/", import.meta.url);
const numberedTemplates = (await readdir(templateDir)).filter((name) => /^\d{2}/.test(name) && name.endsWith(".md"));
assert.equal(numberedTemplates.length, 11);
for (const name of numberedTemplates) {
  const parsed = parsePromptTemplateSummary(await readFile(new URL(name, templateDir), "utf8"), name);
  assert.notEqual(parsed.coreQuestion, "未提供", name);
  assert.notEqual(parsed.factBoundary, "未提供", name);
}

const packageText = buildPromptPackage({
  promptPreset: resolvePromptPreset(DEFAULT_SETTINGS).content,
  media: {
    title: "Test Video",
    normalized_url: "https://www.youtube.com/watch?v=abc123",
    duration_seconds: 75
  },
  artifactText: "# Test Video\n\n00:01 hello",
  format: "md"
});
assert.ok(packageText.includes("Test Video"));
assert.ok(packageText.includes("00:01 hello"));
assert.ok(!packageText.includes("{source_title}"));

const transcriptText = "# Test Video\n\n00:01 hello";
const fencedPackageText = buildPromptPackage({
  promptPreset: [
    "**核心问题：**",
    "This should only be preview text.",
    "",
    "```markdown",
    "标题：{source_title}",
    "字幕如下：",
    "{{字幕}}",
    "```"
  ].join("\n"),
  media: {
    title: "Test Video",
    normalized_url: "https://www.youtube.com/watch?v=abc123",
    duration_seconds: 75
  },
  artifactText: transcriptText,
  format: "md"
});
assert.equal(fencedPackageText, `标题：Test Video\n字幕如下：\n{{${transcriptText}}}`);
assert.ok(!fencedPackageText.includes("核心问题"));

const appendedPackageText = buildPromptPackage({
  promptPreset: [
    "Preview only.",
    "",
    "```markdown",
    "请总结 {source_title}",
    "```"
  ].join("\n"),
  media: {
    title: "Test Video",
    normalized_url: "https://www.youtube.com/watch?v=abc123",
    duration_seconds: 75
  },
  artifactText: transcriptText,
  format: "md"
});
assert.equal(appendedPackageText, `请总结 Test Video\n\n字幕如下：\n${transcriptText}`);

let extensionMessageListener;
const extensionRequests = [];
const localStorageWrites = [];
const originalFetch = globalThis.fetch;
globalThis.chrome = {
  storage: {
    local: {
      get(_keys, callback) {
        callback({});
      },
      set(items, callback) {
        localStorageWrites.push(items);
        callback();
      },
    },
    sync: {
      get(_keys, callback) {
        callback({ backendUrl: 'http://127.0.0.1:8899' });
      },
      set(_items, callback) {
        callback();
      },
    },
  },
  runtime: {
    onMessage: {
      addListener(listener) {
        extensionMessageListener = listener;
      },
    },
  },
};
globalThis.fetch = async (input, init = {}) => {
  const url = String(input);
  const method = String(init.method || 'GET').toUpperCase();
  extensionRequests.push({
    url,
    method,
    body: String(init.body || ''),
    hasSignal: init.signal instanceof AbortSignal,
  });
  if (url.endsWith('/api/prompt-presets')) {
    return Response.json({});
  }
  if (url.endsWith('/api/media') && method === 'POST') {
    return Response.json({
      media: { media_id: 'extension-media' },
      reused: false,
      detail_url: '/?media_id=extension-media',
    }, { status: 202 });
  }
  if (url.endsWith('/api/media/extension-media/summarize') && method === 'POST') {
    return Response.json({ reused: false }, { status: 202 });
  }
  if (url.endsWith('/api/media/extension-media')) {
    return Response.json({
      media: {
        media_id: 'extension-media',
        normalized_url: 'https://www.youtube.com/watch?v=extension-media',
        title: 'Extension media',
        status: 'queued',
        target_statuses: { transcribe: 'queued', summarize: 'not_requested' },
        artifact_kinds: [],
        summary_available: false,
        retry_available: false,
      },
      stages: [{ kind: 'transcribe', status: 'queued' }],
      transcript_segments: [],
      summaries: [],
    });
  }
  throw new Error(`unexpected extension request: ${method} ${url}`);
};
await import(`../src/background.js?validation=${Date.now()}`);
assert.equal(typeof extensionMessageListener, 'function');
const extensionReply = await new Promise((resolve) => {
  extensionMessageListener(
    {
      action: 'START_MEDIA',
      payload: { url: 'https://youtu.be/extension-media' },
    },
    {},
    resolve,
  );
});
assert.equal(extensionReply.ok, true);
assert.equal(extensionReply.result.media.media_id, 'extension-media');
assert.equal(extensionReply.result.media.status, 'queued');
assert.equal(
  extensionReply.result.media.detail_url,
  'http://127.0.0.1:8899/?media_id=extension-media',
);
assert.ok(extensionRequests.some(({ url, method }) => url.endsWith('/api/media') && method === 'POST'));
assert.ok(localStorageWrites.length > 0);
assert.ok(extensionRequests.some(({ url, hasSignal }) => url.endsWith('/api/prompt-presets') && hasSignal));
const summaryReply = await new Promise((resolve) => {
  extensionMessageListener(
    {
      action: 'REQUEST_SUMMARY',
      payload: { mediaId: 'extension-media' },
    },
    {},
    resolve,
  );
});
assert.equal(summaryReply.ok, true);
assert.deepEqual(summaryReply.result.result, { reused: false });
assert.equal('prompt_id' in summaryReply.result.result, false);
assert.equal(
  extensionRequests.find(({ url }) => url.endsWith('/api/media/extension-media/summarize')).body,
  '{}',
);
globalThis.fetch = originalFetch;
delete globalThis.chrome;

console.log("extension validation passed");

assert.equal(mediaCardState({
  summary_available: true,
  target_statuses: { transcribe: 'completed', summarize: 'failed' }
}).status, 'readable', 'A failed optional summary must preserve readable results');
assert.equal(mediaCardState({
  summary_available: false,
  target_statuses: { transcribe: 'failed', summarize: 'not_requested' }
}).status, 'needs_attention');

assert.equal(mediaCardState({
  summary_available: true,
  target_statuses: { transcribe: 'completed', summarize: 'completed' },
  summary_target_statuses: { retelling: 'completed', chapter: 'failed' }
}).label, '可阅读 · 部分摘要失败');
assert.equal(mediaCardState({
  target_statuses: { transcribe: 'failed' },
  artifact_kinds: ['main_transcript', 'srt']
}).label, '字幕可用 · 重新转写失败');
assert.equal(mediaCardState({
  inbox_status: 'needs_attention',
  summary_available: true,
  target_statuses: { transcribe: 'failed' }
}).status, 'needs_attention', 'Explicit attention must remain actionable');
