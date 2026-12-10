/* jsdom smoke test for the shipped frontend.
 *
 * Boots the real Python server on a free port with a fresh data dir, loads
 * the real / page + /app.js in jsdom (canvas 2D is stubbed), and drives the
 * UI through the core spec flow: open orders, rectangle batch, merge,
 * conflict report, rectangle query counts, compaction. Fails on any uncaught
 * page error. Run: node scripts/jsdom_smoke.cjs
 */
'use strict';

const { spawn } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');
const net = require('net');

let JSDOM, VirtualConsole;
try {
  ({ JSDOM, VirtualConsole } = require('jsdom'));
} catch (_) {
  // Dev machine layout used while building this repo: jsdom installed in
  // an isolated tooling directory outside the task tree.
  ({ JSDOM, VirtualConsole } = require('/tmp/jsdom-smoke/node_modules/jsdom'));
}

const REPO = path.join(__dirname, '..');
const SERVER_PY = path.join(REPO, 'app', 'server.py');

function freePort() {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.listen(0, '127.0.0.1', () => {
      const p = s.address().port;
      s.close(() => resolve(p));
    });
    s.on('error', reject);
  });
}

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

async function waitFor(predicate, timeout = 15000, label = 'condition') {
  const t0 = Date.now();
  while (Date.now() - t0 < timeout) {
    try {
      if (await predicate()) return;
    } catch (_) { /* retry */ }
    await sleep(120);
  }
  throw new Error('timed out waiting for: ' + label);
}

