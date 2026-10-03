import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import path from 'node:path';
import { readFileSync } from 'node:fs';

const page = readFileSync('src/sovoice/web/static/voice-studio.html', 'utf8');
for (const requiredControl of [
  'voice-design-form',
  'voice-design-batches',
  'voice-clone-source-type',
  'voice-clone-source-value',
  'voice-clone-evidence-kind',
  'voice-clone-evidence-file',
  'voice-speaker-selections',
  'voice-profile-delete',
  'voice-mobile-nav',
]) {
  assert.match(page, new RegExp(`id="${requiredControl}"`));
}
assert.match(page, /<option value="mixed">中英混排<\/option>/);
assert.doesNotMatch(page, /voice-clone-target-segments/);
assert.doesNotMatch(page, /voice-clone-target-speaker/);
assert.doesNotMatch(page, /voice-clone-speaker-count/);
assert.match(page, /自动识别说话人/);
assert.match(page, /id="voice-clone-expires-at" type="date"/);
assert.match(page, /id="voice-dictionary-entries"[^>]*hidden/);
assert.match(page, /class="active" href="\/voice-studio" aria-current="page"/);

class Element {
  constructor() {
    this._innerHTML = '';
    this.options = [];
    this.value = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.dataset = {};
    this.listeners = new Map();
    this.seedInputs = [];
  }
  set innerHTML(value) {
    this._innerHTML = value;
    const hadOptions = this.options.length > 0;
    this.options = [...value.matchAll(/<option value="([^"]*)"/g)].map((match) => ({ value: match[1] }));
    // Mirror a real <select>: replacing the options resets the selection.
    if (hadOptions || this.options.length > 0) this.value = this.options[0]?.value ?? '';
    this.seedInputs = [...value.matchAll(/data-segment-seed="([^"]*)" value="([^"]*)"/g)].map((match) => {
      const input = new Element();
      input.dataset.segmentSeed = match[1];
      input.value = input.defaultValue = match[2];
      input.details = { open: false };
      input.parent = this;
      return input;
    });
  }
  get innerHTML() { return this._innerHTML; }
  addEventListener(name, listener) { this.listeners.set(name, listener); }
  click() {}
  querySelectorAll(selector) { return selector === '[data-segment-seed]' ? this.seedInputs : []; }
  closest(selector) { return selector === 'details' ? this.details : null; }
  focus() { document.activeElement = this; }
  replaceWith(previous) {
    this.parent.seedInputs[this.parent.seedInputs.indexOf(this)] = previous;
    previous.details = this.details;
    previous.parent = this.parent;
  }
}

const script = path.resolve('src/sovoice/web/static/voice-studio.js');
let scenarioId = 0;

