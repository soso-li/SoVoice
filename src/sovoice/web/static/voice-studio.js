const profileSelect = document.querySelector('#voice-profile');
const statusNode = document.querySelector('#voice-status');
const generationList = document.querySelector('#voice-generations');
const previewPanel = document.querySelector('#voice-preview-panel');
const spokenText = document.querySelector('#voice-spoken-text');
const languageResult = document.querySelector('#voice-language-result');
const normalizationWarnings = document.querySelector('#voice-normalization-warnings');
const dictionaryEntries = document.querySelector('#voice-dictionary-entries');
const dictionaryList = document.querySelector('#voice-dictionary-list');
const dictionaryStatus = document.querySelector('#voice-dictionary-status');
const actionPanel = document.querySelector('#voice-generation-actions');
const actionGeneration = document.querySelector('#voice-action-generation');
const cloneSubjectKind = document.querySelector('#voice-clone-subject-kind');
const cloneEvidenceKind = document.querySelector('#voice-clone-evidence-kind');
const cloneEvidenceUrl = document.querySelector('#voice-clone-evidence-url');
const cloneEvidenceFile = document.querySelector('#voice-clone-evidence-file');
const cloneStatus = document.querySelector('#voice-clone-status');
const designStatus = document.querySelector('#voice-design-status');
const designBatches = document.querySelector('#voice-design-batches');
const profileDeleteTarget = document.querySelector('#voice-profile-delete-target');
const profileStatus = document.querySelector('#voice-profile-status');
const speakerSelections = document.querySelector('#voice-speaker-selections');
const voiceForm = document.querySelector('#voice-form');
const cloneSourceType = document.querySelector('#voice-clone-source-type');
let currentPreview = null;
let spokenTextEdited = false;
let loadedGenerations = [];
let generationPollTimer = null;
let generationPollRequest = null;
let designPollTimer = null;
let profilePollTimer = null;
const dirtyVoiceSections = new Set();
const GENERATION_POLL_MS = 1000;

function setVoiceStatus(node, text, state = '') {
  if (!node) return;
  node.textContent = String(text || '');
  node.classList?.toggle('error', state === 'error');
  node.classList?.toggle('attention', state === 'attention');
  node.setAttribute?.('role', state === 'error' ? 'alert' : 'status');
  node.setAttribute?.('aria-live', state === 'error' ? 'assertive' : 'polite');
}

function trackDirtySection(selector, key) {
  const node = document.querySelector(selector);
  if (!node) return;
  const markDirty = () => dirtyVoiceSections.add(key);
  node.addEventListener('input', markDirty);
  node.addEventListener('change', markDirty);
}

for (const [selector, key] of [
  ['#voice-design-form', 'design'],
  ['#voice-design-batches', 'design'],
  ['#voice-clone-form', 'clone'],
  ['#voice-form', 'generation-form'],
  ['#voice-generations', 'generation-revision'],
  ['#voice-dictionary-list', 'dictionary'],
]) {
  trackDirtySection(selector, key);
}

function escapeHtml(value) {
  return String(value)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#039;');
}

async function jsonRequest(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
  });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.detail || payload.error || '请求失败');
  return payload;
}

function renderCatalog(select, items, selected) {
  if (select.options.length > 0) return;
  select.innerHTML = items
    .map((item) => `<option value="${escapeHtml(item.id)}">${escapeHtml(item.label)}</option>`)
    .join('');
  select.value = selected;
}

function renderNormalizationWarnings(warnings) {
  normalizationWarnings.innerHTML = warnings
    .map((warning) => `<li data-warning-code="${escapeHtml(warning.code)}"><span class="voice-warning-text">${escapeHtml(warning.text || '')}</span><span class="voice-warning-message">${escapeHtml(warning.message)}</span></li>`)
    .join('');
  normalizationWarnings.hidden = warnings.length === 0;
}

function profileStatusLabel(status) {
  return {
    ready: '可用',
    queued: '等待处理',
    processing: '处理中',
    selection_required: '待确认说话人',
    failed: '失败',
  }[status] || '未知状态';
}

function generationStatusLabel(status) {
  return {
    queued: '等待生成',
    processing: '生成中',
    completed: '已完成',
    failed: '失败',
  }[status] || '未知状态';
}

function stopGenerationPolling() {
  if (generationPollTimer !== null) clearTimeout(generationPollTimer);
  generationPollTimer = null;
}

function stopDesignPolling() {
  if (designPollTimer !== null) clearTimeout(designPollTimer);
  designPollTimer = null;
}

