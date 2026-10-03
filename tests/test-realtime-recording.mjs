import assert from 'node:assert/strict';

import {
  createSileroMicVad,
  Pcm16kFramer,
  RealtimePcmSession,
} from '../src/sovoice/web/static/realtime-recording.js';

const stream = {};
const audioContext = {};
let sileroOptions = null;
let sileroStarted = 0;
const silero = await createSileroMicVad({
  stream,
  audioContext,
  factory: {
    async new(options) {
      sileroOptions = options;
      return {
        async start() {
          sileroStarted += 1;
        },
      };
    },
  },
});
assert.ok(silero);
assert.equal(sileroStarted, 1);
assert.equal(sileroOptions.model, 'v5');
assert.equal(sileroOptions.startOnLoad, false);
assert.equal(await sileroOptions.getStream(), stream);
assert.equal(sileroOptions.audioContext, audioContext);
assert.match(sileroOptions.baseAssetPath, /vendor\/silero-vad\/$/);
assert.match(sileroOptions.onnxWASMBasePath, /vendor\/onnxruntime-web\/$/);

const framer = new Pcm16kFramer(48_000);
const frames = framer.push(new Float32Array(480).fill(0.5));
assert.equal(frames.length, 1);
assert.equal(frames[0].length, 160);
assert.ok(frames[0].every((sample) => sample === 16_384));

const requests = [];
const fetcher = async (url, options = {}) => {
  requests.push({ url, options });
  return {
    ok: true,
    status: 200,
    async json() {
      return url.endsWith('/finalize')
        ? { result: { main_transcript: '完成' } }
        : { next_sequence: 1, partial: { text: '部分' } };
    },
  };
};
const session = new RealtimePcmSession({
  sessionId: 'session-1',
  fetcher,
});
session.pushFrame(new Int16Array(160).fill(100));
session.pushFrame(new Int16Array(160).fill(200));
session.flush(true);
const result = await session.finish();

assert.equal(result.result.main_transcript, '完成');
assert.equal(requests.length, 2);
assert.equal(requests[0].url, '/api/realtime/sessions/session-1/chunks/0');
assert.equal(requests[0].options.headers['X-Audio-Duration-Ms'], '20');
assert.equal(requests[0].options.headers['X-Silence-Boundary'], 'true');
assert.equal(new Uint8Array(requests[0].options.body).slice(0, 4).toString(), '82,73,70,70');
assert.equal(requests[1].url, '/api/realtime/sessions/session-1/finalize');

const cancelled = new RealtimePcmSession({
  sessionId: 'session-2',
  fetcher,
});
await cancelled.cancel();
assert.equal(requests.at(-1).url, '/api/realtime/sessions/session-2/cancel');

const originalFetch = globalThis.fetch;
try {
  const defaultFetchCalls = [];
  globalThis.fetch = async function nativeLikeFetch(url) {
    assert.equal(this, globalThis);
    defaultFetchCalls.push(url);
    return { ok: true, status: 200, async json() { return {}; } };
  };
  const defaultFetcherSession = new RealtimePcmSession({ sessionId: 'session-3' });
  defaultFetcherSession.pushFrame(new Int16Array(160));
  await defaultFetcherSession.finish();
  assert.deepEqual(defaultFetchCalls, [
    '/api/realtime/sessions/session-3/chunks/0',
    '/api/realtime/sessions/session-3/finalize',
  ]);
} finally {
  globalThis.fetch = originalFetch;
}

console.log('realtime recording tests passed');
