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
assert.ok(
  ['media-inbox', 'creator-subscription'].includes(options.scenario),
  'known scenario is required',
);
if (options.scenario === 'creator-subscription') {
  assert.ok(options.creatorSourceUrl, 'creator source URL is required');
  assert.ok(options.replacementFeedUrl, 'replacement Feed URL is required');
} else {
  assert.ok(options.completedMediaId, 'completed media ID is required');
  assert.ok(options.failedMediaId, 'failed media ID is required');
  assert.ok(options.summaryFailedMediaId, 'summary-failed media ID is required');
}

const { browserProcess, profileDir } = launchBrowser('sovoice-browser-', [
  '--headless=new',
  '--window-size=1507,1266',
]);

let socket;

async function runCreatorSubscriptionJourney({ evaluate, waitFor }, scenario) {
  await waitFor(
    `document.readyState === 'complete' && document.querySelector('#rss-nav-btn') !== null`,
    'creator subscription page did not load',
  );
  await evaluate(`document.querySelector('#rss-nav-btn').click()`);
  await waitFor(
    `document.querySelector('#rss-page')?.hidden === false
      && document.querySelector('#rss-page-title')?.textContent.includes('创作者订阅')`,
    'creator subscription navigation failed',
  );

  await evaluate(`(() => {
    const source = document.querySelector('#home-rss-url');
    const mode = document.querySelector('#home-rss-start-mode');
    if (mode.value !== 'now' || !document.querySelector('#home-rss-start-date-field').hidden) {
      throw new Error('a new subscription did not start from now by default');
    }
    source.value = ${JSON.stringify(scenario.creatorSourceUrl)};
    mode.value = 'now';
    mode.dispatchEvent(new Event('change', { bubbles: true }));
    if (!document.querySelector('#home-rss-start-date').disabled
      || !document.querySelector('#home-rss-start-date-field').hidden) {
      throw new Error('from-now mode did not hide its irrelevant date input');
    }
    document.querySelector('#home-rss-status').textContent = '';
    document.querySelector('#home-rss-add').click();
    return true;
  })()`);
  await waitFor(
    `document.querySelector('#home-rss-status')?.textContent === ''
      && !document.querySelector('#home-rss-status')?.classList.contains('error')
      && document.querySelectorAll('#home-rss-list .rss-item').length === 1
      && document.querySelector('#home-rss-add')?.disabled === false`,
    'creator subscription create feedback did not complete',
  );
  assert.equal(
    await evaluate(`document.querySelector('#home-rss-list .rss-item-title')?.textContent`),
    'Public Fixture Creator',
    'creator identity was not rendered',
  );
  await waitFor(
    `document.querySelector('#home-rss-list .rss-feed-details')?.textContent.includes(
        'http://127.0.0.1:1200/bilibili/user/video/999999999999999999'
      )
      && document.querySelector('#home-rss-list .rss-item-meta')?.textContent.startsWith('Bilibili · 正常 · ')
      && document.querySelector('#home-rss-list .rss-item-more .danger-action')?.textContent === '删除'`,
    'creator subscription status did not render',
  );
  assert.equal(
    await evaluate(`(() => {
      const button = [...document.querySelectorAll('#home-rss-list button')]
        .find((item) => item.textContent === '替换订阅源');
      return button?.hidden === false && button?.disabled === false;
    })()`),
    true,
    'healthy creator subscription did not expose Feed replacement',
  );
  assert.equal(
    await evaluate(`(() => {
      const button = [...document.querySelectorAll('#home-rss-list button')]
        .find((item) => item.textContent === '高级覆盖订阅源');
      return button?.hidden === true;
    })()`),
    true,
    'healthy creator subscription exposed failure-gated advanced override',
  );
  await evaluate(`(() => {
    const button = [...document.querySelectorAll('#home-rss-list button')]
      .find((item) => item.textContent === '暂停');
    button.click();
    return true;
  })()`);
  await waitFor(
    `document.querySelector('#home-rss-status')?.textContent === ''
      && document.querySelector('#home-rss-list .rss-item-meta')?.textContent.startsWith('Bilibili · 已暂停 · ')
      && [...document.querySelectorAll('#home-rss-list button')].some(
        (item) => item.textContent === '恢复' && !item.disabled
      )`,
    'creator subscription pause did not render',
  );
  await evaluate(`(() => {
    const button = [...document.querySelectorAll('#home-rss-list button')]
      .find((item) => item.textContent === '恢复');
    button.click();
    return true;
  })()`);
  await waitFor(
    `document.querySelector('#home-rss-status')?.textContent === ''
      && document.querySelector('#home-rss-list .rss-item-meta')?.textContent.startsWith('Bilibili · 正常 · ')
      && [...document.querySelectorAll('#home-rss-list button')].some(
        (item) => item.textContent === '暂停' && !item.disabled
      )`,
    'creator subscription resume did not render',
  );
  const beforeReplacement = await evaluate(`fetch('/api/rss/subscriptions', { cache: 'no-store' })
    .then((response) => response.json())
    .then((payload) => ({
      id: payload.subscriptions[0].id,
      seenIds: payload.subscriptions[0].seen_ids,
    }))`);

  await evaluate(`(() => {
    const button = [...document.querySelectorAll('#home-rss-list button')]
      .find((item) => item.textContent === '替换订阅源');
    button.click();
    return true;
  })()`);
  await waitFor(
    `document.querySelector('#home-rss-feed-override')?.hidden === false
      && document.querySelector('#home-rss-feed-url')?.value.includes('/bilibili/user/video/999999999999999999')
      && document.querySelector('#home-rss-status')?.textContent.includes('输入新的 RSSHub 订阅源')`,
    'Feed replacement controls did not open',
  );
  await evaluate(`(() => {
    document.querySelector('#home-rss-feed-url').value = ${JSON.stringify(scenario.replacementFeedUrl)};
    document.querySelector('#home-rss-status').textContent = '';
    document.querySelector('#home-rss-add').click();
    return true;
  })()`);
  await waitFor(
    `document.querySelector('#home-rss-status')?.textContent === ''
      && !document.querySelector('#home-rss-status')?.classList.contains('error')
      && document.querySelector('#home-rss-feed-override')?.hidden === true
      && document.querySelector('#home-rss-list .rss-feed-details')?.textContent.includes(
        ${JSON.stringify(scenario.replacementFeedUrl)}
      )
      && document.querySelector('#home-rss-list .rss-item-meta')?.textContent.startsWith('Bilibili · 正常 · ')
      && [...document.querySelectorAll('#home-rss-list button')].some(
        (item) => item.textContent === '替换订阅源' && !item.hidden && !item.disabled
      )`,
    'Feed replacement did not complete through the Hub UI',
  );
  const afterReplacement = await evaluate(`fetch('/api/rss/subscriptions', { cache: 'no-store' })
    .then((response) => response.json())
    .then((payload) => ({
      id: payload.subscriptions[0].id,
      seenIds: payload.subscriptions[0].seen_ids,
    }))`);
  assert.deepEqual(afterReplacement, beforeReplacement, 'Feed replacement changed identity or history');
}