function syncSelectOptions(select, optionsHtml) {
  if (select.dataset.optionsSignature === optionsHtml) return;
  const selected = String(select.value || '');
  select.innerHTML = optionsHtml;
  if (selected && [...select.options].some((option) => option.value === selected)) {
    select.value = selected;
  }
  select.dataset.optionsSignature = optionsHtml;
}

function renderProfiles(profiles) {
  const readyProfiles = profiles.filter((profile) => profile.status === 'ready');
  const pendingSelections = profiles.filter((profile) => profile.status === 'selection_required');
  const readyOptions = readyProfiles
    .map((profile) => `<option value="${escapeHtml(profile.profile_id)}">${escapeHtml(profile.display_name)}</option>`)
    .join('');
  syncSelectOptions(profileSelect, readyOptions);
  syncSelectOptions(profileDeleteTarget, profiles
    .map((profile) => `<option value="${escapeHtml(profile.profile_id)}">${escapeHtml(profile.display_name)} · ${profileStatusLabel(profile.status)}</option>`)
    .join(''));
  document.querySelector('#voice-profile-delete').disabled = profiles.length === 0;
  document.querySelector('#voice-profile-delete-controls').hidden = profiles.length === 0;
  document.querySelector('#voice-profile-empty').hidden = profiles.length > 0;
  document.querySelector('#voice-profile-required-empty').hidden = readyProfiles.length > 0;
  voiceForm.hidden = readyProfiles.length === 0;
  document.querySelector('#voice-speaker-selection-section').hidden = pendingSelections.length === 0;
  speakerSelections.innerHTML = profiles
    .filter((profile) => profile.status === 'selection_required')
    .map((profile) => {
      const candidates = (profile.speaker_candidates || []).map((candidate) => (
        `<article><p>检测到的说话人 ${candidate.ordinal}</p><audio controls src="/api/voice/profiles/${encodeURIComponent(profile.profile_id)}/speaker-candidates/${encodeURIComponent(candidate.candidate_id)}/audio"></audio><button type="button" class="action-btn primary" data-speaker-profile="${escapeHtml(profile.profile_id)}" data-speaker-candidate="${escapeHtml(candidate.candidate_id)}">选择并确认此说话人</button></article>`
      )).join('');
      return `<section><h3>${escapeHtml(profile.display_name)}</h3>${candidates}</section>`;
    })
    .join('') || '<p>暂无待确认素材</p>';
}

function renderDictionaryEntries(entries) {
  dictionaryList.innerHTML = entries.map((entry, index) => {
    const language = entry.language ?? '';
    return `<div class="voice-dictionary-entry" data-dictionary-entry="${index}">
      <label>书面形式<input name="dictionary-written" autocomplete="off" data-dictionary-field="written" value="${escapeHtml(entry.written || '')}" /></label>
      <label>实际读法<input name="dictionary-spoken" autocomplete="off" data-dictionary-field="spoken" value="${escapeHtml(entry.spoken || '')}" /></label>
      <label>语言<select name="dictionary-language" autocomplete="off" data-dictionary-field="language">
        <option value=""${language === '' ? ' selected' : ''}>全部</option>
        <option value="zh"${language === 'zh' ? ' selected' : ''}>中文</option>
        <option value="en"${language === 'en' ? ' selected' : ''}>英文</option>
        <option value="mixed"${language === 'mixed' ? ' selected' : ''}>中英混排</option>
      </select></label>
      <button type="button" class="ghost-btn danger-action" data-dictionary-remove="${index}">删除</button>
    </div>`;
  }).join('') || '<p class="voice-empty-state">暂无词条。</p>';
}

function dictionaryValue() {
  try {
    const value = JSON.parse(dictionaryEntries.value || '[]');
    return Array.isArray(value) ? value : [];
  } catch (_) {
    return [];
  }
}

function syncDictionaryFromRows() {
  const entries = [...dictionaryList.querySelectorAll('[data-dictionary-entry]')].map((row) => {
    const language = row.querySelector('[data-dictionary-field="language"]').value;
    return {
      written: row.querySelector('[data-dictionary-field="written"]').value,
      spoken: row.querySelector('[data-dictionary-field="spoken"]').value,
      language: language || null,
    };
  });
  dictionaryEntries.value = JSON.stringify(entries, null, 2);
}

function stopProfilePolling() {
  if (profilePollTimer !== null) clearTimeout(profilePollTimer);
  profilePollTimer = null;
}

function startProfilePolling(profiles) {
  stopProfilePolling();
  if (!profiles.some((profile) => ['queued', 'processing'].includes(profile.status))) return;
  profilePollTimer = setTimeout(() => {
    profilePollTimer = null;
    loadProfiles().catch(() => {
      setVoiceStatus(cloneStatus, '音色档案状态读取失败。请刷新页面。', 'error');
    });
  }, GENERATION_POLL_MS);
}

