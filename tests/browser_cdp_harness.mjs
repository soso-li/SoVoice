import { spawn } from 'node:child_process';
import { existsSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const BROWSER_CANDIDATES = [
  process.env.SOVOICE_TEST_BROWSER,
  '/Applications/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing',
  '/Applications/Chromium.app/Contents/MacOS/Chromium',
  '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  '/usr/bin/google-chrome',
  '/usr/bin/chromium',
  '/usr/bin/chromium-browser',
];

export const delay = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));

export function launchBrowser(profilePrefix, extraArguments = []) {
  const browserPath = BROWSER_CANDIDATES.find(
    (candidate) => candidate && existsSync(candidate),
  );
  if (!browserPath) throw new Error('Chrome or Chromium is required for browser tests');
  const profileDir = mkdtempSync(join(tmpdir(), profilePrefix));
  const browserProcess = spawn(browserPath, [
    ...extraArguments,
    '--disable-gpu',
    '--no-first-run',
    '--no-default-browser-check',
    '--remote-debugging-port=0',
    `--user-data-dir=${profileDir}`,
    'about:blank',
  ], { stdio: ['ignore', 'ignore', 'pipe'] });
  return { browserProcess, profileDir };
}

export function devtoolsUrl(browserProcess) {
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(new Error('browser did not expose DevTools')), 10_000);
    let stderr = '';
    browserProcess.stderr.setEncoding('utf8');
    browserProcess.stderr.on('data', (chunk) => {
      stderr += chunk;
      const match = stderr.match(/DevTools listening on (ws:\/\/\S+)/);
      if (!match) return;
      clearTimeout(timeout);
      resolve(match[1]);
    });
    browserProcess.once('exit', (code) => {
      clearTimeout(timeout);
      reject(new Error(`browser exited before DevTools was ready (${code})`));
    });
  });
}

export function connectDevtools(url) {
  return new Promise((resolve, reject) => {
    const socket = new WebSocket(url);
    socket.addEventListener('open', () => resolve(socket), { once: true });
    socket.addEventListener(
      'error',
      () => reject(new Error('failed to connect to DevTools')),
      { once: true },
    );
  });
}

export function cdpClient(socket) {
  let nextId = 1;
  const pending = new Map();
  const eventListeners = new Set();
  socket.addEventListener('message', (event) => {
    const message = JSON.parse(String(event.data));
    if (!message.id) {
      for (const listener of eventListeners) listener(message);
      return;
    }
    if (!pending.has(message.id)) return;
    const { resolve, reject } = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) reject(new Error(message.error.message));
    else resolve(message.result);
  });
  const send = (method, params = {}, sessionId = undefined) => new Promise((resolve, reject) => {
    const id = nextId;
    nextId += 1;
    pending.set(id, { resolve, reject });
    socket.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
  });
  send.onEvent = (listener) => {
    eventListeners.add(listener);
    return () => eventListeners.delete(listener);
  };
  return send;
}

export async function stopBrowser(browserProcess, profileDir, socket) {
  if (socket?.readyState === WebSocket.OPEN) socket.close();
  const exited = browserProcess.exitCode === null
    ? new Promise((resolve) => browserProcess.once('exit', resolve))
    : Promise.resolve();
  browserProcess.kill('SIGTERM');
  await Promise.race([exited, delay(2_000)]);
  if (browserProcess.exitCode === null) {
    browserProcess.kill('SIGKILL');
    await Promise.race([exited, delay(2_000)]);
  }
  rmSync(profileDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
}
