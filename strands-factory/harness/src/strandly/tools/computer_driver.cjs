'use strict';
// Browser driver for the `computer` tool. It runs inside the sandbox, never on the host.
//   serve <sock-dir> <run-dir>   start headless Chromium and answer requests on <sock-dir>/driver.sock
//   call <sock-dir> <request>    send the JSON request file <request> to a running server, print the reply
// The only IPC is a Unix socket in an owner-only directory; there is no TCP listener and no
// browser debugging port. Requests are JSON read from a file, never interpolated into a shell command.
const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');

const VIEWPORT = { width: 1280, height: 800 };
const SETTLE_MS = 500;
const JPEG_QUALITY = 70;
const NAVIGATION_TIMEOUT_MS = 30000;
const IDLE_MS = 15 * 60 * 1000;
const SOCKET = 'driver.sock';

function loopback(rawUrl) {
  let url;
  try {
    url = new URL(rawUrl);
  } catch {
    return false;
  }
  return ['http:', 'ws:'].includes(url.protocol) && ['127.0.0.1', 'localhost'].includes(url.hostname);
}

async function serve(sockDir, runDir) {
  const { chromium } = require('playwright-core');
  fs.mkdirSync(runDir, { recursive: true });
  // Every non-loopback request goes to a proxy nothing listens on, so redirects, IP literals and
  // WebSockets fail too, not only the requests the route below sees. WebRTC would bypass the proxy
  // with UDP, so it may not send any that is not proxied.
  const browser = await chromium.launch({
    args: ['--force-webrtc-ip-handling-policy=disable_non_proxied_udp'],
    proxy: { server: 'http://127.0.0.1:1', bypass: '127.0.0.1,localhost' },
  });
  const context = await browser.newContext({
    viewport: VIEWPORT,
    recordVideo: { dir: runDir, size: VIEWPORT },
    serviceWorkers: 'block',
  });
  await context.route('**/*', (route) => {
    const url = route.request().url();
    return loopback(url) || url.startsWith('data:') ? route.continue() : route.abort('blockedbyclient');
  });
  const page = await context.newPage();
  context.on('page', (popup) => popup.close());
  const video = page.video();
  let closing = false;

  const steps = {
    async launch({ url }) {
      if (!loopback(url)) throw new Error(`only http://127.0.0.1 and http://localhost are allowed: ${url}`);
      await page.goto(url, { waitUntil: 'load', timeout: NAVIGATION_TIMEOUT_MS });
    },
    async screenshot() {},
    async click({ x, y }) {
      await page.mouse.click(x, y);
    },
    async type({ text }) {
      await page.keyboard.type(text);
    },
    async key({ name }) {
      await page.keyboard.press(name);
    },
    async wait({ seconds }) {
      await page.waitForTimeout(seconds * 1000);
    },
  };

  async function handle(request) {
    if (request.action === 'close') {
      closing = true;
      await context.close();
      await video.saveAs(path.join(runDir, 'video.webm'));
      await video.delete();
      await browser.close();
      return { ok: true, closing: true };
    }
    if (!Object.hasOwn(steps, request.action)) throw new Error(`unknown action: ${request.action}`);
    await steps[request.action](request);
    await page.waitForTimeout(SETTLE_MS);
    await page.screenshot({ path: request.screenshot });
    // A smaller copy of the screenshot for the evidence page, which has a 2 MB limit.
    await page.screenshot({ path: request.screenshot.replace(/\.png$/, '.jpg'), type: 'jpeg', quality: JPEG_QUALITY });
    return { ok: true };
  }

  let queue = Promise.resolve();
  let idle;
  const armIdleClose = () => {
    idle = setTimeout(() => handle({ action: 'close' }).finally(() => process.exit(0)), IDLE_MS);
  };
  const server = net.createServer((conn) => {
    let received = '';
    conn.setEncoding('utf8');
    conn.on('data', (chunk) => {
      received += chunk;
      if (!received.endsWith('\n')) return;
      clearTimeout(idle);
      queue = queue.then(async () => {
        let reply;
        try {
          reply = await handle(JSON.parse(received));
        } catch (error) {
          reply = { ok: false, error: String(error && error.message ? error.message : error) };
        }
        conn.end(JSON.stringify(reply) + '\n', () => {
          if (reply.closing) process.exit(0);
        });
        armIdleClose();
      });
    });
  });
  const socketPath = path.join(sockDir, SOCKET);
  process.on('exit', () => fs.rmSync(socketPath, { force: true }));
  browser.on('disconnected', () => closing || process.exit(1));
  server.listen(socketPath, () => fs.chmodSync(socketPath, 0o600));
  armIdleClose();
}

function call(sockDir, requestFile) {
  const conn = net.connect(path.join(sockDir, SOCKET));
  let reply = '';
  conn.setEncoding('utf8');
  conn.on('connect', () => conn.write(fs.readFileSync(requestFile, 'utf8').trim() + '\n'));
  conn.on('data', (chunk) => {
    reply += chunk;
  });
  conn.on('end', () => {
    process.stdout.write(reply);
    process.exit(JSON.parse(reply).ok ? 0 : 1);
  });
  conn.on('error', (error) => {
    process.stdout.write(JSON.stringify({ ok: false, error: `driver not reachable: ${error.message}` }) + '\n');
    process.exit(1);
  });
}

const [mode, sockDir, arg] = process.argv.slice(2);
if (mode === 'serve') {
  serve(sockDir, arg).catch((error) => {
    console.error(error);
    process.exit(1);
  });
} else if (mode === 'call') {
  call(sockDir, arg);
} else {
  console.error('usage: serve <sock-dir> <run-dir> | call <sock-dir> <request-file>');
  process.exit(2);
}