async function loadProfiles() {
  const payload = await jsonRequest('/api/voice/profiles');
  renderProfiles(payload.profiles);
  startProfilePolling(payload.profiles);
}

function renderDesignBatches(batches) {
  designBatches.innerHTML = batches.map((batch) => {
    const candidates = (batch.candidates || []).map((candidate) => {
      const audio = candidate.status === 'ready'
        ? `<audio controls src="/api/voice/design-batches/${encodeURIComponent(batch.batch_id)}/candidates/${encodeURIComponent(candidate.candidate_id)}/audio"></audio><button type="button" class="action-btn" data-design-action="select" data-batch-id="${escapeHtml(batch.batch_id)}" data-candidate-id="${escapeHtml(candidate.candidate_id)}">选择候选 ${candidate.ordinal}</button>`
        : `<p>候选 ${candidate.ordinal}：${escapeHtml(candidate.status)}</p>`;
      return `<article class="voice-design-candidate">${audio}</article>`;
    }).join('');
    const actions = ['completed', 'rejected', 'abandoned', 'expired'].includes(batch.status)
      ? ''
      : `<label>正式音色名称 <input name="design-display-name" autocomplete="off" data-design-name="${escapeHtml(batch.batch_id)}" value="${escapeHtml(batch.display_name || '')}" /></label><button type="button" class="action-btn" data-design-action="abandon" data-batch-id="${escapeHtml(batch.batch_id)}">放弃本批候选</button>`;
    return `<section class="settings-section"><h3>${escapeHtml(batch.description)}</h3><p>状态：${escapeHtml(batch.status)}</p>${candidates}${actions}</section>`;
  }).join('') || '<p>暂无 AI 音色设计批次</p>';
}

async function loadDesignBatches() {
  const payload = await jsonRequest('/api/voice/design-batches');
  renderDesignBatches(payload.batches);
  stopDesignPolling();
  if (payload.batches.some((batch) => !['completed', 'rejected', 'abandoned', 'expired', 'promotion_failed', 'promotion_blocked'].includes(batch.status))) {
    designPollTimer = setTimeout(() => loadDesignBatches().catch(() => {
      setVoiceStatus(designStatus, '候选状态读取失败。请刷新页面。', 'error');
    }), GENERATION_POLL_MS);
  }
}

function startGenerationPolling() {
  stopGenerationPolling();
  const pending = loadedGenerations.some((item) => (
    ['queued', 'processing'].includes(item.status)
    || (item.segments || []).some((segment) => (
      segment.candidates || []
    ).some((candidate) => ['queued', 'processing'].includes(candidate.status)))
  ));
  if (!pending) return;
  generationPollTimer = setTimeout(async () => {
    generationPollTimer = null;
    if (generationPollRequest) return;
    generationPollRequest = loadGenerations();
    try {
      await generationPollRequest;
    } catch (error) {
      setVoiceStatus(statusNode, '生成状态读取失败。请刷新页面。', 'error');
    } finally {
      generationPollRequest = null;
      startGenerationPolling();
    }
  }, GENERATION_POLL_MS);
}