async function loadScenario(init = {}) {
  const state = {
    status: init.status ?? 'queued',
    error: null,
    profiles: init.profiles ?? null,
  };
  const requests = [];
  const requestBodies = [];
  const elements = new Map();
  const element = (selector) => {
    const seed = selector.match(/^\[data-segment-seed="([^"]*)"\]$/);
    if (seed) {
      const input = elements.get('#voice-generations')?.seedInputs.find((item) => item.dataset.segmentSeed === seed[1]);
      if (input) return input;
    }
    if (!elements.has(selector)) elements.set(selector, new Element());
    return elements.get(selector);
  };
  globalThis.document = {
    querySelector: element,
    querySelectorAll: () => [],
    createElement: () => new Element(),
  };
  globalThis.CSS = { escape: (value) => String(value) };

  const windowListeners = new Map();
  globalThis.window = globalThis;
  window.addEventListener = (name, listener) => windowListeners.set(name, listener);
  delete window.__sovoiceVoiceStudioPolling;

  globalThis.fetch = async (requestPath, options = {}) => {
    requests.push(requestPath);
    if (options.body) requestBodies.push({ path: requestPath, body: JSON.parse(options.body) });
    let payload;
    if (requestPath === '/api/voice/generations/g1/segments/0/candidates' && options.method === 'POST') {
      payload = { candidate: { candidate_id: 'candidate-1', status: 'queued' } };
    } else if (requestPath === '/api/voice/profiles/profile-1/speaker-selection' && options.method === 'POST') {
      payload = { profile: { profile_id: 'profile-1', status: 'queued' } };
    } else if (requestPath === '/api/voice/profiles/p1' && options.method === 'DELETE') {
      payload = { deleted: true };
    } else if (requestPath === '/api/voice/profiles' && options.method !== 'POST') {
      payload = { profiles: state.profiles ?? [{ profile_id: 'p1', display_name: 'Voice', status: 'ready' }] };
    } else if (requestPath === '/api/voice/generation-catalog') {
      payload = {
        catalog: {
          language_modes: [{ id: 'auto', label: 'Auto' }],
          styles: [{ id: 'neutral', label: 'Neutral' }],
          speeds: [{ id: 'normal', label: 'Normal' }],
          defaults: { language_mode: 'auto', style: 'neutral', speed: 'normal' },
        },
      };
    } else if (requestPath === '/api/voice/pronunciation-dictionary') {
      payload = {
        dictionary: {
          revision: '2',
          entries: [{ written: 'SoVoice', spoken: '搜沃伊斯', language: 'zh' }],
        },
      };
    } else if (requestPath === '/api/voice/design-batches') {
      payload = options.method === 'POST'
        ? { batch: { batch_id: 'design-1', status: 'queued' } }
        : { batches: [] };
    } else if (requestPath === '/api/voice/generation-previews') {
      payload = {
        preview: {
          spoken_text: 'Keep 2026-02-30',
          detected_language: 'en',
          language_verified: true,
          normalization_warnings: [{
            code: 'invalid_date',
            text: '2026-02-30',
            message: 'Cannot safely expand <date>',
          }],
        },
      };
    } else if (requestPath === '/api/voice/authorizations') {
      payload = { authorization: { authorization_id: 'auth-1' } };
    } else if (requestPath === '/api/voice/profiles') {
      payload = { profile: { profile_id: 'profile-1', status: 'queued' } };
    } else if (requestPath === '/api/voice/generations') {
      const generation = {
          generation_id: 'g1',
          status: state.status,
          master: state.status === 'completed' ? { path: 'master.wav' } : null,
          error: state.error,
          snapshot: {
            original_text: 'Hello',
            voice_profile: { display_name: 'Voice' },
            style: { preset: 'neutral' },
            speed: { preset: 'normal' },
          },
        };
      payload = { generations: [generation] };
    } else if (requestPath === '/api/voice/generations/g1') {
      payload = {
        generation: {
          generation_id: 'g1',
          status: 'completed',
          master: { path: 'master.wav' },
          error: null,
          snapshot: {
            original_text: 'Hello',
            spoken_text: 'Hello',
            voice_profile: { display_name: 'Voice' },
            style: { preset: 'neutral' },
            speed: { preset: 'normal' },
          },
          segments: [{ segment_index: 0, spoken_range: [0, 5], seed: 4, candidates: init.candidates ?? [] }],
        },
      };
    } else {
      throw new Error(`unexpected fetch ${requestPath}`);
    }
    return { ok: true, json: async () => payload };
  };

  let nextTimer = 1;
  const timers = new Map();
  globalThis.setTimeout = (callback) => {
    const id = nextTimer++;
    timers.set(id, callback);
    return id;
  };
  globalThis.clearTimeout = (id) => timers.delete(id);

  scenarioId += 1;
  await import(`${pathToFileURL(script).href}?ui-test=${scenarioId}`);
  await new Promise((resolve) => setImmediate(resolve));
  return { element, state, timers, windowListeners, requests, requestBodies };
}

async function runPoll(scenario) {
  const poll = [...scenario.timers.values()][0];
  scenario.timers.clear();
  await poll();
  await new Promise((resolve) => setImmediate(resolve));
}

