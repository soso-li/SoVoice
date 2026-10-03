import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  cdpClient,
  connectDevtools,
  delay,
  devtoolsUrl,
  launchBrowser,
  stopBrowser,
} from './browser_cdp_harness.mjs';

const [baseUrl] = process.argv.slice(2);
assert.ok(baseUrl, 'base URL is required');

const extensionDir = dirname(dirname(fileURLToPath(import.meta.url)));
const { browserProcess, profileDir } = launchBrowser('sovoice-extension-browser-', [
  `--disable-extensions-except=${extensionDir}`,
  `--load-extension=${extensionDir}`,
]);

let socket;

async function hubJson(path, body = undefined) {
  const response = await fetch(`${baseUrl}${path}`, {
    method: body === undefined ? 'GET' : 'POST',
    headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  const payload = await response.json();
  assert.ok(response.ok, `${path}: ${response.status} ${JSON.stringify(payload)}`);
  return payload;
}

try {
  socket = await connectDevtools(await devtoolsUrl(browserProcess));
  const send = cdpClient(socket);
  let extensionId = '';
  const extensionDeadline = Date.now() + 5_000;
  while (!extensionId && Date.now() < extensionDeadline) {
    const { targetInfos } = await send('Target.getTargets');
    const worker = targetInfos.find(
      (target) => target.type === 'service_worker' && target.url.includes('/src/background.js'),
    );
    extensionId = worker?.url.match(/^chrome-extension:\/\/([^/]+)/)?.[1] || '';
    if (!extensionId) await delay(50);
  }
  extensionId ||= createHash('sha256')
    .update(extensionDir)
    .digest('hex')
    .slice(0, 32)
    .replace(/[0-9a-f]/g, (digit) => String.fromCharCode(97 + Number.parseInt(digit, 16)));

  const openExtensionPage = async () => {
    const { targetId } = await send('Target.createTarget', {
      url: `chrome-extension://${extensionId}/src/options.html`,
    });
    const { sessionId } = await send('Target.attachToTarget', { targetId, flatten: true });
    await send('Page.enable', {}, sessionId);
    const evaluate = async (expression) => {
      const result = await send('Runtime.evaluate', {
        expression,
        awaitPromise: true,
        returnByValue: true,
        userGesture: true,
      }, sessionId);
      if (result.exceptionDetails) {
        throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
      }
      return result.result.value;
    };
    const deadline = Date.now() + 10_000;
    while (Date.now() < deadline) {
      if (await evaluate(`document.readyState === 'complete' && !!chrome.runtime?.sendMessage`)) {
        return { targetId, evaluate };
      }
      await delay(50);
    }
    throw new Error('extension options page did not become ready');
  };

  const firstPage = await openExtensionPage();
  await firstPage.evaluate(`new Promise((resolve) => chrome.storage.sync.set({
    backendUrl: ${JSON.stringify(baseUrl)}
  }, resolve))`);
  await send('Target.closeTarget', { targetId: firstPage.targetId });

  const pageHtml = Buffer.from(`<!doctype html>
    <html><body><main><h1>Local YouTube fixture</h1><video></video></main></body></html>`).toString('base64');
  const openSupportedPage = async (videoId) => {
    const { targetId } = await send('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await send('Target.attachToTarget', { targetId, flatten: true });
    await send('Page.enable', {}, sessionId);
    await send('Runtime.enable', {}, sessionId);
    await send('Fetch.enable', {
      patterns: [{
        urlPattern: 'https://www.youtube.com/*',
        resourceType: 'Document',
        requestStage: 'Request',
      }],
    }, sessionId);
    const removeEventListener = send.onEvent((message) => {
      if (message.sessionId !== sessionId || message.method !== 'Fetch.requestPaused') return;
      void send('Fetch.fulfillRequest', {
        requestId: message.params.requestId,
        responseCode: 200,
        responseHeaders: [{ name: 'Content-Type', value: 'text/html; charset=utf-8' }],
        body: pageHtml,
      }, sessionId);
    });
    const evaluate = async (expression) => {
      const result = await send('Runtime.evaluate', {
        expression,
        awaitPromise: true,
        returnByValue: true,
        userGesture: true,
      }, sessionId);
      if (result.exceptionDetails) {
        throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
      }
      return result.result.value;
    };
    await send('Page.navigate', {
      url: `https://www.youtube.com/watch?v=${encodeURIComponent(videoId)}`,
    }, sessionId);
    const deadline = Date.now() + 10_000;
    while (Date.now() < deadline) {
      if (await evaluate(`!!document.querySelector('#sovoice-root')?.shadowRoot?.getElementById('va-start')`)) {
        return { targetId, evaluate, removeEventListener };
      }
      await delay(50);
    }
    throw new Error('content script did not inject on the supported page');
  };
  const waitForUi = async (page, expression, message) => {
    const deadline = Date.now() + 15_000;
    while (Date.now() < deadline) {
      if (await page.evaluate(expression)) return;
      await delay(50);
    }
    throw new Error(message);
  };
  const clickUi = (page, selector) => page.evaluate(
    `document.querySelector('#sovoice-root').shadowRoot.querySelector(${JSON.stringify(selector)}).click()`,
  );
  const waitForMedia = async (videoId) => {
    const deadline = Date.now() + 10_000;
    while (Date.now() < deadline) {
      const result = await hubJson('/api/media');
      const media = result.media.find(
        (item) => String(item.normalized_url || '').includes(`v=${videoId}`),
      );
      if (media) return media;
      await delay(50);
    }
    throw new Error(`Hub did not receive media ${videoId}`);
  };
  const waitForDetail = async (mediaId, predicate, message) => {
    const deadline = Date.now() + 10_000;
    while (Date.now() < deadline) {
      const detail = await hubJson(`/api/media/${mediaId}`);
      if (predicate(detail)) return detail;
      await delay(50);
    }
    throw new Error(message);
  };

  const workerId = 'extension-browser-worker';
  await hubJson('/api/workers/register', {
    worker_id: workerId,
    software_version: 'extension-browser-test',
    capabilities: ['transcribe', `analysis.test_api.${'a'.repeat(64)}`],
    model_revisions: {
      transcribe: 'fake-transcribe',
      [`analysis.test_api.${'a'.repeat(64)}`]: 'test-analysis-model',
    },
    slots: { transcribe: 1, [`analysis.test_api.${'a'.repeat(64)}`]: 1 },
    mode: 'remote',
  });

  const videoId = 'extension-browser-journey';
  const contentPage = await openSupportedPage(videoId);
  await clickUi(contentPage, '#va-toggle');
  await clickUi(contentPage, '#va-start');
  const submitted = await waitForMedia(videoId);
  const mediaId = submitted.media_id;
  const transcribeClaim = await hubJson(`/api/workers/${workerId}/leases/claim`, {});
  assert.equal(transcribeClaim.lease.kind, 'transcribe');
  await hubJson(`/api/workers/${workerId}/leases/${transcribeClaim.lease.lease_id}/complete`, {
    main_transcript: 'Extension browser transcript.\n',
    srt: '1\n00:00:00,000 --> 00:00:02,000\nExtension browser transcript.\n',
    media_duration_seconds: 2,
  });
  await waitForUi(
    contentPage,
    `(() => {
      const root = document.querySelector('#sovoice-root').shadowRoot;
      return root.getElementById('va-artifacts').hidden === false
        && root.getElementById('va-timeline-section').hidden === false
        && root.getElementById('va-media-detail').href.includes(${JSON.stringify(mediaId)});
    })()`,
    'content UI polling did not expose transcript artifacts, timeline and detail link',
  );
  await clickUi(contentPage, '[data-preview-format="txt"]');
  await waitForUi(
    contentPage,
    `(() => {
      const preview = document.querySelector('#sovoice-root').shadowRoot.getElementById('va-preview');
      return preview.hidden === false && preview.textContent.includes('Extension browser transcript');
    })()`,
    'content UI did not render readable transcript text',
  );

  await clickUi(contentPage, '#va-chatgpt-save');
  await waitForDetail(
    mediaId,
    (detail) => detail.media.target_statuses.summarize === 'queued',
    'content UI did not queue summary target',
  );
  const summaryClaim = await hubJson(`/api/workers/${workerId}/leases/claim`, {});
  assert.equal(summaryClaim.lease.kind, 'analysis_generate');
  await hubJson(`/api/workers/${workerId}/leases/${summaryClaim.lease.lease_id}/fail`, {
    error_code: 'analysis_failed',
    message: 'Fake analysis summary failed',
    retryable: true,
  });
  await waitForUi(
    contentPage,
    `(() => {
      const root = document.querySelector('#sovoice-root').shadowRoot;
      return root.getElementById('va-failure').hidden === false
        && root.getElementById('va-failure').textContent.includes('总结失败')
        && root.getElementById('va-artifacts').hidden === false
        && root.getElementById('va-preview').textContent.includes('Extension browser transcript');
    })()`,
    'summary failure hid transcript UI or was not surfaced separately',
  );
  const targetsBeforeDetailClick = (await send('Target.getTargets')).targetInfos.map(
    (target) => target.targetId,
  );
  await clickUi(contentPage, '#va-media-detail');
  const detailDeadline = Date.now() + 10_000;
  let detailTarget;
  while (!detailTarget && Date.now() < detailDeadline) {
    detailTarget = (await send('Target.getTargets')).targetInfos.find(
      (target) => !targetsBeforeDetailClick.includes(target.targetId)
        && target.url.startsWith(`${baseUrl}/?media_id=${mediaId}`),
    );
    if (!detailTarget) await delay(50);
  }
  assert.ok(detailTarget, 'content UI detail link did not open the Hub media detail');

  contentPage.removeEventListener();
  await send('Target.closeTarget', { targetId: contentPage.targetId });
  const reopenedPage = await openSupportedPage(videoId);
  await clickUi(reopenedPage, '#va-toggle');
  await clickUi(reopenedPage, '#va-start');
  await waitForUi(
    reopenedPage,
    `(() => {
      const root = document.querySelector('#sovoice-root').shadowRoot;
      return root.getElementById('va-timeline').textContent.includes('Extension browser transcript');
    })()`,
    'reopened content UI did not reload the transcript timeline',
  );

  const retryVideoId = 'extension-safe-retry';
  const retryPage = await openSupportedPage(retryVideoId);
  await clickUi(retryPage, '#va-toggle');
  await clickUi(retryPage, '#va-start');
  const retryMedia = await waitForMedia(retryVideoId);
  const retryMediaId = retryMedia.media_id;
  const retryClaim = await hubJson(`/api/workers/${workerId}/leases/claim`, {});
  assert.equal(retryClaim.lease.media_id, retryMediaId);
  await hubJson(`/api/workers/${workerId}/leases/${retryClaim.lease.lease_id}/fail`, {
    error_code: 'temporary_failure',
    message: 'temporary fake failure',
    retryable: true,
  });
  await waitForUi(
    retryPage,
    `document.querySelector('#sovoice-root').shadowRoot.getElementById('va-retry').hidden === false`,
    'retryable transcribe failure did not expose the content UI retry button',
  );
  await clickUi(retryPage, '#va-retry');
  await waitForDetail(
    retryMediaId,
    (detail) => detail.media.target_statuses.transcribe === 'queued'
      && detail.media.retry_available === false,
    'content UI safe retry did not restore the transcribe target to queued',
  );
} finally {
  await stopBrowser(browserProcess, profileDir, socket);
}