function renderGenerations(generations) {
  const activeInput = document.activeElement;
  const previousInputs = new Map([...generationList.querySelectorAll('[data-segment-seed]')]
    .map((input) => [input.dataset.segmentSeed, input]));
  loadedGenerations = generations;
  generationList.innerHTML = loadedGenerations
    .map((item) => {
      const segmentControls = (item.segments || []).map((segment) => {
        const spokenRange = segment.spoken_range || [0, 0];
        const segmentText = String(item.snapshot.spoken_text || '').slice(spokenRange[0], spokenRange[1]);
        const candidates = (segment.candidates || []).map((candidate) => {
          const preview = candidate.status === 'verified'
            ? `<audio controls src="/api/voice/generations/${encodeURIComponent(item.generation_id)}/segments/${segment.segment_index}/candidates/${encodeURIComponent(candidate.candidate_id)}/audio"></audio><button type="button" class="action-btn" data-segment-action="accept" data-generation-id="${escapeHtml(item.generation_id)}" data-segment-index="${segment.segment_index}" data-candidate-id="${escapeHtml(candidate.candidate_id)}">确认替换</button>`
            : `<span>候选状态：${escapeHtml(candidate.status)}</span>`;
          return `<div>${preview}<button type="button" class="action-btn" data-segment-action="reject" data-generation-id="${escapeHtml(item.generation_id)}" data-segment-index="${segment.segment_index}" data-candidate-id="${escapeHtml(candidate.candidate_id)}">拒绝并清理</button></div>`;
        }).join('');
        return `<details><summary>片段 ${segment.segment_index + 1} · ${escapeHtml(segmentText.slice(0, 48))}</summary><audio controls src="/api/voice/generations/${encodeURIComponent(item.generation_id)}/segments/${segment.segment_index}/audio"></audio><label>新候选种子 <input name="segment-seed" type="number" inputmode="numeric" autocomplete="off" data-segment-seed="${escapeHtml(item.generation_id)}:${segment.segment_index}" value="${Number(segment.seed) + 1}" /></label><button type="button" class="action-btn" data-segment-action="create" data-generation-id="${escapeHtml(item.generation_id)}" data-segment-index="${segment.segment_index}">生成新候选</button>${candidates}</details>`;
      }).join('');
      return `<article id="generation-${encodeURIComponent(item.generation_id)}" class="settings-section voice-generation-record"><strong>${escapeHtml(item.snapshot.voice_profile.display_name)}</strong><p>${escapeHtml(item.snapshot.original_text)}</p>${item.master ? `<audio controls src="/api/voice/generations/${encodeURIComponent(item.generation_id)}/assets/master"></audio>` : `<p>状态：${generationStatusLabel(item.status)}</p>${item.error ? '<p role="alert">生成失败。请在下方重试或重新生成。</p>' : ''}`}<p>${escapeHtml(item.snapshot.style.preset)} · ${escapeHtml(item.snapshot.speed.preset)}</p>${segmentControls}</article>`;
    })
    .join('') || '<p>暂无生成记录</p>';
  for (const input of generationList.querySelectorAll('[data-segment-seed]')) {
    const previous = previousInputs.get(input.dataset.segmentSeed);
    if (!previous) continue;
    input.closest('details').open = previous.closest('details').open;
    if (previous === activeInput || previous.value !== previous.defaultValue) {
      // Keep the actual input, including incomplete numeric edits and its draft value.
      input.replaceWith(previous);
      if (previous === activeInput) previous.focus({ preventScroll: true });
    }
  }
  syncSelectOptions(actionGeneration, loadedGenerations
    .map((item) => `<option value="${escapeHtml(item.generation_id)}">${escapeHtml(item.snapshot.original_text.slice(0, 48))} · ${generationStatusLabel(item.status)}</option>`)
    .join(''));
  actionPanel.hidden = loadedGenerations.length === 0;
  updateActionState();
}

async function loadGenerations() {
  const payload = await jsonRequest('/api/voice/generations');
  renderGenerations(await generationDetails(payload.generations));
}

async function generationDetails(generations) {
  return Promise.all(generations.map(async (generation) => {
    if (generation.status !== 'completed') return generation;
    const payload = await jsonRequest(`/api/voice/generations/${encodeURIComponent(generation.generation_id)}`);
    return payload.generation;
  }));
}

async function loadStudio() {
  const [profiles, generations, catalogPayload, dictionaryPayload, batches] = await Promise.all([
    jsonRequest('/api/voice/profiles'),
    jsonRequest('/api/voice/generations'),
    jsonRequest('/api/voice/generation-catalog'),
    jsonRequest('/api/voice/pronunciation-dictionary'),
    jsonRequest('/api/voice/design-batches'),
  ]);
  const catalog = catalogPayload.catalog;
  renderCatalog(document.querySelector('#voice-language-mode'), catalog.language_modes, catalog.defaults.language_mode);
  renderCatalog(document.querySelector('#voice-style'), catalog.styles, catalog.defaults.style);
  renderCatalog(document.querySelector('#voice-speed'), catalog.speeds, catalog.defaults.speed);
  renderProfiles(profiles.profiles);
  startProfilePolling(profiles.profiles);
  renderDesignBatches(batches.batches);
  dictionaryEntries.value = JSON.stringify(dictionaryPayload.dictionary.entries, null, 2);
  renderDictionaryEntries(dictionaryPayload.dictionary.entries);
  setVoiceStatus(dictionaryStatus, `当前版本 ${dictionaryPayload.dictionary.revision}`);
  renderGenerations(await generationDetails(generations.generations));
  startGenerationPolling();
  if (batches.batches.some((batch) => !['completed', 'rejected', 'abandoned', 'expired', 'promotion_failed', 'promotion_blocked'].includes(batch.status))) {
    designPollTimer = setTimeout(() => loadDesignBatches().catch(() => {
      setVoiceStatus(designStatus, '候选状态读取失败。请刷新页面。', 'error');
    }), GENERATION_POLL_MS);
  }
}

