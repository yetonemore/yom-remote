// Measure the classic working bubble against /app/ at 360 and 1280.
// Usage: node tests/app_bubble_geometry.mjs http://127.0.0.1:PORT OUT_DIR
// Writes shots, compare-*.png (via Pillow), and geometry.json.
// Exit 0 when the phone boxes match and the desktop bubble is the same
// card in its own message column. Absolute x/width at 1280 are recorded
// and are not forced equal: the /app/ shell is a split pane there.

import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const base = process.argv[2];
const outDir = process.argv[3];
if (!base || !outDir) {
  console.error('usage: node app_bubble_geometry.mjs BASE OUT_DIR');
  process.exit(2);
}
if (base.includes(':8765')) {
  console.error('refusing port 8765');
  process.exit(2);
}
fs.mkdirSync(outDir, { recursive: true });

function resolvePlaywright() {
  const req = createRequire(import.meta.url);
  const envCand = process.env.PLAYWRIGHT_INDEX || process.env.PLAYWRIGHT_PATH || '';
  if (envCand && fs.existsSync(envCand)) {
    return envCand;
  }
  const here = path.dirname(fileURLToPath(import.meta.url));
  const searchPaths = [
    process.cwd(),
    here,
    os.homedir(),
    path.join(os.homedir(), '.local', 'share', 'agency-playwright'),
    ...(process.env.NODE_PATH ? process.env.NODE_PATH.split(path.delimiter).filter(Boolean) : []),
  ];
  try {
    return req.resolve('playwright', { paths: searchPaths });
  } catch {
    const homeFallback = path.join(os.homedir(), 'node_modules', 'playwright', 'index.js');
    if (fs.existsSync(homeFallback)) {
      return homeFallback;
    }
    return null;
  }
}

const pwFile = resolvePlaywright();
if (!pwFile) {
  console.log('SKIP: playwright is not installed');
  process.exit(77);
}
const pw = await import(pathToFileURL(pwFile).href);
const chromium = pw.chromium || pw.default?.chromium;
if (!chromium) {
  console.log('SKIP: playwright chromium export missing');
  process.exit(77);
}

const TOL = 2;
const VIEW_H = 900;

function near(a, b, tol = TOL) {
  return Math.abs(a - b) <= tol;
}

async function measure(page) {
  return page.evaluate(() => {
    const bubble = document.querySelector('#turn-poll');
    const stop = document.querySelector('#turn-poll .btn-stop-bubble');
    const details = document.querySelector('#turn-poll details.turn-details');
    const messages = document.querySelector('.messages');
    const box = (el) => {
      const r = el.getBoundingClientRect();
      return {
        x: r.x, y: r.y, width: r.width, height: r.height,
        right: r.right, top: r.top, bottom: r.bottom,
      };
    };
    const cs = getComputedStyle(messages);
    const padL = parseFloat(cs.paddingLeft) || 0;
    const padR = parseFloat(cs.paddingRight) || 0;
    const b = box(bubble);
    const s = box(stop);
    const d = box(details);
    const m = box(messages);
    const bcs = getComputedStyle(bubble);
    const contentRight = b.right
      - (parseFloat(bcs.borderRightWidth) || 0)
      - (parseFloat(bcs.paddingRight) || 0);
    const composerStop = document.querySelector('#btn-stop');
    return {
      bubble: b,
      stop: s,
      detailsTop: d.top,
      contentW: messages.clientWidth - padL - padR,
      inset: b.x - (m.x + padL),
      rightGap: contentRight - s.right,
      stopAboveDetails: s.bottom <= d.top + 2,
      stopText: (stop.textContent || '').trim(),
      line: (document.querySelector('#turn-poll .turn-state-line') || {}).innerText || '',
      scrolling: messages.scrollHeight > messages.clientHeight + 2,
      composerStopHidden: composerStop ? composerStop.hidden : null,
      display: bcs.display,
      widthCss: bcs.width,
      alignSelf: bcs.alignSelf,
      borderStyle: bcs.borderTopStyle,
      lineHeight: bcs.lineHeight,
      padding: bcs.padding,
    };
  });
}

function judge(classic, app, width) {
  const delta = {
    x: +(app.bubble.x - classic.bubble.x).toFixed(2),
    width: +(app.bubble.width - classic.bubble.width).toFixed(2),
    height: +(app.bubble.height - classic.bubble.height).toFixed(2),
  };
  const absoluteOk = near(delta.x, 0) && near(delta.width, 0) && near(delta.height, 0);
  const heightOk = near(delta.height, 0);
  const column = (row) => near(row.bubble.width, row.contentW * 0.92)
    && near(row.inset, 0);
  const columnOk = column(classic) && column(app) && near(classic.inset, app.inset);
  const stopOk = (row) => near(row.rightGap, 0)
    && row.stopAboveDetails
    && row.stop.right > row.bubble.x + row.bubble.width * 0.55;
  const stopsOk = stopOk(classic) && stopOk(app);
  const appStopHidden = app.composerStopHidden === true;
  // Phone (one column): absolute boxes must match. Desktop split pane:
  // height and the 92% column card must match. Absolute x/width cannot,
  // because the /app/ chat pane is not the centered 640px classic page.
  const ok = width === 360
    ? absoluteOk && stopsOk && appStopHidden
    : heightOk && columnOk && stopsOk && appStopHidden;
  return { delta, absoluteOk, heightOk, columnOk, stopsOk, appStopHidden, ok };
}

