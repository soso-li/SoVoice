const URL_IN_TEXT_RE = /(https?:\/\/[^\s<>'"]+)/i;
const URL_TRAILING_PUNCT_RE = /[.,;:!?)]}"']+$/g;
const DOMAIN_LIKE_RE = /^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}(?::\d+)?(?:[/?#].*)?$/i;

function stripTrailingPunct(text) {
  return String(text || '').replace(URL_TRAILING_PUNCT_RE, '');
}

function extractUrlFromLine(line) {
  const raw = String(line || '').trim();
  if (!raw) return '';

  const match = raw.match(URL_IN_TEXT_RE);
  if (match && match[1]) return stripTrailingPunct(match[1]);

  for (const token of raw.split(/\s+/)) {
    const candidate = stripTrailingPunct(token);
    if (DOMAIN_LIKE_RE.test(candidate)) return `https://${candidate}`;
  }
  return '';
}

function looksLikeHttpUrl(url) {
  try {
    const parsed = new URL(String(url || '').trim());
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch (_) {
    return false;
  }
}

function dedupeKey(url) {
  try {
    const parsed = new URL(url);
    parsed.hash = '';
    return parsed.toString();
  } catch (_) {
    return String(url || '');
  }
}

export function parseAcceptedUrls(text) {
  const accepted = [];
  const seen = new Set();
  const lines = String(text || '').split(/\r?\n/);
  for (const line of lines) {
    const extracted = extractUrlFromLine(line);
    if (!extracted || !looksLikeHttpUrl(extracted)) continue;
    const key = dedupeKey(extracted);
    if (seen.has(key)) continue;
    seen.add(key);
    accepted.push(extracted);
  }
  return accepted;
}

const INBOX_STATUS_LABELS = {
  unprocessed: '未处理',
  processing: '处理中',
  readable: '可阅读',
  failed: '失败',
  needs_attention: '需关注',
};

const TARGET_STATUS_LABELS = {
  not_requested: '未请求',
  waiting_transcript: '等待主文稿',
  waiting_classification: '等待视频类型分类',
  queued: '等待处理',
  generation_queued: '等待处理',
  processing: '处理中',
  leased: '处理中',
  completed: '可用',
  failed: '失败',
};

const MEDIA_PLATFORM_LABELS = {
  youtube: 'YouTube',
  bilibili: '哔哩哔哩',
  local_upload: '本地上传',
  local: '本地媒体',
  web: '网络媒体',
};

const MEDIA_CONTENT_TYPE_LABELS = {
  news_screening: '资讯快筛',
  viewpoint_review: '观点审查',
  chapter_navigation: '章节导航',
  study_notes: '学习笔记',
  procedural_sop: '实操步骤',
  interview_digest: '访谈播客提炼',
  meeting_minutes: '会议纪要',
  research_screening: '调研素材初筛',
  multi_media_synthesis: '多媒体综述',
  content_deconstruction: '创作拆解',
  derivative_rewrite: '二创改写',
  manual_prompt: '手动提示词',
};

export function mediaPlatformLabel(value) {
  return MEDIA_PLATFORM_LABELS[String(value || '')] || '其他来源';
}

export function mediaContentTypeLabel(value) {
  return MEDIA_CONTENT_TYPE_LABELS[String(value || '')] || '其他类型';
}

export function mediaQueueStatus(value) {
  const raw = String(value || 'not_requested');
  const status = {
    generation_queued: 'queued',
    running: 'processing',
    leased: 'processing',
  }[raw] || raw;
  const label = {
    not_requested: '未请求',
    queued: '排队中',
    processing: '处理中',
    completed: '成功',
    failed: '失败',
  }[status] || '未知状态';
  const active = status === 'queued' || status === 'processing';
  return {
    status,
    label,
    active,
    retryDisabled: active,
  };
}

export function mediaHue(value) {
  let hash = 0;
  for (const character of String(value || '')) {
    hash = (hash * 31 + character.codePointAt(0)) >>> 0;
  }
  return hash % 360;
}

export function mediaCardState(media) {
  const targets = media?.target_statuses || {};
  const transcribe = String(targets.transcribe || 'not_requested');
  const summarize = String(targets.summarize || 'not_requested');
  const projection = media?.client_projection || {};
  const summaryStage = String(projection.summary?.current_stage || '');
  const active = new Set(['waiting_transcript', 'waiting_classification', 'queued', 'generation_queued', 'leased', 'processing', 'running']);
  const failed = [transcribe, summarize].some((status) => status === 'failed');

  if (media?.completed_at) {
    return { status: 'completed', label: '已完成', active: false, progress: 0 };
  }
  if (media?.inbox_status === 'needs_attention') {
    return { status: 'needs_attention', label: '需关注', active: false, progress: 0 };
  }
  const summaryFailed = summarize === 'failed'
    || Object.values(media?.summary_target_statuses || {}).includes('failed');
  const hasTranscript = projection.transcript?.available === true
    || ['main_transcript', 'srt'].every((kind) => media?.artifact_kinds?.includes(kind));
  if ((failed || summaryFailed) && (media?.summary_available === true || hasTranscript)) {
    const hasSummary = media?.summary_available === true;
    const resultLabel = hasSummary ? '可阅读' : '字幕可用';
    const failureLabel = transcribe === 'failed' ? '重新转写失败' : '部分摘要失败';
    return {
      status: hasSummary ? 'readable' : 'ready_summary',
      label: `${resultLabel} · ${failureLabel}`, active: false, progress: 0, failed: true,
    };
  }
  if (failed) {
    return { status: 'needs_attention', label: '需关注', active: false, progress: 0 };
  }
  if (active.has(transcribe)) {
    return {
      status: 'processing',
      label: transcribe === 'queued' ? '等待转写' : '正在转写',
      active: true,
      progress: transcribe === 'queued' ? 12 : 36,
    };
  }
  if (active.has(summarize)) {
    const state = summaryStage === 'analysis_route' || summarize === 'waiting_classification'
      ? ['正在分类', 58]
      : summaryStage === 'analysis_generate' || ['leased', 'processing', 'running'].includes(summarize)
        ? ['正在生成摘要', 84]
        : summarize === 'waiting_transcript'
          ? ['等待转写', 36]
          : ['等待生成摘要', 68];
    return { status: 'processing', label: state[0], active: true, progress: state[1] };
  }
  if (media?.summary_available === true || summarize === 'completed') {
    return { status: 'readable', label: '可阅读', active: false, progress: 0 };
  }
  if (transcribe === 'completed') {
    return { status: 'ready_summary', label: '可生成摘要', active: false, progress: 0 };
  }
  return { status: 'unprocessed', label: '未处理', active: false, progress: 0 };
}

// The status filter groups cards by what they still need; completion has its own switch.
const STATUS_GROUPS = {
  needs_attention: 'needs_attention',
  processing: 'processing',
  readable: 'readable',
  ready_summary: 'readable',
  unprocessed: 'unprocessed',
};

function dateKey(value) {
  const match = String(value || '').match(/^(\d{4}-\d{2}-\d{2})/);
  return match ? match[1] : '';
}

function mediaCardView(media) {
  const platform = String(media?.platform || 'unknown');
  const platformLabel = mediaPlatformLabel(platform);
  const contentId = String(media?.content_id || media?.media_id || 'unknown');
  const creator = String(media?.creator || '').trim();
  const discoveries = Array.isArray(media?.discoveries) ? media.discoveries : [];
  const targetStatuses = media?.target_statuses || {};
  const status = String(media?.inbox_status || 'unknown');
  const publishedAt = dateKey(media?.published_at);
  const displayState = mediaCardState(media);
  // Readable is the normal state and completion has its own filter, so the
  // card chip only names states that still need a look.
  const chipState = media?.completed_at
    ? mediaCardState({ ...media, completed_at: null })
    : displayState;
  return {
    mediaId: String(media?.media_id || ''),
    platform,
    platformLabel,
    sourceUrl: String(media?.normalized_url || '').trim(),
    title: String(media?.title || '').trim() || `${platformLabel} · ${contentId}`,
    creator,
    creatorLabel: creator || '创作者未知',
    publishedAt,
    publishedLabel: publishedAt || '发布时间未知',
    thumbnailUrl: String(media?.thumbnail_url || '').trim(),
    createdAt: String(media?.created_at || ''),
    durationSeconds: Number(media?.duration_seconds || 0),
    completedAt: String(media?.completed_at || ''),
    hue: mediaHue(media?.media_id),
    displayStatus: displayState.status,
    displayStatusLabel: displayState.label,
    chipStatus: chipState.failed ? 'needs_attention' : chipState.status,
    statusGroup: STATUS_GROUPS[chipState.status] || 'unprocessed',
    chipLabel: chipState.status === 'readable'
      ? chipState.label.replace(/^可阅读(?: · )?/, '')
      : chipState.label,
    progress: displayState.progress,
    discoveries,
    sourceLabels: discoveries.map((item) => String(item?.label || item?.id || item?.kind || '来源')),
    status,
    statusLabel: INBOX_STATUS_LABELS[status] || '未知状态',
    transcribeStatus: String(targetStatuses.transcribe || 'not_requested'),
    classifyStatus: String(targetStatuses.classify || 'not_requested'),
    summarizeStatus: String(targetStatuses.summarize || 'not_requested'),
    transcribeLabel: TARGET_STATUS_LABELS[String(targetStatuses.transcribe || 'not_requested')] || '未知状态',
    classifyLabel: TARGET_STATUS_LABELS[String(targetStatuses.classify || 'not_requested')] || '未知状态',
    classificationType: String(media?.current_classification?.content_type || ''),
    classificationTypeLabel: media?.current_classification?.content_type
      ? mediaContentTypeLabel(media.current_classification.content_type)
      : '',
    summaryPreview: String(media?.summary_preview || media?.current_summary?.summary || '').trim(),
    summaryNeedsRefresh: media?.summary_needs_refresh === true,
    summarizeLabel: TARGET_STATUS_LABELS[String(targetStatuses.summarize || 'not_requested')] || '未知状态',
  };
}

export function buildMediaInboxView(mediaItems, filters = {}) {
  const cards = (Array.isArray(mediaItems) ? mediaItems : []).map(mediaCardView);
  const completion = String(filters.completion || '').trim();
  const status = String(filters.status || '').trim();
  const platform = String(filters.platform || '').trim();
  const creator = String(filters.creator || '').trim();
  const subscription = String(filters.subscription || '').trim();
  const dateFrom = dateKey(filters.dateFrom);
  const dateTo = dateKey(filters.dateTo);
  const narrowed = cards.filter((card) => {
    if (platform && card.platform !== platform) return false;
    if (creator && card.creator !== creator) return false;
    if (
      subscription
      && !card.discoveries.some(
        (item) => String(item?.kind || '') === 'subscription' && String(item?.id || '') === subscription
      )
    ) return false;
    if (dateFrom && (!card.publishedAt || card.publishedAt < dateFrom)) return false;
    if (dateTo && (!card.publishedAt || card.publishedAt > dateTo)) return false;
    return true;
  });
  // Counts follow the other filters: the switch counts both sides, the status chips count this side.
  const segment = narrowed.filter((card) => (
    completion === 'completed' ? Boolean(card.completedAt) : completion !== 'incomplete' || !card.completedAt
  ));
  const items = status ? segment.filter((card) => card.statusGroup === status) : segment;
  const statusCounts = { '': segment.length };
  for (const group of ['needs_attention', 'processing', 'readable', 'unprocessed']) {
    statusCounts[group] = segment.filter((card) => card.statusGroup === group).length;
  }
  const subscriptions = new Map();
  for (const card of cards) {
    for (const item of card.discoveries) {
      if (String(item?.kind || '') !== 'subscription') continue;
      const id = String(item?.id || '').trim();
      if (!id) continue;
      subscriptions.set(id, String(item?.label || id));
    }
  }
  return {
    items,
    totalCount: cards.length,
    filteredCount: items.length,
    counts: {
      completion: {
        incomplete: narrowed.filter((card) => !card.completedAt).length,
        completed: narrowed.filter((card) => card.completedAt).length,
      },
      status: statusCounts,
    },
    options: {
      platforms: [...new Set(cards.map((card) => card.platform).filter(Boolean))].sort(),
      creators: [...new Set(cards.map((card) => card.creator).filter(Boolean))].sort(),
      subscriptions: [...subscriptions.entries()]
        .map(([id, label]) => ({ id, label }))
        .sort((left, right) => left.label.localeCompare(right.label) || left.id.localeCompare(right.id)),
    },
  };
}

export function isCurrentMediaRequest(state, generation, mediaId) {
  return generation === state.mediaDetailGeneration && mediaId === state.selectedMediaId;
}

export function clearMediaSelection(state) {
  state.selectedMediaId = '';
  state.selectedMediaDetail = null;
  state.mediaDetailSnapshot = '';
  state.mediaDetailGeneration = Number(state.mediaDetailGeneration || 0) + 1;
  state.mediaDetailLoadingId = '';
  state.mediaDetailLoadingGeneration = 0;
}

export function activateMediaSelection(state, mediaId) {
  clearMediaSelection(state);
  state.selectedMediaId = mediaId;
}

export async function refreshMediaState({
  state,
  fetchMedia,
  loadDetail,
  clearMedia,
  renderInbox,
  renderResults,
  setLoading = () => {},
  showError = () => {},
}) {
  const generation = Number(state.mediaListGeneration || 0) + 1;
  state.mediaListGeneration = generation;
  setLoading(true);
  try {
    const response = await fetchMedia();
    if (generation !== state.mediaListGeneration) return;
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const payload = await response.json();
    if (generation !== state.mediaListGeneration) return;
    const nextMedia = Array.isArray(payload.media) ? payload.media : [];
    const nextSnapshot = JSON.stringify(nextMedia);
    const mediaChanged = nextSnapshot !== String(state.mediaSnapshot || '');
    state.mediaItems = nextMedia;
    state.mediaSnapshot = nextSnapshot;
    setLoading(false);
    if (mediaChanged) {
      renderInbox(state.mediaItems);
      renderResults(state.mediaItems);
    }
    if (state.selectedMediaId) {
      const exists = state.mediaItems.some(
        (media) => String(media.media_id || '') === state.selectedMediaId
      );
      if (!exists) {
        await clearMedia();
      } else {
        await loadDetail(state.selectedMediaId);
      }
    }
  } catch (error) {
    if (generation !== state.mediaListGeneration) return;
    setLoading(false);
    if (!Array.isArray(state.mediaItems) || state.mediaItems.length === 0) {
      state.mediaItems = [];
      state.mediaSnapshot = '[]';
      renderInbox([]);
      renderResults([]);
    }
    showError(error);
  } finally {
    if (generation === state.mediaListGeneration) setLoading(false);
  }
}

export async function loadSelectedMediaDetail({
  state,
  mediaId,
  silent = false,
  fetchDetail,
  renderDetail,
  showError,
}) {
  if (!mediaId) return;
  if (state.mediaDetailLoadingId === mediaId) return;
  const generation = Number(state.mediaDetailGeneration || 0) + 1;
  state.mediaDetailGeneration = generation;
  state.mediaDetailLoadingId = mediaId;
  state.mediaDetailLoadingGeneration = generation;
  try {
    const response = await fetchDetail(mediaId);
    if (!isCurrentMediaRequest(state, generation, mediaId)) return;
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const detail = await response.json();
    if (!isCurrentMediaRequest(state, generation, mediaId)) return;
    const stableDetail = {
      ...detail,
      stages: Array.isArray(detail?.stages)
        ? detail.stages.map(({ updated_at, expires_at, ...stage }) => stage)
        : detail?.stages,
    };
    const snapshot = JSON.stringify(stableDetail);
    const changed = snapshot !== String(state.mediaDetailSnapshot || '');
    state.selectedMediaDetail = detail;
    state.mediaDetailSnapshot = snapshot;
    if (changed) await renderDetail(generation);
  } catch (error) {
    if (!isCurrentMediaRequest(state, generation, mediaId)) return;
    state.selectedMediaDetail = null;
    state.mediaDetailSnapshot = '';
    await renderDetail(generation);
    if (!silent) showError(error);
  } finally {
    if (state.mediaDetailLoadingGeneration === generation) {
      state.mediaDetailLoadingId = '';
      state.mediaDetailLoadingGeneration = 0;
    }
  }
}

export async function loadBoundMediaTranscript({
  detail,
  showSegments,
  showBoundError = () => {},
  loadArtifact,
}) {
  const segments = Array.isArray(detail?.transcript_segments)
    ? detail.transcript_segments
    : [];
  if (segments.length > 0) {
    showSegments(segments);
    return;
  }
  if (detail?.displayed_transcript_version?.bound_summary_id) {
    showBoundError(detail.displayed_transcript_error || {
      code: 'artifact_integrity_unavailable',
      detail: 'bound transcript is unavailable',
    });
    return;
  }
  await loadArtifact();
}

export function transcriptSegmentAnchorId(segment) {
  return `transcript-${String(segment?.segment_id || '')}`;
}

export async function loadMediaTextArtifact({
  state,
  generation,
  mediaId,
  detail,
  fetchArtifact,
  showLoading,
  showArtifact,
  showError,
}) {
  if (
    !isCurrentMediaRequest(state, generation, mediaId)
    || state.selectedMediaDetail !== detail
  ) return;
  showLoading();
  try {
    const response = await fetchArtifact();
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const text = await response.text();
    if (
      !isCurrentMediaRequest(state, generation, mediaId)
      || state.selectedMediaDetail !== detail
    ) return;
    showArtifact(text);
  } catch (error) {
    if (
      !isCurrentMediaRequest(state, generation, mediaId)
      || state.selectedMediaDetail !== detail
    ) return;
    showError(error);
  }
}
