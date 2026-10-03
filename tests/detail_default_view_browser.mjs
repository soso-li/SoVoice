import assert from 'node:assert/strict';
import {
  cdpClient,
  connectDevtools,
  delay,
  devtoolsUrl,
  launchBrowser,
  stopBrowser,
} from './browser_cdp_harness.mjs';

const options = JSON.parse(process.argv[2] || '{}');
assert.ok(options.baseUrl, 'base URL is required');
assert.ok(options.mediaId, 'media ID is required');

const { browserProcess, profileDir } = launchBrowser('sovoice-default-view-', [
  '--headless=new',
]);
let socket;

try {
  socket = await connectDevtools(await devtoolsUrl(browserProcess));
  const send = cdpClient(socket);
  const { targetId } = await send('Target.createTarget', { url: 'about:blank' });
  const { sessionId } = await send('Target.attachToTarget', { targetId, flatten: true });
  await send('Page.enable', {}, sessionId);
  await send('Emulation.setDeviceMetricsOverride', {
    width: 1440,
    height: 900,
    deviceScaleFactor: 1,
    mobile: false,
  }, sessionId);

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
  const waitFor = async (expression, message) => {
    const deadline = Date.now() + 10_000;
    while (Date.now() < deadline) {
      if (await evaluate(expression)) return;
      await delay(50);
    }
    throw new Error(message);
  };

  await send('Page.navigate', {
    url: `${options.baseUrl}/?media_id=${encodeURIComponent(options.mediaId)}`,
  }, sessionId);
  await waitFor(
    `document.querySelector('.detail-tab[aria-selected="true"]')?.dataset.detailView === 'standard'
      && document.querySelector('#media-standard-summary-panel')?.hidden === false
      && document.querySelector('#media-standard-summary-preview')?.textContent.includes('普通摘要')
      && new URL(location.href).searchParams.get('view') === null`,
    'detail did not open the only summary that has content',
  );
  assert.deepEqual(
    await evaluate(`Object.fromEntries([...document.querySelectorAll('.detail-tab')].map(
      (tab) => [tab.dataset.detailView, tab.dataset.resultState]
    ))`),
    { workbench: 'missing', standard: 'ready', chapter: 'missing', transcript: 'ready' },
    'result tabs did not mark which results are missing',
  );

  await evaluate(`document.querySelector('.detail-tab[data-detail-view="workbench"]').click()`);
  await waitFor(
    `document.querySelector('#media-summary-preview .summary-empty-title')?.textContent === '还没有转述摘要'
      && document.querySelector('#media-summary-preview .summary-empty-action')?.textContent === '生成转述摘要'
      && document.querySelector('#media-summarize-btn').hidden
      && new URL(location.href).searchParams.get('view') === 'workbench'`,
    'missing retelling did not offer to generate it in the reading pane',
  );
} finally {
  await stopBrowser(browserProcess, profileDir, socket);
}