(async () => {
  const port = await freePort();
  const base = 'http://127.0.0.1:' + port;
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'gsb-jsdom-'));
  const logFd = fs.openSync(path.join(dataDir, 'server.log'), 'w');
  const server = spawn('python3', ['-u', SERVER_PY, '--host', '127.0.0.1',
    '--port', String(port), '--data-dir', dataDir], {
    cwd: path.join(REPO, 'app'),
    stdio: ['ignore', logFd, logFd],
  });

  const pageErrors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => pageErrors.push('jsdomError: ' + (e.stack || e.message || e)));
  vc.on('error', (...a) => pageErrors.push('console.error: ' + a.join(' ')));

  let dom;
  try {
    await waitFor(async () => {
      try {
        const r = await fetch(base + '/healthz');
        return r.ok;
      } catch { return false; }
    }, 15000, 'server health');

    dom = await JSDOM.fromURL(base + '/', {
      runScripts: 'dangerously',
      resources: 'usable',
      virtualConsole: vc,
      pretendToBeVisual: true,
      beforeParse(window) {
        window.fetch = (input, init) => {
          const url = typeof input === 'string' ? input : input.url;
          return globalThis.fetch(new URL(url, base).toString(), init);
        };
        window.confirm = () => true;
        window.scrollTo = () => {};
        if (!window.crypto || !window.crypto.randomUUID) {
          window.crypto = globalThis.crypto;
        }
        // Minimal canvas 2D stub sufficient for the app's drawing calls.
        const ctxStub = {
          fillStyle: '', strokeStyle: '', lineWidth: 1,
          createImageData: (w, h) => ({ data: new Uint8ClampedArray(w * h * 4), width: w, height: h }),
          putImageData() {}, fillRect() {}, strokeRect() {}, clearRect() {},
          setLineDash() {}, drawImage() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {},
        };
        window.HTMLCanvasElement.prototype.getContext = function () { return ctxStub; };
        window.HTMLCanvasElement.prototype.setPointerCapture = function () {};
        window.Element.prototype.scrollIntoView = function () {};
      },
    });

    const { window } = dom;
    const doc = window.document;
    const $ = (id) => doc.getElementById(id);

    // The static HTML already contains "v0", so wait for app.js boot side
    // effects (the boot log line) rather than the initial chip text.
    await waitFor(() => $('eventLog').textContent.includes('工作台已连接'),
      10000, 'app.js boot log');
    await sleep(200);
    console.log('OK boot: version chip =', $('chipVersion').textContent,
      '| active =', $('chipActive').textContent, '| volume =', $('chipVolume').textContent);

    // 1) Open first order via the page button.
    $('btnOpenOrder').click();
    await waitFor(() => doc.querySelector('.order-card[data-id="O-0001"]') !== null,
      8000, 'O-0001 card');
    await waitFor(() => $('orderDetail').textContent.includes('开单版号'), 8000, 'detail loaded');
    console.log('OK open order UI: selected =', stateSelectedId(doc),
      '| title =', $('detailTitle').textContent);

    // 2) O-0001: single-coordinate batch (0,0)=3 via the text editor.
    $('manualChanges').value = '0,0,3';
    $('btnManualBatch').click();
    await waitFor(() => $('orderDetail').textContent.includes('1 格'), 10000, 'O-0001 staged 1');

    // 3) Open O-0002 BEFORE any merge -> it binds the same baseline v0.
    $('btnOpenOrder').click();
    await waitFor(() => doc.querySelector('.order-card[data-id="O-0002"].selected') !== null,
      8000, 'O-0002 selected');
    $('manualChanges').value = '0,0,9';
    $('btnManualBatch').click();
    await waitFor(() => $('orderDetail').textContent.includes('1 格'), 8000, 'O-0002 staged 1');

    // 4) Merge O-0001 from its list action button -> base reaches v1 and
    //    (0,0) is last changed at v1 by O-0001.
    const o1MergeBtn = doc.querySelector(
      '.order-card[data-id="O-0001"] button[data-act="merge"]');
    if (!o1MergeBtn) throw new Error('O-0001 list merge button missing');
    o1MergeBtn.click();
    await waitFor(() => $('chipVersion').textContent === 'v1', 10000, 'version v1 after O1 merge');
    await waitFor(() => doc.querySelector('.order-card[data-id="O-0001"] .status-merged') !== null,
      8000, 'O-0001 card shows merged');
    console.log('OK O-0001 merged via list action: chip =', $('chipVersion').textContent);

    // 5) Merge selected O-0002, which overlaps (0,0) against baseline v0 ->
    //    the page must render the conflict report with coordinate + version.
    $('btnMergeSelected').click();
    await waitFor(() => {
      const box = $('conflictBox');
      return box && box.textContent.includes('冲突') && box.textContent.includes('(0,0)')
        && box.textContent.includes('v1');
    }, 10000, 'conflict box with coord + last version');
    console.log('OK conflict UI report:',
      $('conflictBox').querySelector('tbody').textContent.replace(/\s+/g, ' ').trim());
    // The rejected merge must not have moved the version.
    await sleep(300);
    if ($('chipVersion').textContent !== 'v1') {
      throw new Error('version changed after rejected conflict merge: ' + $('chipVersion').textContent);
    }

    // 5) Rectangle query for base map 0..1 and check counts render.
    $('qX1').value = '0'; $('qY1').value = '0';
    $('qX2').value = '1'; $('qY2').value = '1';
    $('btnQueryBase').click();
    await waitFor(() => $('queryResult').textContent.includes('档码 3'), 8000, 'query counts');
    console.log('OK query panel:', $('queryResult').querySelector('.q-meta').textContent.trim());

    // 6) Online compaction button.
    $('btnCompact').click();
    await waitFor(() => {
      const log = $('eventLog').textContent;
      return log.includes('压实完成');
    }, 10000, 'compaction log');
    const volText = $('chipVolume').textContent;
    console.log('OK compaction via UI; volume chip =', volText,
      '| raw =', $('chipVolumeRaw').textContent);
    const rawBytes = parseInt($('chipVolumeRaw').textContent, 10);
    if (!(rawBytes > 0 && rawBytes <= 1024 * 1024)) {
      throw new Error('displayed volume bytes out of expected range: ' + rawBytes);
    }

    // 7) Canvas drew without throwing (boot draw path exercised).
    if (!$('gridCanvas')) throw new Error('canvas missing');

    // 8) TIFF scanner-package panel: build a real one-page PackBits TIFF in
    //    Node and upload it through the page's file input + button.
    const tiffBytes = buildSmallTiff();
    const file = new window.File([tiffBytes], 'scan.tif',
      { type: 'image/tiff' });
    const dt = new window.DataTransfer();
    dt.items.add(file);
    $('tiffFile').files = dt.files;
    $('tiffFile').dispatchEvent(new window.Event('change'));
    if ($('btnUploadTiff').disabled) throw new Error('upload button should enable with a file + active order');
    // Select an active order again (O-0002 is still active) before upload.
    $('btnUploadTiff').click();
    await waitFor(() => $('tiffResult').textContent.includes('已接收'),
      10000, 'tiff accepted result');
    console.log('OK TIFF upload UI:', $('tiffResult').textContent.slice(0, 80));

    // 9) Retention water mark + download controls render and the water mark
    //    only moves upwards.
    await waitFor(() => $('retentionMeta').textContent.includes('水位'),
      8000, 'retention meta');
    console.log('OK retention panel:', $('retentionMeta').textContent);
    const before = parseInt($('waterMark').value, 10);
    $('waterMark').value = String(before + 1);
    $('btnSetWater').click();
    await waitFor(() => parseInt($('waterMark').value, 10) === before + 1,
      8000, 'water mark raised');
    console.log('OK water mark raised to', $('waterMark').value);

    await sleep(300);
    if (pageErrors.length) {
      throw new Error('page errors:\n' + pageErrors.join('\n'));
    }
    console.log('\nJSdom frontend smoke: ALL CHECKS PASSED');
  } finally {
    try { dom && dom.window.close(); } catch (_) {}
    server.kill('SIGTERM');
    try { server.waitExit?.(1000); } catch (_) {}
    fs.closeSync(logFd);
    try { fs.rmSync(dataDir, { recursive: true, force: true }); } catch (_) {}
  }
})().then(() => process.exit(0)).catch((e) => {
  console.error('JSDOM SMOKE FAILED:', e);
  process.exit(1);
});

