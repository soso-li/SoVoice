import assert from 'node:assert/strict';
import {
  cdpClient,
  connectDevtools,
  devtoolsUrl,
  launchBrowser,
  stopBrowser,
} from './browser_cdp_harness.mjs';

const scenario = JSON.parse(process.argv[2] || '{}');
assert.ok(scenario.baseUrl, 'base URL is required');
assert.ok(scenario.mediaId, 'media ID is required');
assert.ok(scenario.worker, 'worker descriptor is required');
assert.ok(scenario.workerResult, 'worker result is required');

const { browserProcess, profileDir } = launchBrowser('sovoice-summary-narration-', [
  '--headless=new',
]);
let socket;

try {
  socket = await connectDevtools(await devtoolsUrl(browserProcess));
  const send = cdpClient(socket);
  const { targetId } = await send('Target.createTarget', {
    url: `${scenario.baseUrl}/?media_id=${encodeURIComponent(scenario.mediaId)}`,
  });
  const { sessionId } = await send('Target.attachToTarget', { targetId, flatten: true });
  await send('Runtime.enable', {}, sessionId);

  const evaluate = async (expression) => {
    const result = await send('Runtime.evaluate', {
      expression,
      awaitPromise: true,
      returnByValue: true,
    }, sessionId);
    if (result.exceptionDetails) {
      throw new Error(result.exceptionDetails.exception?.description || 'browser evaluation failed');
    }
    return result.result.value;
  };
  const waitFor = async (expression, message, timeoutMs = 10000) => {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (await evaluate(expression)) return;
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    throw new Error(message);
  };

  await waitFor(
    `document.querySelector('#media-summary-preview')?.textContent.trim().length > 0
      && document.querySelector('#media-summary-narration')?.hidden === false
      && document.querySelector('#media-summary-voice-profile')?.options.length === 1`,
    'completed media summary did not expose narration controls',
  );
  assert.equal(
    await evaluate(`document.querySelector('#media-summary-narrate').disabled`),
    false,
    'ready Voice Profile did not enable narration',
  );

  await evaluate(`document.querySelector('#media-summary-narrate').click()`);
  await waitFor(
    `document.querySelector('#media-summary-narrations')?.textContent.includes('总结旁白 · 等待生成')`,
    'narration creation did not render queued state',
  );
  const generationId = await evaluate(
    `document.querySelector('.media-summary-narration-record')?.dataset.generationId`,
  );
  assert.ok(generationId, 'narration generation ID was not rendered');

  const failed = await evaluate(`(async () => {
    const register = await fetch('/api/workers/register', {
      method: 'POST',
      credentials: 'omit',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(${JSON.stringify(scenario.worker)}),
    });
    if (!register.ok) return { stage: 'register', status: register.status };
    const claim = await fetch('/api/workers/${scenario.worker.worker_id}/voice-generations/claim', {
      method: 'POST',
      credentials: 'omit',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
    const claimed = await claim.json();
    const failure = await fetch(
      '/api/workers/${scenario.worker.worker_id}/voice-generations/'
        + encodeURIComponent(claimed.lease.lease_id) + '/fail',
      {
        method: 'POST',
        credentials: 'omit',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message: 'browser fake worker failure', retryable: false }),
      },
    );
    return { stage: 'fail', status: failure.status };
  })()`);
  assert.deepEqual(failed, { stage: 'fail', status: 200 });
  await waitFor(
    `document.querySelector('.media-summary-narration-record [role="alert"]')?.textContent.includes('请使用下方按钮重试')
      && !document.querySelector('.media-summary-narration-record [role="alert"]')?.textContent.includes('browser fake worker failure')
      && [...document.querySelectorAll('.media-summary-narration-record button')]
        .some((button) => button.textContent === '重试生成')`,
    'failed narration did not render failure and retry states',
  );

  await evaluate(`([...document.querySelectorAll('.media-summary-narration-record button')]
    .find((button) => button.textContent === '重试生成')).click()`);
  await waitFor(
    `document.querySelector('#media-summary-narrations')?.textContent.includes('总结旁白 · 等待生成')`,
    'retry did not restore queued state',
  );
  const completed = await evaluate(`(async () => {
    const claim = await fetch('/api/workers/${scenario.worker.worker_id}/voice-generations/claim', {
      method: 'POST',
      credentials: 'omit',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
    const claimed = await claim.json();
    const completion = await fetch(
      '/api/workers/${scenario.worker.worker_id}/voice-generations/'
        + encodeURIComponent(claimed.lease.lease_id) + '/complete',
      {
        method: 'POST',
        credentials: 'omit',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(${JSON.stringify(scenario.workerResult)}),
      },
    );
    return completion.status;
  })()`);
  assert.equal(completed, 200);
  await waitFor(
    `document.querySelector('.media-summary-narration-record audio') !== null
      && document.querySelector('.media-summary-narration-record a[download]')?.textContent.includes('WAV')
      && [...document.querySelectorAll('.media-summary-narration-record button')]
        .some((button) => button.textContent === '导出 FLAC')`,
    'completed narration did not expose listening and export actions',
  );
  assert.match(
    await evaluate(`document.querySelector('.media-summary-narration-record a:not([download])').href`),
    new RegExp(`/voice-studio#generation-${generationId}$`),
    'narration did not link to its Voice Studio record',
  );

  const assets = await evaluate(`(async () => {
    const master = await fetch('/api/voice/generations/${generationId}/assets/master');
    const masterBytes = [...new Uint8Array(await master.arrayBuffer()).slice(0, 4)];
    const exported = await fetch('/api/voice/generations/${generationId}/exports', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ format: 'wav', sample_rate: 48000 }),
    });
    const payload = await exported.json();
    const derived = await fetch(
      '/api/voice/generations/${generationId}/assets/' + encodeURIComponent(payload.export.export_id)
    );
    return {
      masterStatus: master.status,
      masterHeader: masterBytes,
      exportStatus: exported.status,
      derivedStatus: derived.status,
    };
  })()`);
  assert.deepEqual(assets, {
    masterStatus: 200,
    masterHeader: [82, 73, 70, 70],
    exportStatus: 201,
    derivedStatus: 200,
  });
} finally {
  if (socket) socket.close();
  stopBrowser(browserProcess, profileDir);
}
