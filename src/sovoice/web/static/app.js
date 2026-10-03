import './summary-markdown.js';
import {
  activateMediaSelection,
  buildMediaInboxView,
  clearMediaSelection,
  isCurrentMediaRequest,
  loadBoundMediaTranscript,
  loadMediaTextArtifact,
  loadSelectedMediaDetail,
  mediaContentTypeLabel,
  mediaHue,
  mediaPlatformLabel,
  mediaQueueStatus,
  parseAcceptedUrls,
  refreshMediaState,
  transcriptSegmentAnchorId,
} from './media-ui.js';
import {
  createSileroMicVad,
  Pcm16kFramer,
  RealtimePcmSession,
} from './realtime-recording.js';

(function () {
  const body = document.body;
  const readingSize = document.querySelector('#reading-text-size');
  function applyReadingSize(value) {
    const size = ['18', '20', '22'].includes(value) ? value : '20';
    document.documentElement.style.setProperty('--reading-text-size', `${size}px`);
    if (readingSize) readingSize.value = size;
    return size;
  }
  try { applyReadingSize(window.localStorage.getItem('sovoice-reading-text-size')); }
  catch { applyReadingSize('20'); }
  readingSize?.addEventListener('change', () => {
    const size = applyReadingSize(readingSize.value);
    try { window.localStorage.setItem('sovoice-reading-text-size', size); } catch { /* Session-only when storage is unavailable. */ }
  });
  if (!body || String(body.getAttribute('data-page') || '') !== 'desktop') return;

  const WORKBENCH_ARTIFACT_VIEWS = {
    md: { label: 'MD', detailView: 'md', copyable: true },
    txt: { label: 'TXT', detailView: 'transcript', copyable: true },
    srt: { label: 'SRT', detailView: 'srt', copyable: true },
  };
  const ON_DEMAND_SUMMARY_LABELS = {
    standard: '普通摘要',
    chapter: '章节摘要',
  };
  const ACTIVE_SUMMARY_STATUSES = new Set([
    'waiting_transcript',
    'waiting_classification',
    'queued',
    'processing',
    'leased',
    'running',
  ]);
  const MEDIA_FILTER_IDS = [
    'media-filter-completion',
    'media-filter-status',
    'media-filter-platform',
    'media-filter-creator',
    'media-filter-subscription',
    'media-filter-date-from',
    'media-filter-date-to',
  ];
  const MEDIA_FILTER_URL_PARAMS = {
    'media-filter-completion': 'completion',
    'media-filter-status': 'status',
    'media-filter-platform': 'platform',
    'media-filter-creator': 'creator',
    'media-filter-subscription': 'subscription',
    'media-filter-date-from': 'from',
    'media-filter-date-to': 'to',
  };
  const LEFT_RAIL_WIDTH_KEY = 'sovoice-left-rail-width';
  const LEFT_RAIL_WIDTH_DEFAULT = 260;
  const LEFT_RAIL_WIDTH_MIN = 220;
  const LEFT_RAIL_WIDTH_MAX = 520;
  const ENV_VARIABLE_NAME_PATTERN = /^[A-Za-z_][A-Za-z0-9_]*$/;

  function showToast(message, isError = false) {
    let node = document.querySelector('.toast');
    if (!node) {
      node = document.createElement('div');
      node.className = 'toast';
      node.setAttribute('role', 'status');
      node.setAttribute('aria-live', 'polite');
      node.setAttribute('aria-atomic', 'true');
      document.body.appendChild(node);
    }
    node.textContent = message;
    node.setAttribute('role', isError ? 'alert' : 'status');
    node.setAttribute('aria-live', isError ? 'assertive' : 'polite');
    node.classList.toggle('error', isError);
    node.classList.add('show');
    window.clearTimeout(showToast.timer);
    showToast.timer = window.setTimeout(
      () => node.classList.remove('show'),
      isError ? 6000 : 2500,
    );
  }

  function setStatus(text, isError) {
    const status = document.querySelector('#home-status');
    if (!status) return;
    const message = String(text || '');
    status.textContent = message;
    status.hidden = !message;
    status.classList.toggle('error', !!isError);
    status.setAttribute('role', isError ? 'alert' : 'status');
    status.setAttribute('aria-live', isError ? 'assertive' : 'polite');
  }

  function intOrDefault(value, fallback) {
    const parsed = Number.parseInt(String(value || ''), 10);
    if (Number.isFinite(parsed) && parsed > 0) return parsed;
    return fallback;
  }

  function floatOrDefault(value, fallback) {
    const parsed = Number.parseFloat(String(value || ''));
    if (Number.isFinite(parsed)) return parsed;
    return fallback;
  }

  const MODEL_MODE_PRESETS = {
    mlx_audio_8bit_bf16: {
      backend: 'mlx_audio',
      profile: 'mlx_audio_8bit_bf16',
      label: 'MLX 8bit + BF16 aligner',
      model: 'mlx-community/Qwen3-ASR-1.7B-8bit',
      forcedAligner: 'mlx-community/Qwen3-ForcedAligner-0.6B-bf16',
    },
    mlx_audio_4bit_bf16: {
      backend: 'mlx_audio',
      profile: 'mlx_audio_4bit_bf16',
      label: 'MLX 4bit + BF16 aligner',
      model: 'mlx-community/Qwen3-ASR-1.7B-4bit',
      forcedAligner: 'mlx-community/Qwen3-ForcedAligner-0.6B-bf16',
    },
  };

  function resolveModelModePreset(mode) {
    return MODEL_MODE_PRESETS[mode] || MODEL_MODE_PRESETS.mlx_audio_4bit_bf16;
  }

  async function requestJson(url, options) {
    const resp = await fetch(url, options);
    let data = {};
    try {
      data = await resp.json();
    } catch (_) {
      data = {};
    }
    if (!resp.ok) {
      const detail = String(data.detail || data.error || `HTTP ${resp.status}`);
      throw new Error(detail);
    }
    return data;
  }

  function postJson(url, payload) {
    return requestJson(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  }

  function selectedMediaChat() {
    const mediaId = String(state.selectedMediaId || '');
    if (!mediaId) return null;
    if (!state.mediaChatSessions.has(mediaId)) {
      state.mediaChatSessions.set(mediaId, { sessionId: '', turns: [] });
    }
    return state.mediaChatSessions.get(mediaId);
  }

  function renderMediaChat() {
    const container = document.querySelector('#media-chat-messages');
    if (!container) return;
    const chat = selectedMediaChat();
    container.replaceChildren();
    if (!chat || chat.turns.length === 0) return;
    for (const turn of chat.turns) {
      for (const role of ['user', 'assistant']) {
        const message = document.createElement('p');
        message.className = `media-chat-message ${role}`;
        message.textContent = String(turn[role] || '');
        container.appendChild(message);
      }
    }
    container.scrollTop = container.scrollHeight;
  }

  async function submitMediaChat() {
    const mediaId = String(state.selectedMediaId || '');
    const input = document.querySelector('#media-chat-input');
    const send = document.querySelector('#media-chat-send');
    const status = document.querySelector('#media-chat-status');
    const message = String(input?.value || '').trim();
    if (!mediaId || !message || !input || !send) return;
    const chat = selectedMediaChat();
    if (!chat) return;
    input.disabled = true;
    send.disabled = true;
    if (status) {
      status.textContent = chat.sessionId ? '正在继续对话…' : '正在载入字幕并开启对话…';
      status.classList.remove('error');
    }
    try {
      const payload = { message };
      if (chat.sessionId) payload.session_id = chat.sessionId;
      const result = await postJson(`/api/media/${encodeURIComponent(mediaId)}/chat`, payload);
      chat.sessionId = String(result.session_id || '');
      chat.turns.push({ user: message, assistant: String(result.reply || '') });
      input.value = '';
      if (status) {
        status.textContent = result.context_initialized ? '已用字幕开启对话。' : '';
      }
      if (mediaId === state.selectedMediaId) renderMediaChat();
    } catch (error) {
      if (status) {
        status.textContent = String(error?.message || '发送失败，请重试。');
        status.classList.add('error');
      }
    } finally {
      input.disabled = false;
      send.disabled = false;
      input.focus();
    }
  }

  function deleteJson(url) {
    return requestJson(url, { method: 'DELETE' });
  }

  function setAuthGate(open, message) {
    const gate = document.querySelector('#auth-gate');
    const status = document.querySelector('#auth-status');
    if (gate) gate.hidden = !open;
    if (status) status.textContent = String(message || '');
  }

  function clampLeftRailWidth(width) {
    const viewportLimit = Math.max(LEFT_RAIL_WIDTH_DEFAULT, Math.floor(window.innerWidth * 0.5));
    return Math.round(Math.min(Math.max(width, LEFT_RAIL_WIDTH_MIN), LEFT_RAIL_WIDTH_MAX, viewportLimit));
  }

  function setLeftRailWidth(width, { persist = false } = {}) {
    const shell = document.querySelector('.home-shell');
    const resizer = document.querySelector('#left-rail-resizer');
    if (!shell || !resizer) return;
    const next = clampLeftRailWidth(Number(width) || LEFT_RAIL_WIDTH_DEFAULT);
    shell.style.setProperty('--left-rail-width', `${next}px`);
    resizer.setAttribute('aria-valuenow', String(next));
    if (!persist) return;
    try {
      window.sessionStorage.setItem(LEFT_RAIL_WIDTH_KEY, String(next));
    } catch (_) {
      // Layout persistence is optional when browser storage is unavailable.
    }
  }

  function wireLeftRailResizer() {
    const shell = document.querySelector('.home-shell');
    const resizer = document.querySelector('#left-rail-resizer');
    if (!shell || !resizer) return;
    try {
      const stored = Number(window.sessionStorage.getItem(LEFT_RAIL_WIDTH_KEY));
      if (Number.isFinite(stored) && stored > 0) setLeftRailWidth(stored);
    } catch (_) {
      // Keep the CSS default when browser storage is unavailable.
    }

    let startX = 0;
    let startWidth = LEFT_RAIL_WIDTH_DEFAULT;
    let resizing = false;
    const finishResize = () => {
      if (!resizing) return;
      resizing = false;
      document.body.classList.remove('resizing-left-rail');
      setLeftRailWidth(parseFloat(getComputedStyle(shell).getPropertyValue('--left-rail-width')), { persist: true });
    };
    resizer.addEventListener('mousedown', (event) => {
      if (event.button !== 0) return;
      startX = event.clientX;
      startWidth = document.querySelector('.left-rail')?.getBoundingClientRect().width || LEFT_RAIL_WIDTH_DEFAULT;
      resizing = true;
      document.body.classList.add('resizing-left-rail');
      event.preventDefault();
    });
    window.addEventListener('mousemove', (event) => {
      if (!resizing) return;
      setLeftRailWidth(startWidth + event.clientX - startX);
    });
    window.addEventListener('mouseup', finishResize);
    window.addEventListener('blur', finishResize);
    resizer.addEventListener('keydown', (event) => {
      if (!['ArrowLeft', 'ArrowRight', 'Home'].includes(event.key)) return;
      event.preventDefault();
      const current = parseFloat(getComputedStyle(shell).getPropertyValue('--left-rail-width'))
        || LEFT_RAIL_WIDTH_DEFAULT;
      const next = event.key === 'Home'
        ? LEFT_RAIL_WIDTH_DEFAULT
        : current + (event.key === 'ArrowRight' ? 20 : -20);
      setLeftRailWidth(next, { persist: true });
    });
  }

  function wirePaneResizer({ resizer, target, container, property, direction, minFactor, maxFactor, remainingMin }) {
    if (!resizer || !target || !container) return;
    let baseWidth = 0;
    let startX = 0;
    let startWidth = 0;
    let resizing = false;
    const initialize = () => {
      if (baseWidth > 0) return;
      baseWidth = target.getBoundingClientRect().width;
      resizer.setAttribute('aria-valuemin', String(Math.round(baseWidth * minFactor)));
      resizer.setAttribute('aria-valuemax', String(Math.round(baseWidth * maxFactor)));
    };
    const setWidth = (width) => {
      initialize();
      const min = baseWidth * minFactor;
      const max = Math.min(baseWidth * maxFactor, container.getBoundingClientRect().width - remainingMin);
      const next = Math.round(Math.min(Math.max(width, min), Math.max(min, max)));
      container.style.setProperty(property, `${next}px`);
      resizer.setAttribute('aria-valuenow', String(next));
    };
    const finish = () => {
      if (!resizing) return;
      resizing = false;
      resizer.classList.remove('is-resizing');
      document.body.classList.remove('resizing-pane');
    };
    resizer.addEventListener('mousedown', (event) => {
      if (event.button !== 0) return;
      initialize();
      startX = event.clientX;
      startWidth = target.getBoundingClientRect().width;
      resizing = true;
      resizer.classList.add('is-resizing');
      document.body.classList.add('resizing-pane');
      event.preventDefault();
    });
    window.addEventListener('mousemove', (event) => {
      if (resizing) setWidth(startWidth + ((event.clientX - startX) * direction));
    });
    window.addEventListener('mouseup', finish);
    window.addEventListener('blur', finish);
    resizer.addEventListener('keydown', (event) => {
      if (!['ArrowLeft', 'ArrowRight', 'Home'].includes(event.key)) return;
      event.preventDefault();
      initialize();
      const current = target.getBoundingClientRect().width;
      const next = event.key === 'Home'
        ? baseWidth
        : current + ((event.key === 'ArrowRight' ? 20 : -20) * direction);
      setWidth(next);
    });
  }

  function wirePaneResizers() {
    wirePaneResizer({
      resizer: document.querySelector('#library-pane-resizer'),
      target: document.querySelector('#library-page'),
      container: document.querySelector('.home-main'),
      property: '--library-pane-width',
      direction: 1,
      minFactor: 2 / 3,
      maxFactor: 1.5,
      remainingMin: 420,
    });
    wirePaneResizer({
      resizer: document.querySelector('#workbench-pane-resizer'),
      target: document.querySelector('.workbench-right-column'),
      container: document.querySelector('.workbench-layout'),
      property: '--workbench-right-width',
      direction: -1,
      minFactor: 0.5,
      maxFactor: 4 / 3,
      remainingMin: 210,
    });
  }

  function exchangeBrowserSession(credential) {
    const headers = { 'Content-Type': 'application/json' };
    const value = String(credential || '').trim();
    if (value) headers.Authorization = `Bearer ${value}`;
    return requestJson('/api/auth/session', {
      method: 'POST',
      headers,
      body: '{}',
    });
  }

  async function ensureBrowserSession() {
    // Future remote User gate: private LAN browsers auto-exchange a local session.
    // Retain this fallback for non-private clients; ask before deleting it as unused UI.
    const current = await fetch('/api/auth/session', { cache: 'no-store' });
    if (current.ok) return true;
    try {
      await exchangeBrowserSession('');
      return true;
    } catch (_) {
      setAuthGate(true, '跨设备访问需要 User 管理员凭证。');
      return false;
    }
  }

  function setRunButtonsDisabled(disabled) {
    const runBtn = document.querySelector('#home-btn-run');
    if (runBtn) {
      runBtn.disabled = !!disabled;
      runBtn.setAttribute('aria-busy', disabled ? 'true' : 'false');
    }
  }

  function setRecordingControls(recording) {
    const start = document.querySelector('#home-record-start');
    const stop = document.querySelector('#home-record-stop');
    if (start) start.disabled = !!recording;
    if (stop) stop.disabled = !recording;
  }

  function setRecordingStatus(text) {
    const status = document.querySelector('#home-record-status');
    if (status) status.textContent = text;
  }

  function updateRecordMeter(level, speaking) {
    const bar = document.querySelector('#home-record-meter span');
    if (bar) bar.style.width = `${Math.max(0, Math.min(100, Math.round(level * 240)))}%`;
    setRecordingStatus(`${formatDuration((Date.now() - state.recordingStartedAt) / 1000)} · ${speaking ? '有声' : '安静'}`);
  }

  function stopRecordingCapture() {
    window.clearTimeout(state.recordingTimeout);
    state.recordingTimeout = 0;
    if (state.recordingVadStop) state.recordingVadStop();
    state.recordingVadStop = null;
    if (state.recordingStream) {
      for (const track of state.recordingStream.getTracks()) track.stop();
    }
    state.recordingStream = null;
  }

  function armRecordingTimeout() {
    window.clearTimeout(state.recordingTimeout);
    state.recordingTimeout = window.setTimeout(
      () => failRealtimeRecording(new Error('实时录音会话已超时。')),
      120_000,
    );
    state.recordingTimeoutArmedAt = Date.now();
  }

  async function startRealtimeRecording() {
    const AudioContextCtor = window.AudioContext || window.webkitAudioContext;
    if (!navigator.mediaDevices?.getUserMedia || !AudioContextCtor) {
      setStatus('当前浏览器不支持录音。', true);
      return;
    }
    if (state.recordingSession || state.recordingStopping) return;
    let stream = null;
    let session = null;
    let vad = null;
    let audioContext = null;
    try {
      const workers = await requestJson('/api/workers', { cache: 'no-store' });
      const worker = (workers.workers || []).find(
        (item) => item.health === 'online' && (item.capabilities || []).includes('realtime_asr'),
      );
      if (!worker) throw new Error('没有可用的实时转写节点。');
      stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      audioContext = new AudioContextCtor();
      await audioContext.resume();
      const created = await postJson('/api/realtime/sessions', {
        worker_id: worker.worker_id,
        content_type: 'audio/wav',
      });
      session = new RealtimePcmSession({
        sessionId: created.session.session_id,
        onPartial: () => setStatus('已在语音停顿处完成一次部分转写。', false),
        onError: (error) => failRealtimeRecording(error),
      });
      vad = await createSileroMicVad({
        stream,
        audioContext,
        onSpeechEnd: () => session.flush(true),
        onFrameProcessed: (probabilities) => {
          const confidence = Number(probabilities?.isSpeech || 0);
          updateRecordMeter(confidence, confidence >= 0.5);
        },
      });
      const source = audioContext.createMediaStreamSource(stream);
      const processor = audioContext.createScriptProcessor(4096, 1, 1);
      const mutedOutput = audioContext.createGain();
      mutedOutput.gain.value = 0;
      const framer = new Pcm16kFramer(audioContext.sampleRate);
      processor.addEventListener('audioprocess', (event) => {
        const input = event.inputBuffer.getChannelData(0);
        for (const frame of framer.push(input)) session.pushFrame(frame);
        if (Date.now() - state.recordingTimeoutArmedAt >= 5000) armRecordingTimeout();
      });
      source.connect(processor);
      processor.connect(mutedOutput);
      mutedOutput.connect(audioContext.destination);

      state.recordingStartedAt = Date.now();
      state.recordingStream = stream;
      state.recordingSession = session;
      state.recordingFramer = framer;
      state.recordingVadStop = () => {
        processor.disconnect();
        mutedOutput.disconnect();
        source.disconnect();
        vad.destroy().catch(() => {}).finally(() => audioContext.close().catch(() => {}));
      };
      armRecordingTimeout();
      setRecordingControls(true);
      setStatus('录音中。', false);
    } catch (err) {
      if (session) {
        await session.cancel().catch(() => {});
      }
      if (vad) await vad.destroy().catch(() => {});
      if (stream) {
        for (const track of stream.getTracks()) track.stop();
      }
      if (audioContext) await audioContext.close().catch(() => {});
      stopRecordingCapture();
      state.recordingSession = null;
      state.recordingFramer = null;
      setRecordingControls(false);
      setRecordingStatus('未录音');
      setStatus(recordingFailureMessage(err), true);
    }
  }

  function recordingFailureMessage(err) {
    const name = String(err?.name || '');
    if (name === 'NotAllowedError' || name === 'SecurityError') {
      return '麦克风权限被拒绝，请在浏览器设置中允许麦克风后重试。';
    }
    if (name === 'NotFoundError' || name === 'DevicesNotFoundError') {
      return '未找到可用麦克风。请连接麦克风后重试。';
    }
    return String(err?.message || '录音失败。请检查麦克风后重试。');
  }

  async function stopRealtimeRecording() {
    const session = state.recordingSession;
    if (!session || state.recordingStopping) return;
    state.recordingStopping = true;
    setRecordingStatus('正在处理录音…');
    setRecordingControls(false);
    stopRecordingCapture();
    try {
      const duration = (Date.now() - state.recordingStartedAt) / 1000;
      const tail = state.recordingFramer?.takeTail() || new Int16Array();
      const finalized = await session.finish(tail);
      setRecordingStatus(`已录音 ${formatDuration(duration)}`);
      setStatus(
        finalized.result?.main_transcript
          ? '录音已结束，并生成了最终转写。'
          : '录音已结束。',
        false,
      );
    } catch (error) {
      await session.cancel().catch(() => {});
      setRecordingStatus('未录音');
      setStatus(recordingFailureMessage(error), true);
    } finally {
      state.recordingSession = null;
      state.recordingFramer = null;
      state.recordingStopping = false;
    }
  }

  async function failRealtimeRecording(error) {
    const session = state.recordingSession;
    if (!session || state.recordingStopping) return;
    state.recordingStopping = true;
    stopRecordingCapture();
    await session.cancel().catch(() => {});
    state.recordingSession = null;
    state.recordingFramer = null;
    state.recordingStopping = false;
    setRecordingControls(false);
    setRecordingStatus('未录音');
    setStatus(recordingFailureMessage(error), true);
  }

  async function submitMediaUrls(forceBatch) {
    const textarea = document.querySelector('#home-url-textarea');
    if (!textarea) return;
    const text = String(textarea.value || '');
    const accepted = parseAcceptedUrls(text);
    if (accepted.length === 0) {
      setStatus('未检测到有效 URL。', true);
      return;
    }

    setRunButtonsDisabled(true);
    setStatus('正在提交…', false);
    try {
      if (!forceBatch && accepted.length === 1) {
        const result = await postJson('/api/media', { url: accepted[0] });
        const mediaId = String(result?.media?.media_id || '');
        setStatus(result.reused ? '媒体已存在，已复用处理目标。' : '媒体已入队，等待处理节点。', false);
        await loadMedia();
        if (mediaId) await selectMedia(mediaId);
      } else {
        let reused = 0;
        let created = 0;
        for (const url of accepted) {
          const result = await postJson('/api/media', { url });
          if (result.reused) reused += 1;
          else created += 1;
        }
        setStatus(
          `批量媒体已处理：新建 ${created} 条，复用 ${reused} 条；模型与语言由处理节点能力统一决定。`,
          false
        );
      }
      textarea.value = '';
      if (forceBatch || accepted.length > 1) await loadMedia();
    } catch (err) {
      setStatus('提交失败。请检查链接后重试。', true);
    } finally {
      setRunButtonsDisabled(false);
    }
  }

  async function uploadLocalMedia(file) {
    if (!file) return false;
    const note = document.querySelector('#home-media-note');
    const fileInput = document.querySelector('#home-media-file');
    const libraryInput = document.querySelector('#home-media-library-file');
    setRunButtonsDisabled(true);
    if (fileInput) fileInput.disabled = true;
    if (libraryInput) libraryInput.disabled = true;
    let sessionId = '';
    try {
      if (!globalThis.crypto?.subtle) {
        throw new Error('当前浏览器环境无法计算安全摘要，请通过 HTTPS 或本机地址打开 SoVoice。');
      }
      if (!file.size) throw new Error('文件为空。');
      const chunkSize = 512 * 1024;
      setStatus(`正在创建媒体中转：${file.name}`, false);
      const created = await postJson('/api/relay/uploads', {
        filename: file.name,
        total_size: file.size,
        chunk_size: Math.min(chunkSize, file.size),
        purpose: 'media_transcribe',
      });
      sessionId = String(created.upload?.session_id || '');
      if (!sessionId) throw new Error('Hub 未返回上传会话。');
      for (let offset = 0, number = 0; offset < file.size; offset += chunkSize, number += 1) {
        const chunk = await file.slice(offset, Math.min(offset + chunkSize, file.size)).arrayBuffer();
        setStatus(`正在上传：${file.name} · ${number + 1}/${Math.ceil(file.size / chunkSize)}`, false);
        await postJson(`/api/relay/uploads/${encodeURIComponent(sessionId)}/chunks`, {
          chunk_number: number,
          sha256: await sha256Hex(chunk),
          data_base64: arrayBufferBase64(chunk),
        });
      }
      const result = await postJson(`/api/relay/uploads/${encodeURIComponent(sessionId)}/finalize`, {});
      sessionId = ''; // The Hub now owns the finalized media; do not cancel it on a later UI error.
      const mediaId = String(result.media?.media_id || '');
      if (note) note.textContent = result.reused ? `已复用媒体：${file.name}` : `已加入资料库：${file.name}`;
      setStatus(result.reused ? '本地媒体已复用。' : '本地媒体已入队，等待处理节点。', false);
      await loadMedia();
      if (mediaId) await selectMedia(mediaId);
      return true;
    } catch (err) {
      if (sessionId) {
        try {
          await deleteJson(`/api/relay/uploads/${encodeURIComponent(sessionId)}`);
        } catch (_) {
          // Offline cleanup falls back to the Hub's upload expiry.
        }
      }
      setStatus('上传失败。请检查文件后重试。', true);
      return false;
    } finally {
      if (fileInput) {
        fileInput.disabled = false;
        fileInput.value = '';
      }
      if (libraryInput) {
        libraryInput.disabled = false;
        libraryInput.value = '';
      }
      setRunButtonsDisabled(false);
    }
  }

  async function sha256Hex(buffer) {
    const digest = await crypto.subtle.digest('SHA-256', buffer);
    return [...new Uint8Array(digest)]
      .map((value) => value.toString(16).padStart(2, '0'))
      .join('');
  }

  function arrayBufferBase64(buffer) {
    const bytes = new Uint8Array(buffer);
    let binary = '';
    const stride = 0x8000;
    for (let offset = 0; offset < bytes.length; offset += stride) {
      binary += String.fromCharCode(...bytes.subarray(offset, offset + stride));
    }
    return btoa(binary);
  }

  function clearLocalMediaPreview() {
    if (state.pendingMediaUrl) URL.revokeObjectURL(state.pendingMediaUrl);
    state.pendingMediaFile = null;
    state.pendingMediaUrl = '';
    const panel = document.querySelector('#home-media-preview-panel');
    const video = document.querySelector('#home-media-video-preview');
    const audio = document.querySelector('#home-media-audio-preview');
    const note = document.querySelector('#home-media-note');
    const inputs = [
      document.querySelector('#home-media-file'),
      document.querySelector('#home-media-library-file'),
    ];
    if (panel) panel.hidden = true;
    for (const media of [video, audio]) {
      if (!media) continue;
      media.pause();
      media.removeAttribute('src');
      media.load();
      media.hidden = true;
    }
    if (note) note.textContent = '选择文件后下方显示播放器预览';
    for (const input of inputs) {
      if (input) input.value = '';
    }
  }

  function fileLooksVideo(file) {
    const type = String(file?.type || '').toLowerCase();
    if (type.startsWith('video/')) return true;
    const name = String(file?.name || '').toLowerCase();
    return /\.(mp4|webm|mov|m4v|mkv|avi|mpeg|mpg)$/.test(name);
  }

  function showLocalMediaPreview(file) {
    if (!file) return;
    clearLocalMediaPreview();
    const panel = document.querySelector('#home-media-preview-panel');
    const title = document.querySelector('#home-media-preview-name');
    const meta = document.querySelector('#home-media-preview-meta');
    const note = document.querySelector('#home-media-note');
    const video = document.querySelector('#home-media-video-preview');
    const audio = document.querySelector('#home-media-audio-preview');
    if (!panel || !video || !audio) return;
    const url = URL.createObjectURL(file);
    state.pendingMediaFile = file;
    state.pendingMediaUrl = url;
    const player = fileLooksVideo(file) ? video : audio;
    player.src = url;
    player.hidden = false;
    panel.hidden = false;
    if (title) title.textContent = file.name || '本地文件预览';
    if (meta) {
      const mb = Number(file.size || 0) / (1024 * 1024);
      meta.textContent = `${mb > 0 ? `${mb.toFixed(1)} MB` : '大小未知'} · 确认内容后加入资料库`;
    }
    if (note) note.textContent = `待确认：${file.name || '本地文件'}`;
    setStatus('', false);
  }

  async function uploadPendingLocalMedia() {
    if (!state.pendingMediaFile) {
      setStatus('请先选择本地音视频文件。', true);
      return;
    }
    const ok = await uploadLocalMedia(state.pendingMediaFile);
    if (ok) clearLocalMediaPreview();
  }

  function setRssStatus(text, isError, isAttention = false) {
    const status = document.querySelector('#home-rss-status');
    if (!status) return;
    status.textContent = text || '';
    status.classList.toggle('error', !!isError);
    status.classList.toggle('attention', !!isAttention && !isError);
    status.setAttribute('role', isError ? 'alert' : 'status');
    status.setAttribute('aria-live', isError ? 'assertive' : 'polite');
  }

  function formatTime(value) {
    if (!value) return '-';
    try {
      const date = new Date(value);
      if (Number.isNaN(date.getTime())) return String(value);
      const locale = document.documentElement.lang || navigator.languages?.[0] || navigator.language;
      return new Intl.DateTimeFormat(locale, {
        year: 'numeric',
        month: 'long',
        day: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
      }).format(date);
    } catch (_) {
      return String(value);
    }
  }

  function formatRelativeTime(value) {
    const timestamp = Date.parse(String(value || ''));
    if (!Number.isFinite(timestamp)) return '时间未知';
    const difference = timestamp - Date.now();
    const absolute = Math.abs(difference);
    const units = [
      ['year', 365 * 24 * 60 * 60 * 1000],
      ['month', 30 * 24 * 60 * 60 * 1000],
      ['day', 24 * 60 * 60 * 1000],
      ['hour', 60 * 60 * 1000],
      ['minute', 60 * 1000],
    ];
    const [unit, milliseconds] = units.find(([, size]) => absolute >= size) || ['minute', 60 * 1000];
    const locale = document.documentElement.lang || navigator.language || 'zh-CN';
    return new Intl.RelativeTimeFormat(locale, { numeric: 'auto' })
      .format(Math.round(difference / milliseconds), unit);
  }

  function formatTimestamp(seconds) {
    const total = Math.max(0, Math.floor(Number(seconds) || 0));
    const hh = Math.floor(total / 3600);
    const mm = Math.floor((total % 3600) / 60);
    const ss = total % 60;
    if (hh > 0) return `${hh}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}`;
    return `${mm}:${String(ss).padStart(2, '0')}`;
  }

  function formatDuration(value) {
    const seconds = Number(value);
    if (!Number.isFinite(seconds) || seconds <= 0) return '时长未知';
    return formatTimestamp(seconds);
  }

  function timestampToSeconds(value) {
    const match = String(value || '').match(/((?:\d+:)?\d+:\d{2})(?!\d)/);
    if (!match) return null;
    const parts = match[1].split(':').map((part) => Number.parseInt(part, 10));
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

  function summaryTimestampMatches(text) {
    return String(text || '').matchAll(
      /(【(?:约 )?((?:\d+:)?\d+:\d{2})】|约[ \t]+((?:\d+:)?\d+:\d{2})|(?<![\d约【\[–—-])((?:\d+:)?\d+:\d{2})(?![\d】\]–—-]))/g,
    );
  }

  function summaryTimestampIsSupported(seconds, transcriptVersionId) {
    const detail = state.selectedMediaDetail || {};
    if (
      !Number.isFinite(seconds)
      || !transcriptVersionId
      || String(detail.displayed_transcript_version?.version_id || '')
        !== String(transcriptVersionId)
    ) return false;
    const segments = Array.isArray(detail.transcript_segments)
      ? detail.transcript_segments
      : [];
    return segments.some((segment) => {
      const start = Number(segment?.start_ms) / 1000;
      const end = Number(segment?.end_ms) / 1000;
      return Number.isFinite(start)
        && (Math.floor(start) === seconds || (start <= seconds && seconds < end));
    });
  }

  function mediaExtensionFromPath(path) {
    const value = String(path || '').split('?', 1)[0].toLowerCase();
    const match = value.match(/\.([a-z0-9]+)$/);
    return match ? `.${match[1]}` : '';
  }

  function isVideoExtension(ext) {
    return ['.mp4', '.webm', '.mov', '.m4v', '.mkv', '.avi', '.mpeg', '.mpg'].includes(ext);
  }

  function isAudioExtension(ext) {
    return ['.aac', '.aiff', '.flac', '.m4a', '.mp3', '.ogg', '.opus', '.wav'].includes(ext);
  }

  function youtubeVideoId(url) {
    try {
      const parsed = new URL(String(url || ''));
      const host = parsed.hostname.toLowerCase().replace(/^www\./, '');
      if (host === 'youtu.be') return parsed.pathname.split('/').filter(Boolean)[0] || '';
      if (host === 'youtube.com' || host === 'm.youtube.com' || host === 'music.youtube.com') {
        if (parsed.pathname === '/watch') return parsed.searchParams.get('v') || '';
        if (
          parsed.pathname.startsWith('/shorts/') ||
          parsed.pathname.startsWith('/live/') ||
          parsed.pathname.startsWith('/embed/')
        ) {
          return parsed.pathname.split('/').filter(Boolean)[1] || '';
        }
      }
    } catch (_) {
      return '';
    }
    return '';
  }

  function bilibiliVideoId(url) {
    try {
      const parsed = new URL(String(url || ''));
      const host = parsed.hostname.toLowerCase();
      if (!host.endsWith('bilibili.com')) return null;
      const match = parsed.pathname.match(/\/video\/((?:BV|bv)[A-Za-z0-9]+|(?:av|AV)\d+)/);
      if (!match) return null;
      const id = match[1];
      return {
        id,
        aid: parsed.searchParams.get('aid') || (/^av/i.test(id) ? id.replace(/^av/i, '') : ''),
        bvid: /^bv/i.test(id) ? id : parsed.searchParams.get('bvid') || '',
        cid: parsed.searchParams.get('cid') || '',
        page: parsed.searchParams.get('p') || '1',
      };
    } catch (_) {
      return null;
    }
  }

  function youtubeEmbedUrl(videoId, seconds) {
    const url = new URL(`https://www.youtube.com/embed/${encodeURIComponent(videoId)}`);
    url.searchParams.set('controls', '1');
    url.searchParams.set('enablejsapi', '1');
    url.searchParams.set('origin', window.location.origin);
    url.searchParams.set('rel', '0');
    url.searchParams.set('playsinline', '1');
    url.searchParams.set('start', String(Math.max(0, Math.floor(Number(seconds) || 0))));
    return url.toString();
  }

  function bilibiliEmbedUrl(video, seconds, autoplay = false) {
    const url = new URL('https://player.bilibili.com/player.html');
    const aid = String(video?.aid || '').trim();
    const cid = String(video?.cid || '').trim();
    const bvid = String(video?.bvid || '').trim();
    if (aid) url.searchParams.set('aid', aid);
    if (cid) url.searchParams.set('cid', cid);
    if (bvid) url.searchParams.set('bvid', bvid);
    url.searchParams.set('p', String(video?.page || '1'));
    url.searchParams.set('t', String(Math.max(0, Math.floor(Number(seconds) || 0))));
    url.searchParams.set('as_wide', '1');
    url.searchParams.set('high_quality', '1');
    url.searchParams.set('danmaku', '0');
    url.searchParams.set('autoplay', autoplay ? '1' : '0');
    return url.toString();
  }

  function resolvePlayerSource(media) {
    const sourceUrl = String(media?.normalized_url || '').trim();
    const sourceMediaPath = String(media?.artifacts?.source_media || '').trim();
    const sourceMediaExt = mediaExtensionFromPath(sourceMediaPath);
    const sourceMediaUrl = media?.media_id && sourceMediaPath ? artifactUrl(String(media.media_id), 'source_media', false) : '';
    const sourceIsLocal = sourceUrl.startsWith('file:') || String(media?.download_provider || '') === 'local_file';

    if (sourceIsLocal && sourceMediaUrl && isVideoExtension(sourceMediaExt)) {
      return { kind: 'local_video', src: sourceMediaUrl, sourceUrl, note: '本地视频文件' };
    }
    if (sourceIsLocal && sourceMediaUrl && isAudioExtension(sourceMediaExt)) {
      return { kind: 'local_audio', src: sourceMediaUrl, sourceUrl, note: '本地音频文件' };
    }

    const youtubeId = youtubeVideoId(sourceUrl);
    if (youtubeId) {
      return {
        kind: 'youtube',
        src: youtubeEmbedUrl(youtubeId),
        sourceUrl,
        note: 'YouTube 嵌入播放器',
      };
    }

    const bilibili = bilibiliVideoId(sourceUrl);
    if (bilibili) {
      return {
        kind: 'bilibili',
        src: bilibiliEmbedUrl(bilibili, state.currentTime),
        sourceUrl,
        note: 'Bilibili 嵌入播放器',
      };
    }

    if (sourceMediaUrl && isVideoExtension(sourceMediaExt)) {
      return { kind: 'local_video', src: sourceMediaUrl, sourceUrl, note: '已下载视频文件' };
    }
    if (sourceMediaUrl && isAudioExtension(sourceMediaExt)) {
      return { kind: 'local_audio', src: sourceMediaUrl, sourceUrl, note: '已下载音频文件' };
    }

    return { kind: 'unavailable', src: '', sourceUrl, note: '当前媒体没有可嵌入的播放器。' };
  }

  function buildTimestampedSourceUrl(media, seconds) {
    const source = String(media?.normalized_url || '').trim();
    if (!source || !Number.isFinite(seconds)) return '';
    try {
      const parsed = new URL(source);
      const host = parsed.hostname.toLowerCase();
      if (host.includes('youtube.com') || host === 'youtu.be') {
        parsed.searchParams.set('t', String(Math.max(0, Math.floor(seconds))));
        return parsed.toString();
      }
      if (host.endsWith('bilibili.com')) {
        parsed.searchParams.set('t', String(Math.max(0, Math.floor(seconds))));
        return parsed.toString();
      }
    } catch (_) {
      return '';
    }
    return '';
  }

  function appendTimestampedText(node, text, onClick, transcriptVersionId) {
    const input = String(text || '');
    let cursor = 0;
    for (const match of summaryTimestampMatches(input)) {
      const label = String(match[1] || '');
      const startLabel = String(match[2] || match[3] || label);
      const index = Number(match.index || 0);
      const seconds = timestampToSeconds(startLabel);
      if (index > cursor) node.appendChild(document.createTextNode(input.slice(cursor, index)));
      if (
        seconds === null
        || !summaryTimestampIsSupported(seconds, transcriptVersionId)
      ) {
        node.appendChild(document.createTextNode(label));
      } else {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'timestamp-inline';
        btn.textContent = label;
        btn.setAttribute('aria-label', `跳转到 ${startLabel}`);
        btn.addEventListener('click', () => onClick(seconds));
        node.appendChild(btn);
      }
      cursor = index + label.length;
    }
    if (cursor < input.length) node.appendChild(document.createTextNode(input.slice(cursor)));
  }

  function renderSummaryPreview(container, text, onClick, transcriptVersionId) {
    globalThis.SoVoiceMarkdown.render(container, text,
      (node, value) => appendTimestampedText(node, value, onClick, transcriptVersionId));
  }

  function queueStatusLabel(media) {
    const targets = media?.target_statuses || {};
    const transcribe = mediaQueueStatus(targets.transcribe || media?.status);
    // A finished transcript is not the end of the work while its summary still runs.
    const status = transcribe.status === 'completed' && targets.summarize
      ? mediaQueueStatus(targets.summarize)
      : transcribe;
    if (status.status === 'processing') {
      const stage = {
        transcribe: '转字幕',
        analysis_route: '选择总结类型',
        analysis_generate: '生成总结',
      }[String(media?.current_stage || '')];
      return `${status.label}${stage ? ` · ${stage}` : ''}`;
    }
    return status.label;
  }

  function queueMediaTitle(media) {
    return String(media?.title || media?.normalized_url || media?.media_id || '未命名媒体');
  }

  function setQueueOpen(open) {
    const opening = !!open;
    const drawer = document.querySelector('#queue-drawer');
    const toggle = document.querySelector('#queue-toggle');
    const backdrop = document.querySelector('#queue-backdrop');
    const shell = document.querySelector('.home-shell');
    if (opening && !state.queueOpen) {
      state.queueReturnFocus = document.activeElement instanceof HTMLElement
        ? document.activeElement
        : toggle;
    }
    state.queueOpen = opening;
    if (shell) shell.inert = state.queueOpen;
    if (!state.queueOpen) {
      if (state.queueReturnFocus?.isConnected) state.queueReturnFocus.focus();
      state.queueReturnFocus = null;
    }
    if (drawer) {
      drawer.classList.toggle('open', state.queueOpen);
      drawer.setAttribute('aria-hidden', state.queueOpen ? 'false' : 'true');
    }
    if (toggle) {
      toggle.classList.toggle('active', state.queueOpen);
      toggle.setAttribute('aria-expanded', state.queueOpen ? 'true' : 'false');
    }
    if (backdrop) backdrop.hidden = !state.queueOpen;
    document.body.classList.toggle('queue-open', state.queueOpen);
    if (state.queueOpen) {
      window.requestAnimationFrame(() => document.querySelector('#queue-close')?.focus());
    }
  }

  function renderQueueDrawer(mediaItems) {
    const drawer = document.querySelector('#queue-drawer');
    const list = document.querySelector('#queue-list');
    const empty = document.querySelector('#queue-empty');
    const summary = document.querySelector('#queue-summary');
    const badge = document.querySelector('#queue-badge');
    if (!drawer || !list || !empty || !summary || !badge) return;

    const allMedia = Array.isArray(mediaItems) ? mediaItems : [];
    const activeMedia = allMedia.filter((media) => [
      media?.target_statuses?.transcribe || media?.status,
      media?.target_statuses?.summarize,
    ].some((status) => mediaQueueStatus(status).active));
    const visibleMedia = activeMedia.slice(0, 8);

    badge.hidden = false;
    badge.textContent = String(activeMedia.length);
    summary.textContent = activeMedia.length > 0 ? `${activeMedia.length} 个进行中` : '当前空闲';
    const renderSignature = JSON.stringify(visibleMedia.map((media) => [
      media.media_id,
      media.status,
      media.current_stage,
      media.title,
      media.created_at,
    ]));
    if (state.queueRenderSignature === renderSignature) return;
    state.queueRenderSignature = renderSignature;
    list.textContent = '';
    empty.hidden = visibleMedia.length > 0;

    for (const media of visibleMedia) {
      const mediaId = String(media.media_id || '').trim();
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'queue-item';
      item.dataset.status = mediaQueueStatus(
        media?.target_statuses?.transcribe || media?.status
      ).status;
      item.disabled = !mediaId;
      item.addEventListener('click', async () => {
        if (!mediaId) return;
        setQueueOpen(false);
        await selectMediaResult(mediaId);
      });

      const dot = document.createElement('span');
      dot.className = 'queue-dot';
      dot.setAttribute('aria-hidden', 'true');

      const body = document.createElement('div');
      const title = document.createElement('strong');
      title.textContent = queueMediaTitle(media);
      const meta = document.createElement('span');
      meta.textContent = [queueStatusLabel(media), formatTime(media.created_at)].filter(Boolean).join(' · ');
      body.append(title, meta);
      item.append(dot, body);
      list.appendChild(item);
    }
  }

  function renderMediaResults(mediaItems) {
    renderQueueDrawer(mediaItems);
    const list = document.querySelector('#media-list');
    const empty = document.querySelector('#media-list-empty');
    if (!list || !empty) return;

    list.innerHTML = '';
    if (!Array.isArray(mediaItems) || mediaItems.length === 0) {
      empty.style.display = 'block';
      return;
    }

    empty.style.display = 'none';
    for (const media of mediaItems) {
      const item = document.createElement('div');
      item.className = 'media-item';
      item.dataset.status = mediaQueueStatus(
        media?.target_statuses?.transcribe || media?.status
      ).status;
      item.dataset.mediaId = String(media.media_id || '');
      if (String(media.media_id || '') === state.selectedMediaId) {
        item.classList.add('active');
      }

      const title = document.createElement('div');
      title.className = 'media-title';
      title.textContent = String(
        media.title || media.normalized_url || media.media_id || '媒体'
      );

      const meta = document.createElement('div');
      meta.className = 'media-meta';
      meta.textContent = [queueStatusLabel(media), formatTime(media.created_at)].filter(Boolean).join(' · ');

      const main = document.createElement('button');
      main.type = 'button';
      main.className = 'media-item-main';
      main.setAttribute('aria-label', `${title.textContent || 'media'}，${meta.textContent}`);
      main.append(title, meta);
      main.addEventListener('click', () => selectMediaResult(String(media.media_id || '').trim()));

      const more = document.createElement('button');
      more.type = 'button';
      more.className = 'media-more-btn';
      more.textContent = '…';
      more.setAttribute('aria-label', `更多：${title.textContent || 'media'}`);
      more.setAttribute('aria-haspopup', 'menu');
      more.setAttribute('aria-expanded', 'false');

      const menu = document.createElement('div');
      menu.className = 'media-menu';
      menu.setAttribute('role', 'menu');
      menu.hidden = true;
      menu.addEventListener('click', (event) => event.stopPropagation());

      const retryBtn = document.createElement('button');
      retryBtn.type = 'button';
      retryBtn.className = 'media-menu-item';
      retryBtn.textContent = '重试';
      retryBtn.setAttribute('role', 'menuitem');
      retryBtn.disabled = mediaQueueStatus(
        media?.target_statuses?.transcribe || media?.status
      ).retryDisabled;
      retryBtn.addEventListener('click', async (event) => {
        event.stopPropagation();
        closeMediaMenus();
        await retryMediaResult(String(media.media_id || '').trim());
      });

      const summaryBtn = document.createElement('button');
      summaryBtn.type = 'button';
      summaryBtn.className = 'media-menu-item';
      summaryBtn.textContent = '重新生成总结';
      summaryBtn.setAttribute('role', 'menuitem');
      summaryBtn.disabled = !canSummarizeMedia(media);
      summaryBtn.addEventListener('click', async (event) => {
        event.stopPropagation();
        closeMediaMenus();
        await summarizeMediaResult(String(media.media_id || '').trim());
      });

      const deleteBtn = document.createElement('button');
      deleteBtn.type = 'button';
      deleteBtn.className = 'media-menu-item danger';
      const isWatchlaterMedia = !!String(media.watchlater_platform || '').trim()
        && !!String(media.watchlater_entry_id || '').trim();
      deleteBtn.textContent = isWatchlaterMedia ? '删除并忽略' : '删除';
      deleteBtn.setAttribute('role', 'menuitem');
      deleteBtn.addEventListener('click', (event) => {
        event.stopPropagation();
        deleteBtn.hidden = true;
        confirmRow.hidden = false;
        openMediaMenu(more, menu);
      });

      const confirmRow = document.createElement('div');
      confirmRow.className = 'media-confirm-row';
      confirmRow.hidden = true;

      const confirmBtn = document.createElement('button');
      confirmBtn.type = 'button';
      confirmBtn.className = 'media-confirm-delete';
      confirmBtn.textContent = isWatchlaterMedia ? '确认删除并忽略' : '确认删除';
      confirmBtn.addEventListener('click', async (event) => {
        event.stopPropagation();
        closeMediaMenus();
        await deleteMediaResult(String(media.media_id || '').trim());
      });

      const cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'media-confirm-cancel';
      cancelBtn.textContent = '取消';
      cancelBtn.addEventListener('click', (event) => {
        event.stopPropagation();
        confirmRow.hidden = true;
        deleteBtn.hidden = false;
        openMediaMenu(more, menu);
      });

      confirmRow.append(confirmBtn, cancelBtn);
      menu.appendChild(retryBtn);
      menu.appendChild(summaryBtn);
      menu.appendChild(deleteBtn);
      menu.appendChild(confirmRow);

      const actions = document.createElement('div');
      actions.className = 'media-actions';
      more.addEventListener('click', (event) => {
        event.stopPropagation();
        const shouldOpen = menu.hidden;
        closeMediaMenus();
        if (shouldOpen) openMediaMenu(more, menu);
      });
      actions.append(more, menu);
      item.append(main, actions);
      list.appendChild(item);
    }
  }

  function closeMediaMenus() {
    const portaledMenus = Array.from(document.querySelectorAll('body > .media-menu'));
    for (const menu of document.querySelectorAll('.media-menu')) {
      menu.hidden = true;
    }
    for (const button of document.querySelectorAll('.media-more-btn')) {
      button.setAttribute('aria-expanded', 'false');
    }
    for (const button of document.querySelectorAll('.media-menu-item.danger')) {
      button.hidden = false;
    }
    for (const row of document.querySelectorAll('.media-confirm-row')) {
      row.hidden = true;
    }
    for (const menu of portaledMenus) {
      menu.remove();
    }
  }

  function openMediaMenu(button, menu) {
    if (menu.parentElement !== document.body) document.body.appendChild(menu);
    menu.hidden = false;
    menu.style.visibility = 'hidden';
    const anchor = button.getBoundingClientRect();
    const bounds = menu.getBoundingClientRect();
    const gap = 6;
    const margin = 8;
    const railRight = button.closest('.left-rail')?.getBoundingClientRect().right || anchor.right;
    const right = Math.max(anchor.right, railRight) + gap;
    const left = right + bounds.width <= window.innerWidth - margin
      ? right
      : Math.max(margin, anchor.left - bounds.width - gap);
    const top = Math.min(
      Math.max(margin, anchor.top),
      Math.max(margin, window.innerHeight - bounds.height - margin),
    );
    menu.style.left = `${Math.round(left)}px`;
    menu.style.top = `${Math.round(top)}px`;
    menu.style.visibility = '';
    button.setAttribute('aria-expanded', 'true');
  }

  async function deleteMediaResult(mediaId) {
    const id = String(mediaId || '').trim();
    if (!id) return;
    try {
      await deleteJson(`/api/media/${encodeURIComponent(id)}`);
      if (state.selectedMediaId === id) {
        clearSelectedMediaResult();
        syncUrlState({ replace: true });
        await renderSelectedArtifact();
        setMediaFocusMode(false);
      }
      await loadMedia();
    } catch (err) {
      showToast('删除媒体失败。请重试。', true);
    }
  }

  async function retryMediaResult(mediaId) {
    const id = String(mediaId || '').trim();
    if (!id) return;
    try {
      await postJson(`/api/media/${encodeURIComponent(id)}/retry`, {});
      await loadMedia();
    } catch (err) {
      showToast('媒体重试失败。请重试。', true);
    }
  }

  function canSummarizeMedia(media) {
    const artifacts = media?.artifacts && typeof media.artifacts === 'object' ? media.artifacts : {};
    return artifacts.main_transcript === true;
  }

  async function summarizeMediaResult(mediaId, request = '') {
    const id = String(mediaId || '').trim();
    if (!id) return false;
    const payload = typeof request === 'string'
      ? (request ? { summary_kind: request } : {})
      : { ...(request || {}) };
    const projectedSummary = state.selectedMediaId === id
      ? state.selectedMediaDetail?.client_projection?.summary
      : null;
    const summaryKind = String(payload.summary_kind || (
      projectedSummary?.status === 'failed' ? projectedSummary.summary_kind : ''
    ) || '');
    if (summaryKind) payload.summary_kind = summaryKind;
    const summaryLabel = ON_DEMAND_SUMMARY_LABELS[summaryKind]
      || (summaryKind === 'legacy' ? '自定义摘要' : '');
    const setSummaryStatus = (text, isError = false) => {
      if (summaryKind === 'standard' || summaryKind === 'chapter') {
        const status = document.querySelector(`#media-${summaryKind}-summary-status`);
        if (!status) return;
        if (isError) status.dataset.actionError = 'true';
        else delete status.dataset.actionError;
        status.textContent = String(text || '');
        status.classList.toggle('error', isError);
        status.classList.remove('attention');
        status.setAttribute('role', isError ? 'alert' : 'status');
        status.setAttribute('aria-live', isError ? 'assertive' : 'polite');
      } else if (summaryKind === 'legacy') {
        setWorkbenchArtifactMessage(text, isError, true);
      } else {
        setChatGptStatus(text, isError, true);
      }
    };
    try {
      setSummaryStatus(summaryLabel ? `正在请求${summaryLabel}…` : '正在生成转述摘要…');
      await postJson(`/api/media/${encodeURIComponent(id)}/summarize`, payload);
      await loadMedia();
      setSummaryStatus(summaryLabel ? `${summaryLabel}等待处理。` : '转述摘要等待处理。');
      return true;
    } catch (err) {
      setSummaryStatus(
        `${summaryLabel || '转述摘要'}请求失败。请重试；如果再次失败，到“处理状态”查看详细原因。`,
        true,
      );
      return false;
    }
  }

  function currentMediaFilters() {
    return {
      completion: String(document.querySelector('#media-filter-completion')?.value || 'incomplete'),
      status: String(document.querySelector('#media-filter-status')?.value || ''),
      platform: String(document.querySelector('#media-filter-platform')?.value || ''),
      creator: String(document.querySelector('#media-filter-creator')?.value || ''),
      subscription: String(document.querySelector('#media-filter-subscription')?.value || ''),
      dateFrom: String(document.querySelector('#media-filter-date-from')?.value || ''),
      dateTo: String(document.querySelector('#media-filter-date-to')?.value || ''),
    };
  }

  function replaceMediaFilterOptions(selectId, defaultLabel, options) {
    const select = document.querySelector(`#${selectId}`);
    if (!select) return;
    const signature = JSON.stringify([defaultLabel, options]);
    if (select.dataset.optionsSignature === signature) return;
    const selected = String(select.value || '');
    select.textContent = '';
    const defaultOption = document.createElement('option');
    defaultOption.value = '';
    defaultOption.textContent = defaultLabel;
    select.appendChild(defaultOption);
    for (const item of options) {
      const option = document.createElement('option');
      option.value = typeof item === 'string' ? item : item.id;
      option.textContent = typeof item === 'string' ? item : item.label;
      select.appendChild(option);
    }
    select.value = Array.from(select.options).some((option) => option.value === selected)
      ? selected
      : '';
    select.dataset.optionsSignature = signature;
  }

  function renderMediaFilterOptions(options) {
    replaceMediaFilterOptions(
      'media-filter-platform',
      '全部平台',
      options.platforms.map((platform) => ({ id: platform, label: mediaPlatformLabel(platform) })),
    );
    replaceMediaFilterOptions('media-filter-creator', '全部创作者', options.creators);
    replaceMediaFilterOptions('media-filter-subscription', '全部订阅', options.subscriptions);
  }

  function visibleMediaIds() {
    return Array.from(document.querySelectorAll('#media-inbox-list > [data-media-id]'))
      .map((item) => String(item.dataset.mediaId || ''))
      .filter(Boolean);
  }

  function updateMediaBulkControls(cards) {
    const availableIds = new Set(
      state.mediaItems.map((media) => String(media.media_id || '')).filter(Boolean),
    );
    for (const mediaId of state.selectedMediaIds) {
      if (!availableIds.has(mediaId)) state.selectedMediaIds.delete(mediaId);
    }
    const currentIds = Array.isArray(cards)
      ? cards.map((card) => String(card.mediaId || '')).filter(Boolean)
      : visibleMediaIds();
    const selectedVisibleCount = currentIds.filter((mediaId) => state.selectedMediaIds.has(mediaId)).length;
    const toggle = document.querySelector('#media-bulk-toggle');
    const actions = document.querySelector('#media-bulk-actions');
    const selectAll = document.querySelector('#media-bulk-select-all');
    const deleteButton = document.querySelector('#media-bulk-delete');
    const count = document.querySelector('#media-bulk-count');
    if (toggle) {
      toggle.hidden = state.mediaBulkMode;
      toggle.disabled = currentIds.length === 0;
    }
    if (actions) actions.hidden = !state.mediaBulkMode;
    if (selectAll) {
      selectAll.checked = currentIds.length > 0 && selectedVisibleCount === currentIds.length;
      selectAll.indeterminate = selectedVisibleCount > 0 && selectedVisibleCount < currentIds.length;
      selectAll.disabled = currentIds.length === 0 || state.mediaBulkDeleting;
    }
    if (deleteButton) {
      deleteButton.disabled = state.selectedMediaIds.size === 0 || state.mediaBulkDeleting;
    }
    if (count) count.textContent = String(state.selectedMediaIds.size);
    for (const item of document.querySelectorAll('#media-inbox-list > [data-media-id]')) {
      const mediaId = String(item.dataset.mediaId || '');
      const selected = state.selectedMediaIds.has(mediaId);
      item.classList.toggle('bulk-selecting', state.mediaBulkMode);
      item.classList.toggle('bulk-selected', selected);
      const checkbox = item.querySelector('.media-select-control input');
      if (checkbox) {
        checkbox.checked = selected;
        checkbox.disabled = state.mediaBulkDeleting;
      }
    }
  }

  function setMediaBulkMode(open) {
    state.mediaBulkMode = !!open;
    if (!state.mediaBulkMode) state.selectedMediaIds.clear();
    updateMediaBulkControls();
  }

  function mediaInboxCardSignature(card) {
    return JSON.stringify({
      title: card.title,
      platform: card.platform,
      platformLabel: card.platformLabel,
      creatorLabel: card.creatorLabel,
      publishedLabel: card.publishedLabel,
      status: card.status,
      statusLabel: card.statusLabel,
      displayStatus: card.displayStatus,
      displayStatusLabel: card.displayStatusLabel,
      chipStatus: card.chipStatus,
      chipLabel: card.chipLabel,
      progress: card.progress,
      completedAt: card.completedAt,
      hue: card.hue,
      transcribeStatus: card.transcribeStatus,
      transcribeLabel: card.transcribeLabel,
      classifyStatus: card.classifyStatus,
      classifyLabel: card.classifyLabel,
      classificationType: card.classificationType,
      classificationTypeLabel: card.classificationTypeLabel,
      summaryPreview: card.summaryPreview,
      summarizeStatus: card.summarizeStatus,
      summarizeLabel: card.summarizeLabel,
      summaryNeedsRefresh: card.summaryNeedsRefresh,
      sourceUrl: card.sourceUrl,
      thumbnailUrl: card.thumbnailUrl,
      sourceLabels: card.sourceLabels,
      createdAt: card.createdAt,
      durationSeconds: card.durationSeconds,
    });
  }

  function mediaCardThumbnailUrl(sourceUrl) {
    const videoId = youtubeVideoId(sourceUrl);
    return videoId ? `https://i.ytimg.com/vi/${encodeURIComponent(videoId)}/hqdefault.jpg` : '';
  }

  function createMediaCardStatus(card) {
    const chip = document.createElement('span');
    chip.className = `media-card-status status-${card.chipStatus}`;
    chip.textContent = card.chipLabel;
    return chip;
  }

  function createMediaInboxCard(card) {
    const mediaId = card.mediaId;
    const item = document.createElement('div');
    item.className = `media-item media-inbox-item status-${card.status}`;
    item.dataset.mediaId = mediaId;
    item.dataset.renderSignature = mediaInboxCardSignature(card);
    item.style.setProperty('--media-hue', String(card.hue));

    const selectControl = document.createElement('label');
    selectControl.className = 'media-select-control';
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.setAttribute('aria-label', `选择 ${card.title}`);
    checkbox.addEventListener('change', () => {
      if (checkbox.checked) state.selectedMediaIds.add(mediaId);
      else state.selectedMediaIds.delete(mediaId);
      updateMediaBulkControls();
    });
    selectControl.appendChild(checkbox);

    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'media-item-main';
    button.setAttribute('aria-label', `${card.title}，${card.displayStatusLabel}`);
    const title = document.createElement('div');
    title.className = 'media-title';
    title.textContent = card.title;
    const thumbnail = document.createElement('span');
    thumbnail.className = 'media-card-thumbnail';
    const thumbnailFallback = document.createElement('span');
    thumbnailFallback.textContent = card.platformLabel;
    thumbnail.appendChild(thumbnailFallback);
    const thumbnailUrl = card.thumbnailUrl || mediaCardThumbnailUrl(card.sourceUrl);
    if (thumbnailUrl) {
      const image = document.createElement('img');
      image.src = thumbnailUrl;
      image.alt = '';
      image.loading = 'lazy';
      image.referrerPolicy = 'no-referrer';
      image.addEventListener('load', () => thumbnailFallback.remove());
      image.addEventListener('error', () => image.remove());
      thumbnail.appendChild(image);
    }
    if (card.durationSeconds > 0) {
      const duration = document.createElement('span');
      duration.className = 'media-card-duration';
      duration.textContent = formatTimestamp(card.durationSeconds);
      thumbnail.appendChild(duration);
    }
    const hoverPlay = document.createElement('span');
    hoverPlay.className = 'media-card-play';
    hoverPlay.setAttribute('aria-hidden', 'true');
    const playGlyph = document.createElement('span');
    playGlyph.textContent = '▶';
    hoverPlay.appendChild(playGlyph);
    thumbnail.appendChild(hoverPlay);
    if (card.progress > 0) {
      const progress = document.createElement('span');
      progress.className = 'media-card-progress';
      progress.setAttribute('aria-hidden', 'true');
      const fill = document.createElement('span');
      fill.style.width = `${card.progress}%`;
      progress.appendChild(fill);
      thumbnail.appendChild(progress);
    }
    const meta = document.createElement('div');
    meta.className = 'media-meta media-card-context';
    const creator = document.createElement('span');
    creator.textContent = card.creatorLabel;
    const published = document.createElement('span');
    published.textContent = formatRelativeTime(card.createdAt || card.publishedAt);
    meta.append(creator, published);
    const statuses = document.createElement('div');
    statuses.className = 'media-card-statuses';
    statuses.append(createMediaCardStatus(card));
    statuses.hidden = !card.chipLabel;
    const sources = document.createElement('div');
    sources.className = 'media-meta media-card-sources';
    sources.textContent = card.sourceLabels.length
      ? card.sourceLabels.join(' · ')
      : '发现来源未知';
    const mobileSummary = document.createElement('div');
    mobileSummary.className = 'media-card-mobile-summary';
    mobileSummary.textContent = [
      card.summaryPreview
        || (card.classificationType === 'news_screening' ? '' : card.classificationTypeLabel),
      card.creatorLabel,
      card.statusLabel,
    ].filter(Boolean).join(' · ');
    const mobileDate = document.createElement('div');
    mobileDate.className = 'media-card-mobile-date';
    mobileDate.textContent = formatRelativeTime(card.createdAt || card.publishedAt);
    const cardBody = document.createElement('span');
    cardBody.className = 'media-card-pad';
    cardBody.append(title, meta, statuses, sources, mobileSummary, mobileDate);
    button.append(thumbnail, cardBody);
    button.addEventListener('click', () => {
      if (state.mediaBulkMode) {
        checkbox.click();
        return;
      }
      selectMediaResult(mediaId);
    });

    const actions = document.createElement('div');
    actions.className = 'media-actions';
    const more = document.createElement('button');
    more.type = 'button';
    more.className = 'media-more-btn';
    more.textContent = '•••';
    more.setAttribute('aria-label', `${card.title}的更多操作`);
    more.setAttribute('aria-haspopup', 'menu');
    more.setAttribute('aria-expanded', 'false');
    const menu = document.createElement('div');
    menu.className = 'media-menu';
    menu.setAttribute('role', 'menu');
    menu.hidden = true;

    const menuTitle = document.createElement('div');
    menuTitle.className = 'media-menu-title';
    menuTitle.textContent = '操作';

    const linkGroup = document.createElement('div');
    linkGroup.className = 'media-menu-group';
    const detailUrl = new URL(window.location.href);
    detailUrl.search = '';
    detailUrl.hash = '';
    detailUrl.searchParams.set('media_id', mediaId);
    const menuLink = (label, href) => {
      const link = document.createElement('a');
      link.className = 'media-menu-item media-menu-link';
      link.href = href;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.setAttribute('role', 'menuitem');
      link.textContent = label;
      link.addEventListener('click', closeMediaMenus);
      linkGroup.appendChild(link);
    };
    menuLink('新窗口打开详情', detailUrl.toString());
    if (/^https?:\/\//i.test(card.sourceUrl)) menuLink('打开原视频', card.sourceUrl);

    const analysisGroup = document.createElement('div');
    analysisGroup.className = 'media-menu-group';

    const menuAction = (label, action, disabled) => {
      const control = document.createElement('button');
      control.type = 'button';
      control.className = 'media-menu-item';
      control.textContent = label;
      control.disabled = disabled;
      control.setAttribute('role', 'menuitem');
      control.addEventListener('click', async (event) => {
        event.stopPropagation();
        closeMediaMenus();
        await action();
      });
      analysisGroup.appendChild(control);
    };
    menuAction(
      card.summarizeStatus === 'completed' ? '重新生成转述摘要' : '生成转述摘要',
      () => summarizeMediaResult(mediaId),
      card.transcribeStatus !== 'completed'
        || ['waiting_transcript', 'waiting_classification', 'queued', 'processing'].includes(card.summarizeStatus),
    );

    const dangerGroup = document.createElement('div');
    dangerGroup.className = 'media-menu-group';

    const deleteButton = document.createElement('button');
    deleteButton.type = 'button';
    deleteButton.className = 'media-menu-item danger';
    deleteButton.textContent = '删除';
    deleteButton.setAttribute('role', 'menuitem');

    const confirmRow = document.createElement('div');
    confirmRow.className = 'media-confirm-row';
    confirmRow.hidden = true;

    const confirmButton = document.createElement('button');
    confirmButton.type = 'button';
    confirmButton.className = 'media-confirm-delete';
    confirmButton.textContent = '确认删除';
    confirmButton.addEventListener('click', async (event) => {
      event.stopPropagation();
      closeMediaMenus();
      await deleteMediaResult(mediaId);
    });

    const cancelButton = document.createElement('button');
    cancelButton.type = 'button';
    cancelButton.className = 'media-confirm-cancel';
    cancelButton.textContent = '取消';
    cancelButton.addEventListener('click', (event) => {
      event.stopPropagation();
      confirmRow.hidden = true;
      deleteButton.hidden = false;
      openMediaMenu(more, menu);
    });

    deleteButton.addEventListener('click', (event) => {
      event.stopPropagation();
      deleteButton.hidden = true;
      confirmRow.hidden = false;
      openMediaMenu(more, menu);
    });
    confirmRow.append(confirmButton, cancelButton);
    dangerGroup.append(deleteButton, confirmRow);
    const analysisSeparator = document.createElement('div');
    analysisSeparator.className = 'media-menu-separator';
    analysisSeparator.setAttribute('role', 'separator');
    const dangerSeparator = analysisSeparator.cloneNode();
    menu.append(
      menuTitle,
      linkGroup,
      analysisSeparator,
      analysisGroup,
      dangerSeparator,
      dangerGroup,
    );
    more.addEventListener('click', (event) => {
      event.stopPropagation();
      const shouldOpen = menu.hidden;
      closeMediaMenus();
      if (shouldOpen) openMediaMenu(more, menu);
    });
    actions.append(more, menu);
    item.append(selectControl, button, actions);
    return item;
  }

  function renderMediaInbox(mediaItems) {
    const list = document.querySelector('#media-inbox-list');
    const empty = document.querySelector('#media-inbox-empty');
    const count = document.querySelector('#media-inbox-count');
    const mobileCount = document.querySelector('#mobile-library-count');
    if (!list || !empty || !count) return;
    const pendingFilters = state.pendingUrlFilters;
    if (pendingFilters) {
      for (const id of ['media-filter-completion', 'media-filter-status', 'media-filter-date-from', 'media-filter-date-to']) {
        const control = document.querySelector(`#${id}`);
        if (control) control.value = String(pendingFilters[id] || '');
      }
    }
    let view = buildMediaInboxView(mediaItems, currentMediaFilters());
    renderMediaFilterOptions(view.options);
    if (pendingFilters) {
      for (const id of MEDIA_FILTER_IDS) {
        const control = document.querySelector(`#${id}`);
        if (control) control.value = String(pendingFilters[id] || '');
      }
      state.pendingUrlFilters = null;
    }
    view = buildMediaInboxView(mediaItems, currentMediaFilters());
    const { completion: activeCompletion, status: activeStatus } = currentMediaFilters();
    // Filters and bulk deletion stay a cleanup tool for finished items.
    document.querySelector('#media-inbox-group')?.classList.toggle(
      'show-completed-tools',
      activeCompletion === 'completed',
    );
    for (const [attribute, active, counts] of [
      ['data-media-completion', activeCompletion, view.counts.completion],
      ['data-media-status', activeStatus, view.counts.status],
    ]) {
      for (const button of document.querySelectorAll(`[${attribute}]`)) {
        const value = String(button.getAttribute(attribute) || '');
        button.setAttribute('aria-pressed', value === active ? 'true' : 'false');
        const count = button.querySelector('.media-filter-count');
        if (count) count.textContent = String(counts[value] ?? 0);
      }
    }
    const mobileQuery = String(state.mobileLibraryQuery || '').trim().toLocaleLowerCase();
    if (mobileQuery) {
      view.items = view.items.filter((card) => [
        card.title,
        card.creatorLabel,
        card.platformLabel,
        card.classificationTypeLabel,
      ].join(' ').toLocaleLowerCase().includes(mobileQuery));
      view.filteredCount = view.items.length;
    }
    if (mobileCount) mobileCount.textContent = String(view.filteredCount);
    count.textContent = view.filteredCount === view.totalCount
      ? `${view.totalCount} 条媒体`
      : `${view.filteredCount} / ${view.totalCount} 条媒体`;
    if (view.items.length === 0) {
      empty.textContent = view.totalCount === 0 ? '暂无媒体' : '没有符合筛选条件的媒体';
      empty.hidden = false;
      list.textContent = '';
      updateMediaBulkControls([]);
      return;
    }
    empty.hidden = true;
    const existing = new Map(
      Array.from(list.querySelectorAll(':scope > [data-media-id]')).map(
        (item) => [String(item.dataset.mediaId || ''), item],
      ),
    );
    const retained = new Set();
    view.items.forEach((card, index) => {
      const signature = mediaInboxCardSignature(card);
      let item = existing.get(card.mediaId);
      if (!item || item.dataset.renderSignature !== signature) {
        const replacement = createMediaInboxCard(card);
        if (item) item.replaceWith(replacement);
        item = replacement;
      }
      retained.add(card.mediaId);
      item.classList.toggle('active', card.mediaId === state.selectedMediaId);
      const current = list.children[index];
      if (current !== item) list.insertBefore(item, current || null);
    });
    for (const [mediaId, item] of existing) {
      if (!retained.has(mediaId)) item.remove();
    }
    updateMediaBulkControls(view.items);
  }

  function setMediaInboxLoading(loading) {
    const node = document.querySelector('#media-inbox-loading');
    if (node) node.hidden = !loading || state.mediaItems.length > 0;
    const empty = document.querySelector('#media-inbox-empty');
    if (empty && loading) empty.hidden = true;
  }

  function setMediaInboxError(error, force = false) {
    const node = document.querySelector('#media-inbox-error');
    if (!node) return;
    if (!error && node.dataset.actionError === 'true' && !force) return;
    if (force || error) delete node.dataset.actionError;
    const message = error ? '读取资料库失败。请刷新页面。' : '';
    node.hidden = !message;
    node.textContent = message;
    const empty = document.querySelector('#media-inbox-empty');
    if (empty && message) empty.hidden = true;
  }

  function wireMediaInboxFilters() {
    for (const id of MEDIA_FILTER_IDS) {
      document.querySelector(`#${id}`)?.addEventListener('change', () => {
        renderMediaInbox(state.mediaItems);
        syncUrlState();
      });
    }
    document.querySelector('#media-filter-reset')?.addEventListener('click', () => {
      // Clearing filters keeps the 未完成 / 已完成 side the reader is on.
      for (const id of MEDIA_FILTER_IDS) {
        const control = document.querySelector(`#${id}`);
        if (control && id !== 'media-filter-completion') control.value = '';
      }
      renderMediaInbox(state.mediaItems);
      syncUrlState();
    });
    for (const [attribute, controlId] of [
      ['data-media-completion', 'media-filter-completion'],
      ['data-media-status', 'media-filter-status'],
    ]) {
      for (const button of document.querySelectorAll(`[${attribute}]`)) {
        button.addEventListener('click', () => {
          const control = document.querySelector(`#${controlId}`);
          if (!control) return;
          control.value = String(button.getAttribute(attribute) || '');
          renderMediaInbox(state.mediaItems);
          syncUrlState();
        });
      }
    }
  }

  async function deleteSelectedMediaResults() {
    if (state.mediaBulkDeleting || state.selectedMediaIds.size === 0) return;
    const mediaIds = Array.from(state.selectedMediaIds);
    if (!window.confirm(`确定删除选中的 ${mediaIds.length} 条媒体及其工作流记录吗？此操作无法撤销。`)) return;
    state.mediaBulkDeleting = true;
    setMediaInboxError(null, true);
    updateMediaBulkControls();
    const deletedIds = [];
    const failures = [];
    try {
      for (const mediaId of mediaIds) {
        try {
          await deleteJson(`/api/media/${encodeURIComponent(mediaId)}`);
          deletedIds.push(mediaId);
          state.selectedMediaIds.delete(mediaId);
        } catch (err) {
          failures.push(mediaId);
        }
      }
      if (deletedIds.includes(state.selectedMediaId)) {
        clearSelectedMediaResult();
        syncUrlState({ replace: true });
        await renderSelectedArtifact();
        setMediaFocusMode(false);
      }
      await loadMedia();
    } finally {
      state.mediaBulkDeleting = false;
    }
    if (failures.length === 0) {
      setMediaBulkMode(false);
      return;
    }
    updateMediaBulkControls();
    const error = document.querySelector('#media-inbox-error');
    if (error) {
      error.hidden = false;
      error.textContent = `${failures.length} 条媒体删除失败。请重试。`;
      error.dataset.actionError = 'true';
    }
  }

  function wireMediaBulkActions() {
    document.querySelector('#media-bulk-toggle')?.addEventListener('click', () => {
      setMediaBulkMode(true);
    });
    document.querySelector('#media-bulk-cancel')?.addEventListener('click', () => {
      setMediaBulkMode(false);
    });
    document.querySelector('#media-bulk-select-all')?.addEventListener('change', (event) => {
      for (const mediaId of visibleMediaIds()) {
        if (event.currentTarget.checked) state.selectedMediaIds.add(mediaId);
        else state.selectedMediaIds.delete(mediaId);
      }
      updateMediaBulkControls();
    });
    document.querySelector('#media-bulk-delete')?.addEventListener('click', deleteSelectedMediaResults);
  }

  function syncAnalysisProviderControls() {
    const providerSelect = document.querySelector('#media-detail-analysis-provider');
    const modelSelect = document.querySelector('#media-detail-analysis-model');
    const analysisEgressNote = document.querySelector('#media-detail-analysis-egress-note');
    if (!providerSelect || !modelSelect || !analysisEgressNote) return;
    const selectedProvider = String(providerSelect.value || '');
    const selectedModel = String(modelSelect.value || '');
    const selected = state.analysisProviders.find(
      (item) => String(item.provider) === selectedProvider
    );
    modelSelect.textContent = '';
    if (!selected) {
      const option = document.createElement('option');
      option.value = '';
      option.textContent = '请先配置提供方';
      modelSelect.appendChild(option);
      modelSelect.disabled = true;
      analysisEgressNote.textContent = (
        '请先在设置中配置 OpenAI-compatible 提供方、Endpoint 和模型。'
      );
      return;
    }
    for (const model of selected.models || []) {
      const option = document.createElement('option');
      option.value = String(model);
      option.textContent = String(model);
      modelSelect.appendChild(option);
    }
    if ((selected.models || []).map(String).includes(selectedModel)) {
      modelSelect.value = selectedModel;
    }
    modelSelect.disabled = false;
    analysisEgressNote.textContent = selected.text_egress === true
      ? '总结时，所选提供方会收到冻结模板与由 SRT 转换的带时间戳正文；显式分类另发送标题和主文稿。音频和视频绝不外发。'
      : '总结时，所选本地提供方只接收冻结模板与由 SRT 转换的带时间戳正文；显式分类另接收标题和主文稿。不发生文本或媒体外发。';
  }

  async function loadAnalysisProviders() {
    try {
      const response = await fetch('/api/analysis/providers', { cache: 'no-store' });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const payload = await response.json();
      state.analysisProviders = Array.isArray(payload.providers) ? payload.providers : [];
      const providerSelect = document.querySelector('#media-detail-analysis-provider');
      if (!providerSelect) return;
      providerSelect.textContent = '';
      for (const provider of state.analysisProviders) {
        const option = document.createElement('option');
        option.value = String(provider.provider);
        option.textContent = String(provider.provider);
        providerSelect.appendChild(option);
      }
      if (!providerSelect.options.length) {
        const option = document.createElement('option');
        option.value = '';
        option.textContent = '请先配置提供方';
        providerSelect.appendChild(option);
        providerSelect.disabled = true;
      } else {
        providerSelect.disabled = false;
      }
      syncAnalysisProviderControls();
    } catch (_) {
      state.analysisProviders = [];
      syncAnalysisProviderControls();
    }
  }

  async function loadNarrationProfiles() {
    try {
      const response = await fetch('/api/voice/profiles', { cache: 'no-store' });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const payload = await response.json();
      state.narrationProfiles = (Array.isArray(payload.profiles) ? payload.profiles : [])
        .filter((profile) => profile.status === 'ready');
    } catch (_) {
      state.narrationProfiles = [];
    }
  }

  function scheduleNarrationPoll(narrations) {
    if (state.narrationPollTimer !== null) window.clearTimeout(state.narrationPollTimer);
    state.narrationPollTimer = null;
    if (!narrations.some((item) => ['queued', 'processing'].includes(item.status))) return;
    const mediaId = state.selectedMediaId;
    state.narrationPollTimer = window.setTimeout(async () => {
      state.narrationPollTimer = null;
      if (mediaId && mediaId === state.selectedMediaId) {
        await loadMediaDetail(mediaId, { silent: true });
      }
    }, 1000);
  }

  function renderSummaryNarrations(detail, currentSummary) {
    const panel = document.querySelector('#media-summary-narration');
    const actions = panel?.querySelector('.media-summary-narration-actions');
    const empty = document.querySelector('#media-summary-narration-empty');
    const profileSelect = document.querySelector('#media-summary-voice-profile');
    const createButton = document.querySelector('#media-summary-narrate');
    const status = document.querySelector('#media-summary-narration-status');
    const list = document.querySelector('#media-summary-narrations');
    if (!panel || !profileSelect || !createButton || !status || !list) return;
    const setNarrationStatus = (text, isError = false) => {
      status.textContent = String(text || '');
      status.classList.toggle('error', isError);
      status.setAttribute('role', isError ? 'alert' : 'status');
      status.setAttribute('aria-live', isError ? 'assertive' : 'polite');
    };
    panel.hidden = !currentSummary;
    if (!currentSummary) {
      list.textContent = '';
      scheduleNarrationPoll([]);
      return;
    }
    const selectedProfile = profileSelect.value;
    profileSelect.textContent = '';
    for (const profile of state.narrationProfiles) {
      const option = document.createElement('option');
      option.value = String(profile.profile_id);
      option.textContent = String(profile.display_name);
      profileSelect.appendChild(option);
    }
    if (state.narrationProfiles.some((item) => String(item.profile_id) === selectedProfile)) {
      profileSelect.value = selectedProfile;
    }
    const hasProfiles = state.narrationProfiles.length > 0;
    profileSelect.disabled = !hasProfiles;
    createButton.disabled = !hasProfiles;
    if (actions) actions.hidden = !hasProfiles;
    if (empty) empty.hidden = hasProfiles;
    if (!hasProfiles) status.textContent = '';

    const narrations = Array.isArray(detail?.summary_narrations)
      ? detail.summary_narrations
      : [];
    list.textContent = '';
    for (const narration of narrations) {
      const generationId = String(narration.generation_id || '');
      const record = document.createElement('article');
      record.className = 'media-summary-narration-record';
      record.dataset.generationId = generationId;
      const heading = document.createElement('strong');
      heading.textContent = `总结旁白 · ${{ queued: '等待生成', processing: '生成中', completed: '已生成', failed: '失败' }[narration.status] || '未知状态'}`;
      record.appendChild(heading);
      const meta = document.createElement('span');
      meta.textContent = '讲述 · 正常 1.0×';
      record.appendChild(meta);
      if (narration.error) {
        const failure = document.createElement('p');
        failure.setAttribute('role', 'alert');
        failure.textContent = '生成失败。请使用下方按钮重试。';
        record.appendChild(failure);
      }
      if (narration.master) {
        const audio = document.createElement('audio');
        audio.controls = true;
        audio.src = `/api/voice/generations/${encodeURIComponent(generationId)}/assets/master`;
        record.appendChild(audio);
      }
      const links = document.createElement('div');
      links.className = 'media-summary-narration-links';
      const studio = document.createElement('a');
      studio.href = `/voice-studio#generation-${encodeURIComponent(generationId)}`;
      studio.textContent = '在语音工作室查看';
      links.appendChild(studio);
      if (narration.master) {
        const wav = document.createElement('a');
        wav.href = `/api/voice/generations/${encodeURIComponent(generationId)}/assets/master`;
        wav.download = `sovoice-${generationId}.wav`;
        wav.textContent = '下载原生 WAV';
        links.appendChild(wav);
        for (const format of ['flac', 'mp3']) {
          const exportButton = document.createElement('button');
          exportButton.type = 'button';
          exportButton.className = 'ghost-btn';
          exportButton.textContent = `导出 ${format.toUpperCase()}`;
          exportButton.addEventListener('click', async () => {
            exportButton.disabled = true;
            setNarrationStatus(`正在导出 ${format.toUpperCase()}…`);
            try {
              const payload = await postJson(
                `/api/voice/generations/${encodeURIComponent(generationId)}/exports`,
                { format },
              );
              const download = document.createElement('a');
              download.href = `/api/voice/generations/${encodeURIComponent(generationId)}/assets/${encodeURIComponent(payload.export.export_id)}`;
              download.download = `sovoice-${generationId}.${format}`;
              download.click();
              setNarrationStatus('');
            } catch (error) {
              setNarrationStatus(`导出 ${format.toUpperCase()} 失败。请重试。`, true);
            } finally {
              exportButton.disabled = false;
            }
          });
          links.appendChild(exportButton);
        }
      }
      if (narration.status === 'failed') {
        const retryButton = document.createElement('button');
        retryButton.type = 'button';
        retryButton.className = 'file-btn';
        retryButton.textContent = '重试生成';
        retryButton.addEventListener('click', async () => {
          retryButton.disabled = true;
          setNarrationStatus('正在重新排队…');
          try {
            await postJson(
              `/api/voice/generations/${encodeURIComponent(generationId)}/retry`,
              {},
            );
            await loadMediaDetail(state.selectedMediaId, { silent: true });
            setNarrationStatus('');
          } catch (error) {
            setNarrationStatus('重试总结旁白失败。请重试。', true);
            retryButton.disabled = false;
          }
        });
        links.appendChild(retryButton);
      }
      record.appendChild(links);
      list.appendChild(record);
    }
    scheduleNarrationPoll(narrations);
  }

  function wireSummaryNarration() {
    document.querySelector('#media-summary-narrate')?.addEventListener('click', async () => {
      const mediaId = state.selectedMediaId;
      const profileId = String(
        document.querySelector('#media-summary-voice-profile')?.value || ''
      );
      const button = document.querySelector('#media-summary-narrate');
      const status = document.querySelector('#media-summary-narration-status');
      if (!mediaId || !profileId || !button || !status) return;
      const setNarrationStatus = (text, isError = false) => {
        status.textContent = String(text || '');
        status.classList.toggle('error', isError);
        status.setAttribute('role', isError ? 'alert' : 'status');
        status.setAttribute('aria-live', isError ? 'assertive' : 'polite');
      };
      button.disabled = true;
      setNarrationStatus('正在创建讲述 · 正常 1.0× 的独立生成记录…');
      try {
        await postJson(
          `/api/media/${encodeURIComponent(mediaId)}/summary-narrations`,
          { profile_id: profileId },
        );
        await loadMediaDetail(mediaId, { silent: true });
        setNarrationStatus('');
      } catch (error) {
        setNarrationStatus('创建总结旁白失败。请重试。', true);
        button.disabled = false;
      }
    });
  }

  function wireMediaRetry() {
    const resolutionInput = document.querySelector('#media-detail-resolution');
    const conflictResolved = document.querySelector('#media-detail-conflict-resolved');
    resolutionInput?.addEventListener('input', () => {
      const retry = document.querySelector('#media-detail-retry');
      const reason = String(state.selectedMediaDetail?.media?.attention?.reason || '');
      if (retry && reason === 'selection_required') {
        retry.disabled = !String(resolutionInput.value || '').trim();
      }
    });
    conflictResolved?.addEventListener('change', () => {
      const retry = document.querySelector('#media-detail-retry');
      const reason = String(state.selectedMediaDetail?.media?.attention?.reason || '');
      if (retry && reason === 'conflict') retry.disabled = !conflictResolved.checked;
    });
    document.querySelector('#media-detail-retry')?.addEventListener('click', async () => {
      const mediaId = state.selectedMediaId;
      if (!mediaId) return;
      const button = document.querySelector('#media-detail-retry');
      if (button) button.disabled = true;
      const actionError = document.querySelector('#media-detail-error');
      if (actionError) actionError.hidden = true;
      try {
        const reason = String(state.selectedMediaDetail?.media?.attention?.reason || '');
        const selectionId = String(resolutionInput?.value || '').trim();
        let retryPayload = {};
        if (reason === 'selection_required') {
          retryPayload = { resolution: { selection_id: selectionId } };
        } else if (reason === 'conflict') {
          retryPayload = { resolution: { conflict_resolved: conflictResolved?.checked === true } };
        }
        const result = await postJson(
          `/api/media/${encodeURIComponent(mediaId)}/retry`,
          retryPayload,
        );
        const retriedMediaId = String(result.media?.media_id || mediaId);
        await loadMedia();
        if (retriedMediaId !== mediaId) await selectMedia(retriedMediaId);
        else await loadMediaDetail(mediaId, { silent: true });
      } catch (error) {
        if (actionError) {
          actionError.hidden = false;
          actionError.textContent = '媒体重试失败。请检查处理要求后重试。';
        }
      } finally {
        if (button) button.disabled = false;
      }
    });
    document.querySelector('#media-detail-retranscribe')?.addEventListener('click', async () => {
      const mediaId = state.selectedMediaId;
      if (!mediaId) return;
      const button = document.querySelector('#media-detail-retranscribe');
      if (button) button.disabled = true;
      try {
        await postJson(
          `/api/media/${encodeURIComponent(mediaId)}/retry`,
          { resolution: { force_local_asr: true } },
        );
        await loadMedia();
        await loadMediaDetail(mediaId, { silent: true });
      } catch (error) {
        if (actionError) {
          actionError.hidden = false;
          actionError.textContent = '本地重转写请求失败。请重试。';
        }
      } finally {
        if (button) button.disabled = false;
      }
    });
    document.querySelector('#media-detail-classify')?.addEventListener('click', async () => {
      const mediaId = state.selectedMediaId;
      if (!mediaId) return;
      const button = document.querySelector('#media-detail-classify');
      if (button) button.disabled = true;
      try {
        await postJson(
          `/api/media/${encodeURIComponent(mediaId)}/classify`,
          {},
        );
        await loadMedia();
        await loadMediaDetail(mediaId, { silent: true });
      } catch (error) {
        if (actionError) {
          actionError.hidden = false;
          actionError.textContent = '分类请求失败。请重试。';
        }
      } finally {
        if (button) button.disabled = false;
      }
    });
    document.querySelector('#media-detail-summarize')?.addEventListener('click', async () => {
      const mediaId = state.selectedMediaId;
      if (!mediaId) return;
      const button = document.querySelector('#media-detail-summarize');
      if (button) button.disabled = true;
      try {
        const provider = String(
          document.querySelector('#media-detail-analysis-provider')?.value || ''
        );
        const model = String(
          document.querySelector('#media-detail-analysis-model')?.value || ''
        );
        const selection = { provider, model };
        await postJson(
          `/api/media/${encodeURIComponent(mediaId)}/summarize`,
          selection,
        );
        await loadMedia();
        await loadMediaDetail(mediaId, { silent: true });
      } catch (error) {
        if (actionError) {
          actionError.hidden = false;
          actionError.textContent = '总结请求失败。请重试。';
        }
      } finally {
        if (button) button.disabled = false;
      }
    });
    document.querySelector('#media-detail-analysis-provider')?.addEventListener(
      'change',
      syncAnalysisProviderControls,
    );
  }

  async function renderMediaDetail(generation = state.mediaDetailGeneration) {
    const title = document.querySelector('#media-detail-title');
    const meta = document.querySelector('#media-detail-meta');
    const empty = document.querySelector('#media-detail-empty');
    const content = document.querySelector('#media-detail-content');
    const targetsNode = document.querySelector('#media-detail-targets');
    const platform = document.querySelector('#media-detail-platform');
    const creator = document.querySelector('#media-detail-creator');
    const published = document.querySelector('#media-detail-published');
    const discoveries = document.querySelector('#media-detail-discoveries');
    const availability = document.querySelector('#media-detail-availability');
    const subtitleSource = document.querySelector('#media-detail-subtitle-source');
    const analysisEgressNote = document.querySelector('#media-detail-analysis-egress-note');
    const analysisMeta = document.querySelector('#media-detail-analysis-meta');
    const summary = document.querySelector('#media-detail-summary');
    const stageList = document.querySelector('#media-detail-stages');
    const attention = document.querySelector('#media-detail-attention');
    const attentionMessage = document.querySelector('#media-detail-attention-message');
    const resolutionField = document.querySelector('#media-detail-resolution-field');
    const resolutionInput = document.querySelector('#media-detail-resolution');
    const conflictField = document.querySelector('#media-detail-conflict-field');
    const conflictResolved = document.querySelector('#media-detail-conflict-resolved');
    const retry = document.querySelector('#media-detail-retry');
    const classify = document.querySelector('#media-detail-classify');
    const summarize = document.querySelector('#media-detail-summarize');
    const retranscribe = document.querySelector('#media-detail-retranscribe');
    const transcript = document.querySelector('#media-detail-transcript');
    const srtContent = document.querySelector('#media-detail-srt-content');
    const source = document.querySelector('#media-detail-source');
    const srt = document.querySelector('#media-detail-srt');
    const error = document.querySelector('#media-detail-error');
    if (
      !title || !meta || !empty || !content || !targetsNode || !platform
      || !creator || !published || !discoveries || !availability || !subtitleSource
      || !analysisEgressNote || !analysisMeta || !summary || !stageList
      || !attention || !attentionMessage
      || !resolutionField || !resolutionInput || !conflictField || !conflictResolved || !retry
      || !classify || !summarize || !retranscribe
      || !transcript || !srtContent || !source || !srt || !error
    ) return;
    syncAnalysisProviderControls();

    const detail = state.selectedMediaDetail;
    const media = detail?.media;
    const mediaId = String(media?.media_id || '');
    if (!media || !mediaId || !isCurrentMediaRequest(state, generation, mediaId)) {
      title.textContent = '媒体详情';
      meta.textContent = '未选择媒体';
      empty.hidden = false;
      content.hidden = true;
      source.hidden = true;
      srt.hidden = true;
      error.hidden = true;
      attention.hidden = true;
      resolutionField.hidden = true;
      resolutionInput.value = '';
      conflictField.hidden = true;
      conflictResolved.checked = false;
      retranscribe.hidden = true;
      classify.hidden = true;
      summarize.hidden = true;
      analysisMeta.hidden = true;
      transcript.textContent = '主文稿尚未完成。';
      srtContent.textContent = 'SRT 尚未完成。';
      return;
    }

    const card = buildMediaInboxView([media], {}).items[0];
    title.textContent = card?.title || `${mediaPlatformLabel(media.platform)} · ${String(media.content_id || mediaId)}`;
    meta.textContent = card?.statusLabel || '未知状态';
    empty.hidden = true;
    content.hidden = false;
    error.hidden = true;
    source.hidden = false;
    source.href = String(media.normalized_url || '#');

    const stages = Array.isArray(detail.stages) ? detail.stages : [];
    const stageHistory = Array.isArray(detail.stage_history)
      ? detail.stage_history
      : stages;
    targetsNode.textContent = '';
    for (const text of [
      `转字幕 ${card?.transcribeLabel || '未知'}`,
      `分类 ${card?.classifyLabel || '未知'}`,
      `总结 ${card?.summarizeLabel || '未知'}`,
    ]) {
      const chip = document.createElement('span');
      chip.className = 'media-target-chip';
      chip.textContent = text;
      targetsNode.appendChild(chip);
    }
    platform.textContent = mediaPlatformLabel(media.platform);
    creator.textContent = card?.creatorLabel || '创作者未知';
    published.textContent = card?.publishedLabel || '发布时间未知';
    discoveries.textContent = card?.sourceLabels.length
      ? card.sourceLabels.join(' · ')
      : '发现来源未知';
    availability.textContent = {
      available: '可访问',
      unavailable: '来源不可用',
      unknown: '尚未检查',
    }[String(media.source_availability || 'unknown')] || String(media.source_availability || '未知');
    subtitleSource.textContent = {
      human_caption: '平台人工字幕',
      platform_human: '平台人工字幕',
      automatic_caption: '平台自动字幕',
      platform_auto: '平台自动字幕',
      local_asr: '本地转写',
    }[String(media.subtitle_source || '')] || '待确定';
    if (media.subtitle_language && media.subtitle_source) {
      subtitleSource.textContent += ` · ${String(media.subtitle_language)}`;
    }

    const targetStatuses = media.target_statuses || {};
    const classifyStatus = String(targetStatuses.classify || 'not_requested');
    const summarizeStatus = String(targetStatuses.summarize || 'not_requested');
    summary.textContent = {
      not_requested: '尚未请求总结。',
      queued: '总结等待处理。',
      processing: '总结处理中。',
      completed: '总结已完成。',
      failed: '总结失败，请查看阶段信息。',
    }[summarizeStatus] || `总结状态：${summarizeStatus}`;
    const summaries = Array.isArray(detail.summaries) ? detail.summaries : [];
    const currentSummary = [...summaries].reverse().find(
      (item) => item.is_current === true && item.summary_kind === 'retelling'
    ) || [...summaries].reverse().find((item) => item.is_current === true);
    const analysisRuns = Array.isArray(detail.analysis_runs) ? detail.analysis_runs : [];
    const latestAnalysisRun = [...analysisRuns].reverse()[0];
    const summaryAnalysisRun = currentSummary
      ? analysisRuns.find((item) => item.run_id === currentSummary.run_id)
      : null;
    const analysisRun = summaryAnalysisRun || (!currentSummary ? latestAnalysisRun : null);
    const displayedTranscriptVersion = detail.displayed_transcript_version;
    const transcriptSegments = Array.isArray(detail.transcript_segments)
      ? detail.transcript_segments
      : [];
    const boundTranscriptUnavailable = Boolean(
      displayedTranscriptVersion?.bound_summary_id
      && transcriptSegments.length === 0
    );
    const analysisMetadata = analysisRun
      ? [
          `分析提供方：${String(analysisRun.provider || '待确定')}`,
          `分析模型：${String(analysisRun.model || '待确定')}`,
          `执行时间：${analysisRun.execution_ms == null ? '待完成' : `${Number(analysisRun.execution_ms)} ms`}`,
          `文本外发：${analysisRun.text_egress === true ? '是' : '否'}`,
          `媒体外发：${analysisRun.media_egress === true ? '是' : '否'}`,
          `内容类型：${analysisRun.content_type ? mediaContentTypeLabel(analysisRun.content_type) : '待路由'}`,
          `模板 ID：${String(analysisRun.template_id || '待路由')}`,
          `模板版本：${String(analysisRun.template_version || '待路由')}`,
        ]
      : [];
    const currentClassification = detail.current_classification || media.current_classification;
    if (currentClassification) {
      analysisMetadata.push(
        `当前分类：${mediaContentTypeLabel(currentClassification.content_type)}`
        + ` / v${String(currentClassification.version_number || '?')}`,
      );
    }
    if (media.summary_needs_refresh === true) {
      analysisMetadata.push('当前总结引用旧分类版本，需要重新总结。');
    }
    if (
      latestAnalysisRun
      && (!summaryAnalysisRun || latestAnalysisRun.run_id !== summaryAnalysisRun.run_id)
    ) {
      analysisMetadata.push(
        `最新分析尝试：${String(latestAnalysisRun.provider || '待确定')}`
        + ` / ${String(latestAnalysisRun.model || '待确定')}`
        + ` / ${String(latestAnalysisRun.status || '待确定')}`,
      );
    }
    if (analysisRun?.text_egress === true) {
      analysisMetadata.push(
        analysisRun.run_kind === 'classification'
          ? '分类外发文本仅含标题、主文稿与分类提示词。'
          : '总结外发文本仅含冻结模板与由 SRT 转换的带时间戳正文。'
      );
    }
    if (displayedTranscriptVersion?.bound_summary_id) {
      analysisMetadata.push(
        `总结绑定文稿：v${String(displayedTranscriptVersion.version || '?')}`
        + (displayedTranscriptVersion.is_current ? '（当前）' : '（历史版本）')
      );
    }
    if (boundTranscriptUnavailable) {
      analysisMetadata.push('绑定文稿完整性不可用。');
    }
    analysisMeta.hidden = analysisMetadata.length === 0;
    analysisMeta.textContent = analysisMetadata.join(' · ');
    if (currentSummary) {
      summary.textContent = '';
      const heading = document.createElement('strong');
      heading.textContent = '中文总结';
      summary.appendChild(heading);
      const overview = document.createElement('p');
      overview.textContent = String(currentSummary.summary || '');
      summary.appendChild(overview);
    }
    renderSummaryNarrations(detail, currentSummary);

    stageList.textContent = '';
    for (const stage of stageHistory) {
      const item = document.createElement('li');
      const parts = [
        String(stage.kind || 'stage'),
        String(stage.status || 'unknown'),
        stage.updated_at ? formatTime(stage.updated_at) : '',
        String(stage.error_message || ''),
      ].filter(Boolean);
      item.textContent = parts.join(' · ');
      stageList.appendChild(item);
    }
    if (stageHistory.length === 0) {
      const item = document.createElement('li');
      item.textContent = '尚无处理阶段。';
      stageList.appendChild(item);
    }

    const failedStage = [...stages].reverse().find((stage) => stage.status === 'failed');
    const selectionRequired = String(media.attention?.reason || '') === 'selection_required';
    const conflictRequired = String(media.attention?.reason || '') === 'conflict';
    const retryAvailable = media.retry_available === true;
    const hasAttention = !!String(media.attention?.message || failedStage?.error_message || '').trim();
    const attentionText = selectionRequired
      ? '需要确认条目或说话人标识。填写确认值后再安全重试。'
      : conflictRequired
        ? '检测到来源冲突。确认冲突已解决后再安全重试。'
        : hasAttention
          ? retryAvailable
            ? '处理未完成。请安全重试；若仍失败，请查看阶段历史确认失败环节。'
            : '处理未完成。请查看阶段历史确认失败环节，并修正来源后重新提交。'
          : '';
    attention.hidden = !attentionText;
    attentionMessage.textContent = attentionText;
    resolutionField.hidden = !selectionRequired;
    resolutionInput.value = '';
    conflictField.hidden = !conflictRequired;
    conflictResolved.checked = false;
    retry.hidden = !retryAvailable;
    retry.disabled = selectionRequired || conflictRequired;

    const artifacts = Array.isArray(detail.artifacts) ? detail.artifacts : [];
    const hasTranscript = artifacts.some((item) => String(item.kind || '') === 'main_transcript');
    const hasSrt = artifacts.some((item) => String(item.kind || '') === 'srt');
    const transcribeStatus = String(media.target_statuses?.transcribe || 'not_requested');
    classify.hidden = !hasTranscript;
    classify.disabled = ['waiting_transcript', 'queued', 'processing'].includes(classifyStatus);
    classify.textContent = classifyStatus === 'completed' ? '重新分类' : '视频类型分类';
    summarize.hidden = !hasTranscript;
    summarize.disabled = ['waiting_transcript', 'waiting_classification', 'queued', 'processing'].includes(summarizeStatus);
    summarize.textContent = {
      completed: '重新分析中文总结',
      failed: '重试中文总结',
    }[summarizeStatus] || '生成中文总结';
    retranscribe.hidden = !hasTranscript;
    retranscribe.disabled = ['queued', 'processing'].includes(transcribeStatus);
    srt.hidden = !hasSrt;
    srt.href = hasSrt
      ? `/api/media/${encodeURIComponent(mediaId)}/artifacts/srt`
      : '#';
    srtContent.textContent = 'SRT 尚未完成。';
    if (hasSrt) {
      await loadMediaTextArtifact({
        state,
        generation,
        mediaId,
        detail,
        fetchArtifact: () => fetch(
          `/api/media/${encodeURIComponent(mediaId)}/artifacts/srt`,
          { cache: 'no-store' }
        ),
        showLoading: () => {
          srtContent.textContent = '正在读取 SRT…';
        },
        showArtifact: (text) => {
          srtContent.textContent = text || '(空 SRT)';
        },
        showError: () => {
          srtContent.textContent = '读取 SRT 失败。请重试。';
        },
      });
    }
    if (
      !hasTranscript
      && transcriptSegments.length === 0
      && !displayedTranscriptVersion?.bound_summary_id
    ) {
      transcript.textContent = '主文稿尚未完成。';
      return;
    }
    await loadBoundMediaTranscript({
      detail,
      showSegments: (segments) => {
        transcript.textContent = '';
        for (const segment of segments) {
          const row = document.createElement('span');
          row.id = transcriptSegmentAnchorId(segment);
          row.className = 'media-transcript-segment';
          row.textContent = `[${formatTimestamp(Number(segment.start_ms || 0) / 1000)}] ${String(segment.text || '')}`;
          transcript.appendChild(row);
        }
      },
      showBoundError: (displayedError) => {
        transcript.textContent = '';
        error.hidden = false;
        const version = String(displayedTranscriptVersion?.version || '?');
        error.textContent = `绑定文稿 v${version} 无法读取，引用跳转已停用。请到阶段历史查看详细原因。`;
      },
      loadArtifact: () => loadMediaTextArtifact({
        state,
        generation,
        mediaId,
        detail,
        fetchArtifact: () => fetch(
          `/api/media/${encodeURIComponent(mediaId)}/artifacts/main_transcript`,
          { cache: 'no-store' }
        ),
        showLoading: () => {
          transcript.textContent = '正在读取主文稿…';
        },
        showArtifact: (text) => {
          transcript.textContent = text || '(空主文稿)';
        },
        showError: () => {
          transcript.textContent = '';
          error.hidden = false;
          error.textContent = '读取主文稿失败。请重试。';
        },
      }),
    });
  }

  async function loadMediaDetail(mediaId, { silent } = { silent: false }) {
    await loadSelectedMediaDetail({
      state,
      mediaId,
      silent,
      fetchDetail: (id) => fetch(`/api/media/${encodeURIComponent(id)}`, { cache: 'no-store' }),
      renderDetail: async () => renderSelectedArtifact(),
      showError: () => {
        const error = document.querySelector('#media-result-error');
        if (!error) return;
        error.hidden = false;
        error.textContent = '读取媒体失败。请重试。';
      },
    });
  }

  async function selectMedia(mediaId, { syncUrl = true, confirmLeave = true } = {}) {
    return selectMediaResult(mediaId, { syncUrl, confirmLeave });
  }

  async function clearSelectedMedia() {
    clearMediaSelection(state);
    renderMediaInbox(state.mediaItems);
    await renderSelectedArtifact();
  }

  async function loadMedia() {
    setMediaInboxError(null);
    await refreshMediaState({
      state,
      fetchMedia: () => fetch('/api/media', { cache: 'no-store' }),
      loadDetail: async (mediaId) => loadMediaDetail(mediaId, { silent: true }),
      clearMedia: clearSelectedMedia,
      renderInbox: renderMediaInbox,
      renderResults: (items) => {
        renderMediaResults(items);
      },
      setLoading: setMediaInboxLoading,
      showError: setMediaInboxError,
    });
  }

  function renderRssSubscriptions(subscriptions) {
    const list = document.querySelector('#home-rss-list');
    const empty = document.querySelector('#home-rss-empty');
    const summary = document.querySelector('#home-rss-summary');
    if (!list || !empty || !summary) return;
    const items = Array.isArray(subscriptions) ? subscriptions : [];
    summary.textContent = items.length ? `${items.length} 个订阅` : '暂无订阅';
    list.textContent = '';
    empty.hidden = items.length > 0;

    for (const sub of items) {
      const id = String(sub.id || '').trim();
      const item = document.createElement('section');
      item.className = 'rss-item';

      const head = document.createElement('div');
      head.className = 'rss-item-head';
      const titleWrap = document.createElement('div');
      const title = document.createElement('div');
      title.className = 'rss-item-title';
      title.textContent = String(sub.creator_name || sub.title || sub.feed_url || id || '订阅');
      const meta = document.createElement('div');
      meta.className = 'rss-item-meta';
      const result = sub.last_result || {};
      const accepted = Number(result.accepted_count || 0);
      const reused = Number(result.reused_count || 0);
      const skipped = Number(result.skipped_count || 0);
      const added = Math.max(0, accepted - reused);
      const backlog = Number(sub.backlog_count || 0);
      const feedHealth = {
        healthy: '正常',
        degraded: '异常',
        failed: '失败',
        unknown: '未知',
      }[String(sub.feed_health || 'unknown')] || '未知';
      // One plain status line; the raw counters stay under 详情.
      const parts = [
        { youtube: 'YouTube', bilibili: 'Bilibili' }[String(sub.platform || '')] || sub.platform || null,
        sub.status === 'paused' ? '已暂停' : feedHealth,
        sub.last_checked_at ? `${formatRelativeTime(sub.last_checked_at)}检查` : '尚未检查',
        sub.last_checked_at ? (added ? `新增 ${added} 条` : '没有新内容') : null,
        backlog ? `待处理 ${backlog} 条` : null,
      ].filter(Boolean);
      if (sub.last_error) parts.push('订阅源异常，可刷新或替换订阅源');
      meta.textContent = parts.join(' · ');
      titleWrap.append(title, meta);

      const actions = document.createElement('div');
      actions.className = 'rss-item-actions';
      const replaceFeed = document.createElement('button');
      replaceFeed.type = 'button';
      replaceFeed.className = 'ghost-btn';
      replaceFeed.textContent = '替换订阅源';
      const canReplaceFeed = Boolean(
        id
        && sub.platform === 'bilibili'
        && sub.creator_url
      );
      replaceFeed.hidden = !canReplaceFeed;
      replaceFeed.disabled = !canReplaceFeed;
      replaceFeed.addEventListener('click', () => {
        const sourceInput = document.querySelector('#home-rss-url');
        const feedOverride = document.querySelector('#home-rss-feed-override');
        const feedInput = document.querySelector('#home-rss-feed-url');
        if (sourceInput) sourceInput.value = String(sub.creator_url || sub.source_url || '');
        if (feedOverride) {
          feedOverride.hidden = false;
          feedOverride.dataset.mode = 'ordinary';
        }
        if (feedInput) {
          feedInput.value = String(sub.feed_url || '');
          feedInput.focus();
        }
        setRssStatus('输入新的 RSSHub 订阅源地址后重新提交。', false, true);
      });
      const advancedFeed = document.createElement('button');
      advancedFeed.type = 'button';
      advancedFeed.className = 'ghost-btn';
      advancedFeed.textContent = '高级覆盖订阅源';
      const canAdvancedOverride = Boolean(
        id
        && sub.creator_url
        && sub.automatic_feed_resolution_failed === true
      );
      advancedFeed.hidden = !canAdvancedOverride;
      advancedFeed.disabled = !canAdvancedOverride;
      advancedFeed.addEventListener('click', () => {
        const sourceInput = document.querySelector('#home-rss-url');
        const feedOverride = document.querySelector('#home-rss-feed-override');
        const feedInput = document.querySelector('#home-rss-feed-url');
        if (sourceInput) sourceInput.value = String(sub.creator_url || sub.source_url || '');
        if (feedOverride) {
          feedOverride.hidden = false;
          feedOverride.dataset.mode = 'advanced';
        }
        if (feedInput) {
          feedInput.value = String(sub.feed_url || '');
          feedInput.focus();
        }
        setRssStatus('自动解析订阅源失败，可输入替代地址后重新提交。', false, true);
      });
      const paused = sub.status === 'paused';
      const togglePaused = document.createElement('button');
      togglePaused.type = 'button';
      togglePaused.className = 'ghost-btn';
      togglePaused.textContent = paused ? '恢复' : '暂停';
      togglePaused.disabled = !id;
      togglePaused.addEventListener('click', () => (
        updateRssSubscriptionState(id, paused ? 'resume' : 'pause')
      ));
      const refresh = document.createElement('button');
      refresh.type = 'button';
      refresh.className = 'ghost-btn';
      refresh.textContent = '刷新';
      refresh.disabled = !id;
      refresh.addEventListener('click', () => refreshRssSubscription(id));
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'ghost-btn danger-action';
      remove.textContent = '删除';
      remove.disabled = !id;
      remove.addEventListener('click', () => deleteRssSubscription(id));
      // Replacing the feed and deleting are rare, so they wait in the ••• menu instead of matching 刷新 in size.
      const more = document.createElement('details');
      more.className = 'rss-item-more';
      const moreSummary = document.createElement('summary');
      moreSummary.textContent = '•••';
      moreSummary.setAttribute('aria-label', '更多订阅操作');
      const menu = document.createElement('div');
      menu.append(replaceFeed, remove);
      menu.addEventListener('click', (event) => {
        if (event.target.closest('button')) more.open = false;
      });
      more.append(moreSummary, menu);
      actions.append(refresh, togglePaused, advancedFeed, more);
      head.append(titleWrap, actions);
      item.appendChild(head);
      const feedDetails = document.createElement('details');
      feedDetails.className = 'rss-feed-details';
      const feedSummary = document.createElement('summary');
      feedSummary.textContent = '详情';
      const counters = document.createElement('p');
      counters.textContent = [
        `起始 ${formatTime(sub.cutoff_at)}`,
        sub.feed_kind ? `采集方式 ${String(sub.feed_kind)}` : null,
        sub.last_checked_at ? `上次检查 ${formatTime(sub.last_checked_at)}` : null,
        `最近一次：新增 ${added}，复用 ${reused}，跳过 ${skipped}`,
      ].filter(Boolean).join(' · ');
      feedDetails.append(feedSummary, counters);
      if (sub.feed_url) {
        const feedUrl = document.createElement('code');
        feedUrl.textContent = String(sub.feed_url);
        feedDetails.append(feedUrl);
      }
      item.appendChild(feedDetails);
      list.appendChild(item);
    }
  }

  async function loadRssSubscriptions() {
    try {
      const resp = await fetch('/api/rss/subscriptions', { cache: 'no-store' });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const payload = await resp.json();
      state.rssSubscriptions = Array.isArray(payload.subscriptions) ? payload.subscriptions : [];
      renderRssSubscriptions(state.rssSubscriptions);
    } catch (err) {
      state.rssSubscriptions = [];
      renderRssSubscriptions([]);
      setRssStatus('RSS 读取失败。请稍后重试。', true);
    }
  }

  function setRssButtonsDisabled(disabled) {
    const node = document.querySelector('#home-rss-add');
    if (node) node.disabled = !!disabled;
  }

  function syncRssDateInput() {
    const mode = document.querySelector('#home-rss-start-mode');
    const date = document.querySelector('#home-rss-start-date');
    const startsNow = String(mode?.value || 'now') === 'now';
    if (date) {
      date.disabled = startsNow;
      const field = date.closest('label');
      if (field) field.hidden = startsNow;
      // A chosen start date begins at today until the person picks another day.
      if (!startsNow && !date.value) {
        const today = new Date();
        date.value = [
          today.getFullYear(),
          String(today.getMonth() + 1).padStart(2, '0'),
          String(today.getDate()).padStart(2, '0'),
        ].join('-');
      }
    }
  }

  async function createRssSubscription() {
    const input = document.querySelector('#home-rss-url');
    const feedInput = document.querySelector('#home-rss-feed-url');
    const mode = document.querySelector('#home-rss-start-mode');
    const date = document.querySelector('#home-rss-start-date');
    const sourceUrl = String(input?.value || '').trim();
    if (!sourceUrl) {
      setRssStatus('创作者主页或视频链接不能为空。', true);
      return;
    }
    const startMode = String(mode?.value || 'now').trim() || 'now';
    const payload = {
      source_url: sourceUrl,
      start_mode: startMode,
    };
    const feedUrl = String(feedInput?.value || '').trim();
    if (feedUrl) payload.feed_url = feedUrl;
    const feedOverride = document.querySelector('#home-rss-feed-override');
    if (feedUrl && feedOverride?.dataset.mode === 'advanced') {
      payload.advanced_feed_override = true;
    }
    if (startMode === 'date') payload.start_date = String(date?.value || '').trim();

    setRssButtonsDisabled(true);
    setRssStatus('', false);
    try {
      await postJson('/api/rss/subscriptions', payload);
      if (feedInput) feedInput.value = '';
      if (feedOverride) {
        feedOverride.hidden = true;
        delete feedOverride.dataset.mode;
      }
      await loadRssSubscriptions();
      await loadMedia();
      setRssStatus('', false);
    } catch (err) {
      setRssStatus('添加订阅失败。请检查地址后重试。', true);
    } finally {
      setRssButtonsDisabled(false);
    }
  }

  async function refreshRssSubscription(id) {
    if (!id) return;
    setRssStatus('', false);
    try {
      await postJson(`/api/rss/subscriptions/${encodeURIComponent(id)}/refresh`, {});
      await loadRssSubscriptions();
      await loadMedia();
      setRssStatus('', false);
    } catch (err) {
      setRssStatus('刷新订阅失败。请稍后重试。', true);
    }
  }

  async function deleteRssSubscription(id) {
    if (!id) return;
    if (!window.confirm('确定删除这个 RSS 订阅吗？已经导入的媒体不会被删除。')) return;
    setRssStatus('', false);
    try {
      const resp = await fetch(`/api/rss/subscriptions/${encodeURIComponent(id)}`, {
        method: 'DELETE',
      });
      let data = {};
      try {
        data = await resp.json();
      } catch (_) {
        data = {};
      }
      if (!resp.ok) throw new Error(String(data.detail || data.error || `HTTP ${resp.status}`));
      state.rssSubscriptions = Array.isArray(data.subscriptions) ? data.subscriptions : [];
      renderRssSubscriptions(state.rssSubscriptions);
      setRssStatus('', false);
    } catch (err) {
      setRssStatus('删除订阅失败。请重试。', true);
    }
  }

  async function updateRssSubscriptionState(id, action) {
    if (!id || !['pause', 'resume'].includes(action)) return;
    setRssStatus('', false);
    try {
      await postJson(
        `/api/rss/subscriptions/${encodeURIComponent(id)}/${action}`,
        {},
      );
      await loadRssSubscriptions();
      await loadMedia();
      setRssStatus('', false);
    } catch (err) {
      const label = action === 'pause' ? '暂停' : '恢复';
      setRssStatus(`${label}订阅失败。请重试。`, true);
    }
  }

  function setWatchlaterActionStatus(text, isError) {
    const status = document.querySelector('#settings-watchlater-action-status');
    if (!status) return;
    status.textContent = text || '';
    status.classList.toggle('error', !!isError);
    status.classList.remove('attention');
    status.setAttribute('role', isError ? 'alert' : 'status');
    status.setAttribute('aria-live', isError ? 'assertive' : 'polite');
  }

  function setWatchlaterHealthStatus(text, isError) {
    const status = document.querySelector('#settings-watchlater-health-status');
    if (!status) return;
    status.textContent = text || '';
    status.classList.toggle('error', !!isError);
    status.classList.toggle('attention', !!text && !isError);
    status.setAttribute('role', isError ? 'alert' : 'status');
    status.setAttribute('aria-live', isError ? 'assertive' : 'polite');
  }

  function watchlaterSummaryCounts(payload, summaryIntents = []) {
    const counts = payload?.summary_intents_counts || {};
    const errors = summaryIntents.filter((item) => item.error_message);
    const attention = errors.filter(
      (item) => item.needs_attention === true || item.retryable !== true
    );
    const configurationItems = attention.filter(
      (item) => item.attention_reason === 'configuration_required'
    );
    const attentionItems = attention.filter(
      (item) => item.attention_reason !== 'configuration_required'
    );
    const retryableItems = errors.filter(
      (item) => item.retryable === true && item.needs_attention !== true
    );
    return {
      total: Number(counts.total ?? payload?.summary_intents_total ?? summaryIntents.length),
      configuration: Number(
        counts.configuration_required
          ?? configurationItems.length
      ),
      attention: Number(
        counts.attention_required
          ?? attentionItems.length
      ),
      retryable: Number(
        counts.retryable_failed
          ?? retryableItems.length
      ),
      configurationItems,
      attentionItems,
      retryableItems,
    };
  }

  function renderWatchlaterStatus(payload) {
    state.watchlaterStatus = payload || {};
    const summary = document.querySelector('#settings-watchlater-summary');
    const list = document.querySelector('#settings-watchlater-platforms');
    if (!summary || !list) return;
    const platforms = state.watchlaterStatus.platforms || {};
    const summaryIntents = state.watchlaterStatus.summary_intents || [];
    const summaryCounts = watchlaterSummaryCounts(state.watchlaterStatus, summaryIntents);
    const summaryTotal = summaryCounts.total;
    const enabled = !!state.watchlaterStatus.enabled;
    summary.textContent = enabled
      ? `已启用 · ${state.watchlaterStatus.ttl_minutes || 15} 分钟 · 自动总结待处理 ${summaryTotal} 条`
      : `未启用 · 自动总结待处理 ${summaryTotal} 条`;
    list.textContent = '';

    const configurationErrorCount = summaryCounts.configuration;
    const manualErrorCount = summaryCounts.attention;
    const retryableErrorCount = summaryCounts.retryable;
    if (configurationErrorCount || manualErrorCount || retryableErrorCount) {
      const notices = [];
      if (configurationErrorCount) {
        notices.push(`有 ${configurationErrorCount} 条自动总结需要配置。请检查分析提供方和模型设置`);
      }
      if (manualErrorCount) {
        notices.push(`有 ${manualErrorCount} 条自动总结需要人工处理。请打开对应媒体的处理状态`);
      }
      if (retryableErrorCount) {
        notices.push(`有 ${retryableErrorCount} 条自动总结等待自动重试`);
      }
      setWatchlaterHealthStatus(
        notices.join('；'),
        false,
      );
    } else {
      setWatchlaterHealthStatus('', false);
    }

    const labels = { youtube: 'YouTube', bilibili: 'Bilibili' };
    for (const platform of ['youtube', 'bilibili']) {
      const item = platforms[platform] || {};
      const result = item.last_result || {};
      const timeFilter = result.time_filter || {};
      const configuredSince = String(item.filters?.since || '').trim();
      const takeoverDate = String(item.takeover_date || '').trim();
      const beforeSince = Number(timeFilter.before_since_count || 0);
      const ignored = Number(item.ignored_count || 0);
      const recentIgnored = Number(result.ignored_count || 0);
      const accepted = Number(result.accepted_count || 0);
      const reused = Number(result.reused_count || 0);
      const skipped = Number(result.skipped_count || 0);
      const section = document.createElement('section');
      section.className = 'rss-item';

      const head = document.createElement('div');
      head.className = 'rss-item-head';
      const body = document.createElement('div');
      const title = document.createElement('div');
      title.className = 'rss-item-title';
      title.textContent = labels[platform] || platform;
      const meta = document.createElement('div');
      meta.className = 'rss-item-meta';
      const parts = [
        item.enabled ? '已启用' : '未启用',
        `已记录 ${Number(item.seen_count || 0)} 条`,
        `已忽略 ${ignored} 条`,
        item.last_checked_at ? `上次 ${formatTime(item.last_checked_at)}` : '尚未刷新',
        item.initialized_at
          ? `已接管 ${takeoverDate || '全部历史'}`
          : `待首次接管 ${configuredSince || '全部历史'}`,
        `首次按发布时间跳过 ${beforeSince}`,
        `最近：新增 ${Math.max(0, accepted - reused)}，复用 ${reused}，忽略 ${recentIgnored}，跳过 ${skipped}`,
      ];
      if (item.last_error) parts.push('同步异常，请手动重试');
      meta.textContent = parts.join(' · ');
      body.append(title, meta);
      head.appendChild(body);
      section.appendChild(head);
      list.appendChild(section);
    }
  }

  async function loadWatchlaterStatus() {
    try {
      const resp = await fetch('/api/watchlater/status', { cache: 'no-store' });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      renderWatchlaterStatus(await resp.json());
    } catch (err) {
      setWatchlaterHealthStatus(
        '稍后再看状态读取失败。请重新打开设置页。',
        true
      );
    }
  }

  function setWatchlaterRefreshDisabled(disabled) {
    for (const selector of ['#settings-watchlater-refresh-btn', '#settings-watchlater-ignore-current-btn']) {
      const btn = document.querySelector(selector);
      if (btn) btn.disabled = !!disabled;
    }
  }

  async function refreshWatchlaterFromSettings() {
    const platform = String(document.querySelector('#settings-watchlater-refresh-platform')?.value || 'all');
    const rawLimit = String(document.querySelector('#settings-watchlater-refresh-limit')?.value || '').trim();
    const payload = { platform };
    if (rawLimit) payload.limit = intOrDefault(rawLimit, 20);
    setWatchlaterRefreshDisabled(true);
    setWatchlaterActionStatus('', false);
    try {
      await postJson('/api/watchlater/refresh', payload);
      await loadWatchlaterStatus();
      await loadMedia();
      setWatchlaterActionStatus('', false);
    } catch (err) {
      setWatchlaterActionStatus('同步失败。请稍后重试。', true);
    } finally {
      setWatchlaterRefreshDisabled(false);
    }
  }

  async function ignoreCurrentWatchlaterFromSettings() {
    const platform = String(document.querySelector('#settings-watchlater-refresh-platform')?.value || 'all');
    const label = platform === 'all' ? '全部平台' : platform === 'youtube' ? 'YouTube' : 'Bilibili';
    if (!window.confirm(`这会把 ${label} 当前列表中的既有条目标记为已忽略，只处理之后新增的条目。确定继续吗？`)) {
      return;
    }
    setWatchlaterRefreshDisabled(true);
    setWatchlaterActionStatus('', false);
    try {
      await postJson('/api/watchlater/ignore-current', { platform });
      await loadWatchlaterStatus();
      await loadMedia();
      setWatchlaterActionStatus('', false);
    } catch (err) {
      setWatchlaterActionStatus('跳过当前积压失败。请重试。', true);
    } finally {
      setWatchlaterRefreshDisabled(false);
    }
  }

  const state = {
    selectedView: 'workbench',
    selectedArtifactText: '',
    selectedArtifactKey: '',
    workbenchArtifactView: 'md',
    workbenchArtifactText: '',
    workbenchArtifactKey: '',
    promptTemplates: [],
    selectedPromptTemplate: '',
    selectedPromptContent: '',
    playerKind: 'unavailable',
    playerSource: null,
    currentTime: 0,
    activeSegmentIndex: -1,
    activeWordKey: '',
    workbenchSegments: [],
    workbenchSegmentsError: '',
    workbenchSegmentsMediaId: '',
    workbenchSegmentsSnapshot: '',
    workbenchSegmentsRevision: 0,
    workbenchTranscriptRenderKey: '',
    transcriptSearch: '',
    transcriptAutoScroll: false,
    queueOpen: false,
    queueRenderSignature: '',
    queueReturnFocus: null,
    mediaItems: [],
    mediaSnapshot: '',
    mediaListGeneration: 0,
    mediaBulkMode: false,
    mediaBulkDeleting: false,
    selectedMediaIds: new Set(),
    selectedMediaId: '',
    selectedMediaDetail: null,
    mediaDetailSnapshot: '',
    mediaDetailGeneration: 0,
    mediaDetailLoadingId: '',
    mediaDetailLoadingGeneration: 0,
    pendingMediaFile: null,
    pendingMediaUrl: '',
    recordingStream: null,
    recordingSession: null,
    recordingFramer: null,
    recordingStopping: false,
    recordingStartedAt: 0,
    recordingVadStop: null,
    recordingTimeout: 0,
    recordingTimeoutArmedAt: 0,
    currentPage: 'home',
    settingsTab: 'auto',
    settingsBaseline: '',
    pendingUrlFilters: null,
    mobileLibraryQuery: '',
    settings: null,
    analysisProvidersDraft: {},
    editingAnalysisProvider: '',
    clearingAnalysisProviderApiKey: false,
    rssSubscriptions: [],
    watchlaterStatus: null,
    analysisProviders: [],
    narrationProfiles: [],
    narrationPollTimer: null,
    mobileDetailReturnPage: 'library',
    mobileDetailView: 'summary',
    mediaChatSessions: new Map(),
  };

  function selectedMediaView() {
    const detail = state.selectedMediaDetail;
    const media = detail?.media;
    if (!media) return null;
    const projection = detail.client_projection || {};
    const stages = Array.isArray(detail.stages) ? detail.stages : [];
    const activeStage = [...stages].reverse().find((stage) =>
      ['queued', 'leased', 'processing'].includes(String(stage?.status || ''))
    );
    const transcribeFailure = [...stages].reverse().find(
      (stage) => stage?.kind === 'transcribe' && stage?.status === 'failed'
    );
    const summaryFailure = [...stages].reverse().find(
      (stage) => ['analysis_route', 'analysis_generate'].includes(stage?.kind)
        && stage?.status === 'failed'
    );
    const artifactKinds = Array.isArray(media.artifact_kinds)
      ? media.artifact_kinds
      : [];
    const artifacts = {
      ...(projection.artifacts || {}),
      ...Object.fromEntries(artifactKinds.map((kind) => [kind, true])),
    };
    return {
      ...media,
      ...projection,
      status: media.target_statuses?.transcribe || media.status,
      current_stage: activeStage?.kind || null,
      artifacts,
      transcribe: {
        ...(projection.transcribe || {}),
        status: media.target_statuses?.transcribe || 'not_requested',
        failure: transcribeFailure ? {
          category: transcribeFailure.error_code || 'processing_failed',
          stage: transcribeFailure.kind,
          message: transcribeFailure.error_message || '处理失败',
          retryable: transcribeFailure.retryable === true,
        } : null,
      },
      transcript: {
        ...(projection.transcript || {}),
        ...(media.transcript_metrics || {}),
        available: artifactKinds.includes('main_transcript'),
        timeline_available: Array.isArray(detail.transcript_segments)
          && detail.transcript_segments.length > 0,
        language: media.subtitle_language || 'auto',
      },
      summary: {
        ...(projection.summary || {}),
        status: media.target_statuses?.summarize || 'not_requested',
        available: media.summary_available === true,
        failure: summaryFailure ? {
          category: summaryFailure.error_code || 'processing_failed',
          stage: summaryFailure.kind,
          message: summaryFailure.error_message || '处理失败',
          retryable: summaryFailure.retryable === true,
        } : null,
      },
    };
  }

  function settingsEditorSnapshot() {
    const providerForm = document.querySelector('#settings-analysis-provider-form');
    return JSON.stringify({
      settings: collectSettings(),
      identityName: String(document.querySelector('#identity-name')?.value || ''),
      providerDraft: providerForm?.hidden ? null : {
        id: String(document.querySelector('#settings-analysis-provider-id')?.value || ''),
        platform: String(document.querySelector('#settings-analysis-provider-platform')?.value || ''),
        endpoint: String(document.querySelector('#settings-analysis-provider-endpoint')?.value || ''),
        apiKey: String(document.querySelector('#settings-analysis-provider-api-key')?.value || ''),
        clearApiKey: state.clearingAnalysisProviderApiKey,
        apiKeyEnv: String(document.querySelector('#settings-analysis-provider-api-key-env')?.value || ''),
        models: String(document.querySelector('#settings-analysis-provider-models')?.value || ''),
      },
    });
  }

  function markSettingsClean() {
    state.settingsBaseline = settingsEditorSnapshot();
  }

  function markAnalysisProvidersClean() {
    if (!state.settingsBaseline) {
      markSettingsClean();
      return;
    }
    const baseline = JSON.parse(state.settingsBaseline);
    const providers = collectAnalysisProviderSettings();
    baseline.settings.analysis.providers = providers.providers;
    baseline.providerDraft = null;
    state.settingsBaseline = JSON.stringify(baseline);
  }

  function hasUnsavedSettings() {
    return !!state.settingsBaseline && settingsEditorSnapshot() !== state.settingsBaseline;
  }

  function setAppPage(page, { confirmLeave = true } = {}) {
    const requested = page === 'library' ? 'home' : page;
    const normalized = ['settings', 'rss'].includes(requested) ? requested : 'home';
    if (
      confirmLeave
      && state.currentPage === 'settings'
      && normalized !== 'settings'
      && hasUnsavedSettings()
    ) {
      if (!window.confirm('设置尚未保存。确定放弃修改并离开吗？')) return false;
      state.settingsBaseline = '';
    }
    const previousPage = state.currentPage;
    state.currentPage = normalized;
    const settingsPage = document.querySelector('#settings-page');
    const rssPage = document.querySelector('#rss-page');
    const homePanels = Array.from(document.querySelectorAll('.home-page-panel'));
    const settingsButtons = Array.from(document.querySelectorAll('[data-settings-nav]'));
    const settingsBtn = document.querySelector('#settings-nav-btn');
    const rssBtn = document.querySelector('#rss-nav-btn');
    const newSummaryBtn = document.querySelector('#new-summary-btn');
    const mediaSection = document.querySelector('.media-section');
    const mediaDetailPanel = document.querySelector('#media-detail-panel');
    const main = document.querySelector('.home-main');
    const isSettings = normalized === 'settings';
    const isRss = normalized === 'rss';
    const isStandalone = isSettings || isRss;
    if (mediaSection) mediaSection.hidden = false;
    if (mediaDetailPanel) {
      mediaDetailPanel.hidden = true;
      mediaDetailPanel.setAttribute('aria-hidden', 'true');
    }
    if (main) {
      main.classList.toggle('settings-open', isSettings);
      main.classList.toggle('rss-open', isRss);
    }
    for (const panel of homePanels) {
      panel.hidden = isStandalone;
      panel.setAttribute('aria-hidden', isStandalone ? 'true' : 'false');
    }
    if (settingsPage) {
      settingsPage.hidden = !isSettings;
      settingsPage.setAttribute('aria-hidden', isSettings ? 'false' : 'true');
    }
    if (rssPage) {
      rssPage.hidden = !isRss;
      rssPage.setAttribute('aria-hidden', isRss ? 'false' : 'true');
    }
    if (isStandalone) {
      setMediaFocusMode(false);
      setQueueOpen(false);
    }
    if (settingsBtn) settingsBtn.classList.toggle('active', isSettings);
    for (const button of settingsButtons) button.classList.toggle('active', isSettings);
    if (rssBtn) rssBtn.classList.toggle('active', isRss);
    if (newSummaryBtn) newSummaryBtn.classList.toggle('active', normalized === 'home');
    for (const [link, selected] of [
      [newSummaryBtn, normalized === 'home'],
      [rssBtn, isRss],
      [settingsBtn, isSettings],
    ]) {
      if (!link) continue;
      if (selected) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    document.body.dataset.appPage = normalized;
    for (const link of document.querySelectorAll('[data-mobile-page]')) {
      const selected = link.getAttribute('data-mobile-page') === normalized;
      link.classList.toggle('active', selected);
      if (selected) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    if (previousPage !== normalized) {
      setStatus('', false);
      setRssStatus('', false);
      setSettingsStatus('', false);
      setWatchlaterActionStatus('', false);
      setMediaInboxError(null, true);
      if (main) main.scrollTop = 0;
      window.scrollTo(0, 0);
    }
    return true;
  }

  function setSettingsStatus(text, isError, isAttention = false) {
    const status = document.querySelector('#settings-status');
    if (!status) return;
    status.textContent = String(text || '');
    status.classList.toggle('error', !!isError);
    status.classList.toggle('attention', !!isAttention && !isError);
    status.setAttribute('role', isError ? 'alert' : 'status');
    status.setAttribute('aria-live', isError ? 'assertive' : 'polite');
  }

  function setSettingsTab(tabName) {
    const buttons = Array.from(document.querySelectorAll('[data-settings-tab]'));
    const requested = String(tabName || 'auto');
    const active = buttons.some((button) => button.getAttribute('data-settings-tab') === requested)
      ? requested
      : 'auto';
    state.settingsTab = active;
    for (const button of buttons) {
      const selected = button.getAttribute('data-settings-tab') === active;
      button.classList.toggle('active', selected);
      button.setAttribute('aria-selected', selected ? 'true' : 'false');
      button.tabIndex = selected ? 0 : -1;
    }
    for (const panel of document.querySelectorAll('[data-settings-panel]')) {
      const selected = panel.getAttribute('data-settings-panel') === active;
      panel.hidden = !selected;
      panel.tabIndex = selected ? 0 : -1;
    }
    const pageActions = document.querySelector('#settings-page-actions');
    const resetButton = document.querySelector('#settings-reset-btn');
    const saveButton = document.querySelector('#settings-save-btn');
    if (pageActions) pageActions.hidden = ['integrations', 'devices'].includes(active);
    if (resetButton) resetButton.hidden = active === 'integrations';
    if (saveButton) saveButton.hidden = ['prompt', 'integrations'].includes(active);
  }

  function readMediaFiltersFromUrl(params) {
    const filters = Object.fromEntries(
      Object.entries(MEDIA_FILTER_URL_PARAMS).map(([id, param]) => [id, params.get(param) || ''])
    );
    // Older links carried completion in status.
    const status = filters['media-filter-status'];
    if (status === 'completed' && !filters['media-filter-completion']) filters['media-filter-completion'] = 'completed';
    if (!['needs_attention', 'processing', 'readable', 'unprocessed'].includes(status)) {
      filters['media-filter-status'] = '';
    }
    if (filters['media-filter-completion'] !== 'completed') filters['media-filter-completion'] = 'incomplete';
    return filters;
  }

  function syncUrlState({ replace = false } = {}) {
    const url = new URL(window.location.href);
    for (const key of ['page', 'tab', 'media_id', 'view', ...Object.values(MEDIA_FILTER_URL_PARAMS)]) {
      url.searchParams.delete(key);
    }
    if (state.currentPage !== 'home') url.searchParams.set('page', state.currentPage);
    if (state.currentPage === 'settings' && state.settingsTab !== 'auto') {
      url.searchParams.set('tab', state.settingsTab);
    }
    if (state.currentPage === 'home' && state.selectedMediaId) {
      url.searchParams.set('media_id', state.selectedMediaId);
      if (state.selectedView !== defaultDetailView(mediaItemById(state.selectedMediaId))) {
        url.searchParams.set('view', state.selectedView);
      }
    }
    if (state.currentPage === 'home') {
      const filters = currentMediaFilters();
      const values = {
        completion: filters.completion === 'completed' ? 'completed' : '',
        status: filters.status,
        platform: filters.platform,
        creator: filters.creator,
        subscription: filters.subscription,
        from: filters.dateFrom,
        to: filters.dateTo,
      };
      for (const [key, value] of Object.entries(values)) {
        if (value) url.searchParams.set(key, value);
      }
    }
    const next = `${url.pathname}${url.search}${url.hash}`;
    const current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    if (next === current) return;
    window.history[replace ? 'replaceState' : 'pushState']({}, '', next);
  }

  async function applyUrlState({ loadPageData = false, selectLinkedMedia = false, confirmLeave = true } = {}) {
    const params = new URLSearchParams(window.location.search);
    state.pendingUrlFilters = readMediaFiltersFromUrl(params);
    const page = params.get('page') || 'home';
    const previousPage = state.currentPage;
    if (!setAppPage(page, { confirmLeave })) {
      state.pendingUrlFilters = null;
      syncUrlState({ replace: true });
      return false;
    }
    setSettingsTab(params.get('tab') || 'auto');
    renderMediaInbox(state.mediaItems);
    if (loadPageData && state.currentPage === 'rss' && previousPage !== 'rss') await loadRssSubscriptions();
    if (loadPageData && state.currentPage === 'settings' && previousPage !== 'settings') {
      await loadSettings();
      await loadWatchlaterStatus();
      await loadSecurityAdmin();
    }
    const linkedMediaId = state.currentPage === 'home' ? String(params.get('media_id') || '') : '';
    if (selectLinkedMedia && linkedMediaId && linkedMediaId !== state.selectedMediaId) {
      await selectMedia(linkedMediaId, { syncUrl: false, confirmLeave: false });
    } else if (selectLinkedMedia && !linkedMediaId && state.selectedMediaId) {
      clearSelectedMediaResult();
      await clearSelectedMedia();
      await renderSelectedArtifact();
    }
    const requestedView = String(
      params.get('view') || defaultDetailView(mediaItemById(linkedMediaId))
    );
    if (linkedMediaId && ['workbench', 'standard', 'chapter', 'transcript'].includes(requestedView)) {
      state.selectedView = requestedView;
      const mobileView = requestedView === 'workbench' ? 'summary' : requestedView;
      state.mobileDetailView = mobileView;
      setDetailTabActive(requestedView);
      setMobileDetailTabActive(mobileView);
      await renderSelectedArtifact();
    }
    return true;
  }

  function settingsPreset(profile) {
    return resolveModelModePreset(profile || 'mlx_audio_4bit_bf16');
  }

  function applySettingsModelPreset() {
    const select = document.querySelector('#settings-model-profile');
    const profile = String(select?.value || 'mlx_audio_4bit_bf16').trim();
    const preset = settingsPreset(profile);
    const model = document.querySelector('#settings-asr-model');
    const aligner = document.querySelector('#settings-forced-aligner');
    if (model) model.value = preset.model || '';
    if (aligner) aligner.value = preset.forcedAligner || '';
  }

  function analysisProviderPlatform(provider) {
    return provider?.text_egress === true ? 'cloud_api' : 'local_api';
  }

  function parseModelList(value) {
    return String(value || '')
      .split(/[\n,]+/)
      .map((item) => item.trim())
      .filter(Boolean);
  }

  function syncAnalysisSelection(kind, requestedProvider = '', requestedModel = '') {
    const platform = document.querySelector(`#settings-analysis-${kind}-platform`);
    const provider = document.querySelector(`#settings-analysis-${kind}-provider`);
    const model = document.querySelector(`#settings-analysis-${kind}-model`);
    if (!platform || !provider || !model) return;
    const previousProvider = String(requestedProvider || provider.value || '');
    const previousModel = String(requestedModel || model.value || '');
    provider.textContent = '';
    for (const [providerId, config] of Object.entries(state.analysisProvidersDraft || {})) {
      if (analysisProviderPlatform(config) !== platform.value) continue;
      const option = document.createElement('option');
      option.value = providerId;
      option.textContent = providerId;
      provider.appendChild(option);
    }
    if (!provider.options.length) {
      const option = document.createElement('option');
      option.value = '';
      option.textContent = '请先配置提供方';
      provider.appendChild(option);
      provider.disabled = true;
    } else {
      provider.disabled = false;
      provider.value = Array.from(provider.options).some(
        (option) => option.value === previousProvider,
      ) ? previousProvider : provider.options[0].value;
    }

    const models = state.analysisProvidersDraft?.[provider.value]?.models;
    model.textContent = '';
    for (const modelId of Array.isArray(models) ? models : []) {
      const option = document.createElement('option');
      option.value = String(modelId);
      option.textContent = String(modelId);
      model.appendChild(option);
    }
    if (!model.options.length) {
      const option = document.createElement('option');
      option.value = '';
      option.textContent = '请先配置模型';
      model.appendChild(option);
      model.disabled = true;
    } else {
      model.disabled = false;
      model.value = Array.from(model.options).some(
        (option) => option.value === previousModel,
      ) ? previousModel : model.options[0].value;
    }
  }

  function renderAnalysisProviders() {
    const list = document.querySelector('#settings-analysis-provider-list');
    if (!list) return;
    list.textContent = '';
    const entries = Object.entries(state.analysisProvidersDraft || {});
    if (!entries.length) {
      const empty = document.createElement('p');
      empty.className = 'placeholder-text';
      empty.textContent = '尚未配置 API 提供方。';
      list.appendChild(empty);
    }
    for (const [providerId, config] of entries) {
      const row = document.createElement('div');
      row.className = 'rss-item';
      const title = document.createElement('strong');
      title.textContent = `${providerId} · ${analysisProviderPlatform(config) === 'cloud_api' ? '云端 API' : '本地 API'}`;
      const meta = document.createElement('span');
      meta.className = 'muted';
      meta.textContent = `${String(config.endpoint || '')} · ${Array.isArray(config.models) ? config.models.join(', ') : ''} · ${config.api_key_configured ? '密钥已配置' : '密钥未配置'}`;
      const actions = document.createElement('div');
      actions.className = 'rss-item-actions';
      const edit = document.createElement('button');
      edit.type = 'button';
      edit.className = 'ghost-btn';
      edit.textContent = '编辑';
      edit.addEventListener('click', () => openAnalysisProviderForm(providerId));
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'ghost-btn';
      remove.textContent = '删除';
      remove.addEventListener('click', async () => {
        if (!window.confirm(`确定删除提供方“${providerId}”吗？对应的 SecretStore 密钥也会删除。`)) return;
        const previous = state.analysisProvidersDraft[providerId];
        delete state.analysisProvidersDraft[providerId];
        const saved = await persistAnalysisProviders(remove);
        if (saved) markAnalysisProvidersClean();
        else state.analysisProvidersDraft[providerId] = previous;
      });
      actions.append(edit, remove);
      row.append(title, meta, actions);
      list.appendChild(row);
    }
  }

  function openAnalysisProviderForm(providerId = '') {
    const form = document.querySelector('#settings-analysis-provider-form');
    const id = document.querySelector('#settings-analysis-provider-id');
    const platform = document.querySelector('#settings-analysis-provider-platform');
    const endpoint = document.querySelector('#settings-analysis-provider-endpoint');
    const apiKey = document.querySelector('#settings-analysis-provider-api-key');
    const apiKeyEnv = document.querySelector('#settings-analysis-provider-api-key-env');
    const models = document.querySelector('#settings-analysis-provider-models');
    const advanced = document.querySelector('#settings-analysis-provider-advanced');
    if (!form || !id || !platform || !endpoint || !apiKey || !apiKeyEnv || !models) return;
    const config = state.analysisProvidersDraft?.[providerId] || {};
    state.editingAnalysisProvider = providerId;
    id.value = providerId;
    id.readOnly = !!providerId;
    platform.value = analysisProviderPlatform(config);
    endpoint.value = String(config.endpoint || '');
    apiKey.value = '';
    apiKeyEnv.value = String(config.api_key_env || '');
    apiKeyEnv.setCustomValidity('');
    models.value = Array.isArray(config.models) ? config.models.join('\n') : '';
    state.clearingAnalysisProviderApiKey = false;
    if (advanced) advanced.open = false;
    updateAnalysisProviderSecretStatus();
    form.hidden = false;
  }

  function updateAnalysisProviderSecretStatus() {
    const config = state.analysisProvidersDraft?.[state.editingAnalysisProvider] || {};
    const apiKey = document.querySelector('#settings-analysis-provider-api-key');
    const status = document.querySelector('#settings-analysis-provider-api-key-status');
    const clear = document.querySelector('#settings-analysis-provider-api-key-clear');
    const hasNewKey = !!String(apiKey?.value || '');
    const isConfigured = config.api_key_configured === true;
    if (status) {
      status.textContent = state.clearingAnalysisProviderApiKey
        ? '保存后将清除密钥'
        : hasNewKey
          ? '将保存新密钥；保存后不会回显'
          : isConfigured ? '密钥已配置；留空保持原密钥' : '密钥未配置';
    }
    if (clear) {
      clear.textContent = state.clearingAnalysisProviderApiKey ? '撤销清除' : '清除密钥';
      clear.disabled = !state.clearingAnalysisProviderApiKey && !isConfigured;
    }
  }

  function toggleAnalysisProviderApiKeyClear() {
    state.clearingAnalysisProviderApiKey = !state.clearingAnalysisProviderApiKey;
    const apiKey = document.querySelector('#settings-analysis-provider-api-key');
    if (apiKey) apiKey.value = '';
    updateAnalysisProviderSecretStatus();
  }

  function closeAnalysisProviderForm() {
    const form = document.querySelector('#settings-analysis-provider-form');
    if (form) form.hidden = true;
    const apiKey = document.querySelector('#settings-analysis-provider-api-key');
    if (apiKey) apiKey.value = '';
    state.editingAnalysisProvider = '';
    state.clearingAnalysisProviderApiKey = false;
  }

  async function saveAnalysisProvider() {
    const providerId = String(document.querySelector('#settings-analysis-provider-id')?.value || '').trim();
    const platform = String(document.querySelector('#settings-analysis-provider-platform')?.value || 'local_api');
    const endpoint = String(document.querySelector('#settings-analysis-provider-endpoint')?.value || '').trim();
    const apiKey = String(document.querySelector('#settings-analysis-provider-api-key')?.value || '');
    const apiKeyEnvInput = document.querySelector('#settings-analysis-provider-api-key-env');
    const apiKeyEnv = String(apiKeyEnvInput?.value || '').trim().normalize('NFKC');
    const models = parseModelList(
      document.querySelector('#settings-analysis-provider-models')?.value,
    );
    if (!providerId || !endpoint || !models.length) {
      setSettingsStatus('提供方 ID、Endpoint 和至少一个模型不能为空。', true);
      return;
    }
    if (apiKeyEnv && !ENV_VARIABLE_NAME_PATTERN.test(apiKeyEnv)) {
      const message = 'API Key 环境变量名只能包含字母、数字和下划线，且不能以数字开头；不要填写实际 API Key。本地接口无鉴权时请留空。';
      if (apiKeyEnvInput) {
        apiKeyEnvInput.setCustomValidity(message);
        apiKeyEnvInput.focus();
      }
      setSettingsStatus(message, true);
      return;
    }
    if (apiKeyEnvInput) {
      apiKeyEnvInput.value = apiKeyEnv;
      apiKeyEnvInput.setCustomValidity('');
    }
    const hadPrevious = Object.prototype.hasOwnProperty.call(
      state.analysisProvidersDraft,
      providerId,
    );
    const previous = state.analysisProvidersDraft[providerId];
    state.analysisProvidersDraft[providerId] = {
      kind: 'openai_compatible',
      endpoint,
      api_key: apiKey,
      clear_api_key: state.clearingAnalysisProviderApiKey,
      api_key_env: apiKeyEnv,
      models,
      text_egress: platform === 'cloud_api',
      api_key_configured: state.clearingAnalysisProviderApiKey
        ? false
        : !!apiKey || previous?.api_key_configured === true,
    };
    const saved = await persistAnalysisProviders(
      document.querySelector('#settings-analysis-provider-save'),
    );
    if (saved) {
      closeAnalysisProviderForm();
      markAnalysisProvidersClean();
      return;
    }
    if (hadPrevious) state.analysisProvidersDraft[providerId] = previous;
    else delete state.analysisProvidersDraft[providerId];
  }

  function renderSettings(payload) {
    state.settings = payload || {};
    const providerApiKey = document.querySelector('#settings-analysis-provider-api-key');
    if (providerApiKey) providerApiKey.value = '';
    state.clearingAnalysisProviderApiKey = false;
    const asr = state.settings.asr || {};
    const strategy = asr.strategy || {};
    const segmentation = state.settings.segmentation || {};
    const gateway = state.settings.gateway || {};
    const download = state.settings.download || {};
    const ytdlp = download.providers?.ytdlp || {};
    const watchlater = state.settings.watchlater || {};
    const analysis = state.settings.analysis || {};
    state.analysisProvidersDraft = JSON.parse(JSON.stringify(analysis.providers || {}));
    const retellingEnabled = document.querySelector('#settings-analysis-retelling-enabled');
    if (retellingEnabled) retellingEnabled.checked = !!analysis.automation?.retelling_enabled;
    const summaryKinds = analysis.automation?.summary_kinds || ['retelling'];
    document.querySelectorAll('[name="settings-analysis-summary-kinds"]').forEach((input) => {
      input.checked = summaryKinds.includes(input.value);
    });
    const summary = analysis.summary || {};
    const summaryPlatform = document.querySelector('#settings-analysis-summary-platform');
    const summaryProvider = document.querySelector('#settings-analysis-summary-provider');
    const summaryModel = document.querySelector('#settings-analysis-summary-model');
    if (summaryPlatform) summaryPlatform.value = String(summary.platform || 'local_api');
    syncAnalysisSelection('summary');
    if (summaryProvider) summaryProvider.value = String(summary.provider || '');
    if (summaryModel) summaryModel.value = String(summary.model || '');
    renderAnalysisProviders();
    const modelProfile = document.querySelector('#settings-model-profile');
    const language = document.querySelector('#settings-language');
    if (modelProfile) modelProfile.value = String(asr.model_profile || 'mlx_audio_4bit_bf16');
    applySettingsModelPreset();
    if (language) language.value = String(asr.language || 'auto');
    const vadMode = document.querySelector('#settings-vad-mode');
    if (vadMode) vadMode.value = strategy.mode === 'fixed_chunks' ? 'fixed_chunks' : 'silero_vad';
    const semanticEnabled = document.querySelector('#settings-segmentation-enabled');
    const lengthEnabled = document.querySelector('#settings-length-limits-enabled');
    const paddingEnabled = document.querySelector('#settings-padding-enabled');
    if (semanticEnabled) semanticEnabled.checked = segmentation.enabled !== false;
    if (lengthEnabled) lengthEnabled.checked = !!segmentation.length_limits_enabled;
    if (paddingEnabled) paddingEnabled.checked = segmentation.padding_enabled !== false;
    const minChars = document.querySelector('#settings-min-chars');
    const maxChars = document.querySelector('#settings-max-chars');
    const padStart = document.querySelector('#settings-pad-start');
    const padEnd = document.querySelector('#settings-pad-end');
    if (minChars) minChars.value = String(segmentation.min_chars ?? 12);
    if (maxChars) maxChars.value = String(segmentation.max_chars ?? 160);
    if (padStart) padStart.value = String(segmentation.pad_start_sec ?? 0.2);
    if (padEnd) padEnd.value = String(segmentation.pad_end_sec ?? 0.2);
    const trustedProxies = document.querySelector('#settings-trusted-proxies');
    const bufferingDisabled = document.querySelector('#settings-realtime-buffering-disabled');
    if (trustedProxies) {
      trustedProxies.value = Array.isArray(gateway.trusted_proxies)
        ? gateway.trusted_proxies.join('\n')
        : '';
    }
    if (bufferingDisabled) {
      bufferingDisabled.checked = !!gateway.realtime_proxy_buffering_disabled;
    }
    const watchlaterEnabled = document.querySelector('#settings-watchlater-enabled');
    const watchlaterTtl = document.querySelector('#settings-watchlater-ttl');
    const watchlaterLimit = document.querySelector('#settings-watchlater-limit');
    const youtubeEnabled = document.querySelector('#settings-watchlater-youtube-enabled');
    const youtubeUrl = document.querySelector('#settings-watchlater-youtube-playlist-url');
    const youtubeSince = document.querySelector('#settings-watchlater-youtube-filters-since');
    const bilibiliEnabled = document.querySelector('#settings-watchlater-bilibili-enabled');
    const bilibiliUrl = document.querySelector('#settings-watchlater-bilibili-feed-url');
    const bilibiliSince = document.querySelector('#settings-watchlater-bilibili-filters-since');
    const cookies = document.querySelector('#settings-ytdlp-cookies-from-browser');
    const refreshLimit = document.querySelector('#settings-watchlater-refresh-limit');
    if (watchlaterEnabled) watchlaterEnabled.checked = !!watchlater.enabled;
    if (watchlaterTtl) watchlaterTtl.value = String(watchlater.ttl_minutes ?? 15);
    if (watchlaterLimit) watchlaterLimit.value = String(watchlater.max_new_items_per_refresh ?? 20);
    if (youtubeEnabled) youtubeEnabled.checked = !!watchlater.youtube?.enabled;
    if (youtubeUrl) youtubeUrl.value = String(watchlater.youtube?.playlist_url || 'https://www.youtube.com/playlist?list=WL');
    if (youtubeSince) youtubeSince.value = String(watchlater.youtube?.filters?.since || '');
    if (bilibiliEnabled) bilibiliEnabled.checked = !!watchlater.bilibili?.enabled;
    if (bilibiliUrl) bilibiliUrl.value = String(watchlater.bilibili?.feed_url || '');
    if (bilibiliSince) bilibiliSince.value = String(watchlater.bilibili?.filters?.since || '');
    if (cookies) cookies.value = String(ytdlp.cookies_from_browser || '');
    if (refreshLimit) refreshLimit.value = String(watchlater.max_new_items_per_refresh ?? 20);
    markSettingsClean();
  }

  async function loadSettings() {
    try {
      const resp = await fetch('/api/settings', { cache: 'no-store' });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      renderSettings(await resp.json());
      setSettingsStatus('', false);
    } catch (err) {
      setSettingsStatus('设置读取失败。请重新打开设置页。', true);
    }
  }

  function renderSecurityDiagnostics(payload) {
    const node = document.querySelector('#security-diagnostics');
    if (!node) return;
    const transport = payload?.transport || {};
    const checks = payload?.checks || {};
    const warningText = Array.isArray(payload?.warnings) && payload.warnings.length
      ? payload.warnings.map((warning) => String(warning)
        .replace('Disable proxy buffering in Nginx Proxy Manager for realtime streaming.', '请在 Nginx Proxy Manager 中关闭实时流代理缓冲。')
        .replace('Disable proxy buffering in Nginx Proxy Manager', '请在 Nginx Proxy Manager 中关闭代理缓冲')).join(' ')
      : '未发现配置警告。';
    node.textContent = [
      `连接：${transport.mode || 'unknown'} / ${transport.original_scheme || 'unknown'}`,
      `HTTPS 边界：${checks.https_boundary?.ok ? '正常' : '异常'}`,
      `可信代理：${checks.trusted_proxy?.ok ? '已配置' : '未配置'}`,
      `实时流缓冲：${checks.realtime_proxy_buffering?.ok ? '已关闭' : '待确认'}`,
      warningText,
    ].join(' · ');
  }

  function renderAdminDiagnostics(payload) {
    const node = document.querySelector('#admin-diagnostics');
    if (!node) return;
    const backlog = payload?.queue_backlog || {};
    const temporary = payload?.temporary_files || {};
    const slots = payload?.realtime_slots || {};
    const recentErrors = Array.isArray(payload?.recent_errors) ? payload.recent_errors : [];
    const errorResourceLabels = {
      media_stage: '媒体处理',
      realtime_asr: '实时识别',
      realtime_tts: '实时语音',
      voice_profile: '音色档案',
      voice_design: '音色设计',
      voice_design_validation: '音色验证',
      voice_generation: '语音生成',
      longform_tts: '长文本语音',
      atomic_operation: '原子操作',
    };
    const errorCategoryLabels = {
      authorization_required: '需要授权',
      configuration_required: '需要配置',
      attention_required: '需要人工处理',
      retryable: '可重试',
      unrecoverable: '不可重试',
    };
    const lines = [
      `媒体阶段：${payload?.media_stages?.length || 0}`,
      `活动租约：${payload?.leases?.length || 0}`,
      `处理节点：${payload?.workers?.length || 0}`,
      `队列积压：${backlog.total || 0}`,
      `订阅源：${payload?.feed_health?.length || 0}`,
      `临时文件：${temporary.count || 0} 个 / ${temporary.total_bytes || 0} 字节`,
      `实时 ASR：${slots.asr?.used || 0}/${slots.asr?.capacity || 0}`,
      `实时 TTS：${slots.tts?.used || 0}/${slots.tts?.capacity || 0}`,
      `最近错误：${recentErrors.length}`,
      `请求关联：${payload?.request_id || '暂无'}`,
    ];
    if (recentErrors.length) {
      lines.push('最近错误明细：');
      for (const [index, error] of recentErrors.slice(0, 5).entries()) {
        const resource = errorResourceLabels[error.resource_type] || '媒体处理';
        const category = errorCategoryLabels[error.user_category] || '处理失败';
        const correlation = String(error.correlation_id || '').slice(0, 18) || '暂无关联';
        lines.push(`  ${index + 1}. ${resource} · ${category} · ${formatTime(error.updated_at)} · 关联 ${correlation}`);
      }
    }
    node.textContent = lines.join('\n');
  }

  function showCredentialOnce(value) {
    const panel = document.querySelector('#identity-credential-once');
    const output = document.querySelector('#identity-credential-value');
    if (output) output.textContent = String(value || '');
    if (panel) panel.hidden = !value;
  }

  function renderIdentities(payload) {
    const list = document.querySelector('#identity-list');
    const devices = document.querySelector('#device-list');
    if (!list || !devices) return;
    list.replaceChildren();
    devices.replaceChildren();
    const identities = Array.isArray(payload?.identities) ? payload.identities : [];
    for (const identity of identities) {
      const device = identity.role === 'client';
      const row = document.createElement('div');
      row.className = 'rss-item';
      const title = document.createElement('strong');
      title.textContent = device ? identity.name : `${identity.name || identity.identity_id} · ${identity.role}`;
      const meta = document.createElement('span');
      meta.className = 'muted';
      meta.textContent = device
        ? `${identity.status === 'active' ? '已连接' : '已断开'} · 最近使用：${identity.last_used_at ? formatTime(identity.last_used_at) : '尚未使用'}`
        : `${identity.status} · ${(identity.scopes || []).join(' · ')} · ${identity.identity_id}`;
      const actions = document.createElement('div');
      actions.className = 'rss-item-actions';
      if (identity.status === 'active') {
        const edit = document.createElement('button');
        edit.type = 'button';
        edit.className = 'ghost-btn';
        edit.textContent = device ? '重命名' : '轮换';
        edit.addEventListener('click', async () => {
          if (device) {
            edit.disabled = true;
            const form = document.createElement('form');
            form.className = 'settings-grid';
            const name = document.createElement('input');
            name.value = identity.name;
            name.maxLength = 80;
            name.required = true;
            name.setAttribute('aria-label', '新设备名称');
            const save = document.createElement('button');
            save.type = 'submit'; save.className = 'ghost-btn'; save.textContent = '保存名称';
            const cancel = document.createElement('button');
            cancel.type = 'button'; cancel.className = 'ghost-btn'; cancel.textContent = '取消';
            cancel.addEventListener('click', () => { form.remove(); edit.disabled = false; });
            form.addEventListener('submit', async (event) => {
              event.preventDefault(); save.disabled = true;
              try {
                await postJson(`/api/identities/${encodeURIComponent(identity.identity_id)}/rename`, { name: name.value.trim() });
                await loadSecurityAdmin();
              } catch (err) { save.disabled = false; setSettingsStatus('名称更新失败，请重试。', true); }
            });
            form.append(name, save, cancel); row.append(form); name.focus();
            return;
          }
          if (!window.confirm(`确定轮换“${identity.name}”的凭证吗？旧凭证将立即失效。`)) return;
          try {
            const result = await postJson(`/api/identities/${encodeURIComponent(identity.identity_id)}/rotate`, {});
            if (!device) showCredentialOnce(result.credential);
            await loadSecurityAdmin();
          } catch (err) { setSettingsStatus('设备信息更新失败，请重试。', true); }
        });
        const revoke = document.createElement('button');
        revoke.type = 'button';
        revoke.className = 'ghost-btn';
        revoke.textContent = device ? '断开连接' : '吊销';
        revoke.addEventListener('click', async () => {
          if (!window.confirm(`确定断开“${identity.name}”吗？此操作不会影响其他设备。`)) return;
          try {
            await deleteJson(`/api/identities/${encodeURIComponent(identity.identity_id)}`);
            await loadSecurityAdmin();
          } catch (err) { setSettingsStatus('断开失败，请重试。', true); }
        });
        actions.append(edit, revoke);
      }
      row.append(title, meta, actions);
      (device ? devices : list).append(row);
    }
    if (!devices.children.length) devices.textContent = '还没有连接设备。';
  }

  let deviceInvitationTimer;
  function clearDeviceInvitation() {
    clearTimeout(deviceInvitationTimer);
    document.querySelector('#device-invitation').hidden = true;
    document.querySelector('#device-invitation-open').removeAttribute('href');
    document.querySelector('#device-invitation-qr').removeAttribute('src');
  }

  async function createDeviceInvitation() {
    const name = document.querySelector('#device-name').value.trim();
    if (!name) { setSettingsStatus('请填写设备名称。', true); return; }
    if (location.protocol !== 'https:') {
      setSettingsStatus('请通过此 Hub 的 HTTPS 地址打开网页，再添加设备。', true);
      return;
    }
    const button = document.querySelector('#device-invite-btn');
    button.disabled = true;
    clearDeviceInvitation();
    try {
      const result = await postJson('/api/device-invitations', { name });
      document.querySelector('#device-invitation-open').href = result.link;
      document.querySelector('#device-invitation-qr').src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(result.qr_svg)}`;
      document.querySelector('#device-invitation-status').textContent = '在 App 中扫码，或在这台设备上打开。邀请 5 分钟有效，只能使用一次。连接后点刷新即可查看设备。';
      document.querySelector('#device-invitation').hidden = false;
      deviceInvitationTimer = setTimeout(() => {
        clearDeviceInvitation();
        setSettingsStatus('连接邀请已过期，需要时重新添加设备。', false);
      }, Math.max(0, Date.parse(result.expires_at) - Date.now()));
      setSettingsStatus('连接邀请已准备好。', false);
    } catch (err) { setSettingsStatus('无法创建邀请，请检查管理员登录和 HTTPS 连接。', true); }
    finally { button.disabled = false; }
  }

  async function loadSecurityAdmin() {
    try {
      const [identitiesResponse, diagnosticsResponse, adminDiagnosticsResponse] = await Promise.all([
        fetch('/api/identities', { cache: 'no-store' }),
        fetch('/api/security/diagnostics', { cache: 'no-store' }),
        fetch('/api/admin/diagnostics', { cache: 'no-store' }),
      ]);
      if (!identitiesResponse.ok || !diagnosticsResponse.ok || !adminDiagnosticsResponse.ok) {
        throw new Error(`HTTP ${identitiesResponse.status}/${diagnosticsResponse.status}/${adminDiagnosticsResponse.status}`);
      }
      renderIdentities(await identitiesResponse.json());
      renderSecurityDiagnostics(await diagnosticsResponse.json());
      renderAdminDiagnostics(await adminDiagnosticsResponse.json());
    } catch (err) {
      setSettingsStatus('安全配置读取失败。请重新打开设置页。', true);
    }
  }

  async function createIdentity() {
    const name = String(document.querySelector('#identity-name')?.value || '').trim();
    const role = String(document.querySelector('#identity-role')?.value || 'user');
    if (!name) {
      setSettingsStatus('请先填写身份名称。', true);
      return;
    }
    try {
      const result = await postJson('/api/identities', { name, role });
      showCredentialOnce(result.credential);
      const input = document.querySelector('#identity-name');
      if (input) input.value = '';
      await loadSecurityAdmin();
      markSettingsClean();
    } catch (err) {
      setSettingsStatus('创建身份失败。请检查名称后重试。', true);
    }
  }

  function collectAnalysisProviderSettings() {
    const analysisProviders = {};
    for (const [providerId, config] of Object.entries(state.analysisProvidersDraft || {})) {
      analysisProviders[providerId] = {
        kind: 'openai_compatible',
        endpoint: String(config.endpoint || '').trim(),
        api_key_env: String(config.api_key_env || '').trim(),
        models: Array.isArray(config.models) ? config.models.map(String) : [],
        text_egress: config.text_egress === true,
        ...(config.api_key ? { api_key: String(config.api_key) } : {}),
        ...(config.clear_api_key === true ? { clear_api_key: true } : {}),
      };
    }
    return { providers: analysisProviders };
  }

  function collectSettings() {
    const analysisProviders = collectAnalysisProviderSettings();
    return {
      asr: {
        model_profile: String(document.querySelector('#settings-model-profile')?.value || 'mlx_audio_4bit_bf16'),
        language: String(document.querySelector('#settings-language')?.value || 'auto'),
        strategy: {
          mode: String(document.querySelector('#settings-vad-mode')?.value || 'silero_vad'),
        },
      },
      segmentation: {
        enabled: !!document.querySelector('#settings-segmentation-enabled')?.checked,
        length_limits_enabled: !!document.querySelector('#settings-length-limits-enabled')?.checked,
        min_chars: intOrDefault(document.querySelector('#settings-min-chars')?.value, 12),
        max_chars: intOrDefault(document.querySelector('#settings-max-chars')?.value, 160),
        padding_enabled: !!document.querySelector('#settings-padding-enabled')?.checked,
        pad_start_sec: floatOrDefault(document.querySelector('#settings-pad-start')?.value, 0.2),
        pad_end_sec: floatOrDefault(document.querySelector('#settings-pad-end')?.value, 0.2),
      },
      analysis: {
        automation: {
          retelling_enabled: !!document.querySelector('#settings-analysis-retelling-enabled')?.checked,
          summary_kinds: [...document.querySelectorAll('[name="settings-analysis-summary-kinds"]')]
            .filter((input) => input.checked).map((input) => input.value),
        },
        classification: state.settings.analysis?.classification || {
          platform: 'local_api',
          provider: '',
          model: '',
        },
        summary: {
          platform: String(document.querySelector('#settings-analysis-summary-platform')?.value || 'local_api'),
          provider: String(document.querySelector('#settings-analysis-summary-provider')?.value || ''),
          model: String(document.querySelector('#settings-analysis-summary-model')?.value || '').trim(),
        },
        providers: analysisProviders.providers,
      },
      gateway: {
        trusted_proxies: String(document.querySelector('#settings-trusted-proxies')?.value || '')
          .split(/[\n,]+/)
          .map((value) => value.trim())
          .filter(Boolean),
        realtime_proxy_buffering_disabled: !!document.querySelector('#settings-realtime-buffering-disabled')?.checked,
      },
      download: {
        providers: {
          ytdlp: {
            cookies_from_browser: String(document.querySelector('#settings-ytdlp-cookies-from-browser')?.value || '').trim(),
          },
        },
      },
      watchlater: {
        enabled: !!document.querySelector('#settings-watchlater-enabled')?.checked,
        ttl_minutes: intOrDefault(document.querySelector('#settings-watchlater-ttl')?.value, 15),
        max_new_items_per_refresh: intOrDefault(document.querySelector('#settings-watchlater-limit')?.value, 20),
        youtube: {
          enabled: !!document.querySelector('#settings-watchlater-youtube-enabled')?.checked,
          playlist_url: String(document.querySelector('#settings-watchlater-youtube-playlist-url')?.value || 'https://www.youtube.com/playlist?list=WL').trim(),
          filters: {
            since: String(document.querySelector('#settings-watchlater-youtube-filters-since')?.value || '').trim(),
          },
        },
        bilibili: {
          enabled: !!document.querySelector('#settings-watchlater-bilibili-enabled')?.checked,
          feed_url: String(document.querySelector('#settings-watchlater-bilibili-feed-url')?.value || '').trim(),
          filters: {
            since: String(document.querySelector('#settings-watchlater-bilibili-filters-since')?.value || '').trim(),
          },
        },
      },
    };
  }

  async function persistSettings(btn) {
    const settings = collectSettings();
    if (settings.analysis.automation.retelling_enabled && !settings.analysis.automation.summary_kinds.length) {
      setSettingsStatus('请至少选择一种自动摘要：转述、普通或章节。', true);
      return false;
    }
    if (btn) btn.disabled = true;
    setSettingsStatus('', false);
    try {
      const payload = await postJson('/api/settings', settings);
      renderSettings(payload);
      setSettingsStatus('', false);
      await loadWatchlaterStatus();
      await loadSecurityAdmin();
      return true;
    } catch (err) {
      setSettingsStatus('保存设置失败。请检查输入后重试。', true);
      return false;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function persistAnalysisProviders(btn) {
    if (btn) btn.disabled = true;
    setSettingsStatus('', false);
    try {
      const selections = Object.fromEntries(
        ['classification', 'summary'].map((kind) => [kind, {
          provider: String(document.querySelector(`#settings-analysis-${kind}-provider`)?.value || ''),
          model: String(document.querySelector(`#settings-analysis-${kind}-model`)?.value || ''),
        }]),
      );
      const payload = await postJson('/api/settings', {
        analysis: collectAnalysisProviderSettings(),
      });
      state.settings = payload;
      state.analysisProvidersDraft = JSON.parse(
        JSON.stringify(payload.analysis?.providers || {}),
      );
      renderAnalysisProviders();
      for (const kind of ['classification', 'summary']) {
        syncAnalysisSelection(
          kind,
          selections[kind].provider,
          selections[kind].model,
        );
      }
      setSettingsStatus('', false);
      return true;
    } catch (err) {
      setSettingsStatus('保存提供方失败。请检查配置后重试。', true);
      return false;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function saveSettings() {
    await persistSettings(document.querySelector('#settings-save-btn'));
  }

  async function resetSettings() {
    const defaults = state.settings?.defaults || {};
    const value = (selector, next) => {
      const control = document.querySelector(selector);
      if (control) control.value = String(next ?? '');
    };
    const checked = (selector, next) => {
      const control = document.querySelector(selector);
      if (control) control.checked = !!next;
    };
    if (state.settingsTab === 'model') {
      value('#settings-model-profile', defaults.asr_model_profile || 'mlx_audio_4bit_bf16');
      value('#settings-language', 'auto');
      applySettingsModelPreset();
    } else if (state.settingsTab === 'voice') {
      value('#settings-vad-mode', 'silero_vad');
    } else if (state.settingsTab === 'semantic') {
      checked('#settings-segmentation-enabled', defaults.segmentation_enabled !== false);
      checked('#settings-length-limits-enabled', !!defaults.length_limits_enabled);
      value('#settings-min-chars', defaults.min_chars ?? 12);
      value('#settings-max-chars', defaults.max_chars ?? 160);
      checked('#settings-padding-enabled', defaults.padding_enabled !== false);
      value('#settings-pad-start', defaults.pad_start_sec ?? 0.2);
      value('#settings-pad-end', defaults.pad_end_sec ?? 0.2);
    } else if (state.settingsTab === 'prompt') {
      state.selectedPromptTemplate = '';
      await loadPromptTemplateList();
      setSettingsStatus('提示词页已恢复默认模板；尚未保存。', false, true);
      return;
    } else if (state.settingsTab === 'llm') {
      checked('#settings-analysis-retelling-enabled', false);
      document.querySelectorAll('[name="settings-analysis-summary-kinds"]').forEach((input) => {
        input.checked = input.value === 'retelling';
      });
      for (const kind of ['classification', 'summary']) {
        value(`#settings-analysis-${kind}-platform`, 'local_api');
        syncAnalysisSelection(kind);
      }
    } else if (state.settingsTab === 'auto') {
      checked('#settings-watchlater-enabled', false);
      checked('#settings-watchlater-youtube-enabled', false);
      checked('#settings-watchlater-bilibili-enabled', false);
      value('#settings-watchlater-ttl', defaults.watchlater_ttl_minutes ?? 15);
      value('#settings-watchlater-limit', defaults.watchlater_max_new_items_per_refresh ?? 20);
      value('#settings-ytdlp-cookies-from-browser', '');
      value('#settings-watchlater-youtube-playlist-url', defaults.watchlater_youtube_playlist_url || 'https://www.youtube.com/playlist?list=WL');
      value('#settings-watchlater-youtube-filters-since', defaults.watchlater_youtube_filters_since || '');
      value('#settings-watchlater-bilibili-feed-url', '');
      value('#settings-watchlater-bilibili-filters-since', defaults.watchlater_bilibili_filters_since || '');
    } else if (state.settingsTab === 'gateway') {
      value('#settings-trusted-proxies', (defaults.trusted_proxies || []).join('\n'));
      checked('#settings-realtime-buffering-disabled', defaults.realtime_proxy_buffering_disabled);
    } else {
      return;
    }
    setSettingsStatus('当前页已恢复默认值；点击“保存设置”后生效。', false, true);
  }

  function clearSelectedMediaResult() {
    clearMediaSelection(state);
    clearSummaryActionStatuses();
    state.selectedArtifactText = '';
    state.selectedArtifactKey = '';
    state.workbenchArtifactView = 'md';
    state.workbenchArtifactText = '';
    state.workbenchArtifactKey = '';
    state.playerKind = 'unavailable';
    state.playerSource = null;
    state.currentTime = 0;
    state.activeSegmentIndex = -1;
    state.activeWordKey = '';
    state.workbenchSegments = [];
    state.workbenchSegmentsError = '';
    state.workbenchSegmentsMediaId = '';
    state.workbenchSegmentsSnapshot = '';
    state.workbenchSegmentsRevision += 1;
    state.workbenchTranscriptRenderKey = '';
    state.transcriptSearch = '';
    document.body.classList.remove('mobile-processing-open');
    document.querySelector('#mobile-detail-more')?.setAttribute('aria-expanded', 'false');
    setRerunStatus('', false);
    setMediaFocusMode(false);
    renderMediaResultsActive();
  }

  function isCopyableView(view) {
    return view === 'transcript' || view === 'srt' || view === 'md';
  }

  async function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      return;
    }
    const temp = document.createElement('textarea');
    temp.value = text;
    temp.style.position = 'fixed';
    temp.style.opacity = '0';
    document.body.appendChild(temp);
    temp.focus();
    temp.select();
    document.execCommand('copy');
    temp.remove();
  }

  function buildPromptCopyText(promptText, artifactText) {
    return applyTranscriptToPrompt(
      extractMarkdownPromptBody(promptText),
      String(artifactText || '').trim() || '(空字幕)'
    );
  }

  function extractMarkdownPromptBody(template) {
    const match = String(template || '').match(/```markdown[^\S\r\n]*(?:\r?\n)?([\s\S]*?)```/i);
    return (match ? match[1] : template).trim();
  }

  function applyTranscriptToPrompt(prompt, transcript) {
    const text = String(transcript || '').trim() || '(空字幕)';
    const body = String(prompt || '').trim();
    const marker = '{{字幕}}';
    const index = body.lastIndexOf(marker);
    if (index !== -1) {
      return `${body.slice(0, index + 2)}${text}${body.slice(index + marker.length - 2)}`;
    }
    return [body, '', '字幕如下：', text].join('\n').trim();
  }

  function setPromptTemplateError(text) {
    const msg = String(text || '').trim();
    for (const error of document.querySelectorAll('#prompt-template-error, #settings-prompt-template-error')) {
      error.hidden = msg.length === 0;
      error.textContent = msg;
    }
  }

  function setPromptTemplateContent(text) {
    for (const content of document.querySelectorAll('#prompt-template-content, #settings-prompt-template-content')) {
      content.value = String(text || '');
    }
  }

  function setPromptTemplateSummary(summary) {
    const title = document.querySelector('#prompt-template-summary-title');
    const core = document.querySelector('#prompt-template-summary-core');
    const boundary = document.querySelector('#prompt-template-summary-boundary');
    if (title) title.textContent = String(summary?.title || '未命名模板');
    if (core) core.textContent = String(summary?.coreQuestion || '未提供');
    if (boundary) boundary.textContent = String(summary?.factBoundary || '未提供');
  }

  function parsePromptTemplateSummary(template, title) {
    const text = String(template || '');
    return {
      title: String(title || '').trim() || '未命名模板',
      coreQuestion: extractPromptTemplateSection(text, '**核心问题：**', '**事实边界：**'),
      factBoundary: extractPromptTemplateSection(text, '**事实边界：**', '```markdown'),
    };
  }

  function extractPromptTemplateSection(template, startMarker, endMarker) {
    const text = String(template || '');
    const start = text.indexOf(startMarker);
    if (start === -1) return '未提供';
    const bodyStart = start + startMarker.length;
    const end = text.indexOf(endMarker, bodyStart);
    const value = text.slice(bodyStart, end === -1 ? undefined : end).trim();
    return value || '未提供';
  }

  function setWorkbenchPromptPreview(text) {
    const preview = document.querySelector('#workbench-prompt-preview');
    if (!preview) return;
    preview.textContent = String(text || '');
  }

  function renderPromptTemplateSelect() {
    const selects = Array.from(document.querySelectorAll('#prompt-template-select, #settings-prompt-template-select, #workbench-prompt-select'));
    for (const select of selects) {
      select.innerHTML = '';
      for (const item of state.promptTemplates) {
        const opt = document.createElement('option');
        opt.value = String(item.id || '');
        opt.textContent = String(item.name || '提示词');
        select.appendChild(opt);
      }
      if (
        state.selectedPromptTemplate &&
        state.promptTemplates.some((item) => String(item.id || '') === state.selectedPromptTemplate)
      ) {
        select.value = state.selectedPromptTemplate;
      }
    }
  }

  async function loadPromptTemplateContent(name, { silent } = { silent: false }) {
    const promptId = String(name || '').trim();
    if (!promptId) return;

    setPromptTemplateError('');
    setPromptTemplateContent('提示词加载中…');
    setPromptTemplateSummary({ title: '模板加载中…', coreQuestion: '未提供', factBoundary: '未提供' });
    setWorkbenchPromptPreview('提示词加载中…');
    try {
      const prompt = state.promptTemplates.find((item) => String(item.id || '') === promptId);
      if (!prompt) throw new Error('prompt not found');
      const content = String(prompt.content || '');

      state.selectedPromptTemplate = promptId;
      state.selectedPromptContent = content;
      setPromptTemplateContent(content || '（提示词为空）');
      setPromptTemplateSummary(parsePromptTemplateSummary(content, prompt.name));
      setWorkbenchPromptPreview(content || '（提示词为空）');
      renderPromptTemplateSelect();
    } catch (err) {
      state.selectedPromptContent = '';
      setPromptTemplateContent('');
      setPromptTemplateSummary({ title: '未命名模板', coreQuestion: '未提供', factBoundary: '未提供' });
      setWorkbenchPromptPreview('');
      setPromptTemplateError('提示词读取失败。请重新选择提示词。');
    }
  }

  async function loadPromptTemplateList() {
    setPromptTemplateError('');
    setPromptTemplateContent('提示词加载中…');
    setPromptTemplateSummary({ title: '模板加载中…', coreQuestion: '未提供', factBoundary: '未提供' });
    setWorkbenchPromptPreview('提示词加载中…');
    try {
      const resp = await fetch('/api/prompt-presets', { cache: 'no-store' });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const payload = await resp.json();
      const prompts = Array.isArray(payload.promptPresets)
        ? payload.promptPresets
            .map((item, index) => ({
              id: String(item?.id || `prompt-${index + 1}`).trim(),
              name: String(item?.name || `提示词 ${index + 1}`).trim(),
              content: String(item?.content || ''),
              source: String(item?.source || '').trim(),
            }))
            .filter((item) => item.id && item.name && item.content.trim())
        : [];

      state.promptTemplates = prompts;
      if (prompts.length === 0) {
        state.selectedPromptTemplate = '';
        state.selectedPromptContent = '';
        renderPromptTemplateSelect();
        setPromptTemplateContent('未找到可用提示词');
        setPromptTemplateSummary({ title: '未找到可用提示词', coreQuestion: '未提供', factBoundary: '未提供' });
        setWorkbenchPromptPreview('未找到可用提示词');
        setPromptTemplateError('未找到可用提示词');
        return;
      }

      const ids = prompts.map((item) => item.id);
      const preferred = state.selectedPromptTemplate && ids.includes(state.selectedPromptTemplate)
        ? state.selectedPromptTemplate
        : (ids.includes(String(payload.selectedPromptId || '')) ? String(payload.selectedPromptId) : ids[0]);
      state.selectedPromptTemplate = preferred;
      renderPromptTemplateSelect();
      await loadPromptTemplateContent(preferred, { silent: true });
    } catch (err) {
      state.promptTemplates = [];
      state.selectedPromptTemplate = '';
      state.selectedPromptContent = '';
      renderPromptTemplateSelect();
      setPromptTemplateContent('');
      setPromptTemplateSummary({ title: '未命名模板', coreQuestion: '未提供', factBoundary: '未提供' });
      setWorkbenchPromptPreview('');
      setPromptTemplateError('提示词列表读取失败。请重新打开设置页。');
    }
  }

  function stopWorkbenchPlayback() {
    const host = document.querySelector('#workbench-player');
    host?.querySelector('video, audio')?.pause();
    host?.querySelector('iframe')?.remove();
  }

  function setMediaFocusMode(focused) {
    const main = document.querySelector('.home-main');
    const btn = document.querySelector('#new-summary-btn');
    const mediaDetailPanel = document.querySelector('#media-detail-panel');
    if (!main) return;
    if (!focused) stopWorkbenchPlayback();
    main.classList.toggle('media-focused', !!focused);
    document.body.classList.toggle('media-focused-body', !!focused);
    if (mediaDetailPanel) {
      mediaDetailPanel.hidden = true;
      mediaDetailPanel.setAttribute('aria-hidden', 'true');
    }
    if (btn) {
      const active = state.currentPage === 'home';
      btn.classList.toggle('active', active);
      if (active) btn.setAttribute('aria-current', 'page');
      else btn.removeAttribute('aria-current');
    }
  }

  function artifactUrl(mediaId, key, download) {
    const base = `/api/media/${encodeURIComponent(mediaId)}/artifacts/${encodeURIComponent(key)}`;
    return base;
  }

  function resolveArtifactKey(artifacts, view) {
    const keys = Object.keys(artifacts || {}).filter((key) => artifacts[key] === true);
    if (keys.length === 0) return '';
    const lowers = keys.map((k) => [k, String(k).toLowerCase()]);
    if (view === 'transcript') {
      const hit = lowers.find(([, lk]) => lk.includes('transcript') || lk === 'txt');
      if (hit) return hit[0];
    }
    if (view === 'srt') {
      const hit = lowers.find(([, lk]) => lk.includes('srt') || lk.includes('subtitle'));
      if (hit) return hit[0];
    }
    if (view === 'timed') {
      const hit = lowers.find(([, lk]) => lk === 'srt');
      if (hit) return hit[0];
    }
    if (view === 'md') {
      const exact = keys.find((k) => String(k).toLowerCase() === 'main_transcript');
      if (exact) return exact;
      const hit = lowers.find(
        ([, lk]) =>
          lk.endsWith('_md') ||
          lk.includes('markdown') ||
          lk === 'md'
      );
      if (hit) return hit[0];
      return '';
    }
    if (view === 'chatgpt') {
      const exact = keys.find((key) => String(key).toLowerCase() === 'chatgpt_summary');
      if (exact) return exact;
      const hit = lowers.find(([, key]) => key.includes('chatgpt') || key.includes('summary'));
      if (hit) return hit[0];
    }
    return '';
  }

  function normalizeWorkbenchArtifactView(view) {
    return WORKBENCH_ARTIFACT_VIEWS[String(view || '').toLowerCase()] ? String(view).toLowerCase() : 'md';
  }

  function formatMediaFailure(media) {
    const failure = media?.transcribe?.failure || null;
    if (String(media?.status || '') !== 'failed' || !failure) return '';
    return [
      `媒体处理失败：${failureCategoryLabel(failure.category)}`,
      `阶段：${workflowStageLabel(failure.stage || media.current_stage)}`,
      `原因：${conciseFailureMessage(failure.message || '未知错误')}`,
      `建议：${conciseFailureMessage(failure.hint || '检查上方处理状态后重试。')}`,
    ].join('\n');
  }

  function setWorkbenchArtifactMessage(text, isError, fromAction = false) {
    const message = document.querySelector('#workbench-artifact-message');
    if (!message) return;
    if (!fromAction && message.dataset.actionError === 'true') return;
    if (fromAction && isError) message.dataset.actionError = 'true';
    else if (fromAction) delete message.dataset.actionError;
    message.textContent = String(text || '');
    message.classList.toggle('error', !!isError);
    message.classList.remove('attention');
    message.setAttribute('role', isError ? 'alert' : 'status');
    message.setAttribute('aria-live', isError ? 'assertive' : 'polite');
  }

  function renderWorkbenchArtifactControls(view) {
    const normalized = normalizeWorkbenchArtifactView(view);
    const config = WORKBENCH_ARTIFACT_VIEWS[normalized];
    const status = document.querySelector('#workbench-artifact-status');
    const title = document.querySelector('#workbench-artifact-preview-title');
    const copyBtn = document.querySelector('#workbench-artifact-copy');
    if (status) status.textContent = config.label;
    if (title) title.textContent = `${config.label} 内容`;
    if (copyBtn) {
      copyBtn.textContent = config.copyable === false ? '复制当前产物' : '复制提示词和当前格式';
    }
    document.querySelectorAll('.workbench-format-tab').forEach((tab) => {
      const active = String(tab.getAttribute('data-workbench-artifact-view') || '') === normalized;
      tab.classList.toggle('active', active);
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
    });
  }

  function mediaRenderGuard() {
    const mediaId = state.selectedMediaId;
    const generation = state.mediaDetailGeneration;
    const detail = state.selectedMediaDetail;
    const view = state.selectedView;
    return () => isCurrentMediaRequest(state, generation, mediaId)
      && state.selectedMediaDetail === detail && state.selectedView === view;
  }

  async function renderWorkbenchArtifactPanel(media, isCurrent = mediaRenderGuard()) {
    if (!isCurrent()) return;
    const preview = document.querySelector('#workbench-artifact-preview');
    const copyBtn = document.querySelector('#workbench-artifact-copy');
    const download = document.querySelector('#workbench-artifact-download');
    if (!preview || !copyBtn || !download) return;

    const view = normalizeWorkbenchArtifactView(state.workbenchArtifactView);
    const config = WORKBENCH_ARTIFACT_VIEWS[view];
    state.workbenchArtifactView = view;
    renderWorkbenchArtifactControls(view);
    setWorkbenchPromptPreview(
      state.selectedPromptContent || (state.promptTemplates.length === 0 ? '未找到可用提示词' : '提示词加载中…')
    );

    copyBtn.disabled = true;
    download.hidden = true;
    state.workbenchArtifactText = '';
    state.workbenchArtifactKey = '';

    if (!media || !state.selectedMediaId) {
      preview.textContent = '选择媒体后加载内容。';
      setWorkbenchArtifactMessage('', false);
      return;
    }

    const key = resolveArtifactKey(media.artifacts || {}, config.detailView);
    if (!key) {
      preview.textContent = formatMediaFailure(media) || `当前媒体暂无 ${config.label} 格式产物。`;
      setWorkbenchArtifactMessage(`未找到 ${config.label} 产物。`, String(media.status || '') === 'failed');
      return;
    }

    const mediaId = state.selectedMediaId;
    preview.textContent = '加载中…';
    setWorkbenchArtifactMessage('', false);
    try {
      const text = await fetchArtifactText(mediaId, key);
      if (!isCurrent() || view !== state.workbenchArtifactView) return;
      const finalText = text || '(空内容)';
      state.workbenchArtifactText = finalText;
      state.workbenchArtifactKey = key;
      preview.textContent = finalText;
      copyBtn.disabled = config.copyable !== false && !String(state.selectedPromptContent || '').trim();
      download.href = artifactUrl(mediaId, key, true);
      download.hidden = false;
      setWorkbenchArtifactMessage('', false);
    } catch (err) {
      if (!isCurrent() || view !== state.workbenchArtifactView) return;
      preview.textContent = '当前内容无法读取。';
      setWorkbenchArtifactMessage(`读取 ${config.label} 失败。请重试；如果再次失败，到“处理状态”查看详细原因。`, true);
    }
  }

  function setChatGptStatus(text, isError, fromAction = false) {
    const status = document.querySelector('#media-summary-status');
    if (!status) return;
    if (!fromAction && status.dataset.actionError === 'true') return;
    if (fromAction && isError) status.dataset.actionError = 'true';
    else if (fromAction) delete status.dataset.actionError;
    status.textContent = String(text || '');
    status.classList.toggle('error', !!isError);
    status.classList.remove('attention');
    status.setAttribute('role', isError ? 'alert' : 'status');
    status.setAttribute('aria-live', isError ? 'assertive' : 'polite');
  }

  function clearSummaryActionStatuses() {
    for (const id of [
      'media-summary-status',
      'media-standard-summary-status',
      'media-chapter-summary-status',
      'workbench-artifact-message',
    ]) {
      const status = document.querySelector(`#${id}`);
      if (!status) continue;
      delete status.dataset.actionError;
      status.textContent = '';
      status.classList.remove('error', 'attention');
      status.setAttribute('role', 'status');
      status.setAttribute('aria-live', 'polite');
    }
  }

  async function fetchArtifactText(mediaId, key) {
    const resp = await fetch(artifactUrl(mediaId, key, false), { cache: 'no-store' });
    if (!resp.ok) {
      const error = new Error(`HTTP ${resp.status}`);
      error.status = resp.status;
      throw error;
    }
    return resp.text();
  }

  function normalizeWorkbenchWord(raw, index, segmentIndex) {
    const start = Number(raw?.start);
    const end = Number(raw?.end);
    const text = String(raw?.word || raw?.text || raw?.char || '').trim();
    if (!text || !Number.isFinite(start) || !Number.isFinite(end) || end <= start) return null;
    return {
      index,
      segmentIndex,
      start,
      end,
      text,
      score: Number.isFinite(Number(raw?.score)) ? Number(raw.score) : null,
    };
  }

  function normalizeWorkbenchSegment(raw, index) {
    const start = Number(raw?.start || 0);
    const end = Number(raw?.end || 0);
    const words = Array.isArray(raw?.words)
      ? raw.words
          .map((word, wordIndex) => normalizeWorkbenchWord(word, wordIndex, index))
          .filter(Boolean)
      : [];
    return {
      index,
      start,
      end,
      text: String(raw?.text || '').trim(),
      speaker: String(raw?.speaker || raw?.speaker_name || '').trim(),
      words,
    };
  }

  async function loadWorkbenchSegments(mediaId) {
    if (!mediaId) return [];
    const rawSegments = Array.isArray(state.selectedMediaDetail?.transcript_segments)
      ? state.selectedMediaDetail.transcript_segments
      : [];
    const snapshot = JSON.stringify(rawSegments);
    if (
      state.workbenchSegmentsMediaId === mediaId
      && state.workbenchSegmentsSnapshot === snapshot
    ) return state.workbenchSegments;
    state.workbenchSegments = rawSegments
      .map((item, index) => normalizeWorkbenchSegment({
        ...item,
        start: Number(item?.start_ms || 0) / 1000,
        end: Number(item?.end_ms || 0) / 1000,
      }, index))
      .filter((item) => Number.isFinite(item.start) && item.start >= 0);
    state.workbenchSegmentsError = '';
    state.workbenchSegmentsMediaId = mediaId;
    state.workbenchSegmentsSnapshot = snapshot;
    state.workbenchSegmentsRevision += 1;
    return state.workbenchSegments;
  }

  function updatePlayerTimeLabel() {
    const node = document.querySelector('#workbench-player-time');
    if (node) node.textContent = formatTimestamp(state.currentTime);
  }

  function formatTranscriptTimestamp(seconds) {
    const label = formatTimestamp(seconds);
    return label.split(':').length === 2 ? label.padStart(5, '0') : label;
  }

  function filteredWorkbenchSegments() {
    const query = String(state.transcriptSearch || '').trim().toLowerCase();
    if (!query) return state.workbenchSegments;
    return state.workbenchSegments.filter((segment) =>
      `${formatTranscriptTimestamp(segment.start)} ${segment.text}`.toLowerCase().includes(query)
    );
  }

  function transcriptCopyText(segments) {
    return segments
      .map((segment) => `${formatTranscriptTimestamp(segment.start)} ${segment.text || ''}`.trim())
      .filter(Boolean)
      .join('\n');
  }

  function activeWordAt(words, currentTime) {
    const value = Number(currentTime);
    if (!Number.isFinite(value)) return null;
    return (words || []).find((word) => value >= word.start && value < word.end) || null;
  }

  function workbenchWordKey(segment, word) {
    return `${segment.index}:${word.index}`;
  }

  function updateWorkbenchMetadata(media) {
    const title = document.querySelector('#workbench-open-source');
    const sourceMeta = document.querySelector('#workbench-source-meta');
    const durationMeta = document.querySelector('#workbench-duration-meta');
    const categoryMeta = document.querySelector('#workbench-category-meta');
    const description = document.querySelector('#workbench-media-description');
    const modelChip = document.querySelector('.model-chip');
    const mobileTitle = document.querySelector('#mobile-detail-title');
    const mobileSource = document.querySelector('#mobile-detail-source-meta');
    const mobileDuration = document.querySelector('#mobile-detail-duration');
    const player = document.querySelector('#workbench-player');
    const displayTitle = String(
      media?.title || media?.normalized_url || media?.media_id || '未命名视频'
    );
    const sourceUrl = String(media?.normalized_url || '').trim();
    const asrStatus = media?.transcript || {};
    const mode = String(asrStatus.model_mode || '').trim();
    const language = String(asrStatus.language || '').trim();
    if (title) title.textContent = displayTitle;
    if (mobileTitle) mobileTitle.textContent = displayTitle;
    if (mobileSource) {
      mobileSource.textContent = [
        mediaPlatformLabel(media?.platform),
        String(media?.creator || '').trim(),
        media?.published_at ? formatRelativeTime(media.published_at) : '',
      ].filter(Boolean).join(' · ');
    }
    if (mobileDuration) mobileDuration.textContent = formatDuration(media?.duration_seconds);
    if (sourceMeta) sourceMeta.textContent = mediaPlatformLabel(media?.platform);
    if (durationMeta) durationMeta.textContent = formatDuration(media?.duration_seconds);
    if (categoryMeta) {
      // Unclassified media simply has no category badge.
      const contentType = media?.current_classification?.content_type;
      categoryMeta.textContent = contentType ? mediaContentTypeLabel(contentType) : '';
      categoryMeta.hidden = !contentType;
    }
    if (player) player.style.setProperty('--media-hue', String(mediaHue(media?.media_id)));
    if (description) {
      description.textContent = sourceUrl || '该媒体没有来源链接。';
    }
    const original = document.querySelector('#workbench-open-original');
    if (original) {
      const external = /^https?:\/\//i.test(sourceUrl);
      original.hidden = !external;
      if (external) original.href = sourceUrl;
      else original.removeAttribute('href');
    }
    if (modelChip) {
      modelChip.textContent = [mode || '默认模型', language].filter(Boolean).join(' · ');
    }
    renderMediaChat();
    const canComplete = Boolean(media && !media.completed_at);
    for (const selector of ['#media-complete-btn', '#mobile-detail-complete']) {
      const button = document.querySelector(selector);
      if (button) button.hidden = !canComplete;
    }
  }

  function processingStatusValue(media, key) {
    const status = media?.transcript || {};
    const value = status[key];
    if (value === undefined || value === null || value === '') return '';
    return String(value);
  }

  function processingStepSeconds(status, key) {
    const timing = status?.step_times?.[key] || {};
    const started = Date.parse(String(timing.started_at || ''));
    const finished = Date.parse(String(timing.finished_at || ''));
    return Number.isFinite(started) && Number.isFinite(finished) && finished >= started
      ? (finished - started) / 1000
      : null;
  }

  function workflowStatusLabel(value) {
    return {
      not_requested: '未请求',
      waiting_transcript: '等待主文稿',
      waiting_classification: '等待视频类型分类',
      queued: '等待处理',
      generation_queued: '等待处理',
      leased: '处理中',
      processing: '处理中',
      completed: '成功',
      failed: '失败',
    }[String(value || 'not_requested')] || '未知状态';
  }

  function workflowStageLabel(value) {
    return {
      ingest: '接收媒体',
      download: '下载媒体',
      transcribe: '生成主文稿',
      classify: '视频类型分类',
      analysis_route: '视频类型分类',
      summarize: '生成总结',
      analysis_generate: '生成总结',
      complete: '完成',
    }[String(value || '')] || '未知阶段';
  }

  function failureCategoryLabel(value) {
    return {
      configuration: '配置问题',
      input: '输入问题',
      network: '网络问题',
      provider: '处理服务失败',
      timeout: '处理超时',
      conflict: '来源冲突',
      internal: '内部错误',
    }[String(value || '')] || '处理失败';
  }

  // Failures recorded before the plain wording keep their old text in the database.
  const LEGACY_FAILURE_MESSAGES = {
    '分析处理失败，请检查 Worker 日志': '摘要服务出错',
    'Worker 处理失败，请检查 Worker 日志': '处理出错',
    'Worker 处理失败，无法自动重试': '处理出错，无法自动重试',
    '媒体下载失败，请检查 Worker 日志': '媒体下载出错',
  };

  function conciseFailureMessage(value, limit = 360) {
    let normalized = String(value || '')
      .replace(/\s+/g, ' ')
      .trim();
    for (const [legacy, plain] of Object.entries(LEGACY_FAILURE_MESSAGES)) normalized = normalized.split(legacy).join(plain);
    if (normalized.length <= limit) return normalized;
    return `${normalized.slice(0, limit)}…（调试产物可按需打开）`;
  }

  function renderWorkbenchStageHistory() {
    const list = document.querySelector('#workbench-stage-history');
    if (!list) return;
    const detail = state.selectedMediaDetail || {};
    const stages = Array.isArray(detail.stage_history)
      ? detail.stage_history
      : Array.isArray(detail.stages)
        ? detail.stages
        : [];
    list.textContent = '';
    for (const stage of stages) {
      const item = document.createElement('li');
      const heading = document.createElement('span');
      heading.textContent = [
        workflowStageLabel(stage?.kind),
        workflowStatusLabel(stage?.status),
        stage?.updated_at ? formatTime(stage.updated_at) : '',
      ].filter(Boolean).join(' · ');
      item.appendChild(heading);
      const error = String(stage?.error_message || '').trim();
      if (error) {
        const brief = document.createElement('p');
        brief.className = 'workbench-stage-error';
        brief.textContent = conciseFailureMessage(error);
        item.appendChild(brief);
        if (error.length > 360) {
          const detailNode = document.createElement('details');
          const summary = document.createElement('summary');
          summary.textContent = '查看错误详情';
          const output = document.createElement('pre');
          output.textContent = error.length > 8000
            ? `${error.slice(0, 8000)}\n…（其余调试输出已截断）`
            : error;
          detailNode.append(summary, output);
          item.appendChild(detailNode);
        }
      }
      list.appendChild(item);
    }
    if (stages.length === 0) {
      const item = document.createElement('li');
      item.textContent = '尚无处理阶段。';
      list.appendChild(item);
    }
  }

  function updateWorkflowRetryState() {
    const retry = document.querySelector('#media-workflow-retry');
    if (!retry || retry.hidden) return;
    const reason = String(state.selectedMediaDetail?.media?.attention?.reason || '');
    if (reason === 'selection_required') {
      retry.disabled = !String(document.querySelector('#media-workflow-resolution')?.value || '').trim();
    } else if (reason === 'conflict') {
      retry.disabled = document.querySelector('#media-workflow-conflict-resolved')?.checked !== true;
    }
  }

  function renderWorkflowActions(media) {
    const detail = state.selectedMediaDetail || {};
    const sourceMedia = detail.media || {};
    const targetStatuses = sourceMedia.target_statuses || media?.target_statuses || {};
    const transcribeStatus = String(targetStatuses.transcribe || 'not_requested');
    const artifacts = media?.artifacts || {};
    const hasTranscript = artifacts.main_transcript === true
      || (Array.isArray(detail.artifacts)
        && detail.artifacts.some((item) => String(item?.kind || '') === 'main_transcript'));
    const retranscribe = document.querySelector('#media-retranscribe-btn');
    if (retranscribe) {
      retranscribe.hidden = !hasTranscript;
      retranscribe.disabled = ['queued', 'processing', 'leased'].includes(transcribeStatus);
    }

    const attention = document.querySelector('#media-workflow-attention');
    const message = document.querySelector('#media-workflow-attention-message');
    const resolutionField = document.querySelector('#media-workflow-resolution-field');
    const resolutionInput = document.querySelector('#media-workflow-resolution');
    const conflictField = document.querySelector('#media-workflow-conflict-field');
    const conflictInput = document.querySelector('#media-workflow-conflict-resolved');
    const retry = document.querySelector('#media-workflow-retry');
    const failedStage = [...(Array.isArray(detail.stages) ? detail.stages : [])]
      .reverse()
      .find((stage) => String(stage?.status || '') === 'failed');
    const failure = media?.summary?.failure || media?.transcribe?.failure || null;
    const rawMessage = sourceMedia.attention?.message
      || failure?.message
      || failedStage?.error_message
      || '';
    const reason = String(sourceMedia.attention?.reason || '');
    const retryAvailable = sourceMedia.retry_available === true;
    // The reason, the choice it needs and the retry stay together above the reading tabs.
    const hasAttention = Boolean(rawMessage) || retryAvailable;
    if (attention) attention.hidden = !hasAttention;
    if (message) {
      const stage = String(failure?.stage || failedStage?.kind || '');
      const stageLabel = {
        transcribe: '转字幕',
        analysis_route: '视频类型分类',
        analysis_generate: '摘要',
      }[stage] || '处理';
      message.textContent = rawMessage
        ? `${stageLabel}未完成：${conciseFailureMessage(rawMessage)}`
        : hasAttention ? '处理没有完成，可以重试。' : '';
    }
    if (resolutionField) resolutionField.hidden = reason !== 'selection_required';
    if (conflictField) conflictField.hidden = reason !== 'conflict';
    if (resolutionInput && reason !== 'selection_required') resolutionInput.value = '';
    if (conflictInput && reason !== 'conflict') conflictInput.checked = false;
    if (retry) {
      retry.hidden = !retryAvailable;
      retry.textContent = reason === 'selection_required' ? '按所选重试' : reason === 'conflict' ? '确认后重试' : '重试';
      retry.disabled = false;
      updateWorkflowRetryState();
    }
  }

  function renderProcessingStatus(media) {
    const stats = document.querySelector('#processing-stats');
    if (!stats) return;
    renderWorkbenchStageHistory();
    const summaryNode = document.querySelector('#summary-target-status');
    const status = media?.transcript || {};
    const backend = processingStatusValue(media, 'backend');
    const model = processingStatusValue(media, 'model');
    const mode = processingStatusValue(media, 'model_mode');
    const language = processingStatusValue(media, 'language') || 'auto';
    const chunkCount = Number(status.chunk_count || 0);
    const currentChunk = Number(status.current_chunk_index || 0);
    const segmentCount = Number(status.segments_count || 0);
    const semanticCount = Number(status.semantic_segments_count || 0);
    const wordsCount = Number(status.words_count || 0);
    const alignment = status.alignment || {};
    const alignStatus = String(alignment.status || '').trim();
    const quality = status.quality || {};
    const rtf = Number(status.rtf);
    const elapsed = Number(status.elapsed_sec);
    const rows = [
      ['媒体条目 ID', String(media?.media_id || state.selectedMediaId || '未记录')],
      ['模型', model ? [mode, model].filter(Boolean).join(' · ') : '未记录'],
      ['转写后端', backend || '未记录'],
      ['强制对齐', alignment.forced_aligner || status.forced_aligner || '未配置'],
      ['语言提示', language],
      ['音频时长', formatDuration(status.audio_duration_sec || media?.duration_seconds)],
      ['切片策略', status.chunk_strategy || status.chunk_summary?.mode || '等待生成'],
      [
        '分段进度',
        chunkCount > 0 ? `${Math.min(currentChunk, chunkCount)}/${chunkCount}` : '尚未开始',
      ],
      ['字幕段数', segmentCount > 0 ? `${segmentCount} 段` : '等待生成'],
      ['语义分段', semanticCount > 0 ? `${semanticCount} 段` : '等待生成'],
      [
        '真实词时间戳',
        wordsCount > 0
          ? `${wordsCount} 个`
          : alignStatus === 'no_words_from_backend'
            ? '后端未返回真实 word/char 时间戳'
            : '等待生成',
      ],
      [
        '质量状态',
        quality.ok === true
          ? 'ok'
          : quality.ok === false
            ? `需检查（${Number(quality.failure_count || 0)} 项）`
            : '等待报告',
      ],
      ['实时系数', Number.isFinite(rtf) && rtf > 0 ? rtf.toFixed(3) : '等待计算'],
      ['转写耗时', Number.isFinite(elapsed) && elapsed > 0 ? formatTimestamp(elapsed) : '等待开始'],
      ['最近心跳', status.last_heartbeat_at ? formatTime(status.last_heartbeat_at) : '等待心跳'],
    ];
    for (const [key, label] of [
      ['download', '下载耗时'],
      ['normalize_audio', '音频标准化耗时'],
    ]) {
      const seconds = processingStepSeconds(status, key);
      if (seconds !== null) rows.push([label, formatTimestamp(seconds)]);
    }
    stats.textContent = '';
    for (const [label, value] of rows) {
      const item = document.createElement('div');
      const dt = document.createElement('dt');
      const dd = document.createElement('dd');
      dt.textContent = label;
      dd.textContent = value;
      item.append(dt, dd);
      stats.appendChild(item);
    }
    if (summaryNode) {
      const summary = media?.summary || {};
      const failure = summary.failure || null;
      const summaryStatus = String(summary.status || 'not_requested');
      const active = ['waiting_transcript', 'waiting_classification', 'queued', 'processing', 'leased', 'running'].includes(summaryStatus);
      summaryNode.textContent = failure
        ? `转述摘要失败：${conciseFailureMessage(failure.message || failure.category || '未知错误')}。字幕与时间轴仍可使用，可直接重试摘要。`
        : active ? `转述摘要：${workflowStatusLabel(summaryStatus)}` : '';
      summaryNode.classList.toggle('error', !!failure);
      summaryNode.setAttribute('role', failure ? 'alert' : 'status');
      summaryNode.setAttribute('aria-live', failure ? 'assertive' : 'polite');
    }
    renderWorkflowActions(media);
  }

  function setRerunStatus(text, isError) {
    const node = document.querySelector('#media-retranscribe-status');
    if (!node) return;
    node.textContent = String(text || '');
    node.classList.toggle('error', !!isError);
    node.classList.remove('attention');
    node.setAttribute('role', isError ? 'alert' : 'status');
    node.setAttribute('aria-live', isError ? 'assertive' : 'polite');
  }

  async function retranscribeSelectedMediaResult() {
    if (!state.selectedMediaId) {
      setRerunStatus('请先选择媒体。', true);
      return;
    }
    if (!window.confirm('用本地转写重新生成字幕？完成后字幕和摘要会随之更新。')) return;
    const btn = document.querySelector('#media-retranscribe-btn');
    if (btn) {
      btn.disabled = true;
      btn.setAttribute('aria-busy', 'true');
    }
    try {
      await postJson(
        `/api/media/${encodeURIComponent(state.selectedMediaId)}/retry`,
        { resolution: { force_local_asr: true } }
      );
      await loadMedia();
      setRerunStatus('', false);
    } catch (err) {
      setRerunStatus('本地重转写请求失败。请重试；如果再次失败，到“处理状态”查看详细原因。', true);
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.setAttribute('aria-busy', 'false');
      }
    }
  }

  function syncActiveTranscriptSegment(currentTime) {
    const value = Math.max(0, Number(currentTime) || 0);
    state.currentTime = value;
    const segments = state.workbenchSegments;
    let active = -1;
    let activeWordKey = '';
    for (const segment of segments) {
      const word = activeWordAt(segment.words, value);
      if (word) {
        active = segment.index;
        activeWordKey = workbenchWordKey(segment, word);
        break;
      }
    }
    for (const segment of segments) {
      if (active >= 0) break;
      const end = Number(segment.end || 0);
      if (value >= segment.start && (end <= segment.start || value < end)) {
        active = segment.index;
        break;
      }
    }
    if (active < 0 && segments.length > 0) {
      let best = null;
      for (const segment of segments) {
        if (segment.start <= value && (!best || segment.start >= best.start)) {
          best = segment;
        }
      }
      active = best ? best.index : -1;
    }
    state.activeSegmentIndex = active;
    state.activeWordKey = activeWordKey;
    updatePlayerTimeLabel();
    document.querySelectorAll('.transcript-row').forEach((row) => {
      row.classList.toggle('active', Number(row.getAttribute('data-segment-index')) === active);
    });
    document.querySelectorAll('.transcript-word').forEach((word) => {
      word.classList.toggle('active', word.getAttribute('data-word-key') === activeWordKey);
    });
    if (state.transcriptAutoScroll) {
      const activeRow = document.querySelector('.transcript-row.active');
      if (activeRow) activeRow.scrollIntoView({ block: 'nearest' });
    }
  }

  function renderWorkbenchTranscript() {
    const list = document.querySelector('#workbench-transcript-list');
    const empty = document.querySelector('#workbench-transcript-empty');
    const count = document.querySelector('#workbench-transcript-count');
    const download = document.querySelector('#workbench-transcript-download');
    const search = document.querySelector('#workbench-transcript-search');
    const autoScroll = document.querySelector('#workbench-transcript-autoscroll');
    if (!list || !empty) return;
    const segments = filteredWorkbenchSegments();
    const total = state.workbenchSegments.length;
    const renderKey = JSON.stringify([
      state.workbenchSegmentsMediaId,
      state.workbenchSegmentsRevision,
      state.transcriptSearch,
      state.workbenchSegmentsError,
    ]);
    if (count) count.textContent = `${segments.length}条`;
    if (search && document.activeElement !== search) search.value = state.transcriptSearch;
    if (autoScroll) autoScroll.checked = state.transcriptAutoScroll;
    const mediaView = selectedMediaView();
    if (download && mediaView) {
      const key = resolveArtifactKey(mediaView.artifacts || {}, 'srt');
      download.hidden = !key;
      if (key) download.href = artifactUrl(state.selectedMediaId, key, true);
    }
    empty.hidden = total > 0 && segments.length > 0;
    empty.textContent = state.workbenchSegmentsError
      ? `字幕时间轴读取失败：${state.workbenchSegmentsError}`
      : total === 0
      ? '该媒体没有可互动的字幕时间轴。'
      : '没有匹配当前筛选的字幕。';
    empty.classList.toggle('error', Boolean(state.workbenchSegmentsError));
    if (state.workbenchTranscriptRenderKey === renderKey) {
      syncActiveTranscriptSegment(state.currentTime);
      return;
    }
    state.workbenchTranscriptRenderKey = renderKey;
    list.textContent = '';
    let lastSpeaker = '';
    for (const segment of segments) {
      const speaker = segment.speaker;
      if (speaker && speaker !== lastSpeaker) {
        const heading = document.createElement('div');
        heading.className = 'transcript-speaker';
        heading.textContent = speaker;
        list.appendChild(heading);
        lastSpeaker = speaker;
      }

      const row = document.createElement('div');
      row.className = 'transcript-row';
      row.tabIndex = 0;
      row.setAttribute('role', 'button');
      row.setAttribute('data-segment-index', String(segment.index));
      row.setAttribute('aria-label', `跳转到 ${formatTranscriptTimestamp(segment.start)} 的字幕`);
      row.addEventListener('click', () => seekWorkbenchPlayer(segment.start));
      row.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          seekWorkbenchPlayer(segment.start);
        }
      });

      const time = document.createElement('span');
      time.className = 'transcript-time';
      time.textContent = formatTranscriptTimestamp(segment.start);

      const text = document.createElement('span');
      text.className = 'transcript-text';
      if (segment.words && segment.words.length > 0) {
        text.classList.add('transcript-word-list');
        for (const word of segment.words) {
          const wordButton = document.createElement('button');
          wordButton.type = 'button';
          wordButton.className = 'transcript-word';
          wordButton.textContent = word.text;
          wordButton.setAttribute('data-word-key', workbenchWordKey(segment, word));
          wordButton.setAttribute('data-word-start', String(word.start));
          wordButton.setAttribute('data-word-end', String(word.end));
          wordButton.setAttribute('aria-label', `跳转到 ${formatTranscriptTimestamp(word.start)}：${word.text}`);
          wordButton.addEventListener('click', (event) => {
            event.stopPropagation();
            seekWorkbenchPlayer(word.start);
          });
          text.appendChild(wordButton);
        }
      } else {
        text.textContent = segment.text || '(空内容)';
      }

      row.append(time, text);
      list.appendChild(row);
    }
    syncActiveTranscriptSegment(state.currentTime);
  }

  function renderWorkbenchPlayer(media) {
    const host = document.querySelector('#workbench-player');
    const openSource = document.querySelector('#workbench-open-source');
    if (!host || !openSource) return;

    const source = resolvePlayerSource(media);
    state.playerSource = source;
    state.playerKind = source.kind;
    host.classList.toggle('workbench-player-audio', source.kind === 'local_audio');
    if (source.sourceUrl) {
      openSource.href = source.sourceUrl;
    } else {
      openSource.removeAttribute('href');
    }

    const existingPlayer = host.querySelector('iframe, video, audio');
    if (
      existingPlayer &&
      existingPlayer.getAttribute('data-player-kind') === source.kind &&
      existingPlayer.getAttribute('src') === source.src
    ) {
      return;
    }

    host.textContent = '';

    if (source.kind === 'local_video' || source.kind === 'local_audio') {
      const media = document.createElement(source.kind === 'local_video' ? 'video' : 'audio');
      media.className = 'workbench-media';
      if (source.kind === 'local_audio') media.classList.add('workbench-audio');
      media.setAttribute('data-player-kind', source.kind);
      media.controls = true;
      media.preload = 'metadata';
      media.src = source.src;
      media.addEventListener('timeupdate', () => {
        syncActiveTranscriptSegment(media.currentTime);
      });
      media.addEventListener('seeked', () => {
        syncActiveTranscriptSegment(media.currentTime);
      });
      host.appendChild(media);
      if (source.kind === 'local_audio') {
        const controls = document.createElement('div');
        controls.className = 'workbench-player-controls';
        const play = document.createElement('button');
        play.type = 'button';
        play.className = 'toolbar-btn';
        play.textContent = '播放';
        play.addEventListener('click', () => {
          if (media.paused) {
            media.play().catch(() => {});
          } else {
            media.pause();
          }
        });
        media.addEventListener('play', () => {
          play.textContent = '暂停';
        });
        media.addEventListener('pause', () => {
          play.textContent = '播放';
        });
        controls.appendChild(play);
        host.appendChild(controls);
      }
      if (state.currentTime > 0) {
        media.currentTime = state.currentTime;
      }
      return;
    }

    if (source.kind === 'youtube' || source.kind === 'bilibili') {
      const iframe = document.createElement('iframe');
      iframe.className = 'workbench-iframe';
      iframe.setAttribute('data-player-kind', source.kind);
      iframe.src = source.src;
      iframe.allow = source.kind === 'bilibili'
        ? 'autoplay; fullscreen; picture-in-picture'
        : 'accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share';
      if (source.kind === 'bilibili') {
        iframe.setAttribute('sandbox', 'allow-same-origin allow-forms allow-scripts');
      }
      iframe.allowFullscreen = true;
      iframe.referrerPolicy = 'strict-origin-when-cross-origin';
      iframe.title = source.kind === 'youtube' ? 'YouTube video player' : 'Bilibili video player';
      host.appendChild(iframe);
      return;
    }

    const empty = document.createElement('p');
    empty.className = 'placeholder-text';
    empty.textContent = source.note || '当前媒体没有可播放的视频。';
    host.appendChild(empty);
  }

  function seekWorkbenchPlayer(seconds) {
    const value = Math.max(0, Number(seconds) || 0);
    state.currentTime = value;
    syncActiveTranscriptSegment(value);

    const media = document.querySelector('#workbench-player video, #workbench-player audio');
    if (media && typeof media.currentTime === 'number') {
      media.currentTime = value;
      if (typeof media.play === 'function') {
        media.play().catch(() => {});
      }
      return;
    }

    const source = state.playerSource;
    const iframe = document.querySelector('#workbench-player iframe');
    if (!source || !iframe) return;
    if (source.kind === 'youtube') {
      const videoId = youtubeVideoId(source.sourceUrl);
      if (videoId) iframe.src = youtubeEmbedUrl(videoId, value);
      return;
    }
    if (source.kind === 'bilibili') {
      const video = bilibiliVideoId(source.sourceUrl);
      if (video) iframe.src = bilibiliEmbedUrl(video, value, true);
    }
  }

  async function renderWorkbench(media, isCurrent = mediaRenderGuard()) {
    if (!isCurrent()) return;
    const workbench = document.querySelector('#media-workbench');
    const chatPanel = document.querySelector('#media-summary-panel');
    const standardPanel = document.querySelector('#media-standard-summary-panel');
    const transcriptPanel = document.querySelector('#workbench-transcript-panel');
    if (!workbench) return;
    workbench.hidden = false;
    updateWorkbenchMetadata(media);
    updateResultTabMarkers();
    renderResultOverview(media);
    renderProcessingStatus(media);
    renderWorkbenchPlayer(media);
    await loadWorkbenchSegments(state.selectedMediaId);
    if (!isCurrent()) return;
    renderWorkbenchTranscript();
    await renderWorkbenchArtifactPanel(media, isCurrent);
    if (!isCurrent()) return;
    if (state.selectedView === 'transcript') {
      if (chatPanel) chatPanel.hidden = true;
      if (standardPanel) standardPanel.hidden = true;
      if (transcriptPanel) transcriptPanel.hidden = false;
      return;
    }
    if (transcriptPanel) transcriptPanel.hidden = true;
    if (['standard', 'chapter'].includes(state.selectedView)) {
      if (chatPanel) chatPanel.hidden = true;
      renderStandardSummaryPanel(media);
      return;
    }
    if (standardPanel) standardPanel.hidden = true;
    await renderChatGptPanel(media, isCurrent);
  }

  // A dot on a result tab tells the reader it is missing or failed before
  // they open it.
  function updateResultTabMarkers() {
    const projection = state.selectedMediaDetail?.client_projection || {};
    const summaries = projection.summaries || {};
    const summaryState = (summary, hasResult = false) => {
      if (hasResult || summary?.available === true) return 'ready';
      return summary?.status === 'failed' ? 'failed' : 'missing';
    };
    const states = {
      workbench: summaryState(summaries.retelling, projection.artifacts?.chatgpt_summary === true),
      standard: summaryState(summaries.standard),
      chapter: summaryState(summaries.chapter),
      transcript: projection.transcript?.available === true ? 'ready' : 'missing',
    };
    for (const tab of document.querySelectorAll('.detail-tab, .mobile-detail-tab')) {
      const view = tab.dataset.detailView
        || (tab.dataset.mobileDetailView === 'summary' ? 'workbench' : tab.dataset.mobileDetailView);
      const resultState = states[view] || 'ready';
      tab.dataset.resultState = resultState;
      if (resultState === 'ready') tab.removeAttribute('aria-description');
      else tab.setAttribute('aria-description', resultState === 'failed' ? '生成失败' : '还没有内容');
    }
  }

  // One line per result, so the state of everything shows without opening each tab.
  function renderResultOverview(media) {
    const list = document.querySelector('#media-result-overview');
    if (!list) return;
    const projection = state.selectedMediaDetail?.client_projection || {};
    const summaries = projection.summaries || {};
    const describe = (summary, available) => {
      const status = String(summary?.status || 'not_requested');
      if (available || summary?.available === true) return summary?.needs_refresh ? ['可能已过时', 'stale'] : ['已生成', 'ready'];
      if (status === 'failed') return ['生成失败', 'failed'];
      if (ACTIVE_SUMMARY_STATUSES.has(status)) return ['生成中', 'active'];
      return ['未生成', 'missing'];
    };
    const transcribe = String(media?.target_statuses?.transcribe || '');
    const segments = Number(media?.transcript?.segments_count || 0);
    const transcript = projection.transcript?.available === true
      ? [segments > 0 ? `${segments} 段` : '已生成', 'ready']
      : transcribe === 'failed' ? ['生成失败', 'failed']
        : ACTIVE_SUMMARY_STATUSES.has(transcribe) ? ['生成中', 'active'] : ['未生成', 'missing'];
    const rows = [
      ['workbench', '转述摘要', describe(summaries.retelling, projection.artifacts?.chatgpt_summary === true)],
      ['standard', '普通摘要', describe(summaries.standard)],
      ['chapter', '章节摘要', describe(summaries.chapter)],
      ['transcript', '字幕', transcript],
    ];
    const signature = JSON.stringify(rows);
    if (list.dataset.signature === signature) return;
    list.dataset.signature = signature;
    list.textContent = '';
    for (const [view, label, [value, tone]] of rows) {
      const item = document.createElement('li');
      const button = document.createElement('button');
      button.type = 'button';
      button.dataset.overviewView = view;
      const name = document.createElement('span');
      name.className = 'overview-label';
      name.textContent = label;
      const status = document.createElement('span');
      status.className = 'overview-value';
      status.dataset.tone = tone;
      status.textContent = value;
      button.append(name, status);
      button.addEventListener('click', () => {
        document.querySelector(`.detail-tab[data-detail-view="${view}"]`)?.click();
      });
      item.append(button);
      list.append(item);
    }
  }

  // Q&A and processing details open on request, so the column normally belongs to the video and its status.
  function wireDetailPanelToggles() {
    const column = document.querySelector('.workbench-left-column');
    for (const [id, className] of [['media-chat-toggle', 'show-chat'], ['media-processing-toggle', 'show-processing']]) {
      document.querySelector(`#${id}`)?.addEventListener('click', (event) => {
        const open = !column?.classList.contains(className);
        column?.classList.toggle(className, open);
        event.currentTarget.setAttribute('aria-expanded', open ? 'true' : 'false');
        if (!open) return;
        if (className === 'show-processing') {
          const card = document.querySelector('#media-processing-card');
          if (card) card.open = true;
          card?.scrollIntoView({ block: 'nearest' });
        } else {
          document.querySelector('#media-chat-card')?.scrollIntoView({ block: 'nearest' });
          document.querySelector('#media-chat-input')?.focus();
        }
      });
    }
    const toggle = document.querySelector('#library-collapse-toggle');
    const main = document.querySelector('.home-main');
    const apply = (collapsed) => {
      main?.classList.toggle('library-collapsed', collapsed);
      toggle?.setAttribute('aria-pressed', collapsed ? 'true' : 'false');
      const label = collapsed ? '展开资料库栏' : '收起资料库栏';
      toggle?.setAttribute('aria-label', label);
      toggle?.setAttribute('title', label);
    };
    // Browser storage keeps only the reading size, so the collapsed column lasts for this page visit.
    apply(false);
    toggle?.addEventListener('click', () => apply(!main?.classList.contains('library-collapsed')));
    // Tablet portrait pins the video above the text; folding it leaves only the top bar.
    document.querySelector('#workbench-player-toggle')?.addEventListener('click', (event) => {
      const collapsed = !main?.classList.contains('player-collapsed');
      main?.classList.toggle('player-collapsed', collapsed);
      event.currentTarget.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
      event.currentTarget.textContent = collapsed ? '展开播放器' : '收起播放器';
    });
  }

  function renderStandardSummaryPanel(media) {
    const panel = document.querySelector('#media-standard-summary-panel');
    if (!panel) return;
    panel.hidden = false;
    for (const section of panel.querySelectorAll('[data-summary-kind]')) {
      section.hidden = section.getAttribute('data-summary-kind') !== state.selectedView;
    }
    for (const kind of Object.keys(ON_DEMAND_SUMMARY_LABELS)) {
      renderOnDemandSummary(media, kind);
    }
  }

  function renderOnDemandSummary(media, kind) {
    const label = ON_DEMAND_SUMMARY_LABELS[kind];
    if (!label) return;
    const preview = document.querySelector(`#media-${kind}-summary-preview`);
    const status = document.querySelector(`#media-${kind}-summary-status`);
    const button = document.querySelector(`#media-${kind}-summary-generate`);
    if (!preview || !status || !button) return;

    const detail = state.selectedMediaDetail || {};
    const summaries = Array.isArray(detail.summaries) ? detail.summaries : [];
    const current = [...summaries].reverse().find(
      (item) => item.is_current === true && item.summary_kind === kind
    ) || null;
    const projection = detail.client_projection?.summaries?.[kind] || {};
    const summaryStatus = String(projection.status || 'not_requested');
    const active = ACTIVE_SUMMARY_STATUSES.has(summaryStatus);

    // The header button only regenerates; without a result the empty state offers it.
    button.hidden = !canSummarizeMedia(media) || !current;
    button.disabled = active;
    button.textContent = summaryStatus === 'failed' ? `重试${label}` : `重新生成${label}`;
    if (status.dataset.actionError !== 'true') {
      const messages = {
        not_requested: '',
        waiting_transcript: `${label}等待主文稿。`,
        waiting_classification: `${label}等待处理。`,
        queued: `${label}等待处理。`,
        processing: `${label}生成中。`,
        leased: `${label}生成中。`,
        running: `${label}生成中。`,
        completed: current?.needs_refresh ? `${label}需要重新生成。` : '',
        failed: `${label}生成失败。请重试；如果再次失败，到“处理状态”查看详细原因。`,
      };
      status.textContent = Object.hasOwn(messages, summaryStatus) ? messages[summaryStatus] : '';
      const failed = summaryStatus === 'failed';
      status.classList.toggle('error', failed);
      status.classList.toggle('attention', summaryStatus === 'completed' && current?.needs_refresh === true);
      status.setAttribute('role', failed ? 'alert' : 'status');
      status.setAttribute('aria-live', failed ? 'assertive' : 'polite');
    }

    if (current) {
      renderSummaryPreview(
        preview,
        String(current.summary || ''),
        (seconds) => seekWorkbenchPlayer(seconds),
        current.transcript_version_id,
      );
    } else {
      renderSummaryEmptyState(preview, {
        kind,
        label,
        active,
        failed: summaryStatus === 'failed',
        canGenerate: canSummarizeMedia(media),
      });
    }
  }

  // Progress and failure details stay in the status line; the empty state
  // says what is missing and offers the one action that fills it.
  function renderSummaryEmptyState(preview, { kind, label, active, failed, canGenerate }) {
    preview.textContent = '';
    if (active) return;
    const empty = document.createElement('div');
    empty.className = 'summary-empty';
    if (!failed) {
      const title = document.createElement('p');
      title.className = 'summary-empty-title';
      title.textContent = `还没有${label}`;
      empty.append(title);
    }
    if (canGenerate) {
      const action = document.createElement('button');
      action.type = 'button';
      action.className = 'file-btn primary-file summary-empty-action';
      action.textContent = failed ? `重试${label}` : `生成${label}`;
      action.addEventListener('click', () => summarizeMediaResult(state.selectedMediaId, kind));
      empty.append(action);
    } else if (!failed) {
      const note = document.createElement('p');
      note.className = 'summary-empty-note';
      note.textContent = '字幕准备好之后就可以生成。';
      empty.append(note);
    }
    preview.append(empty);
  }

  function confirmSummaryRegeneration(label) {
    return window.confirm(`重新生成会在完成后替换当前的${label}，确定吗？`);
  }

  async function renderChatGptPanel(media, isCurrent = mediaRenderGuard()) {
    if (!isCurrent()) return;
    const panel = document.querySelector('#media-summary-panel');
    const preview = document.querySelector('#media-summary-preview');
    if (!panel || !preview) return;

    panel.hidden = false;
    const detail = state.selectedMediaDetail || {};
    const summaries = Array.isArray(detail.summaries) ? detail.summaries : [];
    const currentSummary = [...summaries].reverse().find(
      (item) => item.is_current === true && item.summary_kind === 'retelling'
    ) || null;
    const projection = detail.client_projection?.summary || {};
    const summaryStatus = String(projection.status || 'not_requested');
    const key = resolveArtifactKey(media.artifacts || {}, 'chatgpt');
    let savedText = '';
    if (key) {
      try {
        savedText = await fetchArtifactText(state.selectedMediaId, key);
        if (!isCurrent()) return;
        state.selectedArtifactText = savedText;
        state.selectedArtifactKey = key;
        setChatGptStatus(currentSummary?.needs_refresh ? '转述摘要需要重新生成。' : '', false);
        document.querySelector('#media-summary-status')?.classList.toggle(
          'attention',
          currentSummary?.needs_refresh === true,
        );
      } catch (err) {
        if (!isCurrent()) return;
        setChatGptStatus('读取转述摘要失败。请重试；如果再次失败，到“处理状态”查看详细原因。', true);
      }
    } else {
      state.selectedArtifactText = '';
      state.selectedArtifactKey = '';
      const message = {
        waiting_transcript: '转述摘要等待主文稿。',
        waiting_classification: '转述摘要等待处理。',
        queued: '转述摘要等待处理。',
        processing: '转述摘要生成中。',
        leased: '转述摘要生成中。',
        running: '转述摘要生成中。',
        failed: '转述摘要生成失败。请重试；如果再次失败，到“处理状态”查看详细原因。',
      }[summaryStatus] || '';
      setChatGptStatus(message, summaryStatus === 'failed');
    }
    preview.hidden = false;
    const canGenerate = canSummarizeMedia(media);
    if (savedText) {
      renderSummaryPreview(
        preview,
        savedText,
        (seconds) => seekWorkbenchPlayer(seconds),
        currentSummary?.transcript_version_id,
      );
    } else {
      renderSummaryEmptyState(preview, {
        kind: '',
        label: '转述摘要',
        active: ACTIVE_SUMMARY_STATUSES.has(summaryStatus),
        failed: summaryStatus === 'failed',
        canGenerate,
      });
    }
    const summarize = document.querySelector('#media-summarize-btn');
    if (summarize) {
      summarize.hidden = !savedText || !canGenerate;
      summarize.disabled = ACTIVE_SUMMARY_STATUSES.has(summaryStatus);
      summarize.textContent = summaryStatus === 'failed' ? '重试转述摘要' : '重新生成转述摘要';
    }
    renderSummaryNarrations(detail, currentSummary);
    panel.hidden = false;
  }

  async function renderSelectedArtifact() {
    const isCurrent = mediaRenderGuard();
    const title = document.querySelector('#media-result-title');
    const meta = document.querySelector('#media-result-meta');
    const empty = document.querySelector('#media-result-empty');
    const content = document.querySelector('#media-result-content');
    const error = document.querySelector('#media-result-error');
    const download = document.querySelector('#media-artifact-download');
    const copyBtn = document.querySelector('#media-artifact-copy');
    const chatPanel = document.querySelector('#media-summary-panel');
    const standardPanel = document.querySelector('#media-standard-summary-panel');
    const workbench = document.querySelector('#media-workbench');
    const transcriptPanel = document.querySelector('#workbench-transcript-panel');
    if (!title || !meta || !empty || !content || !error || !download || !copyBtn) return;

    if (!selectedMediaView() || !state.selectedMediaId) {
      title.textContent = '详情';
      meta.textContent = '未选择媒体';
      empty.hidden = false;
      content.hidden = true;
      error.hidden = true;
      download.hidden = true;
      copyBtn.hidden = true;
      if (chatPanel) chatPanel.hidden = true;
      if (standardPanel) standardPanel.hidden = true;
      if (workbench) workbench.hidden = true;
      if (transcriptPanel) transcriptPanel.hidden = true;
      state.selectedArtifactText = '';
      state.selectedArtifactKey = '';
      return;
    }

    const media = selectedMediaView();
    const displayTitle = String(
      media.title || media.normalized_url || media.media_id || state.selectedMediaId
    );
    title.textContent = displayTitle;
    meta.textContent = `${queueStatusLabel(media)} · ${formatTime(media.created_at)}`;
    const failure = media.transcribe?.failure || null;

    if (['workbench', 'standard', 'chapter', 'transcript'].includes(state.selectedView)) {
      empty.hidden = true;
      content.hidden = true;
      error.hidden = true;
      download.hidden = true;
      copyBtn.hidden = true;
      await renderWorkbench(media, isCurrent);
      return;
    }

    if (workbench) workbench.hidden = true;
    if (state.selectedView === 'chatgpt') {
      empty.hidden = true;
      content.hidden = true;
      error.hidden = true;
      download.hidden = true;
      copyBtn.hidden = true;
      await renderChatGptPanel(media, isCurrent);
      return;
    }
    if (chatPanel) chatPanel.hidden = true;

    const key = resolveArtifactKey(media.artifacts || {}, state.selectedView);
    if (!key) {
      empty.hidden = false;
      content.hidden = true;
      error.hidden = true;
      if (String(media.status || '') === 'failed' && failure) {
        empty.textContent = [
          `媒体处理失败：${failureCategoryLabel(failure.category)}`,
          `阶段：${workflowStageLabel(failure.stage || media.current_stage)}`,
          `原因：${conciseFailureMessage(failure.message || '未知错误')}`,
          `建议：${conciseFailureMessage(failure.hint || '检查上方处理状态后重试。')}`,
        ].join('\n');
      } else {
        empty.textContent = '该媒体暂时没有可展示的产物。';
      }
      download.hidden = true;
      copyBtn.hidden = true;
      state.selectedArtifactText = '';
      state.selectedArtifactKey = '';
      return;
    }

    empty.hidden = true;
    error.hidden = true;
    content.hidden = false;
    content.textContent = '加载中…';
    download.hidden = false;
    download.href = artifactUrl(state.selectedMediaId, key, true);
    copyBtn.hidden = !isCopyableView(state.selectedView) || !state.selectedPromptTemplate;

    try {
      const resp = await fetch(artifactUrl(state.selectedMediaId, key, false), { cache: 'no-store' });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const text = await resp.text();
      if (!isCurrent()) return;
      const finalText = text || '(空内容)';
      content.textContent = finalText;
      state.selectedArtifactText = finalText;
      state.selectedArtifactKey = key;
    } catch (err) {
      if (!isCurrent()) return;
      content.hidden = true;
      error.hidden = false;
      error.textContent = '读取产物失败。请重试；如果再次失败，到“处理状态”查看详细原因。';
      copyBtn.hidden = true;
      state.selectedArtifactText = '';
      state.selectedArtifactKey = '';
    }
  }

  async function loadMediaResult(mediaId, { silent } = { silent: false }) {
    if (!mediaId || mediaId !== state.selectedMediaId) return;
    await loadMediaDetail(mediaId, { silent });
  }

  function mediaItemById(mediaId) {
    const id = String(mediaId || '');
    return (state.mediaItems || []).find((media) => String(media?.media_id || '') === id) || null;
  }

  // Open the first result that already has content instead of an empty tab.
  function defaultDetailView(media) {
    const projection = media?.client_projection || {};
    const summaries = projection.summaries || {};
    if (summaries.retelling?.available === true || projection.artifacts?.chatgpt_summary === true) {
      return 'workbench';
    }
    if (summaries.standard?.available === true) return 'standard';
    if (summaries.chapter?.available === true) return 'chapter';
    if (projection.transcript?.available === true) return 'transcript';
    return 'workbench';
  }

  async function selectMediaResult(mediaId, { syncUrl = true, confirmLeave = true } = {}) {
    if (!mediaId) return;
    clearSummaryActionStatuses();
    setRerunStatus('', false);
    state.mobileDetailReturnPage = 'home';
    if (!setAppPage('home', { confirmLeave })) return false;
    activateMediaSelection(state, mediaId);
    renderMediaInbox(state.mediaItems);
    state.selectedView = defaultDetailView(mediaItemById(mediaId));
    state.workbenchArtifactView = 'md';
    state.workbenchArtifactText = '';
    state.workbenchArtifactKey = '';
    state.currentTime = 0;
    state.activeSegmentIndex = -1;
    state.activeWordKey = '';
    state.workbenchSegments = [];
    state.workbenchSegmentsError = '';
    state.workbenchSegmentsMediaId = '';
    state.workbenchSegmentsSnapshot = '';
    state.workbenchSegmentsRevision += 1;
    state.workbenchTranscriptRenderKey = '';
    state.transcriptSearch = '';
    state.mobileDetailView = state.selectedView === 'workbench' ? 'summary' : state.selectedView;
    document.body.classList.remove('mobile-processing-open');
    document.querySelector('#mobile-detail-more')?.setAttribute('aria-expanded', 'false');
    setMobileDetailTabActive(state.mobileDetailView);
    setDetailTabActive(state.selectedView);
    setMediaFocusMode(true);
    if (syncUrl) syncUrlState();
    renderMediaResultsActive();
    await loadMediaResult(mediaId);
    if (window.matchMedia('(max-width: 1020px)').matches) {
      document.querySelector('#main-content')?.scrollIntoView({ block: 'start' });
    }
    return true;
  }

  function renderMediaResultsActive() {
    const list = document.querySelector('#media-list');
    if (!list) return;
    const nodes = Array.from(list.querySelectorAll('.media-item'));
    for (const node of nodes) {
      const id = String(node.getAttribute('data-media-id') || '');
      node.classList.toggle('active', id === state.selectedMediaId);
    }
  }

  function setDetailTabActive(view) {
    const tabs = Array.from(document.querySelectorAll('.detail-tab'));
    for (const tab of tabs) {
      const tabView = String(tab.getAttribute('data-detail-view') || '');
      const active = tabView === view;
      tab.classList.toggle('active', active);
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
    }
  }

  function setMobileDetailTabActive(view) {
    const activeView = ['summary', 'standard', 'chapter', 'transcript'].includes(view)
      ? view
      : 'summary';
    const panel = document.querySelector('.detail-panel');
    if (panel) panel.dataset.mobileDetailView = activeView;
    for (const tab of document.querySelectorAll('[data-mobile-detail-view]')) {
      if (!tab.classList.contains('mobile-detail-tab')) continue;
      const active = tab.getAttribute('data-mobile-detail-view') === activeView;
      tab.classList.toggle('active', active);
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
    }
  }

  async function setMobileDetailView(view) {
    state.mobileDetailView = view;
    state.selectedView = view === 'transcript'
      ? 'transcript'
      : view === 'chapter' ? 'chapter' : view === 'standard' ? 'standard' : 'workbench';
    setDetailTabActive(state.selectedView);
    setMobileDetailTabActive(view);
    await renderSelectedArtifact();
  }

  async function completeSelectedMedia() {
    const mediaId = String(state.selectedMediaId || '');
    if (!mediaId) {
      showToast('请先选择媒体。', true);
      return;
    }
    const visibleIds = visibleMediaIds();
    const currentIndex = visibleIds.indexOf(mediaId);
    const nextCandidateIds = currentIndex < 0 ? [] : visibleIds.slice(currentIndex + 1);
    const destination = state.mobileDetailReturnPage === 'library' ? 'library' : 'home';
    const buttons = Array.from(document.querySelectorAll('#media-complete-btn, #mobile-detail-complete'));
    for (const button of buttons) button.disabled = true;
    try {
      await postJson(`/api/media/${encodeURIComponent(mediaId)}/complete`, {});
      clearSelectedMediaResult();
      await loadMedia();
      const remainingVisibleIds = new Set(visibleMediaIds());
      const nextMediaId = nextCandidateIds.find((candidateId) => (
        remainingVisibleIds.has(candidateId)
        && !state.mediaItems.find((media) => String(media.media_id || '') === candidateId)?.completed_at
      ));
      if (nextMediaId) {
        await selectMediaResult(nextMediaId, { syncUrl: false, confirmLeave: false });
        showToast('已完成，已打开下一条');
      } else {
        setAppPage(destination, { confirmLeave: false });
        await renderSelectedArtifact();
        showToast(remainingVisibleIds.size === 0 ? '当前列表已处理完' : '已标记完成');
      }
      syncUrlState({ replace: true });
    } catch (_) {
      showToast('标记完成失败。请重试。', true);
    } finally {
      for (const button of buttons) button.disabled = false;
    }
  }

  function wireDetailTabs() {
    const tabs = Array.from(document.querySelectorAll('.detail-tab'));
    for (const tab of tabs) {
      tab.addEventListener('click', async () => {
        const view = String(tab.getAttribute('data-detail-view') || '');
        if (!view) return;
        state.selectedView = view;
        setDetailTabActive(view);
        setMobileDetailTabActive(view === 'workbench' ? 'summary' : view);
        state.mobileDetailView = view === 'workbench' ? 'summary' : view;
        syncUrlState();
        await renderSelectedArtifact();
      });
    }
  }

  function wireMobileUi() {
    for (const link of document.querySelectorAll('[data-mobile-page]')) {
      link.addEventListener('click', async (event) => {
        event.preventDefault();
        const page = String(link.getAttribute('data-mobile-page') || 'home');
        if (!setAppPage(page)) return;
        clearSelectedMediaResult();
        renderMediaInbox(state.mediaItems);
        syncUrlState();
        await renderSelectedArtifact();
        if (page === 'rss') await loadRssSubscriptions();
      });
    }

    for (const button of document.querySelectorAll('.library-search-toggle')) {
      button.addEventListener('click', () => {
        const field = document.querySelector('.mobile-library-search-field');
        if (!field) return;
        const open = field.classList.toggle('is-open');
        for (const toggle of document.querySelectorAll('.library-search-toggle')) {
          toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
        }
        if (open) document.querySelector('#mobile-library-query')?.focus();
      });
    }

    document.querySelector('#mobile-library-query')?.addEventListener('input', (event) => {
      state.mobileLibraryQuery = String(event.currentTarget.value || '');
      renderMediaInbox(state.mediaItems);
    });

    for (const tab of document.querySelectorAll('.mobile-detail-tab')) {
      tab.addEventListener('click', async () => {
        await setMobileDetailView(String(tab.getAttribute('data-mobile-detail-view') || 'summary'));
        syncUrlState();
      });
    }

    for (const button of document.querySelectorAll('#mobile-detail-back, #workbench-back')) {
      button.addEventListener('click', async () => {
        const destination = state.mobileDetailReturnPage === 'library' ? 'library' : 'home';
        clearSelectedMediaResult();
        setAppPage(destination, { confirmLeave: false });
        renderMediaInbox(state.mediaItems);
        syncUrlState({ replace: true });
        await renderSelectedArtifact();
      });
    }

    for (const button of document.querySelectorAll('#media-complete-btn, #mobile-detail-complete')) {
      button.addEventListener('click', completeSelectedMedia);
    }

    document.querySelector('#mobile-detail-more')?.addEventListener('click', (event) => {
      const open = !document.body.classList.contains('mobile-processing-open');
      document.body.classList.toggle('mobile-processing-open', open);
      event.currentTarget.setAttribute('aria-expanded', open ? 'true' : 'false');
      const processing = document.querySelector('.processing-card');
      if (processing) processing.open = open;
      if (open) processing?.scrollIntoView({ block: 'start' });
      else document.querySelector('#main-content')?.scrollIntoView({ block: 'start' });
    });

    document.querySelector('#mobile-detail-share')?.addEventListener('click', async () => {
      const data = {
        title: String(document.querySelector('#mobile-detail-title')?.textContent || 'SoVoice'),
        url: window.location.href,
      };
      try {
        if (navigator.share) await navigator.share(data);
        else {
          await copyText(data.url);
          showToast('详情链接已复制');
        }
      } catch (err) {
        if (String(err?.name || '') !== 'AbortError') showToast('分享失败。请重试。', true);
      }
    });
  }

  function wireCopyButton() {
    const copyBtn = document.querySelector('#media-artifact-copy');
    if (!copyBtn) return;
    copyBtn.addEventListener('click', async () => {
      if (!state.selectedMediaId || !selectedMediaView()) {
        showToast('请先选择媒体。', true);
        return;
      }
      if (!isCopyableView(state.selectedView)) {
        showToast('仅支持复制 TXT、SRT 或 MD。', true);
        return;
      }
      const artifactText = String(state.selectedArtifactText || '').trim();
      if (!artifactText) {
        showToast('当前没有可复制内容。', true);
        return;
      }
      const promptText = String(state.selectedPromptContent || '').trim();
      if (!promptText) {
        showToast('提示词未加载。请先选择可用提示词。', true);
        return;
      }
      const out = buildPromptCopyText(promptText, artifactText);
      try {
        await copyText(out);
        showToast('复制成功');
      } catch (_) {
        showToast('复制失败。请重试。', true);
      }
    });
  }

  function wireChatGptPanel() {
    // The summary panel is read-only; summary versions are produced by the workflow.
  }

  function wireWorkbenchArtifactPanel() {
    document.querySelectorAll('.workbench-format-tab').forEach((tab) => {
      tab.addEventListener('click', async () => {
        const view = normalizeWorkbenchArtifactView(tab.getAttribute('data-workbench-artifact-view'));
        if (view === state.workbenchArtifactView) return;
        state.workbenchArtifactView = view;
        await renderWorkbenchArtifactPanel(selectedMediaView());
      });
    });

    document.querySelector('#workbench-summarize-with-prompt')?.addEventListener('click', async () => {
      if (!state.selectedMediaId) {
        setWorkbenchArtifactMessage('请先选择媒体。', true);
        return;
      }
      const customPrompt = String(
        document.querySelector('#workbench-custom-summary-prompt')?.value || ''
      ).trim();
      if (!customPrompt && !state.selectedPromptTemplate) {
        setWorkbenchArtifactMessage('请先选择提示词。', true);
        return;
      }
      const button = document.querySelector('#workbench-summarize-with-prompt');
      if (button) button.disabled = true;
      const payload = customPrompt
        ? { summary_kind: 'legacy', custom_prompt: customPrompt, prompt_name: '一次性自定义提示词' }
        : { summary_kind: 'legacy', prompt_id: state.selectedPromptTemplate };
      await summarizeMediaResult(state.selectedMediaId, payload);
      if (button) button.disabled = false;
    });

    const copyBtn = document.querySelector('#workbench-artifact-copy');
    if (!copyBtn) return;
    copyBtn.addEventListener('click', async () => {
      if (!state.selectedMediaId || !selectedMediaView()) {
        showToast('请先选择媒体。', true);
        return;
      }
      const artifactText = String(state.workbenchArtifactText || '').trim();
      if (!artifactText) {
        showToast('当前没有可复制内容。', true);
        return;
      }
      const promptText = String(state.selectedPromptContent || '').trim();
      const config = WORKBENCH_ARTIFACT_VIEWS[state.workbenchArtifactView] || WORKBENCH_ARTIFACT_VIEWS.md;
      if (config.copyable !== false && !promptText) {
        showToast('提示词未加载。请先选择可用提示词。', true);
        return;
      }
      try {
        await copyText(config.copyable === false ? artifactText : buildPromptCopyText(promptText, artifactText));
        setWorkbenchArtifactMessage('', false);
        showToast('复制成功');
      } catch (_) {
        showToast('复制失败。请重试。', true);
      }
    });
  }

  function wireWorkbenchTranscriptPanel() {
    const search = document.querySelector('#workbench-transcript-search');
    const autoScroll = document.querySelector('#workbench-transcript-autoscroll');
    const copyBtn = document.querySelector('#workbench-transcript-copy');

    if (search) {
      search.addEventListener('input', () => {
        state.transcriptSearch = String(search.value || '');
        renderWorkbenchTranscript();
      });
    }

    if (autoScroll) {
      autoScroll.addEventListener('change', () => {
        state.transcriptAutoScroll = !!autoScroll.checked;
        syncActiveTranscriptSegment(state.currentTime);
      });
    }

    if (copyBtn) {
      copyBtn.addEventListener('click', async () => {
        const text = transcriptCopyText(filteredWorkbenchSegments());
        if (!text) {
          showToast('当前没有可复制字幕。', true);
          return;
        }
        try {
          await copyText(text);
          showToast('字幕已复制');
        } catch (_) {
          showToast('复制失败。请重试。', true);
        }
      });
    }
  }

  function wireQueueDrawer() {
    const toggle = document.querySelector('#queue-toggle');
    const close = document.querySelector('#queue-close');
    const backdrop = document.querySelector('#queue-backdrop');
    const drawer = document.querySelector('#queue-drawer');
    if (toggle) {
      toggle.addEventListener('click', () => setQueueOpen(!state.queueOpen));
    }
    if (close) {
      close.addEventListener('click', () => setQueueOpen(false));
    }
    if (backdrop) backdrop.addEventListener('click', () => setQueueOpen(false));
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && state.queueOpen) setQueueOpen(false);
      if (event.key !== 'Tab' || !state.queueOpen || !drawer) return;
      const focusable = Array.from(drawer.querySelectorAll(
        'button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
      ));
      if (focusable.length === 0) {
        event.preventDefault();
        drawer.focus();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    });
  }

  function wirePromptTemplateSelect() {
    const selects = Array.from(document.querySelectorAll('#prompt-template-select, #settings-prompt-template-select, #workbench-prompt-select'));
    for (const select of selects) {
      select.addEventListener('change', async () => {
        const name = String(select.value || '').trim();
        if (!name) return;
        await loadPromptTemplateContent(name);
        await renderSelectedArtifact();
      });
    }
  }

  function wireMediaMenus() {
    document.addEventListener('click', (event) => {
      if (event.target.closest?.('.media-menu, .media-more-btn')) return;
      closeMediaMenus();
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') closeMediaMenus();
    });
    document.addEventListener('scroll', closeMediaMenus, true);
    window.addEventListener('resize', closeMediaMenus);
  }

  function wireTxtUpload() {
    const input = document.querySelector('#home-url-textarea');
    const fileInput = document.querySelector('#home-urls-file');
    if (!input || !fileInput) return;

    fileInput.addEventListener('change', async () => {
      const file = fileInput.files && fileInput.files[0];
      if (!file) return;
      try {
        const text = await file.text();
        const current = String(input.value || '').trim();
        const incoming = String(text || '').trim();
        input.value = current && incoming ? `${current}\n${incoming}` : current || incoming;
        setStatus('', false);
      } catch (_) {
        setStatus('TXT 读取失败。请重新选择文件。', true);
      }
      fileInput.value = '';
    });
  }

  function wireQuickPaste() {
    const btn = document.querySelector('#home-btn-paste');
    const input = document.querySelector('#home-url-textarea');
    if (!btn || !input) return;
    btn.addEventListener('click', async () => {
      if (!navigator.clipboard || !navigator.clipboard.readText) {
        showToast('浏览器不支持读取剪贴板。请手动粘贴。', true);
        return;
      }
      try {
        const text = await navigator.clipboard.readText();
        if (!text) {
          showToast('剪贴板为空。', true);
          return;
        }
        const current = String(input.value || '').trim();
        const incoming = String(text || '').trim();
        input.value = current && incoming ? `${current}\n${incoming}` : current || incoming;
        showToast('已粘贴到输入区');
      } catch (_) {
        showToast('读取剪贴板失败。请手动粘贴。', true);
      }
    });
  }

  function wireActions() {
    const urlInput = document.querySelector('#home-url-textarea');
    const runBtn = document.querySelector('#home-btn-run');
    const mediaInput = document.querySelector('#home-media-file');
    const mediaLibraryInput = document.querySelector('#home-media-library-file');
    const mediaCreate = document.querySelector('#home-media-create');
    const mediaCancel = document.querySelector('#home-media-cancel');
    const recordStart = document.querySelector('#home-record-start');
    const recordStop = document.querySelector('#home-record-stop');
    if (urlInput) {
      urlInput.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' && !event.shiftKey) {
          event.preventDefault();
          submitMediaUrls(false);
        }
      });
    }
    if (runBtn) runBtn.addEventListener('click', () => submitMediaUrls(false));
    if (mediaInput) {
      mediaInput.addEventListener('change', () => {
        const file = mediaInput.files && mediaInput.files[0];
        showLocalMediaPreview(file);
      });
    }
    if (mediaLibraryInput) {
      mediaLibraryInput.addEventListener('change', () => {
        const file = mediaLibraryInput.files && mediaLibraryInput.files[0];
        showLocalMediaPreview(file);
      });
    }
    if (mediaCreate) mediaCreate.addEventListener('click', uploadPendingLocalMedia);
    if (mediaCancel) mediaCancel.addEventListener('click', clearLocalMediaPreview);
    if (recordStart) recordStart.addEventListener('click', startRealtimeRecording);
    if (recordStop) recordStop.addEventListener('click', stopRealtimeRecording);
  }

  function wireRssPanel() {
    const nav = document.querySelector('#rss-nav-btn');
    const add = document.querySelector('#home-rss-add');
    const mode = document.querySelector('#home-rss-start-mode');
    if (nav) {
      nav.addEventListener('click', async (event) => {
        event.preventDefault();
        if (!setAppPage('rss')) return;
        clearSelectedMediaResult();
        syncUrlState();
        await renderSelectedArtifact();
        await loadRssSubscriptions();
      });
    }
    if (add) add.addEventListener('click', createRssSubscription);
    if (mode) mode.addEventListener('change', syncRssDateInput);
    syncRssDateInput();
    document.addEventListener('click', (event) => {
      for (const menu of document.querySelectorAll('.rss-item-more[open]')) {
        if (!menu.contains(event.target)) menu.open = false;
      }
    });
  }

  function wireRerunButton() {
    const btn = document.querySelector('#media-retranscribe-btn');
    if (btn) btn.addEventListener('click', retranscribeSelectedMediaResult);
  }

  function wireWorkflowActions() {
    document.querySelector('#media-summarize-btn')?.addEventListener('click', () => {
      if (confirmSummaryRegeneration('转述摘要')) summarizeMediaResult(state.selectedMediaId);
    });
    document.querySelector('#media-standard-summary-generate')?.addEventListener('click', () => {
      if (confirmSummaryRegeneration('普通摘要')) summarizeMediaResult(state.selectedMediaId, 'standard');
    });
    document.querySelector('#media-chapter-summary-generate')?.addEventListener('click', () => {
      if (confirmSummaryRegeneration('章节摘要')) summarizeMediaResult(state.selectedMediaId, 'chapter');
    });
    document.querySelector('#media-workflow-resolution')?.addEventListener(
      'input',
      updateWorkflowRetryState,
    );
    document.querySelector('#media-workflow-conflict-resolved')?.addEventListener(
      'change',
      updateWorkflowRetryState,
    );
    document.querySelector('#media-workflow-retry')?.addEventListener('click', async () => {
      const mediaId = state.selectedMediaId;
      if (!mediaId) return;
      const button = document.querySelector('#media-workflow-retry');
      if (button) button.disabled = true;
      setRerunStatus('正在重新排队…', false);
      try {
        const reason = String(state.selectedMediaDetail?.media?.attention?.reason || '');
        const selectionId = String(document.querySelector('#media-workflow-resolution')?.value || '').trim();
        let payload = {};
        if (reason === 'selection_required') {
          payload = { resolution: { selection_id: selectionId } };
        } else if (reason === 'conflict') {
          payload = {
            resolution: {
              conflict_resolved: document.querySelector('#media-workflow-conflict-resolved')?.checked === true,
            },
          };
        }
        const result = await postJson(`/api/media/${encodeURIComponent(mediaId)}/retry`, payload);
        const retriedMediaId = String(result.media?.media_id || mediaId);
        await loadMedia();
        if (retriedMediaId !== mediaId) await selectMediaResult(retriedMediaId);
        setRerunStatus('', false);
      } catch (error) {
        setRerunStatus('媒体重试失败。请检查处理要求后重试。', true);
      } finally {
        if (button) button.disabled = false;
      }
    });
  }

  function wireMediaChat() {
    const form = document.querySelector('#media-chat-form');
    const input = document.querySelector('#media-chat-input');
    form?.addEventListener('submit', (event) => {
      event.preventDefault();
      submitMediaChat();
    });
    input?.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
      event.preventDefault();
      submitMediaChat();
    });
  }

  function wireSettingsPage() {
    const settingsButtons = Array.from(document.querySelectorAll('[data-settings-nav]'));
    const backBtn = document.querySelector('#settings-back-btn');
    const modelProfile = document.querySelector('#settings-model-profile');
    const saveBtn = document.querySelector('#settings-save-btn');
    const resetBtn = document.querySelector('#settings-reset-btn');
    const watchlaterRefresh = document.querySelector('#settings-watchlater-refresh-btn');
    const watchlaterIgnoreCurrent = document.querySelector('#settings-watchlater-ignore-current-btn');
    const providerNew = document.querySelector('#settings-analysis-provider-new');
    const providerSave = document.querySelector('#settings-analysis-provider-save');
    const providerCancel = document.querySelector('#settings-analysis-provider-cancel');
    const providerApiKey = document.querySelector('#settings-analysis-provider-api-key');
    const providerApiKeyClear = document.querySelector('#settings-analysis-provider-api-key-clear');
    document.querySelector('#device-invite-btn')?.addEventListener('click', createDeviceInvitation);
    document.querySelector('#devices-refresh-btn')?.addEventListener('click', loadSecurityAdmin);
    document.querySelector('#device-invitation-close')?.addEventListener('click', clearDeviceInvitation);
    document.querySelector('#device-invitation-copy')?.addEventListener('click', async () => {
      const link = document.querySelector('#device-invitation-open').getAttribute('href');
      if (!link) return;
      try { await navigator.clipboard.writeText(link); setSettingsStatus('已复制。在 SoVoice 中选择「粘贴连接邀请」。', false); }
      catch { setSettingsStatus('复制失败，请扫码或点击「在 SoVoice 中打开」。', true); }
    });
    const identityCreate = document.querySelector('#identity-create-btn');
    const securityRefresh = document.querySelector('#security-refresh-btn');
    for (const settingsBtn of settingsButtons) {
      settingsBtn.addEventListener('click', async (event) => {
        event.preventDefault();
        if (state.currentPage === 'settings') return;
        if (!setAppPage('settings')) return;
        syncUrlState();
        await loadSettings();
        await loadWatchlaterStatus();
        await loadSecurityAdmin();
      });
    }
    if (backBtn) {
      backBtn.addEventListener('click', async () => {
        if (!setAppPage('home')) return;
        clearSelectedMediaResult();
        renderMediaInbox(state.mediaItems);
        syncUrlState({ replace: true });
        await renderSelectedArtifact();
      });
    }
    if (modelProfile) modelProfile.addEventListener('change', applySettingsModelPreset);
    if (saveBtn) saveBtn.addEventListener('click', saveSettings);
    if (resetBtn) resetBtn.addEventListener('click', resetSettings);
    if (watchlaterRefresh) watchlaterRefresh.addEventListener('click', refreshWatchlaterFromSettings);
    if (watchlaterIgnoreCurrent) watchlaterIgnoreCurrent.addEventListener('click', ignoreCurrentWatchlaterFromSettings);
    if (providerNew) providerNew.addEventListener('click', () => openAnalysisProviderForm());
    if (providerSave) providerSave.addEventListener('click', saveAnalysisProvider);
    if (providerCancel) providerCancel.addEventListener('click', closeAnalysisProviderForm);
    if (providerApiKey) providerApiKey.addEventListener('input', () => {
      if (providerApiKey.value) state.clearingAnalysisProviderApiKey = false;
      updateAnalysisProviderSecretStatus();
    });
    if (providerApiKeyClear) providerApiKeyClear.addEventListener('click', toggleAnalysisProviderApiKeyClear);
    document.querySelector('#settings-analysis-summary-platform')?.addEventListener('change', () => syncAnalysisSelection('summary'));
    document.querySelector('#settings-analysis-summary-provider')?.addEventListener('change', () => {
      const provider = String(document.querySelector('#settings-analysis-summary-provider')?.value || '');
      const models = state.analysisProvidersDraft?.[provider]?.models;
      const model = document.querySelector('#settings-analysis-summary-model');
      if (model && Array.isArray(models) && models.length) model.value = String(models[0]);
    });
    if (identityCreate) identityCreate.addEventListener('click', createIdentity);
    if (securityRefresh) securityRefresh.addEventListener('click', loadSecurityAdmin);
    for (const button of document.querySelectorAll('[data-settings-tab]')) {
      button.addEventListener('click', () => {
        setSettingsTab(button.getAttribute('data-settings-tab'));
        syncUrlState();
      });
      button.addEventListener('keydown', (event) => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
        event.preventDefault();
        const tabs = Array.from(document.querySelectorAll('[data-settings-tab]'));
        const current = tabs.indexOf(button);
        const next = event.key === 'Home'
          ? 0
          : event.key === 'End'
            ? tabs.length - 1
            : (current + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
        tabs[next]?.focus();
        tabs[next]?.click();
      });
    }
    setSettingsTab('auto');
  }

  wireTxtUpload();
  wireQuickPaste();
  wireActions();
  wireRssPanel();
  wireDetailTabs();
  wireDetailPanelToggles();
  wireMobileUi();
  wireCopyButton();
  wireChatGptPanel();
  wireWorkbenchArtifactPanel();
  wireWorkbenchTranscriptPanel();
  wireQueueDrawer();
  wireLeftRailResizer();
  wirePaneResizers();
  wireMediaInboxFilters();
  wireMediaBulkActions();
  wireMediaRetry();
  wireSummaryNarration();
  wirePromptTemplateSelect();
  wireMediaMenus();
  wireRerunButton();
  wireWorkflowActions();
  wireMediaChat();
  wireSettingsPage();
  const authForm = document.querySelector('#auth-form');
  if (authForm) {
    authForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const credential = String(document.querySelector('#auth-credential')?.value || '').trim();
      try {
        await exchangeBrowserSession(credential);
        const input = document.querySelector('#auth-credential');
        if (input) input.value = '';
        setAuthGate(false, '');
        startAuthenticatedApp();
      } catch (err) {
        setAuthGate(true, '登录失败。请检查凭证后重试。');
      }
    });
  }
  const newSummaryBtn = document.querySelector('#new-summary-btn');
  if (newSummaryBtn) {
    newSummaryBtn.addEventListener('click', async (event) => {
      event.preventDefault();
      if (!setAppPage('home')) return;
      clearSelectedMediaResult();
      await clearSelectedMedia();
      syncUrlState();
      await renderSelectedArtifact();
      setStatus('', false);
    });
  }
  const initialParams = new URLSearchParams(window.location.search);
  state.pendingUrlFilters = readMediaFiltersFromUrl(initialParams);
  setMediaFocusMode(false);
  setAppPage(initialParams.get('page') || 'home', { confirmLeave: false });
  setSettingsTab(initialParams.get('tab') || 'auto');
  let authenticatedAppStarted = false;
  async function startAuthenticatedApp() {
    if (authenticatedAppStarted) return;
    authenticatedAppStarted = true;
    loadSettings();
    loadPromptTemplateList();
    await loadNarrationProfiles();
    await loadMedia();
    await applyUrlState({ selectLinkedMedia: true, confirmLeave: false });
    loadRssSubscriptions();
    loadWatchlaterStatus();
    loadAnalysisProviders();
    renderSelectedArtifact();
    window.setInterval(async () => {
      if (document.hidden) return;
      if (state.currentPage === 'home') {
        await loadMedia();
      } else if (state.currentPage === 'rss') {
        await loadRssSubscriptions();
      } else if (state.currentPage === 'settings') {
        await loadWatchlaterStatus();
      }
    }, 5000);
  }
  window.addEventListener('popstate', () => {
    applyUrlState({ loadPageData: true, selectLinkedMedia: true }).catch((err) => {
      showToast('恢复页面状态失败。请刷新页面。', true);
    });
  });
  window.addEventListener('beforeunload', (event) => {
    if (!hasUnsavedSettings()) return;
    event.preventDefault();
    event.returnValue = '';
  });
  window.addEventListener('pagehide', () => {
    stopRecordingCapture();
    state.recordingSession?.dispose();
    state.recordingSession = null;
    state.recordingFramer = null;
  });
  ensureBrowserSession().then((authenticated) => {
    if (authenticated) {
      startAuthenticatedApp();
    }
  }).catch((err) => {
    setAuthGate(true, '会话检查失败。请刷新页面或重新登录。');
  });
})();