function updateActionState() {
  const selected = loadedGenerations.find((item) => item.generation_id === actionGeneration.value);
  document.querySelector('#voice-export').disabled = !selected?.master;
}

actionGeneration.addEventListener('change', updateActionState);

cloneSubjectKind.addEventListener('change', () => {
  const thirdParty = cloneSubjectKind.value === 'third_party';
  cloneEvidenceKind.hidden = !thirdParty;
  cloneEvidenceKind.required = thirdParty;
  document.querySelector('label[for="voice-clone-evidence-url"]').hidden = !thirdParty;
  document.querySelector('label[for="voice-clone-evidence-kind"]').hidden = !thirdParty;
  updateEvidenceFields();
});

function updateEvidenceFields() {
  const thirdParty = cloneSubjectKind.value === 'third_party';
  const licenseUrl = thirdParty && cloneEvidenceKind.value === 'license_url';
  cloneEvidenceUrl.hidden = !licenseUrl;
  cloneEvidenceUrl.required = licenseUrl;
  cloneEvidenceFile.hidden = !thirdParty || licenseUrl;
  cloneEvidenceFile.required = thirdParty && !licenseUrl;
  document.querySelector('label[for="voice-clone-evidence-url"]').hidden = !licenseUrl;
  document.querySelector('label[for="voice-clone-evidence-file"]').hidden = !thirdParty || licenseUrl;
}

cloneEvidenceKind.addEventListener('change', updateEvidenceFields);

async function fileEvidence(kind, file) {
  if (!file) throw new Error('请选择授权文件或同意录音');
  const bytes = new Uint8Array(await file.arrayBuffer());
  const digest = [...new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))]
    .map((value) => value.toString(16).padStart(2, '0')).join('');
  let binary = '';
  for (let offset = 0; offset < bytes.length; offset += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
  }
  return { kind, filename: file.name, data_base64: btoa(binary), sha256: digest };
}

function cloneSource() {
  const type = cloneSourceType.value;
  const value = document.querySelector('#voice-clone-source-value').value.trim();
  if (['media_inbox', 'subscription_video'].includes(type)) return { type, media_id: value };
  if (type === 'worker_local') return { type, handoff_id: value };
  return { type, url: value };
}

function updateCloneSourceField() {
  const label = document.querySelector('#voice-clone-source-value-label');
  const input = document.querySelector('#voice-clone-source-value');
  const help = document.querySelector('#voice-clone-source-help');
  const type = cloneSourceType.value || 'media_inbox';
  const labels = {
    media_inbox: ['媒体条目 ID', '可在资料库详情的“处理信息”中复制。'],
    subscription_video: ['订阅媒体条目 ID', '可在资料库详情的“处理信息”中复制。'],
    worker_local: ['本地交接 ID', '填写处理节点提供的本地素材交接 ID。'],
    download_url: ['素材下载链接', '填写可直接下载音频或视频的 HTTPS 链接。'],
  };
  const copy = labels[type] || labels.media_inbox;
  label.textContent = copy[0];
  help.textContent = copy[1];
  input.placeholder = type === 'download_url' ? 'https://…' : '';
}

function authorizationExpiry(value) {
  const raw = String(value || '').trim();
  if (!/^\d{4}-\d{2}-\d{2}$/.test(raw)) return raw;
  return new Date(`${raw}T23:59:59`).toISOString();
}

cloneSourceType.addEventListener('change', updateCloneSourceField);
updateCloneSourceField();

document.querySelector('#voice-clone-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  setVoiceStatus(cloneStatus, '正在记录授权…');
  try {
    const subjectKind = cloneSubjectKind.value;
    const purpose = document.querySelector('#voice-clone-purpose').value;
    const evidence = subjectKind === 'third_party'
      ? (cloneEvidenceKind.value === 'license_url'
        ? { kind: 'license_url', url: cloneEvidenceUrl.value }
        : await fileEvidence(cloneEvidenceKind.value, cloneEvidenceFile.files?.[0]))
      : undefined;
    const authorization = await jsonRequest('/api/voice/authorizations', {
      method: 'POST',
      body: JSON.stringify({
        voice_owner: document.querySelector('#voice-clone-owner').value,
        subject_kind: subjectKind,
        rights_basis: document.querySelector('#voice-clone-rights-basis').value,
        purposes: [purpose],
        expires_at: authorizationExpiry(document.querySelector('#voice-clone-expires-at').value),
        evidence,
      }),
    });
    setVoiceStatus(cloneStatus, '授权已记录，正在创建音色档案…');
    const profile = await jsonRequest('/api/voice/profiles', {
      method: 'POST',
      body: JSON.stringify({
        authorization_id: authorization.authorization.authorization_id,
        display_name: document.querySelector('#voice-clone-display-name').value,
        purpose,
        source: cloneSource(),
      }),
    });
    setVoiceStatus(cloneStatus, '正在自动分析说话人…');
    await loadProfiles();
    setVoiceStatus(cloneStatus, '');
    dirtyVoiceSections.delete('clone');
  } catch (error) {
    setVoiceStatus(cloneStatus, '创建音色档案失败。请检查授权和素材后重试。', 'error');
  }
});

