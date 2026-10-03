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

const { browserProcess, profileDir } = launchBrowser('sovoice-retelling-', [
  '--headless=new',
]);
let socket;

try {
  socket = await connectDevtools(await devtoolsUrl(browserProcess));
  const send = cdpClient(socket);
  const { targetId } = await send('Target.createTarget', { url: 'about:blank' });
  const { sessionId } = await send('Target.attachToTarget', { targetId, flatten: true });
  await send('Page.enable', {}, sessionId);
  const dialogs = [];
  send.onEvent((message) => {
    if (message.method !== 'Page.javascriptDialogOpening' || message.sessionId !== sessionId) return;
    dialogs.push(message.params.message);
    send('Page.handleJavaScriptDialog', { accept: true }, sessionId);
  });
  if (options.standard || options.chapter) {
    await send('Page.addScriptToEvaluateOnNewDocument', {
      source: `(() => {
        const originalFetch = window.fetch.bind(window);
        window.__summaryRequests = [];
        window.fetch = async (input, init = {}) => {
          const url = new URL(typeof input === 'string' ? input : input.url, location.href);
          const method = String(init.method || input?.method || 'GET').toUpperCase();
          if (method === 'POST' && /\\/api\\/media\\/[^/]+\\/summarize$/.test(url.pathname)) {
            window.__summaryRequests.push(JSON.parse(String(init.body || '{}')));
          }
          return originalFetch(input, init);
        };
      })();`,
    }, sessionId);
  }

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

  const assertResultViews = async (width, height) => {
    await send('Emulation.setDeviceMetricsOverride', {
      width,
      height,
      deviceScaleFactor: 1,
      mobile: width < 600,
    }, sessionId);
    await delay(100);
    const tabSelector = width < 600 ? '.mobile-detail-tab' : '.detail-tab';
    assert.deepEqual(
      await evaluate(`(() => {
        const tabs = [...document.querySelectorAll(${JSON.stringify(tabSelector)})];
        return {
          labels: tabs.map((tab) => tab.textContent.trim()),
          visible: tabs.every((tab) => tab.getClientRects().length > 0),
          selected: tabs.filter((tab) => tab.getAttribute('aria-selected') === 'true')
            .map((tab) => tab.textContent.trim()),
          retellingVisible: document.querySelector('#media-summary-panel')?.hidden === false,
          transcriptHidden: document.querySelector('#workbench-transcript-panel')?.hidden === true,
          classifyButtons: [
            document.querySelector('#media-classify-btn'),
            document.querySelector('#media-detail-classify'),
          ].filter((button) => button?.getClientRects().length > 0).length,
          classificationSettings: document.querySelectorAll('[id^="settings-analysis-classification-"]').length,
          mindMapVisible: document.body.innerText.includes('思维导图'),
        };
      })()`),
      {
        labels: ['转述摘要', '普通摘要', '章节摘要', '字幕列表'],
        visible: true,
        selected: ['转述摘要'],
        retellingVisible: true,
        transcriptHidden: true,
        classifyButtons: 0,
        classificationSettings: 0,
        mindMapVisible: false,
      },
      `${width}px viewport does not expose the four media result views`,
    );
    await evaluate(`document.querySelector(${JSON.stringify(tabSelector + '[data-' + (width < 600 ? 'mobile-' : '') + 'detail-view="standard"]')}).click()`);
    await waitFor(
      `document.querySelector('#media-standard-summary-panel')?.hidden === false
        && document.querySelector('[data-summary-kind="standard"]')?.hidden === false
        && document.querySelector('[data-summary-kind="chapter"]')?.hidden === true
        && document.querySelector('#media-summary-panel')?.hidden === true`,
      `${width}px viewport did not open the ordinary summary view`,
    );
    await evaluate(`document.querySelector(${JSON.stringify(tabSelector + '[data-' + (width < 600 ? 'mobile-' : '') + 'detail-view="chapter"]')}).click()`);
    await waitFor(
      `document.querySelector('#media-standard-summary-panel')?.hidden === false
        && document.querySelector('[data-summary-kind="standard"]')?.hidden === true
        && document.querySelector('[data-summary-kind="chapter"]')?.hidden === false`,
      `${width}px viewport did not open the chapter summary view`,
    );
    await evaluate(`document.querySelector(${JSON.stringify(tabSelector + '[data-' + (width < 600 ? 'mobile-' : '') + 'detail-view="transcript"]')}).click()`);
    await waitFor(
      `document.querySelector('#workbench-transcript-panel')?.hidden === false
        && document.querySelector('#media-standard-summary-panel')?.hidden === true`,
      `${width}px viewport did not open the transcript list`,
    );
    const retellingView = width < 600 ? 'summary' : 'workbench';
    await evaluate(`document.querySelector(${JSON.stringify(tabSelector + '[data-' + (width < 600 ? 'mobile-' : '') + 'detail-view="' + retellingView + '"]')}).click()`);
    await waitFor(
      `document.querySelector('#media-summary-panel')?.hidden === false
        && document.querySelector('#workbench-transcript-panel')?.hidden === true`,
      `${width}px viewport did not restore the retelling summary view`,
    );
  };

  const retellingTimestamp = options.plainApproximate
    ? '约 00:02'
    : options.approximate ? '【约 00:02】' : '【00:02】';
  await send('Page.navigate', {
    url: `${options.baseUrl}/?media_id=${encodeURIComponent(options.mediaId)}`,
  }, sessionId);
  await waitFor(
    options.standard || options.standardRunning || options.chapter
      ? `document.querySelector('#media-summary-panel')?.hidden === false
        && document.querySelector('#media-summary-preview')?.textContent.includes('媒体')`
      : `document.querySelector('#media-summary-panel')?.hidden === false
        && document.querySelector('#workbench-transcript-panel')?.hidden === true
        && document.querySelector('#media-summary-preview')?.textContent.includes(${JSON.stringify(retellingTimestamp)})`,
    'retelling summary was not the default media detail view',
  );
  await assertResultViews(1440, 900);
  await assertResultViews(390, 844);

  const clickTimestamp = async (label, selector = '#media-summary-preview') => {
    await evaluate(`(() => {
      const button = [...document.querySelectorAll(${JSON.stringify(selector)} + ' .timestamp-inline')]
        .find((item) => item.textContent === ${JSON.stringify(label)});
      if (!button) return false;
      button.click();
      return true;
    })()`);
    await waitFor(
      `new URL(document.querySelector('#workbench-player iframe').src).searchParams.get('start') === '2'`,
      `${label} did not seek the player`,
    );
    return evaluate(
      `new URL(document.querySelector('#workbench-player iframe').src).searchParams.get('start')`,
    );
  };

  if (options.standardRunning) {
    await evaluate(`document.querySelector('[data-detail-view="standard"]').click()`);
    await waitFor(
      `document.querySelector('#media-standard-summary-status')?.textContent.includes('生成中')
        && document.querySelector('#media-standard-summary-generate')?.disabled === true`,
      'standard summary did not show its running state',
    );
  } else if (options.chapter) {
    await evaluate(`document.querySelector('[data-detail-view="chapter"]').click()`);
    await waitFor(
      `document.querySelector('#media-standard-summary-panel')?.hidden === false
        && document.querySelector('#media-summary-panel')?.hidden === true
        && document.querySelector('#media-chapter-summary-preview')?.textContent.includes('略：重复与寒暄')`,
      'chapter summary was not shown in its independent view',
    );
    await delay(200);
    assert.deepEqual(await evaluate('window.__summaryRequests'), []);
    assert.equal(
      await evaluate(`document.querySelector('#media-chapter-summary-generate')?.textContent`),
      '重新生成章节摘要',
    );
    assert.equal(
      await clickTimestamp('【00:02】', '#media-chapter-summary-preview'),
      '2',
    );
    await evaluate(`document.querySelector('#media-chapter-summary-generate').click()`);
    await waitFor(
      `window.__summaryRequests.length === 1`,
      'chapter summary button did not send a request',
    );
    assert.deepEqual(dialogs, ['重新生成会在完成后替换当前的章节摘要，确定吗？']);
    assert.deepEqual(await evaluate('window.__summaryRequests[0]'), { summary_kind: 'chapter' });
    await waitFor(
      `document.querySelector('#media-chapter-summary-status')?.textContent.includes('等待处理')
        && document.querySelector('#media-chapter-summary-generate')?.disabled === true
        && document.querySelector('#media-standard-summary-generate')?.disabled === false`,
      'chapter summary did not show its independent queued state',
    );
  } else if (options.standard) {
    await evaluate(`document.querySelector('[data-detail-view="standard"]').click()`);
    await waitFor(
      `document.querySelector('#media-standard-summary-panel')?.hidden === false
        && document.querySelector('#media-summary-panel')?.hidden === true
        && document.querySelector('#media-standard-summary-preview')?.textContent.includes('术语解释')`,
      'standard summary was not shown in the ordinary/chapter view',
    );
    await delay(200);
    assert.deepEqual(await evaluate('window.__summaryRequests'), []);
    assert.equal(
      await evaluate(`document.querySelector('#media-standard-summary-generate')?.textContent`),
      '重新生成普通摘要',
    );

    await evaluate(`document.querySelector('#media-standard-summary-generate').click()`);
    await waitFor(
      `window.__summaryRequests.length === 1`,
      'standard summary button did not send a request',
    );
    assert.deepEqual(dialogs, ['重新生成会在完成后替换当前的普通摘要，确定吗？']);
    assert.deepEqual(await evaluate('window.__summaryRequests[0]'), { summary_kind: 'standard' });
    await waitFor(
      `document.querySelector('#media-standard-summary-status')?.textContent.includes('等待处理')
        && document.querySelector('#media-standard-summary-generate')?.disabled === true`,
      'standard summary did not show its queued state',
    );
  } else {
    const selectedTimestamp = await clickTimestamp(retellingTimestamp);
    if (options.plainApproximate) {
      assert.equal(await clickTimestamp('00:02'), '2');
      assert.equal(
        await evaluate(`document.querySelector('#media-summary-preview')?.textContent.includes('05:28')`),
        true,
      );
      assert.deepEqual(
        await evaluate(`[...document.querySelectorAll('#media-summary-preview .timestamp-inline')]
          .map((item) => item.textContent)
          .filter((label) => label.includes('05:28'))`),
        [],
      );
    }
    if (options.stale) {
      assert.equal(selectedTimestamp, '2');
      await waitFor(
        `document.querySelector('#media-summary-status')?.textContent.includes('需要重新生成')`,
        'stale retelling summary was not labelled for manual regeneration',
      );
    } else {
      assert.equal(selectedTimestamp, '2');
    }
  }
} finally {
  await stopBrowser(browserProcess, profileDir, socket);
}