async function runMediaInboxJourney({ evaluate, waitFor, setViewport, setTouch }, scenario) {
  const { completedMediaId, failedMediaId, summaryFailedMediaId } = scenario;
  await waitFor(
    `document.readyState === 'complete' && document.querySelectorAll('#media-inbox-list [data-media-id]').length >= 3`,
    'media inbox did not render Hub items',
  );
  assert.deepEqual(
    await evaluate(`(() => {
      const status = document.querySelector('#home-status');
      const promptBlock = document.querySelector('.prompt-template-block');
      return {
        statusHidden: status.hidden,
        promptHidden: promptBlock.hidden,
        promptDisplay: getComputedStyle(promptBlock).display,
      };
    })()`),
    { statusHidden: true, promptHidden: true, promptDisplay: 'none' },
    'create-summary page exposed empty status or advanced summary rules',
  );
  assert.deepEqual(
    await evaluate(`(() => {
      const page = document.querySelector('#library-page');
      const composer = document.querySelector('.library-composer');
      const card = document.querySelector('#media-inbox-list [data-media-id]');
      const record = document.querySelector('#home-record-start');
      const upload = document.querySelector('.import-more > summary');
      const search = document.querySelector('.mobile-library-search-field');
      const searchButton = document.querySelector('#desktop-library-search');
      const run = document.querySelector('#home-btn-run');
      const activeStatus = document.querySelector('.media-status-tabs button[aria-pressed="true"]');
      const cardActions = card.querySelector('.media-actions');
      const recordStyle = getComputedStyle(record);
      const uploadStyle = getComputedStyle(upload);
      const brand = document.querySelector('.rail-brand .brand-mark');
      const brandStyle = getComputedStyle(brand);
      const brandRect = brand.getBoundingClientRect();
      const brandIconRect = brand.querySelector('svg').getBoundingClientRect();
      return {
        pageUsesAvailableWidth: Math.abs(
          page.getBoundingClientRect().width
            - (innerWidth - page.getBoundingClientRect().left)
        ) <= 1,
        composerMatchesPrototype: composer.getBoundingClientRect().width === 860
          && composer.getBoundingClientRect().height >= 48
          && composer.getBoundingClientRect().height <= 54,
        cardMatchesPrototype: card.getBoundingClientRect().width >= 240
          && card.getBoundingClientRect().height >= 235
          && card.getBoundingClientRect().height <= 285,
        searchFieldHidden: search.getClientRects().length === 0,
        searchButtonVisible: getComputedStyle(searchButton).display === 'grid',
        toolbarHidden: getComputedStyle(document.querySelector('.media-inbox-toolbar')).display === 'none',
        cardActionsRestingOpacity: getComputedStyle(cardActions).opacity,
        statusCardCount: document.querySelectorAll('#media-inbox-list .media-card-statuses').length,
        mediaCardCount: document.querySelectorAll('#media-inbox-list [data-media-id]').length,
        uploadLabel: upload.textContent.trim(),
        uploadColor: uploadStyle.color,
        uploadFontSize: uploadStyle.fontSize,
        uploadVisible: upload.getClientRects().length > 0,
        recordColor: recordStyle.color,
        recordFontSize: recordStyle.fontSize,
        recordVisible: record.getClientRects().length > 0,
        runLabel: run.textContent.trim(),
        runColor: getComputedStyle(run).color,
        activeStatusColor: getComputedStyle(activeStatus).color,
        brandBackground: brandStyle.backgroundColor,
        brandColor: brandStyle.color,
        brandTextRemoved: brand.textContent.trim() === '',
        brandIconCentered: Math.abs((brandIconRect.left + brandIconRect.width / 2)
          - (brandRect.left + brandRect.width / 2)) <= 1
          && Math.abs((brandIconRect.top + brandIconRect.height / 2)
            - (brandRect.top + brandRect.height / 2)) <= 1,
      };
    })()`),
    {
      pageUsesAvailableWidth: true,
      composerMatchesPrototype: true,
      cardMatchesPrototype: true,
      searchFieldHidden: true,
      searchButtonVisible: true,
      toolbarHidden: true,
      cardActionsRestingOpacity: '0',
      statusCardCount: 3,
      mediaCardCount: 3,
      uploadLabel: '上传',
      uploadColor: 'rgb(118, 119, 127)',
      uploadFontSize: '11.8px',
      uploadVisible: true,
      recordColor: 'rgb(93, 94, 101)',
      recordFontSize: '11.76px',
      recordVisible: true,
      runLabel: '开始处理',
      runColor: 'rgb(25, 18, 4)',
      activeStatusColor: 'rgb(137, 92, 0)',
      brandBackground: 'rgb(229, 160, 13)',
      brandColor: 'rgb(255, 255, 255)',
      brandTextRemoved: true,
      brandIconCentered: true,
    },
    'library does not match the compact full-width prototype layout',
  );
  assert.deepEqual(
    await evaluate(`(() => {
      const button = document.querySelector('#desktop-library-search');
      const field = document.querySelector('.mobile-library-search-field');
      const input = document.querySelector('#mobile-library-query');
      button.click();
      const result = {
        expanded: button.getAttribute('aria-expanded'),
        fieldVisible: field.getClientRects().length > 0,
        fieldWidth: Math.round(field.getBoundingClientRect().width),
        inputFocused: document.activeElement === input,
      };
      button.click();
      return result;
    })()`),
    { expanded: 'true', fieldVisible: true, fieldWidth: 300, inputFocused: true },
    'desktop library search did not expand from the search icon',
  );
  assert.deepEqual(
    await evaluate(`(() => {
      const results = document.querySelector('#media-inbox-group');
      const list = document.querySelector('#media-inbox-list');
      const toolbar = document.querySelector('.media-inbox-toolbar');
      const filters = document.querySelector('.media-filters');
      const clones = Array.from({ length: 36 }, () => list.firstElementChild.cloneNode(true));
      clones.forEach((clone) => list.appendChild(clone));
      const toolbarTop = toolbar.getBoundingClientRect().top;
      void list.scrollHeight;
      const cards = [...list.children];
      const rects = cards.slice(0, 12).map((card) => card.getBoundingClientRect());
      const result = {
        resultsOverflow: getComputedStyle(results).overflowY,
        listOverflow: getComputedStyle(list).overflowY,
        pageScrollable: document.documentElement.scrollHeight > innerHeight,
        gridColumnCount: getComputedStyle(list).gridTemplateColumns.split(' ').length,
        toolbarStayedFixed: Math.round(toolbar.getBoundingClientRect().top) === Math.round(toolbarTop),
        hasFilterFields: !!filters.querySelector('.media-filter-fields'),
        cardsDoNotOverlap: rects.every((a, index) => rects.slice(index + 1).every((b) =>
          a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top
        )),
      };
      clones.forEach((clone) => clone.remove());
      list.scrollTop = 0;
      return result;
    })()`),
    {
      resultsOverflow: 'visible',
      listOverflow: 'visible',
      pageScrollable: true,
        gridColumnCount: 5,
      toolbarStayedFixed: true,
      hasFilterFields: true,
      cardsDoNotOverlap: true,
    },
    'library grid does not keep controls above a non-overlapping page-scrolled card layout',
  );
  assert.deepEqual(
    await evaluate(`(() => {
      const resizer = document.querySelector('#left-rail-resizer');
      const shell = document.querySelector('.home-shell');
      return {
        resizerHidden: resizer.hidden,
        railWidth: Math.round(document.querySelector('.left-rail').getBoundingClientRect().width),
        firstColumn: getComputedStyle(shell).gridTemplateColumns.split(' ')[0],
      };
    })()`),
    { resizerHidden: true, railWidth: 64, firstColumn: '64px' },
    'icon rail was not fixed at the intended compact width',
  );

  await setViewport(1133, 744);
  await setTouch(true);
  await waitFor(
    `Number(getComputedStyle(document.querySelector('#media-inbox-list .media-actions')).opacity) > 0.99`,
    'coarse-pointer media card action menu transition did not finish',
  );
  assert.deepEqual(
    await evaluate(`(() => {
      const actions = document.querySelector('#media-inbox-list .media-actions');
      const button = actions.querySelector('.media-more-btn');
      const rect = button.getBoundingClientRect();
      const style = getComputedStyle(actions);
      return {
        coarsePointer: matchMedia('(pointer: coarse)').matches,
        visible: Number(style.opacity) > 0.99,
        pointerEvents: style.pointerEvents,
        buttonWidthAtLeast44: rect.width >= 44,
        buttonHeightAtLeast44: rect.height >= 44,
        buttonIsHitTarget: button.contains(document.elementFromPoint(
          rect.left + rect.width / 2,
          rect.top + rect.height / 2,
        )),
      };
    })()`),
    {
      coarsePointer: true,
      visible: true,
      pointerEvents: 'auto',
      buttonWidthAtLeast44: true,
      buttonHeightAtLeast44: true,
      buttonIsHitTarget: true,
    },
    'coarse-pointer tablet could not reach the media card action menu',
  );
  await setTouch(false);

  const recordWasDisabled = await evaluate(`(() => {
    const record = document.querySelector('#home-record-start');
    const disabled = record.disabled;
    record.disabled = false;
    return disabled;
  })()`);
  await setViewport(390, 844);
  await waitFor(
    `(() => {
      const composer = document.querySelector('.library-composer');
      const upload = document.querySelector('.import-more > summary');
      const record = document.querySelector('#home-record-start');
      return Math.round(composer.getBoundingClientRect().height) === 58
        && getComputedStyle(composer).borderRadius === '6px'
        && getComputedStyle(upload).fontSize === '12.8px'
        && getComputedStyle(record).color === 'rgb(93, 94, 101)';
    })()`,
    'mobile composer layout and enabled recording style did not settle',
  );
  assert.deepEqual(
    await evaluate(`(() => {
      const card = document.querySelector('#media-inbox-list [data-media-id]');
      const thumbnail = card.querySelector('.media-card-thumbnail').getBoundingClientRect();
      const composerStyle = getComputedStyle(document.querySelector('.library-composer'));
      const searchStyle = getComputedStyle(document.querySelector('.mobile-library-search-field'));
      const record = document.querySelector('#home-record-start');
      const upload = document.querySelector('.import-more > summary');
      const run = document.querySelector('#home-btn-run');
      const mobileSearch = document.querySelector('#mobile-library-search');
      const recordStyle = getComputedStyle(record);
      const recordMatchesSearch = recordStyle.borderRadius === composerStyle.borderRadius
        && recordStyle.color === 'rgb(93, 94, 101)';
      return {
        railHidden: getComputedStyle(document.querySelector('.left-rail')).display === 'none',
        libraryNearViewportEdge: document.querySelector('.library-page').getBoundingClientRect().left <= 6,
        searchFieldHidden: getComputedStyle(document.querySelector('.mobile-library-search-field')).display === 'none',
        searchButtonVisible: getComputedStyle(document.querySelector('#mobile-library-search')).display === 'grid',
        thumbnailSize: [Math.round(thumbnail.width), Math.round(thumbnail.height)],
        cardMenuHidden: getComputedStyle(card.querySelector('.media-actions')).display === 'none',
        uploadVisible: document.querySelector('.import-more > summary').getClientRects().length > 0,
        recordVisible: document.querySelector('#home-record-start').getClientRects().length > 0,
        composerHeight: Math.round(document.querySelector('.library-composer').getBoundingClientRect().height),
        composerControlHeights: [upload, record, run].map(
          (item) => Math.round(item.getBoundingClientRect().height)
        ),
        composerControlFonts: [upload, record, run].map(
          (item) => getComputedStyle(item).fontSize
        ),
        searchFollowsStatuses: mobileSearch.parentElement.classList.contains('media-status-row')
          && Math.round(mobileSearch.getBoundingClientRect().right)
            === Math.round(document.querySelector('.media-status-row').getBoundingClientRect().right),
        composerMatchesSearch: composerStyle.borderColor === searchStyle.borderColor
          && composerStyle.backgroundColor === searchStyle.backgroundColor
          && composerStyle.borderRadius === searchStyle.borderRadius,
        recordMatchesSearch,
        tabBarFixed: getComputedStyle(document.querySelector('.mobile-tab-bar')).position === 'fixed',
        detailTabs: [...document.querySelectorAll('.mobile-detail-tab')].map(
          (item) => item.textContent.trim()
        ),
      };
    })()`),
    {
      railHidden: true,
      libraryNearViewportEdge: true,
      searchFieldHidden: true,
      searchButtonVisible: true,
      thumbnailSize: [96, 58],
      cardMenuHidden: true,
      uploadVisible: true,
      recordVisible: true,
      composerHeight: 58,
      composerControlHeights: [44, 44, 44],
      composerControlFonts: ['12.8px', '12.8px', '12.8px'],
      searchFollowsStatuses: true,
      composerMatchesSearch: true,
      recordMatchesSearch: true,
      tabBarFixed: true,
      detailTabs: ['转述摘要', '普通摘要', '章节摘要', '字幕列表'],
    },
    'mobile library did not retain the agreed list structure and detail tabs',
  );
  await evaluate(`document.querySelector('#home-record-start').disabled = ${recordWasDisabled}`);
  await evaluate(`document.querySelector('#settings-nav-btn').click()`);
  await waitFor(
    `document.querySelector('#settings-page').hidden === false
      && document.querySelector('#settings-back-btn').getClientRects().length > 0`,
    'mobile settings page did not expose a back action',
  );
  assert.equal(
    await evaluate(`getComputedStyle(document.querySelector('.mobile-tab-bar')).display`),
    'none',
    'mobile settings page did not hide the persistent tab bar',
  );
  await evaluate(`document.querySelector('#settings-back-btn').click()`);
  await waitFor(
    `document.querySelector('#library-page').hidden === false
      && getComputedStyle(document.querySelector('.mobile-tab-bar')).display === 'grid'`,
    'mobile settings back action did not return to the library',
  );
  await setViewport(1507, 1266);

  // Completion and processing state filter separately, and every choice shows its count.
  const filterCounts = await evaluate(`(() => Object.fromEntries(
    [...document.querySelectorAll('[data-media-completion], [data-media-status]')].map((button) => [
      button.dataset.mediaCompletion || button.dataset.mediaStatus || 'all',
      Number(button.querySelector('.media-filter-count').textContent),
    ])
  ))()`);
  assert.equal(filterCounts.incomplete, 3, 'the 未完成 switch did not count the open media');
  assert.equal(filterCounts.all, 3, 'the 全部 chip did not count this side of the switch');
  assert.equal(
    filterCounts.needs_attention + filterCounts.processing + filterCounts.readable + filterCounts.unprocessed,
    3,
    'the processing chips did not split the open media between them',
  );
  await evaluate(`document.querySelector('[data-media-status="needs_attention"]').click()`);
  await waitFor(
    `document.querySelectorAll('#media-inbox-list [data-media-id]').length === ${filterCounts.needs_attention}
      && new URL(location.href).searchParams.get('status') === 'needs_attention'
      && document.querySelector('[data-media-completion="incomplete"]').getAttribute('aria-pressed') === 'true'`,
    'the 需关注 chip did not filter within 未完成',
  );
  await evaluate(`document.querySelector('[data-media-status=""]').click()`);

  const resetFilters = async () => {
    await evaluate(`document.querySelector('#media-filter-reset').click()`);
    await waitFor(
      `document.querySelectorAll('#media-inbox-list [data-media-id]').length === 3`,
      'filter reset did not restore all media',
    );
  };
  const assertFilter = async (id, value, message) => {
    await evaluate(`(() => {
      const filter = document.querySelector('#${id}');
      filter.value = ${JSON.stringify(value)};
      filter.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    })()`);
    await waitFor(
      `document.querySelectorAll('#media-inbox-list [data-media-id]').length === 1
        && document.querySelector('[data-media-id="${failedMediaId}"]') !== null`,
      message,
    );
    await resetFilters();
  };

  await assertFilter('media-filter-platform', 'bilibili', 'platform filter failed');
  await assertFilter('media-filter-creator', 'Browser Creator', 'creator filter failed');
  await assertFilter(
    'media-filter-subscription',
    'browser-subscription',
    'subscription filter failed',
  );
  await assertFilter('media-filter-date-from', '2026-07-11', 'start-date filter failed');
  await assertFilter('media-filter-date-to', '2026-07-11', 'end-date filter failed');

  await evaluate(`(() => {
    const filter = document.querySelector('#media-filter-date-from');
    filter.value = '2099-01-01';
    filter.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  })()`);
  await waitFor(
    `document.querySelector('#media-inbox-empty').hidden === false
      && getComputedStyle(document.querySelector('#media-inbox-empty')).display !== 'none'
      && document.querySelector('#media-inbox-empty').textContent.includes('没有符合')`,
    'media inbox did not expose its filtered empty state',
  );
  await resetFilters();

  await evaluate(`(() => {
    const filter = document.querySelector('#media-filter-status');
    filter.value = 'needs_attention';
    filter.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  })()`);
  await waitFor(
    `document.querySelectorAll('#media-inbox-list [data-media-id]').length === 2
      && document.querySelector('[data-media-id="${failedMediaId}"]') !== null
      && document.querySelector('[data-media-id="${summaryFailedMediaId}"]') !== null`,
    'needs-attention filter did not isolate failed media',
  );
  assert.equal(await evaluate(`new URL(location.href).searchParams.get('status')`), 'needs_attention');

  await evaluate(`document.querySelector('[data-media-id="${failedMediaId}"] button').click()`);
  await waitFor(
    `!document.querySelector('#media-workbench').hidden
      && document.querySelector('#media-detail-panel').hidden
      && document.querySelector('#media-workflow-attention-message').textContent.includes('需要选择处理方式后重试')`,
    'failed media workbench did not show the attention reason',
  );
  assert.equal(await evaluate(`new URL(location.href).searchParams.get('media_id')`), failedMediaId);
  assert.equal(await evaluate(`document.querySelector('#media-workflow-retry').hidden`), false);
  assert.equal(await evaluate(`document.querySelector('#media-workflow-retry').disabled`), true);
  assert.equal(
    await evaluate(`getComputedStyle(document.querySelector('#media-workflow-conflict-field')).display`),
    'none',
    'selection attention exposed the unrelated conflict control',
  );
  assert.equal(await evaluate(`document.querySelector('#workbench-stage-history').children.length > 0`), true);
  assert.equal(
    await evaluate(`document.querySelector('#home-status').closest('.home-import-panel') !== null`),
    true,
    'home status is not scoped to the import action panel',
  );

  await evaluate(`(() => {
    const input = document.querySelector('#media-workflow-resolution');
    input.value = 'selected-entry';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    return true;
  })()`);
  await evaluate(`document.querySelector('#media-workflow-retry').click()`);
  await waitFor(
    `document.querySelector('#media-workflow-attention').hidden
      && document.querySelector('#media-result-meta').textContent.includes('排队')`,
    'guided retry did not restore the media to the queue',
  );
  assert.equal(
    await evaluate(`document.querySelector('#media-workflow-retry').hidden`),
    true,
    'queued media exposed retry despite client projection disabling it',
  );
  assert.equal(
    await evaluate(`getComputedStyle(document.querySelector('#media-workflow-attention')).display`),
    'none',
    'hidden workflow attention remained visually present',
  );

  await evaluate(`document.querySelector('#new-summary-btn').click()`);
  assert.deepEqual(
    await evaluate(`(() => {
      const status = document.querySelector('#home-status');
      return { text: status.textContent, hidden: status.hidden };
    })()`),
    { text: '', hidden: true },
    'returning to the inbox exposed a redundant success status',
  );
  await resetFilters();
  await evaluate(`document.querySelector('[data-media-id="${summaryFailedMediaId}"] button').click()`);
  await waitFor(
    `!document.querySelector('#media-workbench').hidden
      && document.querySelector('#summary-target-status').textContent.includes('摘要服务出错')
      && document.querySelector('#media-workflow-attention-message').textContent.includes('摘要服务出错')
      && document.querySelector('.detail-tab[data-detail-view="transcript"]').getAttribute('aria-selected') === 'true'
      && document.querySelector('.detail-tab[data-detail-view="workbench"]').dataset.resultState === 'failed'`,
    'summary failure did not open the readable transcript and mark the failed retelling tab',
  );
  await evaluate(`document.querySelector('.detail-tab[data-detail-view="workbench"]').click()`);
  await waitFor(
    `document.querySelector('#media-summary-preview .summary-empty-action')?.textContent === '重试转述摘要'
      && document.querySelector('#media-summarize-btn').hidden
      && document.querySelector('#media-summary-status').textContent.includes('生成失败')`,
    'summary failure did not expose its summary retry action',
  );
  await setViewport(524, 1266);
  await waitFor(
    `document.querySelector('#media-summary-status').getClientRects().length > 0`,
    'mobile summary failure message was hidden',
  );
  await setViewport(1507, 1266);
  assert.equal(
    await evaluate(`document.querySelector('#media-workflow-retry').hidden`),
    true,
    'summary-only failure exposed the transcribe retry action',
  );
  await evaluate(`document.querySelector('#media-summary-preview .summary-empty-action').click()`);
  await waitFor(
    `document.querySelector('#summary-target-status').textContent.includes('等待处理')
      && document.querySelector('#media-workflow-attention').hidden`,
    'summary retry action did not queue a fresh summary run',
  );

  await evaluate(`document.querySelector('#new-summary-btn').click()`);
  await resetFilters();
  await evaluate(`document.querySelector('[data-media-id="${completedMediaId}"] button').click()`);
  await waitFor(
    `!document.querySelector('#media-workbench').hidden
      && document.querySelector('#workbench-transcript-list').textContent.includes('Browser transcript')`,
    'completed workbench did not render the interactive transcript from the Hub',
  );
  assert.equal(
    await evaluate(`document.querySelector('#media-workflow-retry').hidden`),
    true,
    'completed media exposed retry despite client projection disabling it',
  );
  assert.equal(
    await evaluate(`document.querySelector('#media-retranscribe-btn').hidden`),
    false,
    'completed workbench did not expose force local retranscription',
  );
  assert.equal(
    await evaluate(`document.querySelector('.workbench-right-column > .detail-tabs') !== null`),
    true,
    'desktop detail tabs were not placed at the top of the right content column',
  );
  // Processing details open on request; the status overview lists every result.
  assert.deepEqual(
    await evaluate(`(() => ({
      processingHidden: getComputedStyle(document.querySelector('#media-processing-card')).display === 'none',
      overview: [...document.querySelectorAll('#media-result-overview .overview-label')].map((node) => node.textContent),
    }))()`),
    { processingHidden: true, overview: ['转述摘要', '普通摘要', '章节摘要', '字幕'] },
    'the detail middle column did not keep processing details closed beside its status overview',
  );
  await evaluate(`document.querySelector('#media-processing-toggle').click()`);
  assert.equal(
    await evaluate(`document.querySelector('#media-processing-card').open
      && getComputedStyle(document.querySelector('#media-processing-card')).display !== 'none'
      && document.querySelector('#media-processing-toggle').getAttribute('aria-expanded') === 'true'`),
    true,
    'the 处理信息 button did not open the processing details',
  );
  await evaluate(`document.querySelector('#media-processing-toggle').click()`);
  await evaluate(`document.querySelector('#library-collapse-toggle').click()`);
  assert.equal(
    await evaluate(`getComputedStyle(document.querySelector('#library-page')).display === 'none'
      && document.querySelector('#library-collapse-toggle').getAttribute('aria-pressed') === 'true'`),
    true,
    'the library column did not collapse',
  );
  await evaluate(`document.querySelector('#library-collapse-toggle').click()`);
  assert.equal(
    await evaluate(`(() => {
      const library = document.querySelector('#library-page');
      const detail = document.querySelector('.detail-panel');
      const resizer = document.querySelector('#library-pane-resizer');
      const libraryRect = library.getBoundingClientRect();
      const detailRect = detail.getBoundingClientRect();
      const resizerRect = resizer.getBoundingClientRect();
      return getComputedStyle(library).display !== 'none'
        && libraryRect.width >= 280
        && libraryRect.width <= 380
        && Math.abs(libraryRect.right - resizerRect.left) <= 1
        && Math.abs(resizerRect.right - detailRect.left) <= 1
        && library.querySelector('[data-media-id="${completedMediaId}"]') !== null;
    })()`),
    true,
    'desktop detail view did not retain the library column',
  );
  const paneResizeResult = await evaluate(`(async () => {
      const renderedWidth = async (element, minimum) => {
        const deadline = Date.now() + 10_000;
        while (element.getBoundingClientRect().width < minimum && Date.now() < deadline) {
          await new Promise(requestAnimationFrame);
        }
        return element.getBoundingClientRect().width;
      };
      const library = document.querySelector('#library-page');
      const libraryResizer = document.querySelector('#library-pane-resizer');
      const layout = document.querySelector('.workbench-layout');
      const rightColumn = document.querySelector('.workbench-right-column');
      const workbenchResizer = document.querySelector('#workbench-pane-resizer');
      const narrationLink = document.querySelector('#media-summary-narration-empty > a');
      const initialLibraryWidth = library.getBoundingClientRect().width;
      const libraryDividerX = libraryResizer.getBoundingClientRect().left
        + libraryResizer.getBoundingClientRect().width / 2;
      libraryResizer.dispatchEvent(new MouseEvent('mousedown', {
        bubbles: true,
        button: 0,
        clientX: libraryDividerX,
      }));
      const onlyLibraryResizerActive = libraryResizer.classList.contains('is-resizing')
        && !workbenchResizer.classList.contains('is-resizing');
      const resizerLinesAreThin = libraryResizer.getBoundingClientRect().width === 1
        && workbenchResizer.getBoundingClientRect().width === 1;
      const resizerHitTargetsExtended = getComputedStyle(libraryResizer, '::after').left === '-4px'
        && getComputedStyle(libraryResizer, '::after').right === '-4px';
      window.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, clientX: libraryDividerX + 60 }));
      window.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, clientX: libraryDividerX + 60 }));
      const resizedLibraryWidth = await renderedWidth(library, initialLibraryWidth + 59);
      const initialRightWidth = rightColumn.getBoundingClientRect().width;
      const workbenchDividerX = workbenchResizer.getBoundingClientRect().left
        + workbenchResizer.getBoundingClientRect().width / 2;
      workbenchResizer.dispatchEvent(new MouseEvent('mousedown', {
        bubbles: true,
        button: 0,
        clientX: workbenchDividerX,
      }));
      window.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, clientX: workbenchDividerX - 60 }));
      window.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, clientX: workbenchDividerX - 60 }));
      const resizedRightWidth = await renderedWidth(rightColumn, initialRightWidth + 59);
      const linkStyle = getComputedStyle(narrationLink);
      const layoutRect = layout.getBoundingClientRect();
      const rightRect = rightColumn.getBoundingClientRect();
      const playerColumnRect = document.querySelector('.workbench-left-column').getBoundingClientRect();
      const player = document.querySelector('#workbench-player');
      const playerRect = player.getBoundingClientRect();
      const dimensions = {
        initialLibraryWidth, resizedLibraryWidth, initialRightWidth, resizedRightWidth,
        libraryWidth: document.querySelector('.home-main').style.getPropertyValue('--library-pane-width'),
        rightWidth: layout.style.getPropertyValue('--workbench-right-width'),
        containerWidth: document.querySelector('.home-main').getBoundingClientRect().width,
        layoutWidth: layoutRect.width,
      };
      libraryResizer.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, key: 'Home' }));
      workbenchResizer.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, key: 'Home' }));
      return {
        dimensions,
        libraryResizerVisible: getComputedStyle(libraryResizer).display === 'block',
        onlyLibraryResizerActive,
        resizerLinesAreThin,
        resizerHitTargetsExtended,
        libraryExpanded: resizedLibraryWidth >= initialLibraryWidth + 59,
        rightResizerVisible: getComputedStyle(workbenchResizer).display === 'block',
        rightExpanded: resizedRightWidth >= initialRightWidth + 59,
        rightColumnFits: rightRect.right <= layoutRect.right + 1,
        playerFitsColumn: playerRect.right <= playerColumnRect.right + 1
          && player.scrollWidth <= player.clientWidth,
        linkColor: linkStyle.color,
        linkFont: linkStyle.fontFamily,
        linkBorderColor: linkStyle.borderColor,
      };
    })()`);
  const { dimensions, ...paneResizeStates } = paneResizeResult;
  assert.deepEqual(
    paneResizeStates,
    {
      libraryResizerVisible: true,
      onlyLibraryResizerActive: true,
      resizerLinesAreThin: true,
      resizerHitTargetsExtended: true,
      libraryExpanded: true,
      rightResizerVisible: true,
      rightExpanded: true,
      rightColumnFits: true,
      playerFitsColumn: true,
      linkColor: 'rgb(229, 200, 16)',
      linkFont: 'Arial, sans-serif',
      linkBorderColor: 'rgb(255, 255, 255)',
    },
    `desktop pane resizing and narration link styling did not match the requested behavior: ${JSON.stringify(dimensions)}`,
  );
  // Q&A stays closed until asked for, then fills the bottom of the left column.
  assert.equal(await evaluate(`getComputedStyle(document.querySelector('.media-chat-card')).display`), 'none');
  await evaluate(`document.querySelector('#media-chat-toggle').click()`);
  assert.equal(
    await evaluate(`(() => {
      const chat = document.querySelector('.media-chat-card');
      const chatRect = chat.getBoundingClientRect();
      const messages = chat.querySelector('.media-chat-messages').getBoundingClientRect();
      const form = chat.querySelector('.media-chat-form').getBoundingClientRect();
      return chat?.parentElement?.classList.contains('workbench-left-column')
        && getComputedStyle(chat).display === 'grid'
        && messages.height >= 220
        && Math.abs(form.bottom - (chatRect.bottom - 18)) <= 1
        && !chat.querySelector('.media-chat-context-label, .media-chat-empty');
    })()`),
    true,
    'desktop media chat was not visible at the bottom of the left workbench column',
  );
  for (const [width, height] of [[844, 390], [932, 430]]) {
    await setViewport(width, height);
    await evaluate(`document.querySelector('.detail-tab[data-detail-view="transcript"]').click()`);
    await waitFor(
      `document.querySelector('#workbench-transcript-panel').hidden === false`,
      `${width}x${height} transcript panel did not open`,
    );
    assert.equal(
      await evaluate(`(() => {
        const list = document.querySelector('#workbench-transcript-list');
        return list.children.length > 0 && list.clientHeight > 0;
      })()`),
      true,
      `${width}x${height} transcript rows were clipped to zero height`,
    );
  }
  await setViewport(524, 1266);
  await evaluate(`document.querySelector('.mobile-detail-tab[data-mobile-detail-view="transcript"]').click()`);
  await waitFor(
    `document.querySelector('#workbench-transcript-panel').hidden === false
      && document.querySelector('#workbench-transcript-download').hidden === false`,
    'mobile transcript controls did not render',
  );
  // Chrome for Testing on CI can briefly report the previous viewport's styles, so wait for the phone layout itself.
  await waitFor(
    `(() => {
      const player = document.querySelector('#workbench-player').getBoundingClientRect();
      const actions = document.querySelector('.transcript-action-bar').getBoundingClientRect();
      return player.left <= 1 && innerWidth - player.right <= 1 && actions.height <= 32;
    })()`,
    'mobile detail did not reach the phone layout',
  );
  assert.equal(
    await evaluate(`(() => {
      const player = document.querySelector('.player-card');
      const results = document.querySelector('.workbench-right-column');
      const playerTop = player.getBoundingClientRect().top;
      const expectedScroll = Math.min(120, Math.max(0, results.scrollHeight - results.clientHeight));
      results.scrollTop = expectedScroll;
      const fixed = window.scrollY === 0
        && document.documentElement.scrollHeight === document.documentElement.clientHeight
        && player.getBoundingClientRect().top === playerTop
        && results.scrollTop === expectedScroll;
      results.scrollTop = 0;
      return fixed;
    })()`),
    true,
    'mobile result scrolling moved the pinned player',
  );
  assert.deepEqual(
    await evaluate(`(() => {
      const info = document.querySelector('.media-info-card').getBoundingClientRect();
      const title = document.querySelector('.media-info-card h3').getBoundingClientRect();
      const byline = document.querySelector('.media-byline').getBoundingClientRect();
      const summarize = document.querySelector('#media-summarize-btn');
      const retry = document.querySelector('#media-workflow-retry').getBoundingClientRect();
      const actions = document.querySelector('.transcript-action-bar').getBoundingClientRect();
      const player = document.querySelector('#workbench-player').getBoundingClientRect();
      const share = document.querySelector('#mobile-detail-share').getBoundingClientRect();
      const copyStyle = getComputedStyle(document.querySelector('#workbench-transcript-copy'));
      const downloadStyle = getComputedStyle(document.querySelector('#workbench-transcript-download'));
      return {
        tabBarHidden: getComputedStyle(document.querySelector('.mobile-tab-bar')).display === 'none',
        playerTouchesViewportEdge: player.left <= 1 && innerWidth - player.right <= 1,
        playerMetaHidden: getComputedStyle(document.querySelector('.mobile-player-meta')).display === 'none',
        shareAtViewportEdge: innerWidth - share.right <= 4,
        infoCardCompact: info.height <= 96,
        regenerateInReadingPanel: document.querySelector('#media-summary-panel').contains(summarize)
          && !document.querySelector('.media-info-card').contains(summarize),
        metadataBelowActions: byline.top >= title.bottom,
        retryHiddenWhenUnavailable: retry.width === 0 && retry.height === 0,
        transcriptActionsCompact: actions.height <= 32,
        downloadMatchesCopy: downloadStyle.borderColor === copyStyle.borderColor
          && downloadStyle.backgroundColor === copyStyle.backgroundColor
          && downloadStyle.color === copyStyle.color,
        mediaChatHidden: getComputedStyle(document.querySelector('.media-chat-card')).display === 'none',
      };
    })()`),
    {
      tabBarHidden: true,
      playerTouchesViewportEdge: true,
      playerMetaHidden: true,
      shareAtViewportEdge: true,
      infoCardCompact: true,
      regenerateInReadingPanel: true,
      metadataBelowActions: true,
      retryHiddenWhenUnavailable: true,
      transcriptActionsCompact: true,
      downloadMatchesCopy: true,
      mediaChatHidden: true,
    },
    'mobile detail actions did not match the compact aligned layout',
  );
  // Tablet widths read full width: the list steps aside and 资料库 is one tap back.
  await setViewport(900, 700);
  assert.deepEqual(
    await evaluate(`(() => {
      const visible = (selector) => getComputedStyle(document.querySelector(selector)).display !== 'none';
      const left = document.querySelector('.workbench-left-column').getBoundingClientRect();
      const right = document.querySelector('.workbench-right-column').getBoundingClientRect();
      return {
        list: visible('.library-page'),
        back: visible('#workbench-back'),
        collapse: visible('#library-collapse-toggle'),
        playerToggle: visible('#workbench-player-toggle'),
        sideBySide: left.right <= right.left + 1 && Math.abs(left.top - right.top) <= 1,
      };
    })()`),
    { list: false, back: true, collapse: false, playerToggle: false, sideBySide: true },
    'landscape tablet detail did not put the text beside the video at full width',
  );
  await setViewport(768, 1024);
  assert.deepEqual(
    await evaluate(`(async () => {
      const frames = () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      const panel = document.querySelector('.home-main.media-focused .detail-panel');
      const rect = (selector) => document.querySelector(selector).getBoundingClientRect();
      const toggle = document.querySelector('#workbench-player-toggle');
      const reading = [...document.querySelectorAll('.workbench-right-column > .chatgpt-panel, .workbench-right-column > .transcript-card')]
        .find((element) => !element.hidden);
      const oneScroll = getComputedStyle(document.querySelector('.workbench-right-column')).display === 'contents'
        && panel.scrollHeight > panel.clientHeight + 200
        && reading.getBoundingClientRect().bottom <= rect('.workbench-layout').bottom + 1;
      panel.scrollTop = panel.scrollHeight;
      await frames();
      const pinned = panel.scrollTop > 0
        && Math.abs(rect('.workbench-topbar').top - panel.getBoundingClientRect().top) <= 1
        && Math.abs(rect('.player-card').top - rect('.workbench-topbar').bottom) <= 1
        && rect('#workbench-player').height > 200
        && rect('.workbench-right-column > .detail-tabs').top >= rect('.player-card').bottom - 1;
      toggle.click();
      await frames();
      const folded = rect('#workbench-player').height === 0
        && toggle.getAttribute('aria-expanded') === 'false'
        && toggle.textContent === '展开播放器'
        && rect('.workbench-right-column > .detail-tabs').top >= rect('.workbench-topbar').bottom - 1;
      toggle.click();
      await frames();
      return { oneScroll, pinned, folded, unfolded: rect('#workbench-player').height > 200 };
    })()`),
    { oneScroll: true, pinned: true, folded: true, unfolded: true },
    'portrait tablet detail did not scroll as one page under a pinned, foldable player',
  );
  await evaluate(`document.querySelector('#workbench-back').click()`);
  await waitFor(
    `!document.querySelector('.home-main').classList.contains('media-focused')
      && !new URL(location.href).searchParams.has('media_id')`,
    'tablet back button did not return to the library',
  );
  await setViewport(1507, 1266);

  await evaluate(`document.querySelector('#new-summary-btn').click()`);
  await resetFilters();
  await waitFor(
    `!document.querySelector('#library-page').hidden
      && document.querySelector('[data-media-id="${completedMediaId}"] .media-item-main') !== null`,
    'library did not return before the stable-card check',
  );
  const stableCard = await evaluate(`(() => {
    const card = document.querySelector('[data-media-id="${completedMediaId}"]');
    const button = card.querySelector('.media-item-main');
    window.__stableInboxCard = card;
    button.focus();
    return document.activeElement === button;
  })()`);
  assert.equal(stableCard, true, 'media card could not receive focus');
  await delay(5200);
  assert.equal(
    await evaluate(`window.__stableInboxCard === document.querySelector('[data-media-id="${completedMediaId}"]')
      && document.activeElement === document.querySelector('[data-media-id="${completedMediaId}"] .media-item-main')`),
    true,
    'unchanged polling replaced the media card or destroyed focus',
  );

  await evaluate(`(() => {
    const originalRect = Element.prototype.getBoundingClientRect;
    let menuReads = 0;
    // Reproduce the CI browser returning the previous placement during opening.
    Element.prototype.getBoundingClientRect = function () {
      const rect = originalRect.call(this);
      if (this.matches('.media-menu') && ++menuReads === 2) {
        return new DOMRect(0, 0, rect.width, rect.height);
      }
      return rect;
    };
    try {
      document.querySelector('[data-media-id="${completedMediaId}"] .media-more-btn').click();
    } finally {
      Element.prototype.getBoundingClientRect = originalRect;
    }
  })()`);
  await waitFor(
    `(() => {
      const menu = document.querySelector('.media-menu:not([hidden])');
      if (!menu) return false;
      const bounds = menu.getBoundingClientRect();
      const rail = document.querySelector('.left-rail').getBoundingClientRect();
      return bounds.left >= rail.right && menu.contains(document.elementFromPoint(
        bounds.left + bounds.width / 2, bounds.top + bounds.height / 2,
      ));
    })()`,
    'media inbox menu did not finish positioning and hit testing',
  ).catch(async (error) => {
    const geometry = await evaluate(`(() => {
      const menu = document.querySelector('.media-menu:not([hidden])');
      const button = document.querySelector('[data-media-id="${completedMediaId}"] .media-more-btn');
      const bounds = menu?.getBoundingClientRect();
      const hit = bounds && document.elementFromPoint(
        bounds.left + bounds.width / 2, bounds.top + bounds.height / 2
      );
      return {
        menu: bounds?.toJSON(),
        button: button?.getBoundingClientRect().toJSON(),
        rail: document.querySelector('.left-rail').getBoundingClientRect().toJSON(),
        inlineStyle: menu?.getAttribute('style'),
        viewport: [innerWidth, innerHeight, scrollX, scrollY],
        hit: hit && [hit.tagName, hit.id, hit.className],
      };
    })()`);
    throw new Error(`${error.message}: ${JSON.stringify(geometry)}`);
  });
  const inboxMenu = await evaluate(`(() => {
    const card = document.querySelector('[data-media-id="${completedMediaId}"]');
    const menu = document.querySelector('.media-menu:not([hidden])');
    const button = card.querySelector('.media-more-btn');
    const menuBounds = menu.getBoundingClientRect();
    const buttonBounds = button.getBoundingClientRect();
    const railBounds = document.querySelector('.left-rail').getBoundingClientRect();
    const items = [...menu.querySelectorAll('.media-menu-item')];
    const deleteButton = items.find((item) => item.classList.contains('danger'));
    const result = {
      width: Math.round(menu.getBoundingClientRect().width),
      heading: menu.querySelector('.media-menu-title')?.textContent,
      labels: items.map((item) => item.textContent.trim()),
      labelsStayOnOneLine: items.every((item) => getComputedStyle(item).whiteSpace === 'nowrap'),
      hasDelete: !!deleteButton,
      hasClassification: items.some((item) => item.textContent.includes('分类')),
      hasSections: menu.querySelectorAll('.media-menu-separator').length === 2,
      detailLink: menu.querySelector('a[href*="media_id="]')?.target === '_blank',
      sourceLink: [...menu.querySelectorAll('a')].some(
        (item) => item.textContent.includes('打开原视频') && item.href.startsWith('http')
      ),
      besideButton: menuBounds.left >= buttonBounds.right || menuBounds.right <= buttonBounds.left,
      outsideRail: menuBounds.left >= railBounds.right,
      topmost: menu.contains(document.elementFromPoint(
        menuBounds.left + menuBounds.width / 2,
        menuBounds.top + menuBounds.height / 2,
      )),
      insideViewport: menuBounds.right <= innerWidth && menuBounds.bottom <= innerHeight,
      portal: menu.parentElement === document.body,
      confirmVisible: false,
    };
    if (deleteButton) {
      deleteButton.click();
      result.confirmVisible = menu.querySelector('.media-confirm-row')?.hidden === false;
      menu.querySelector('.media-confirm-cancel')?.click();
    }
    return result;
  })()`);
  assert.deepEqual(
    inboxMenu,
    {
      width: 248,
      heading: '操作',
      labels: ['新窗口打开详情', '打开原视频', '重新生成转述摘要', '删除'],
      labelsStayOnOneLine: true,
      hasDelete: true,
      hasClassification: false,
      hasSections: true,
      detailLink: true,
      sourceLink: true,
      besideButton: true,
      outsideRail: true,
      topmost: true,
      insideViewport: true,
      portal: true,
      confirmVisible: true,
    },
    'media inbox menu is clipped or missing its confirmed delete action',
  );
  await evaluate(`document.querySelector('#settings-nav-btn').click()`);
  await waitFor(
    `document.querySelector('#settings-page').hidden === false
      && document.querySelector('#media-detail-panel').hidden === true
      && document.querySelector('.media-section').hidden === false
      && document.querySelectorAll('#media-inbox-list [data-media-id]').length >= 3`,
    'settings page still exposes media detail',
  );
  await evaluate(`document.querySelector('#settings-tab-llm').click()`);
  await waitFor(
    `document.querySelector('#settings-analysis-retelling-enabled').checked
      && document.querySelector('[id^="settings-analysis-classification-"]') === null
      && document.querySelector('#settings-analysis-summary-model').value === 'test-analysis-model'`,
    'summary settings did not hide classification and retain the shared summary engine',
  );
  assert.deepEqual(
    await evaluate(`(() => {
      const url = new URL(location.href);
      return [
        url.searchParams.get('page'),
        url.searchParams.get('tab'),
        document.querySelectorAll('.rail-nav .active').length,
      ];
    })()`),
    ['settings', 'llm', 1],
  );
  assert.equal(
    await evaluate(`document.querySelector('#settings-analysis-summary-model').tagName === 'SELECT'
      && [...document.querySelector('#settings-analysis-summary-model').options]
        .some((option) => option.value === 'test-analysis-model')`),
    true,
    'analysis models are not provider-managed select options',
  );
  await evaluate(`document.querySelector('#settings-tab-integrations').click()`);
  assert.equal(
    await evaluate(`document.querySelector('#settings-panel-integrations').hidden === false
      && document.querySelector('#settings-page-actions').hidden === true
      && document.querySelectorAll('#settings-integrations-title').length === 1`),
    true,
    'integration guidance is not isolated to its settings page',
  );
  await evaluate(`document.querySelector('#settings-tab-llm').click()`);
  await evaluate(`document.querySelector('#settings-analysis-provider-new').click()`);
  await evaluate(`(() => {
    document.querySelector('#settings-analysis-provider-id').value = 'browser_openai';
    document.querySelector('#settings-analysis-provider-platform').value = 'cloud_api';
    document.querySelector('#settings-analysis-provider-endpoint').value = 'https://api.openai.com/v1/chat/completions';
    document.querySelector('#settings-analysis-provider-api-key').value = 'sk-browser-secret-one';
    document.querySelector('#settings-analysis-provider-api-key-env').value = 'sk-placeholder-not-a-real-key';
    document.querySelector('#settings-analysis-provider-models').value = 'gpt-5-mini';
    document.querySelector('#settings-analysis-provider-save').click();
    return true;
  })()`);
  await waitFor(
    `document.querySelector('#settings-status').textContent.includes('不要填写实际 API Key')
      && document.querySelector('#settings-analysis-provider-form').hidden === false`,
    'provider form did not explain that api_key_env requires an environment variable name',
  );
  assert.equal(
    await evaluate(`fetch('/api/settings', { cache: 'no-store' })
      .then((response) => response.json())
      .then((settings) => settings.analysis.providers.browser_openai === undefined)`),
    true,
    'invalid provider credential field reached persisted settings',
  );
  await evaluate(`(() => {
    document.querySelector('#settings-analysis-provider-api-key-env').value = '';
    document.querySelector('#settings-analysis-provider-save').click();
    return true;
  })()`);
  await waitFor(
    `(async () => {
      const settings = await fetch('/api/settings', { cache: 'no-store' }).then((response) => response.json());
      const provider = settings.analysis.providers.browser_openai;
      return provider?.api_key_configured === true
        && provider.api_key === undefined
        && provider.api_key_secret_ref === undefined
        && settings.analysis.classification.model === 'test-analysis-model'
        && document.querySelector('#settings-analysis-provider-form').hidden;
    })()`,
    'saving an analysis provider did not store its API Key through SecretStore',
  );
  assert.equal(
    await evaluate(`getComputedStyle(document.querySelector('#settings-analysis-provider-form')).display`),
    'none',
    'hidden provider editor still occupies settings layout',
  );
  await evaluate(`(() => {
    const row = [...document.querySelectorAll('#settings-analysis-provider-list .rss-item')]
      .find((item) => item.textContent.includes('browser_openai'));
    [...row.querySelectorAll('button')].find((button) => button.textContent === '编辑').click();
    return true;
  })()`);
  assert.deepEqual(
    await evaluate(`[
      document.querySelector('#settings-analysis-provider-api-key').type,
      document.querySelector('#settings-analysis-provider-api-key').value,
      document.querySelector('#settings-analysis-provider-api-key-status').textContent,
      document.querySelector('#settings-analysis-provider-advanced').open,
    ]`),
    ['password', '', '密钥已配置；留空保持原密钥', false],
    'editing an analysis provider exposed its API Key or ordinary advanced settings',
  );
  await evaluate(`document.querySelector('#settings-analysis-provider-save').click()`);
  await waitFor(
    `(async () => (await fetch('/api/settings', { cache: 'no-store' }).then((response) => response.json()))
      .analysis.providers.browser_openai?.api_key_configured === true
      && document.querySelector('#settings-analysis-provider-form').hidden)()`,
    'blank API Key did not preserve the existing secret',
  );
  await evaluate(`(() => {
    const row = [...document.querySelectorAll('#settings-analysis-provider-list .rss-item')]
      .find((item) => item.textContent.includes('browser_openai'));
    [...row.querySelectorAll('button')].find((button) => button.textContent === '编辑').click();
    document.querySelector('#settings-analysis-provider-api-key-clear').click();
    document.querySelector('#settings-analysis-provider-save').click();
    return true;
  })()`);
  await waitFor(
    `(async () => {
      const settings = await fetch('/api/settings', { cache: 'no-store' }).then((response) => response.json());
      return settings.analysis.providers.browser_openai?.api_key_configured === false
        && document.querySelector('#settings-analysis-provider-form').hidden;
    })()`,
    'clear API Key did not remove the provider secret',
  );
  await evaluate(`(() => {
    const row = [...document.querySelectorAll('#settings-analysis-provider-list .rss-item')]
      .find((item) => item.textContent.includes('browser_openai'));
    [...row.querySelectorAll('button')].find((button) => button.textContent === '编辑').click();
    document.querySelector('#settings-analysis-provider-api-key').value = 'sk-browser-secret-two';
    document.querySelector('#settings-analysis-provider-save').click();
    return true;
  })()`);
  await waitFor(
    `(async () => (await fetch('/api/settings', { cache: 'no-store' }).then((response) => response.json()))
      .analysis.providers.browser_openai?.api_key_configured === true
      && document.querySelector('#settings-analysis-provider-form').hidden)()`,
    'replacing the cleared provider secret failed',
  );
  await evaluate(`(() => {
    window.confirm = (message) => {
      window.__providerDeleteConfirmation = message;
      return true;
    };
    const row = [...document.querySelectorAll('#settings-analysis-provider-list .rss-item')]
      .find((item) => item.textContent.includes('browser_openai'));
    [...row.querySelectorAll('button')].find((button) => button.textContent === '删除').click();
    return true;
  })()`);
  await waitFor(
    `(async () => {
      const settings = await fetch('/api/settings', { cache: 'no-store' }).then((response) => response.json());
      return settings.analysis.providers.browser_openai === undefined
        && !document.querySelector('#settings-analysis-provider-list').textContent.includes('browser_openai');
    })()`,
    'provider delete did not persist',
  );
  assert.equal(
    await evaluate(`window.__providerDeleteConfirmation.includes('browser_openai')
      && window.__providerDeleteConfirmation.includes('SecretStore')`),
    true,
    'provider delete confirmation did not identify the provider and secret deletion',
  );

  await evaluate(`document.querySelector('#new-summary-btn').click()`);
  await resetFilters();
  const disposableIds = await evaluate(`Promise.all([
    'https://youtu.be/browser-bulk-delete-one',
    'https://youtu.be/browser-bulk-delete-two',
  ].map((url) => fetch('/api/media', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      url,
      metadata: { creator: 'Disposable Creator' },
    }),
  }).then((response) => response.json())))
    .then((items) => items.map((item) => item.media.media_id))`);
  await waitFor(
    `${JSON.stringify(disposableIds)}.every((mediaId) => document.querySelector('[data-media-id="' + mediaId + '"]'))`,
    'disposable media did not appear in the inbox',
  );
  await evaluate(`(() => {
    const filter = document.querySelector('#media-filter-creator');
    filter.value = 'Disposable Creator';
    filter.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  })()`);
  await waitFor(
    `document.querySelectorAll('#media-inbox-list [data-media-id]').length === 2`,
    'bulk-delete filter did not isolate disposable media',
  );
  await evaluate(`document.querySelector('#media-bulk-toggle').click()`);
  assert.equal(
    await evaluate(`document.querySelectorAll('#media-inbox-list .media-select-control input').length`),
    2,
    'bulk mode did not expose media checkboxes',
  );
  assert.deepEqual(
    await evaluate(`(() => {
      const before = location.href;
      document.querySelector('#media-inbox-list .media-item-main').click();
      return {
        stayed: location.href === before,
        count: document.querySelector('#media-bulk-count').textContent,
      };
    })()`),
    { stayed: true, count: '1' },
    'bulk-mode row click opened detail instead of selecting the media',
  );
  await evaluate(`document.querySelector('#media-bulk-select-all').click()`);
  assert.equal(await evaluate(`document.querySelector('#media-bulk-count').textContent`), '2');
  await evaluate(`(() => {
    window.confirm = () => true;
    document.querySelector('#media-bulk-delete').click();
    return true;
  })()`);
  await waitFor(
    `(async () => {
      const inbox = await fetch('/api/media', { cache: 'no-store' }).then((response) => response.json());
      return ${JSON.stringify(disposableIds)}.every(
        (mediaId) => !inbox.media.some((media) => media.media_id === mediaId)
      ) && ${JSON.stringify(disposableIds)}.every(
        (mediaId) => !document.querySelector('[data-media-id="' + mediaId + '"]')
      ) && document.querySelector('#home-status').textContent === '';
    })()`,
    'bulk delete did not remove all selected media',
  );

  await resetFilters();
  await evaluate(`document.querySelector('[data-media-id="${summaryFailedMediaId}"] .media-item-main').click()`);
  await waitFor(
    `document.querySelector('#media-complete-btn').hidden === false`,
    'media without a summary did not expose the complete action',
  );
  assert.equal(
    await evaluate(`document.querySelector('#media-complete-btn').textContent.trim()`),
    '完成并下一条',
    'complete action did not describe its next-item behavior',
  );
  await evaluate(`document.querySelector('#media-complete-btn').click()`);
  await waitFor(
    `(async () => {
      const inbox = await fetch('/api/media', { cache: 'no-store' }).then((response) => response.json());
      return new URL(location.href).searchParams.get('media_id') === ${JSON.stringify(failedMediaId)}
        && document.querySelector('[data-media-id="${failedMediaId}"]')?.classList.contains('active')
        && document.querySelector('#workbench-open-source').textContent === 'Browser-driven media'
        && !document.querySelector('[data-media-id="${summaryFailedMediaId}"]')
        && inbox.media.find((media) => media.media_id === ${JSON.stringify(summaryFailedMediaId)})?.completed_at;
    })()`,
    'complete-and-next did not persist completion and open the next incomplete media',
  );
  await evaluate(`document.querySelector('#media-complete-btn').click()`);
  await waitFor(
    `(async () => {
      const inbox = await fetch('/api/media', { cache: 'no-store' }).then((response) => response.json());
      return new URL(location.href).searchParams.get('media_id') === ${JSON.stringify(completedMediaId)}
        && document.querySelector('[data-media-id="${completedMediaId}"]')?.classList.contains('active')
        && inbox.media.find((media) => media.media_id === ${JSON.stringify(failedMediaId)})?.completed_at;
    })()`,
    'consecutive completion did not open the next incomplete media',
  );
  await evaluate(`document.querySelector('#media-complete-btn').click()`);
  await waitFor(
    `(async () => {
      const inbox = await fetch('/api/media', { cache: 'no-store' }).then((response) => response.json());
      return document.querySelector('#library-page').hidden === false
        && document.querySelectorAll('#media-inbox-list [data-media-id]').length === 0
        && new URL(location.href).searchParams.get('media_id') === null
        && document.querySelector('.toast')?.textContent === '当前列表已处理完'
        && inbox.media.find((media) => media.media_id === ${JSON.stringify(completedMediaId)})?.completed_at;
    })()`,
    'completing the last media did not return to the finished library state',
  );
  await evaluate(`document.querySelector('[data-media-completion="completed"]').click()`);
  await waitFor(
    `document.querySelector('[data-media-id="${summaryFailedMediaId}"]')
      && getComputedStyle(document.querySelector('.media-inbox-toolbar')).display === 'flex'`,
    'completed filter did not expose completed media and its batch controls',
  );
  assert.deepEqual(
    await evaluate(`(() => {
      const chip = document.querySelector('[data-media-id="${summaryFailedMediaId}"] .media-card-status');
      return {
        repeatsCompletedFilter: chip.textContent === '已完成',
        showsProcessing: chip.classList.contains('status-processing')
          && !chip.closest('.media-card-statuses').hidden,
      };
    })()`),
    { repeatsCompletedFilter: false, showsProcessing: true },
    'completed media chip did not show its remaining processing state',
  );
  await evaluate(`document.querySelector('#media-bulk-toggle').click()`);
  assert.equal(
    await evaluate(`document.querySelectorAll('#media-inbox-list .media-select-control input').length`),
    3,
    'completed filter did not expose its batch-delete selection control',
  );
  await evaluate(`document.querySelector('#media-bulk-cancel').click()`);

}