speakerSelections.addEventListener('click', async (event) => {
  const button = event.target.closest('[data-speaker-profile]');
  if (!button) return;
  setVoiceStatus(cloneStatus, '正在确认目标说话人…');
  try {
    await jsonRequest(`/api/voice/profiles/${encodeURIComponent(button.dataset.speakerProfile)}/speaker-selection`, {
      method: 'POST',
      body: JSON.stringify({ candidate_id: button.dataset.speakerCandidate }),
    });
    setVoiceStatus(cloneStatus, '正在提取、降噪和筛选参考片段…');
    await loadProfiles();
    setVoiceStatus(cloneStatus, '');
  } catch (error) {
    setVoiceStatus(cloneStatus, '确认目标说话人失败。请重试。', 'error');
  }
});

document.querySelector('#voice-design-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  setVoiceStatus(designStatus, '正在创建三个候选…');
  try {
    await jsonRequest('/api/voice/design-batches', {
      method: 'POST',
      body: JSON.stringify({
        description: document.querySelector('#voice-design-description').value,
        tags: document.querySelector('#voice-design-tags').value.split(',').map((value) => value.trim()).filter(Boolean),
        language: document.querySelector('#voice-design-language').value,
        preview_text: document.querySelector('#voice-design-preview-text').value || undefined,
      }),
    });
    await loadDesignBatches();
    setVoiceStatus(designStatus, '');
    dirtyVoiceSections.delete('design');
  } catch (error) {
    setVoiceStatus(designStatus, '创建音色候选失败。请检查描述后重试。', 'error');
  }
});

designBatches.addEventListener('click', async (event) => {
  const button = event.target.closest?.('[data-design-action]');
  if (!button) return;
  const batchId = button.dataset.batchId;
  try {
    if (button.dataset.designAction === 'select') {
      const displayName = document.querySelector(`[data-design-name="${CSS.escape(batchId)}"]`)?.value;
      if (!displayName) throw new Error('请先为正式音色命名');
      const payload = await jsonRequest(`/api/voice/design-batches/${encodeURIComponent(batchId)}/select`, {
        method: 'POST',
        body: JSON.stringify({ candidate_id: button.dataset.candidateId, display_name: displayName }),
      });
      const status = payload.batch?.status;
      setVoiceStatus(designStatus, status === 'completed'
        ? ''
        : status === 'promotion_blocked'
          ? '候选已保留；请先完成 CosyVoice 离线检查。'
          : status === 'promotion_failed'
            ? '建立正式音色失败。候选已保留，请重试。'
            : '正在建立正式音色…',
      status === 'promotion_failed' ? 'error' : status === 'promotion_blocked' ? 'attention' : '');
    } else {
      if (!window.confirm('确定放弃本批候选吗？候选音频将无法继续使用。')) return;
      await jsonRequest(`/api/voice/design-batches/${encodeURIComponent(batchId)}/abandon`, { method: 'POST', body: '{}' });
      setVoiceStatus(designStatus, '');
    }
    await loadDesignBatches();
    const profiles = await jsonRequest('/api/voice/profiles');
    renderProfiles(profiles.profiles);
    dirtyVoiceSections.delete('design');
  } catch (error) {
    setVoiceStatus(designStatus, '处理音色候选失败。请重试。', 'error');
  }
});

document.querySelector('#voice-profile-delete').addEventListener('click', async () => {
  if (!document.querySelector('#voice-profile-delete-confirm').checked) {
    setVoiceStatus(profileStatus, '请先确认删除范围。', 'attention');
    return;
  }
  setVoiceStatus(profileStatus, '正在删除音色档案…');
  try {
    await jsonRequest(`/api/voice/profiles/${encodeURIComponent(profileDeleteTarget.value)}`, { method: 'DELETE' });
    document.querySelector('#voice-profile-delete-confirm').checked = false;
    const profiles = await jsonRequest('/api/voice/profiles');
    renderProfiles(profiles.profiles);
    setVoiceStatus(profileStatus, '');
  } catch (error) {
    setVoiceStatus(profileStatus, '删除音色档案失败。请重试。', 'error');
  }
});