async function settle(page, stopText) {
  await page.waitForSelector('#turn-poll .btn-stop-bubble', { timeout: 15000 });
  await page.waitForFunction((want) => {
    const stop = document.querySelector('#turn-poll .btn-stop-bubble');
    const state = document.querySelector('#turn-poll .turn-state');
    const trn = document.querySelector('#turn-poll .turn-trn');
    if (!stop || !state || !trn) return false;
    if (!(state.textContent || '').trim()) return false;
    if (!(trn.textContent || '').includes('trn')) return false;
    return (stop.textContent || '').trim() === want;
  }, stopText, { timeout: 8000 });
  await page.evaluate(() => (document.fonts ? document.fonts.ready : null));
  await page.waitForTimeout(150);
}

let browser;
try {
  browser = await chromium.launch({ headless: true });
} catch (err) {
  const msg = String(err && err.message ? err.message : err);
  if (msg.includes("Executable doesn't exist") || msg.includes('playwright install')) {
    console.log(`SKIP: playwright chromium browser is not installed (${msg.split('\n')[0]})`);
    process.exit(77);
  }
  throw err;
}
const report = { pass: true, widths: {} };
try {
  for (const width of [360, 1280]) {
    const context = await browser.newContext({
      viewport: { width, height: VIEW_H },
      deviceScaleFactor: 1,
    });
    const made = await context.request.post(`${base}/api/v1/conversations`, {
      data: { agent_id: 'grok', title: 'smoke hold' },
    });
    if (!made.ok()) throw new Error(`create ${made.status()} ${await made.text()}`);
    const conv = await made.json();
    const id = conv.id;
    const sent = await context.request.post(`${base}/api/v1/conversations/${id}/messages`, {
      data: { text: 'smoke hold', client_request_id: `hold${width}${Date.now()}` },
    });
    if (!sent.ok()) throw new Error(`send ${sent.status()} ${await sent.text()}`);

    const classic = await context.newPage();
    const app = await context.newPage();
    await classic.goto(`${base}/c/${id}`, { waitUntil: 'domcontentloaded' });
    await app.goto(`${base}/app/#c/${id}`, { waitUntil: 'domcontentloaded' });
    await settle(classic, '\u25A0');
    await settle(app, '\u25A0');

    const bucket = {};
    for (const state of ['running', 'armed', 'disarmed']) {
      if (state === 'armed') {
        await classic.locator('#turn-poll .btn-stop-bubble').click();
        await app.locator('#turn-poll .btn-stop-bubble').click();
        await settle(classic, 'Stop turn?');
        await settle(app, 'Stop turn?');
      } else if (state === 'disarmed') {
        await settle(classic, '\u25A0');
        await settle(app, '\u25A0');
      }
      const cShot = path.join(outDir, `classic-${width}-${state}.png`);
      const aShot = path.join(outDir, `app-${width}-${state}.png`);
      await classic.screenshot({ path: cShot });
      await app.screenshot({ path: aShot });
      const cBox = await measure(classic);
      const aBox = await measure(app);
      const verdict = judge(cBox, aBox, width);
      bucket[state] = { classic: cBox, app: aBox, ...verdict };
      if (!verdict.ok) report.pass = false;
      console.log(
        `${width} ${state} ok=${verdict.ok} delta=${JSON.stringify(verdict.delta)} `
        + `abs=${verdict.absoluteOk} col=${verdict.columnOk} stop=${verdict.stopsOk} `
        + `lineC=${JSON.stringify(cBox.line)} lineA=${JSON.stringify(aBox.line)}`,
      );
    }
    report.widths[String(width)] = bucket;
    await context.close();
  }
} finally {
  await browser.close();
}

const jsonPath = path.join(outDir, 'geometry.json');
fs.writeFileSync(jsonPath, JSON.stringify(report, null, 2));

const pyCandidates = [
  process.env.PYTHON || '',
  path.join(process.cwd(), '.venv', 'Scripts', 'python.exe'),
  path.join(process.cwd(), '.venv', 'bin', 'python'),
].filter(Boolean);
const py = pyCandidates.find((p) => fs.existsSync(p)) || 'python';
const composite = `
from PIL import Image, ImageDraw
import pathlib, sys
out = pathlib.Path(sys.argv[1])
for width in (360, 1280):
    for state in ("running", "armed", "disarmed"):
        left = Image.open(out / f"classic-{width}-{state}.png").convert("RGB")
        right = Image.open(out / f"app-{width}-{state}.png").convert("RGB")
        gap, label = 8, 22
        h = max(left.height, right.height)
        canvas = Image.new("RGB", (left.width + gap + right.width, h + label), (12, 14, 18))
        draw = ImageDraw.Draw(canvas)
        draw.text((8, 4), "classic", fill=(230, 230, 230))
        draw.text((left.width + gap + 8, 4), "/app/", fill=(230, 230, 230))
        canvas.paste(left, (0, label))
        canvas.paste(right, (left.width + gap, label))
        canvas.save(out / f"compare-{width}-{state}.png")
print("composites written")
`;
const comp = spawnSync(py, ['-c', composite, outDir], { encoding: 'utf8' });
if (comp.status !== 0) {
  console.error(comp.stdout);
  console.error(comp.stderr);
  process.exit(comp.status || 1);
}
console.log(comp.stdout.trim());
console.log(report.pass ? 'GEOMETRY PASS' : 'GEOMETRY FAIL');
process.exit(report.pass ? 0 : 1);