const completed = await loadScenario();
assert.match(completed.element('#voice-dictionary-entries').value, /SoVoice/);
assert.match(completed.element('#voice-dictionary-status').textContent, /版本 2/);
completed.element('#voice-dictionary-entries').value = '[]';
await completed.element('#voice-dictionary-save').listeners.get('click')();
assert.equal(completed.requests.at(-1), '/api/voice/pronunciation-dictionary');
completed.element('#voice-text').value = 'Keep 2026-02-30';
completed.element('#voice-language-mode').value = 'en';
await completed.element('#voice-preview').listeners.get('click')();
assert.match(completed.element('#voice-normalization-warnings').innerHTML, /invalid_date/);
assert.match(completed.element('#voice-normalization-warnings').innerHTML, /2026-02-30/);
assert.match(completed.element('#voice-normalization-warnings').innerHTML, /Cannot safely expand &lt;date&gt;/);
assert.equal(completed.timers.size, 1, 'queued generation starts exactly one poll timer');
assert.equal('__sovoiceVoiceStudioPolling' in window, false, 'polling stays internal');
completed.state.status = 'completed';
completed.requests.length = 0;
await runPoll(completed);
assert.deepEqual(completed.requests, [
  '/api/voice/generations',
  '/api/voice/generations/g1',
], 'poll refreshes the dynamic generation and its completed segment detail');
assert.equal(completed.timers.size, 0, 'completed generation stops polling');
assert.match(completed.element('#voice-generations').innerHTML, /<audio controls/);
assert.match(completed.element('#voice-generations').innerHTML, /生成新候选/);
completed.element('[data-segment-seed="g1:0"]').value = '5';
await completed.element('#voice-generations').listeners.get('click')({
  target: {
    closest: () => ({
      dataset: { segmentAction: 'create', generationId: 'g1', segmentIndex: '0' },
    }),
  },
});
const segmentRequest = completed.requestBodies.find((item) => item.path.endsWith('/segments/0/candidates'));
assert.deepEqual(segmentRequest.body, { seed: 5 });
assert.equal(completed.element('#voice-status').textContent, '');

const cloning = await loadScenario();
cloning.element('#voice-clone-subject-kind').value = 'third_party';
cloning.element('#voice-clone-evidence-kind').value = 'license_url';
cloning.element('#voice-clone-subject-kind').listeners.get('change')();
assert.equal(cloning.element('#voice-clone-evidence-url').hidden, false);
cloning.element('#voice-clone-owner').value = 'Authorized speaker';
cloning.element('#voice-clone-rights-basis').value = 'written permission';
cloning.element('#voice-clone-purpose').value = 'narration';
cloning.element('#voice-clone-expires-at').value = '2027-07-13T00:00:00+08:00';
cloning.element('#voice-clone-evidence-url').value = 'https://example.test/license';
cloning.element('#voice-clone-display-name').value = 'Authorized voice';
cloning.element('#voice-clone-source-type').value = 'download_url';
cloning.element('#voice-clone-source-value').value = 'https://example.test/voice.wav';
await cloning.element('#voice-clone-form').listeners.get('submit')({ preventDefault() {} });
assert.deepEqual(cloning.requestBodies.map((item) => item.path), [
  '/api/voice/authorizations',
  '/api/voice/profiles',
]);
assert.equal(cloning.requestBodies[0].body.evidence.kind, 'license_url');
assert.equal(cloning.requestBodies[1].body.authorization_id, 'auth-1');
assert.deepEqual(cloning.requestBodies[1].body.source, {
  type: 'download_url',
  url: 'https://example.test/voice.wav',
});
assert.equal('speaker' in cloning.requestBodies[1].body, false);
assert.equal(cloning.element('#voice-clone-status').textContent, '');
await cloning.element('#voice-speaker-selections').listeners.get('click')({
  target: {
    closest: () => ({
      dataset: { speakerProfile: 'profile-1', speakerCandidate: 'speaker-2' },
    }),
  },
});
assert.deepEqual(cloning.requestBodies.at(-1), {
  path: '/api/voice/profiles/profile-1/speaker-selection',
  body: { candidate_id: 'speaker-2' },
});
assert.equal(cloning.element('#voice-clone-status').textContent, '');

const designing = await loadScenario();
designing.element('#voice-design-description').value = '温暖、清晰且沉稳的女声';
designing.element('#voice-design-tags').value = '温暖, 清晰';
designing.element('#voice-design-language').value = 'zh';
await designing.element('#voice-design-form').listeners.get('submit')({ preventDefault() {} });
const designRequest = designing.requestBodies.find((item) => item.path === '/api/voice/design-batches');
assert.deepEqual(designRequest.body, {
  description: '温暖、清晰且沉稳的女声',
  tags: ['温暖', '清晰'],
  language: 'zh',
});
assert.equal(designing.element('#voice-design-status').textContent, '');

