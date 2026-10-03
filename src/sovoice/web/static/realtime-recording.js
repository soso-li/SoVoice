const SAMPLE_RATE = 16_000;
const FRAME_SAMPLES = 160;
const MAX_UPLOAD_SAMPLES = SAMPLE_RATE * 9;

export async function createSileroMicVad({
  stream,
  audioContext,
  onSpeechEnd = () => {},
  onFrameProcessed = () => {},
  factory = globalThis.vad?.MicVAD,
}) {
  if (!factory?.new) throw new Error('Silero VAD browser runtime is unavailable');
  const micVad = await factory.new({
    model: 'v5',
    startOnLoad: false,
    baseAssetPath: new URL('./vendor/silero-vad/', import.meta.url).href,
    onnxWASMBasePath: new URL('./vendor/onnxruntime-web/', import.meta.url).href,
    audioContext,
    getStream: async () => stream,
    pauseStream: async () => {},
    resumeStream: async () => stream,
    positiveSpeechThreshold: 0.5,
    negativeSpeechThreshold: 0.35,
    redemptionMs: 800,
    minSpeechMs: 250,
    preSpeechPadMs: 30,
    ortConfig: (ort) => {
      ort.env.wasm.numThreads = 1;
      ort.env.logLevel = 'error';
    },
    onSpeechEnd,
    onFrameProcessed,
  });
  await micVad.start();
  return micVad;
}

export class Pcm16kFramer {
  constructor(inputSampleRate) {
    if (!(inputSampleRate > 0)) throw new Error('inputSampleRate must be positive');
    this.ratio = inputSampleRate / SAMPLE_RATE;
    this.position = 0;
    this.pending = [];
  }

  push(input) {
    for (let position = this.position; position < input.length; position += this.ratio) {
      const sample = Math.max(-1, Math.min(1, input[Math.floor(position)] || 0));
      this.pending.push(Math.round(sample * (sample < 0 ? 32_768 : 32_767)));
      this.position = position + this.ratio;
    }
    this.position -= input.length;

    const frames = [];
    while (this.pending.length >= FRAME_SAMPLES) {
      frames.push(Int16Array.from(this.pending.splice(0, FRAME_SAMPLES)));
    }
    return frames;
  }

  takeTail() {
    const tail = Int16Array.from(this.pending);
    this.pending = [];
    return tail;
  }
}

export class RealtimePcmSession {
  constructor({
    sessionId,
    fetcher = globalThis.fetch.bind(globalThis),
    onPartial = () => {},
    onError = () => {},
  }) {
    this.sessionId = sessionId;
    this.fetcher = fetcher;
    this.onPartial = onPartial;
    this.onError = onError;
    this.sequence = 0;
    this.pending = [];
    this.pendingSamples = 0;
    this.uploadChain = Promise.resolve();
    this.disposed = false;
  }

  pushFrame(frame) {
    if (this.disposed) return;
    if (!(frame instanceof Int16Array) || frame.length !== FRAME_SAMPLES) {
      throw new Error('PCM frames must contain 160 int16 samples');
    }
    this.pending.push(frame.slice());
    this.pendingSamples += frame.length;
    if (this.pendingSamples >= MAX_UPLOAD_SAMPLES) this.flush(false);
  }

  appendTail(samples) {
    if (this.disposed || !samples.length) return;
    this.pending.push(samples.slice());
    this.pendingSamples += samples.length;
  }

  flush(silenceBoundary = false) {
    if (!this.pendingSamples || this.disposed) return this.uploadChain;
    const samples = new Int16Array(this.pendingSamples);
    let offset = 0;
    for (const item of this.pending) {
      samples.set(item, offset);
      offset += item.length;
    }
    this.pending = [];
    this.pendingSamples = 0;

    const sequence = this.sequence;
    this.sequence += 1;
    this.uploadChain = this.uploadChain
      .then(async () => {
        const response = await this.fetcher(
          `/api/realtime/sessions/${encodeURIComponent(this.sessionId)}/chunks/${sequence}`,
          {
            method: 'POST',
            headers: {
              'Content-Type': 'audio/wav',
              'X-Audio-Duration-Ms': String(
                Math.max(1, Math.round((samples.length * 1000) / SAMPLE_RATE)),
              ),
              'X-Silence-Boundary': String(Boolean(silenceBoundary)),
            },
            body: pcm16Wav(samples),
          },
        );
        const payload = await responseJson(response);
        if (payload.partial) this.onPartial(payload.partial);
      })
      .catch((error) => {
        this.dispose();
        this.onError(error);
        throw error;
      });
    this.uploadChain.catch(() => {});
    return this.uploadChain;
  }

  async finish(tail = new Int16Array()) {
    this.appendTail(tail);
    this.flush(false);
    try {
      await this.uploadChain;
      const response = await this.fetcher(
        `/api/realtime/sessions/${encodeURIComponent(this.sessionId)}/finalize`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: '{}',
        },
      );
      return await responseJson(response);
    } finally {
      this.dispose();
    }
  }

  async cancel() {
    try {
      const response = await this.fetcher(
        `/api/realtime/sessions/${encodeURIComponent(this.sessionId)}/cancel`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: '{}',
        },
      );
      return await responseJson(response);
    } finally {
      this.dispose();
    }
  }

  dispose() {
    if (this.disposed) return;
    this.disposed = true;
  }
}

function pcm16Wav(samples) {
  const buffer = new ArrayBuffer(44 + samples.byteLength);
  const view = new DataView(buffer);
  writeAscii(view, 0, 'RIFF');
  view.setUint32(4, 36 + samples.byteLength, true);
  writeAscii(view, 8, 'WAVE');
  writeAscii(view, 12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, SAMPLE_RATE, true);
  view.setUint32(28, SAMPLE_RATE * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeAscii(view, 36, 'data');
  view.setUint32(40, samples.byteLength, true);
  new Int16Array(buffer, 44).set(samples);
  return buffer;
}

function writeAscii(view, offset, text) {
  for (let index = 0; index < text.length; index += 1) {
    view.setUint8(offset + index, text.charCodeAt(index));
  }
}

async function responseJson(response) {
  let payload = {};
  try {
    payload = await response.json();
  } catch (_) {
    payload = {};
  }
  if (!response.ok) {
    throw new Error(String(payload.detail || payload.error || `HTTP ${response.status}`));
  }
  return payload;
}