generationList.addEventListener('click', async (event) => {
  const button = event.target.closest?.('[data-segment-action]');
  if (!button) return;
  const generationId = button.dataset.generationId;
  const segmentIndex = button.dataset.segmentIndex;
  const base = `/api/voice/generations/${encodeURIComponent(generationId)}/segments/${segmentIndex}`;
  if (
    button.dataset.segmentAction === 'reject'
    && !window.confirm('确定拒绝并清理这个候选吗？该候选音频将被删除。')
  ) return;
  setVoiceStatus(statusNode, '正在处理片段修订…');
  try {
    if (button.dataset.segmentAction === 'create') {
      const seed = Number(document.querySelector(`[data-segment-seed="${CSS.escape(`${generationId}:${segmentIndex}`)}"]`).value);
      await jsonRequest(`${base}/candidates`, { method: 'POST', body: JSON.stringify({ seed }) });
    } else {
      await jsonRequest(`${base}/candidates/${encodeURIComponent(button.dataset.candidateId)}/${button.dataset.segmentAction}`, { method: 'POST', body: '{}' });
    }
    await loadGenerations();
    setVoiceStatus(statusNode, '');
    startGenerationPolling();
    dirtyVoiceSections.delete('generation-revision');
  } catch (error) {
    setVoiceStatus(statusNode, '处理片段修订失败。请重试。', 'error');
  }
});

document.querySelector('#voice-dictionary-save').addEventListener('click', async () => {
  setVoiceStatus(dictionaryStatus, '正在保存…');
  try {
    const entries = JSON.parse(dictionaryEntries.value);
    const payload = await jsonRequest('/api/voice/pronunciation-dictionary', {
      method: 'POST',
      body: JSON.stringify({ entries }),
    });
    dictionaryEntries.value = JSON.stringify(payload.dictionary.entries, null, 2);
    renderDictionaryEntries(payload.dictionary.entries);
    setVoiceStatus(dictionaryStatus, `当前版本 ${payload.dictionary.revision}`);
    dirtyVoiceSections.delete('dictionary');
    currentPreview = null;
    previewPanel.hidden = true;
    renderNormalizationWarnings([]);
  } catch (error) {
    setVoiceStatus(dictionaryStatus, '保存发音词典失败。请检查词条后重试。', 'error');
  }
});

dictionaryList.addEventListener('input', syncDictionaryFromRows);
dictionaryList.addEventListener('change', syncDictionaryFromRows);
dictionaryList.addEventListener('click', (event) => {
  const button = event.target.closest?.('[data-dictionary-remove]');
  if (!button) return;
  const entries = dictionaryValue();
  entries.splice(Number(button.dataset.dictionaryRemove), 1);
  dictionaryEntries.value = JSON.stringify(entries, null, 2);
  renderDictionaryEntries(entries);
  dirtyVoiceSections.add('dictionary');
});

document.querySelector('#voice-dictionary-add').addEventListener('click', () => {
  const entries = dictionaryValue();
  entries.push({ written: '', spoken: '', language: null });
  dictionaryEntries.value = JSON.stringify(entries, null, 2);
  renderDictionaryEntries(entries);
  dirtyVoiceSections.add('dictionary');
});

document.querySelector('#voice-style').addEventListener('change', (event) => {
  const custom = event.target.value === 'custom';
  const field = document.querySelector('#voice-custom-style');
  field.hidden = !custom;
  document.querySelector('label[for="voice-custom-style"]').hidden = !custom;
  field.required = custom;
});

for (const selector of ['#voice-text', '#voice-language-mode']) {
  document.querySelector(selector).addEventListener('input', () => {
    currentPreview = null;
    spokenTextEdited = false;
    spokenText.value = '';
    previewPanel.hidden = true;
    renderNormalizationWarnings([]);
  });
}

document.querySelector('#voice-preview').addEventListener('click', async () => {
  setVoiceStatus(statusNode, '正在准备朗读文本…');
  try {
    const payload = await jsonRequest('/api/voice/generation-previews', {
      method: 'POST',
      body: JSON.stringify({
        text: document.querySelector('#voice-text').value,
        spoken_text: spokenTextEdited ? spokenText.value : undefined,
        language_mode: document.querySelector('#voice-language-mode').value,
      }),
    });
    currentPreview = payload.preview;
    spokenText.value = currentPreview.spoken_text;
    spokenTextEdited = false;
    languageResult.textContent = currentPreview.warning
      ? `检测语言：${currentPreview.detected_language}。${currentPreview.warning}`
      : `检测语言：${currentPreview.detected_language}（已验证）`;
    renderNormalizationWarnings(currentPreview.normalization_warnings || []);
    previewPanel.hidden = false;
    setVoiceStatus(statusNode, '请确认朗读文本与语言结果。', 'attention');
  } catch (error) {
    setVoiceStatus(statusNode, '准备朗读文本失败。请检查文本后重试。', 'error');
  }
});