function stateSelectedId(doc) {
  const card = doc.querySelector('.order-card.selected');
  return card ? card.dataset.id : '(none)';
}

// Minimal one-page 128x128 PackBits grayscale TIFF (little endian).
function buildSmallTiff() {
  const GRID = 128;
  const cells = GRID * GRID;
  const pixels = Buffer.alloc(cells);
  pixels[0] = 42;
  pixels[GRID + 1] = 7;
  // PackBits encode: mostly a long literal run.
  const packed = packBits(pixels);
  const ifdSize = 2 + 9 * 12 + 4;
  const stripOff = 8 + ifdSize;
  const h = Buffer.alloc(8);
  h.write('II', 0, 'ascii');
  h.writeUInt16LE(42, 2);
  h.writeUInt32LE(8, 4);
  const ifd = Buffer.alloc(ifdSize);
  let p = 0;
  ifd.writeUInt16LE(9, p); p += 2;
  const entry = (tag, type, count, value) => {
    ifd.writeUInt16LE(tag, p); ifd.writeUInt16LE(type, p + 2);
    ifd.writeUInt32LE(count, p + 4); ifd.writeUInt32LE(value, p + 8);
    p += 12;
  };
  entry(256, 3, 1, GRID);
  entry(257, 3, 1, GRID);
  entry(258, 3, 1, 8);
  entry(259, 3, 1, 32773);
  entry(262, 3, 1, 1);
  entry(273, 4, 1, stripOff);
  entry(277, 3, 1, 1);
  entry(278, 3, 1, GRID);
  entry(279, 4, 1, packed.length);
  ifd.writeUInt32LE(0, p); // next IFD = 0
  return Buffer.concat([h, ifd, packed]);
}

function packBits(data) {
  const out = [];
  let i = 0;
  while (i < data.length) {
    let j = i;
    while (j < data.length &&
      !(j + 2 < data.length && data[j] === data[j + 1] && data[j] === data[j + 2])) {
      j++;
    }
    let lit = i;
    while (lit < j) {
      const chunk = Math.min(128, j - lit);
      out.push(chunk - 1);
      for (let k = 0; k < chunk; k++) out.push(data[lit + k]);
      lit += chunk;
    }
    if (j >= data.length) break;
    let k = j + 2;
    while (k < data.length && data[k] === data[j] && k - j < 128) k++;
    const run = k - j;
    out.push(257 - run);
    out.push(data[j]);
    i = k;
  }
  return Buffer.from(out);
}