const deletingProfile = await loadScenario();
deletingProfile.element('#voice-profile-delete-target').value = 'p1';
deletingProfile.element('#voice-profile-delete-confirm').checked = true;
await deletingProfile.element('#voice-profile-delete').listeners.get('click')();
assert.ok(deletingProfile.requests.includes('/api/voice/profiles/p1'));
assert.equal(deletingProfile.element('#voice-profile-status').textContent, '');

const pollingProfiles = await loadScenario({
  status: 'completed',
  profiles: [
    { profile_id: 'p1', display_name: 'Voice A', status: 'ready' },
    { profile_id: 'p2', display_name: 'Voice B', status: 'processing' },
  ],
});
const pollingDeleteTarget = pollingProfiles.element('#voice-profile-delete-target');
assert.deepEqual(pollingDeleteTarget.options.map((option) => option.value), ['p1', 'p2']);
assert.equal(pollingDeleteTarget.value, 'p1', 'a rebuilt select starts on its first option');
pollingDeleteTarget.value = 'p2';
assert.equal(pollingProfiles.timers.size, 1, 'processing profile schedules exactly one profile poll');
pollingProfiles.state.profiles = [
  { profile_id: 'p1', display_name: 'Voice A', status: 'ready' },
  { profile_id: 'p2', display_name: 'Voice B', status: 'queued' },
];
await runPoll(pollingProfiles);
assert.equal(
  pollingDeleteTarget.value,
  'p2',
  'polling rebuilds the options without stealing the chosen delete target',
);
assert.equal(pollingProfiles.timers.size, 1, 'pending profile keeps polling');

const failed = await loadScenario();
failed.state.status = 'failed';
failed.state.error = { code: 'voice_generation_failed', message: 'Model failed' };
failed.requests.length = 0;
await runPoll(failed);
assert.deepEqual(failed.requests, ['/api/voice/generations'], 'failed poll avoids static catalog/profile requests');
assert.equal(failed.timers.size, 0, 'failed generation stops polling');
assert.match(failed.element('#voice-generations').innerHTML, /role="alert"/);
assert.match(failed.element('#voice-generations').innerHTML, /请在下方重试或重新生成/);
assert.doesNotMatch(failed.element('#voice-generations').innerHTML, /Model failed/);

const editingSeed = await loadScenario({ status: 'completed', candidates: [{ candidate_id: 'pending', status: 'queued' }] });
const seedInput = editingSeed.element('[data-segment-seed="g1:0"]');
seedInput.value = '12345';
seedInput.closest('details').open = true;
seedInput.focus();
await runPoll(editingSeed);
const retainedSeed = editingSeed.element('[data-segment-seed="g1:0"]');
assert.equal(retainedSeed.value, '12345', 'polling must retain the unsubmitted segment seed');
assert.equal(retainedSeed.closest('details').open, true, 'polling must keep the segment editor expanded');
assert.equal(document.activeElement, retainedSeed, 'polling must retain the active seed editor');

const dirtyGeneration = await loadScenario();
dirtyGeneration.element('#voice-form').listeners.get('input')();
dirtyGeneration.element('#voice-generations').listeners.get('input')();
dirtyGeneration.element('[data-segment-seed="g1:0"]').value = '6';
await dirtyGeneration.element('#voice-generations').listeners.get('click')({
  target: {
    closest: () => ({
      dataset: { segmentAction: 'create', generationId: 'g1', segmentIndex: '0' },
    }),
  },
});
let preventedDirtyGenerationUnload = false;
dirtyGeneration.windowListeners.get('beforeunload')({
  preventDefault() { preventedDirtyGenerationUnload = true; },
  returnValue: null,
});
assert.equal(
  preventedDirtyGenerationUnload,
  true,
  'saving a segment revision does not clear unsaved generation form changes',
);

const dirtyDictionary = await loadScenario();
dirtyDictionary.element('#voice-dictionary-add').listeners.get('click')();
let preventedDirtyDictionaryUnload = false;
dirtyDictionary.windowListeners.get('beforeunload')({
  preventDefault() { preventedDirtyDictionaryUnload = true; },
  returnValue: null,
});
assert.equal(preventedDirtyDictionaryUnload, true, 'adding a dictionary row marks it unsaved');

const unloading = await loadScenario();
assert.equal(unloading.timers.size, 1);
unloading.windowListeners.get('beforeunload')();
assert.equal(unloading.timers.size, 0, 'unloading clears the pending poll timer');