spokenText.addEventListener('input', () => {
  spokenTextEdited = true;
  currentPreview = null;
  languageResult.textContent = '朗读文本已修改，请再次预览语言结果。';
  renderNormalizationWarnings([]);
});

document.querySelector('#voice-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  setVoiceStatus(statusNode, '正在生成…');
  try {
    if (!currentPreview) throw new Error('请先预览并确认朗读文本');
    const style = document.querySelector('#voice-style').value;
    await jsonRequest('/api/voice/generations', {
      method: 'POST',
      body: JSON.stringify({
        profile_id: profileSelect.value,
        text: document.querySelector('#voice-text').value,
        spoken_text: spokenText.value,
        language_mode: document.querySelector('#voice-language-mode').value,
        dictionary_revision: currentPreview.dictionary_revision,
        allow_unverified_language: !currentPreview.language_verified,
        style,
        style_instruction: style === 'custom'
          ? document.querySelector('#voice-custom-style').value
          : undefined,
        speed: document.querySelector('#voice-speed').value,
      }),
    });
    currentPreview = null;
    previewPanel.hidden = true;
    await loadGenerations();
    setVoiceStatus(statusNode, '');
    startGenerationPolling();
    dirtyVoiceSections.delete('generation-form');
  } catch (error) {
    const needsPreview = !currentPreview;
    setVoiceStatus(
      statusNode,
      needsPreview ? '请先预览并确认朗读文本。' : '生成语音失败。请检查设置后重试。',
      needsPreview ? 'attention' : 'error',
    );
  }
});

document.querySelector('#voice-export').addEventListener('click', async () => {
  const generationId = actionGeneration.value;
  const sampleRateValue = document.querySelector('#voice-export-sample-rate').value;
  setVoiceStatus(statusNode, '正在创建派生文件…');
  try {
    const payload = await jsonRequest(`/api/voice/generations/${encodeURIComponent(generationId)}/exports`, {
      method: 'POST',
      body: JSON.stringify({
        format: document.querySelector('#voice-export-format').value,
        sample_rate: sampleRateValue ? Number(sampleRateValue) : undefined,
      }),
    });
    const download = document.createElement('a');
    download.href = `/api/voice/generations/${encodeURIComponent(generationId)}/assets/${encodeURIComponent(payload.export.export_id)}`;
    download.download = `sovoice-${generationId}.${payload.export.format}`;
    download.click();
    await loadGenerations();
    setVoiceStatus(statusNode, '');
    startGenerationPolling();
  } catch (error) {
    setVoiceStatus(statusNode, '创建派生文件失败。请重试。', 'error');
  }
});

document.querySelector('#voice-delete').addEventListener('click', async () => {
  if (!document.querySelector('#voice-delete-confirm').checked) {
    setVoiceStatus(statusNode, '请先确认删除范围。', 'attention');
    return;
  }
  const generationId = actionGeneration.value;
  setVoiceStatus(statusNode, '正在删除…');
  try {
    await jsonRequest(`/api/voice/generations/${encodeURIComponent(generationId)}`, { method: 'DELETE' });
    document.querySelector('#voice-delete-confirm').checked = false;
    await loadGenerations();
    setVoiceStatus(statusNode, '');
    startGenerationPolling();
  } catch (error) {
    setVoiceStatus(statusNode, '删除生成记录失败。请重试。', 'error');
  }
});

for (const link of document.querySelectorAll('.left-rail a')) {
  link.addEventListener('click', (event) => {
    if (dirtyVoiceSections.size === 0) return;
    if (!window.confirm('有尚未提交或保存的语音设置。确定放弃修改并离开吗？')) {
      event.preventDefault();
      return;
    }
    dirtyVoiceSections.clear();
  });
}

window.addEventListener('beforeunload', (event) => {
  stopGenerationPolling();
  stopDesignPolling();
  if (dirtyVoiceSections.size === 0) return;
  event.preventDefault();
  event.returnValue = '';
});
loadStudio().catch(() => {
  setVoiceStatus(statusNode, '语音工作室加载失败。请刷新页面。', 'error');
});