const scenarioRunners = {
  'creator-subscription': runCreatorSubscriptionJourney,
  'media-inbox': runMediaInboxJourney,
};

try {
  socket = await connectDevtools(await devtoolsUrl(browserProcess));
  const send = cdpClient(socket);
  const { targetId } = await send('Target.createTarget', { url: 'about:blank' });
  const { sessionId } = await send('Target.attachToTarget', { targetId, flatten: true });
  await send('Page.enable', {}, sessionId);
  await send('Page.addScriptToEvaluateOnNewDocument', {
    source: `(() => {
      const originalFetch = window.fetch.bind(window);
      window.__mediaGetCount = 0;
      window.fetch = (input, init) => {
        const url = typeof input === 'string' ? input : input.url;
        const method = String(init?.method || input?.method || 'GET').toUpperCase();
        const isInbox = new URL(url, window.location.href).pathname === '/api/media';
        if (isInbox && method === 'GET') {
          window.__mediaGetCount += 1;
          return new Promise((resolve) => setTimeout(resolve, 300))
            .then(() => originalFetch(input, init));
        }
        return originalFetch(input, init);
      };
    })();`,
  }, sessionId);

  const evaluate = async (expression) => {
    const result = await send('Runtime.evaluate', {
      expression,
      awaitPromise: true,
      returnByValue: true,
    }, sessionId);
    if (result.exceptionDetails) {
      throw new Error(result.exceptionDetails.text || 'browser evaluation failed');
    }
    return result.result.value;
  };
  const setViewport = async (width, height) => {
    await send('Emulation.setDeviceMetricsOverride', {
      width,
      height,
      deviceScaleFactor: 1,
      mobile: false,
    }, sessionId);
    await waitFor(
      `innerWidth === ${width} && innerHeight === ${height}`,
      `viewport did not reach ${width}x${height}`,
    );
    // Let the resized viewport render before subsequent UI actions.
    await evaluate(`new Promise((resolve) => requestAnimationFrame(
      () => requestAnimationFrame(resolve)
    ))`);
  };
  const setTouch = (enabled) => send(
    'Emulation.setTouchEmulationEnabled',
    enabled ? { enabled, maxTouchPoints: 5 } : { enabled },
    sessionId,
  );
  const waitFor = async (expression, message) => {
    const deadline = Date.now() + 10_000;
    while (Date.now() < deadline) {
      if (await evaluate(expression)) return;
      await delay(50);
    }
    throw new Error(message);
  };

  await send('Page.navigate', { url: options.baseUrl }, sessionId);
  await scenarioRunners[options.scenario]({ evaluate, waitFor, setViewport, setTouch }, options);
} finally {
  await stopBrowser(browserProcess, profileDir, socket);
}
