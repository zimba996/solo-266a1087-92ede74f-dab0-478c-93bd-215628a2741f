/* 晶圆中测多工位抽检协同台 — vanilla JS, no build step, no CDN. */
'use strict';

const GRID = 128;

const state = {
  status: null,
  selectedId: null,
  view: 'base',           // 'base' | 'order'
  pending: new Map(),     // cell index -> staged value (0 = remove)
  dragging: false,
  lastCell: null,
  hover: null,
  markRect: null,          // rectangle drawn on canvas from query
  pollTimer: null,
  busy: false,
  retention: null,
};

const $ = (id) => document.getElementById(id);

/* ---------------- API ---------------- */

async function api(path, options = {}) {
  const opts = { method: 'GET', headers: {}, ...options };
  if (opts.body !== undefined && typeof opts.body !== 'string') {
    if (typeof Blob !== 'undefined' && opts.body instanceof Blob) {
      // Binary upload (TIFF scan package): send raw; browser sets the type.
      opts.headers['Content-Type'] = 'application/octet-stream';
    } else {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.body);
    }
  }
  let res;
  try {
    res = await fetch(path, opts);
  } catch (networkErr) {
    throw new Error('无法连接服务器: ' + networkErr.message);
  }
  let data = null;
  const text = await res.text();
  if (text) {
    try { data = JSON.parse(text); } catch { data = { raw: text }; }
  }
  if (!res.ok || (data && data.ok === false)) {
    const err = new Error((data && data.message) || ('HTTP ' + res.status));
    err.status = res.status;
    err.data = data || {};
    throw err;
  }
  return data;
}

function batchId() {
  if (window.crypto && typeof crypto.randomUUID === 'function') {
    return 'b-' + crypto.randomUUID();
  }
  return 'b-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
}

/* ---------------- small UI helpers ---------------- */

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KiB';
  return (n / (1024 * 1024)).toFixed(2) + ' MiB';
}

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

let toastTimer = null;
function toast(msg, kind = 'info') {
  const el = $('toast');
  el.textContent = msg;
  el.className = 'toast ' + (kind === 'err' ? 'err' : kind === 'ok' ? 'ok' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add('hidden'), 4200);
}

function logEvent(msg, kind = 'info') {
  const box = $('eventLog');
  const line = document.createElement('div');
  line.className = 'log-line ' + kind;
  const t = new Date().toLocaleTimeString('zh-CN', { hour12: false });
  line.innerHTML = '<span class="log-time">' + t + '</span>' + esc(msg);
  box.prepend(line);
  while (box.children.length > 60) box.lastChild.remove();
}

function statusPill(status) {
  const map = {
    active: ['在途', 'status-active'],
    merged: ['已合入', 'status-merged'],
    voided: ['已作废', 'status-voided'],
  };
  const [label, cls] = map[status] || [status, ''];
  return '<span class="status-pill ' + cls + '">' + label + '</span>';
}

function gradeColor(v) {
  v = Number(v) || 0;
  if (v === 0) return '#0b0f1a';
  // Deterministic, spread-out hue per grade code; readable on dark canvas.
  const hue = (v * 47 + 19) % 360;
  const light = 48 + ((v * 13) % 18);
  return 'hsl(' + hue + ', 72%, ' + light + '%)';
}

/* ---------------- global status ---------------- */

async function refreshStatus(silent = true) {
  try {
    const st = await api('/api/status');
    state.status = st;
    $('chipVersion').textContent = 'v' + st.version;
    $('chipActive').textContent = st.active_order_count;
    $('chipVolume').textContent = fmtBytes(st.volume_bytes);
    $('chipVolumeRaw').textContent = st.volume_bytes + ' 字节';
    $('orderBadge').textContent = st.active_order_count;
    renderOrderList(st.orders);
    $('btnCompact').disabled = !!st.compacting;
    $('btnCompact').querySelector('.btn-icon').textContent = st.compacting ? '…' : '⇜';
    // Keep the selected detail header consistent if status changed elsewhere.
    if (state.selectedId) {
      const sel = st.orders.find((o) => o.id === state.selectedId);
      if (sel && sel.status !== 'active' && state.view === 'order') {
        setView('base');
      }
    }
    syncTiffButton();
    refreshRetention(st);
  } catch (e) {
    if (!silent) toast('状态刷新失败: ' + e.message, 'err');
  }
}

function syncTiffButton() {
  const btn = $('btnUploadTiff');
  if (!btn) return;
  const sel = state.selectedId && state.status
    ? state.status.orders.find((o) => o.id === state.selectedId)
    : null;
  btn.disabled = !(sel && sel.status === 'active') || !$('tiffFile').files.length;
}

async function refreshRetention(st) {
  try {
    const r = await api('/api/retention');
    state.retention = r;
    const meta = $('retentionMeta');
    if (meta) {
      meta.textContent = '水位 v' + r.water_mark +
        ' · 留存 ' + r.retained_count + ' 版 [' +
        (r.retained_versions[0] ?? '-') + '..' +
        (r.retained_versions[r.retained_versions.length - 1] ?? '-') +
        '] · 在途下载 ' + r.active_downloads;
    }
    const wm = $('waterMark');
    if (wm && document.activeElement !== wm) {
      wm.value = r.water_mark;
      wm.min = r.water_mark;
    }
    const dlTo = $('dlTo');
    if (dlTo && document.activeElement !== dlTo) dlTo.value = r.current_version;
    const dlFrom = $('dlFrom');
    if (dlFrom && document.activeElement !== dlFrom) dlFrom.value = r.water_mark;
    $('waterHint').textContent = '当前底图 v' + r.current_version;
  } catch (e) {
    // retention panel is optional; keep the rest of the page working
  }
}

function renderOrderList(orders) {
  const box = $('orderList');
  if (!orders || orders.length === 0) {
    box.innerHTML = '<div class="empty-list">还没有订单。点击右上角“＋ 开新单”，会绑定当前底图版号开出第一张在途单。</div>';
    return;
  }
  // Newest first.
  const list = orders.slice().reverse();
  box.innerHTML = list.map((o) => {
    const selected = o.id === state.selectedId ? ' selected' : '';
    const cls = o.status === 'active' ? '' : o.status;
    let actions = '';
    if (o.status === 'active') {
      actions =
        '<button class="btn btn-primary" data-act="select" data-id="' + esc(o.id) + '">查看</button>' +
        '<button class="btn btn-good" data-act="merge" data-id="' + esc(o.id) + '">合入</button>' +
        '<button class="btn btn-danger" data-act="void" data-id="' + esc(o.id) + '">作废</button>';
    } else if (o.status === 'merged') {
      actions = '<span class="muted" style="font-size:12px">合入版号 v' + o.merged_version +
        ' · 重复合入返回原版本</span>';
    } else {
      actions = '<span class="muted" style="font-size:12px">已作废，重启后不复活</span>';
    }
    return (
      '<div class="order-card ' + cls + selected + '" data-id="' + esc(o.id) + '">' +
        '<div class="oc-top">' +
          '<span class="oc-id">' + esc(o.id) + '</span>' + statusPill(o.status) +
        '</div>' +
        '<div class="oc-meta">' +
          '<span>开单基线 <b>v' + o.base_version + '</b></span>' +
          '<span>暂存 ' + o.staged_count + ' 格</span>' +
          '<span>批次 ' + o.batch_count + '</span>' +
        '</div>' +
        '<div class="oc-actions">' + actions + '</div>' +
      '</div>'
    );
  }).join('');
}

/* ---------------- order selection / detail ---------------- */

async function selectOrder(id) {
  state.selectedId = id;
  state.pending.clear();
  updatePendingUI();
  renderOrderList(state.status ? state.status.orders : []);
  $('btnQueryOrder').disabled = false;
  $('segOrderView').disabled = false;
  setView('order');
  await loadOrderDetail();
  await loadCanvasView();
}

async function loadOrderDetail() {
  if (!state.selectedId) return;
  const slot = $('orderDetail');
  slot.innerHTML = '<p class="muted">加载中…</p>';
  try {
    const data = await api('/api/orders/' + encodeURIComponent(state.selectedId));
    const o = data.order;
    $('detailTitle').textContent = o.id + ' · ' + (
      o.status === 'active' ? '在途' : o.status === 'merged' ? '已合入 v' + o.merged_version : '已作废');
    const rows = (o.staged || []).map((c) =>
      '<tr><td>(' + c.x + ',' + c.y + ')</td><td>#' + c.index + '</td>' +
      '<td class="' + (c.value === 0 ? 'val-zero' : '') + '">' +
      (c.value === 0 ? '0 拔除' : c.value) + '</td></tr>').join('');
    slot.innerHTML =
      '<dl class="detail-grid">' +
        '<dt>订单号</dt><dd>' + esc(o.id) + '</dd>' +
        '<dt>状态</dt><dd>' + statusPill(o.status) + '</dd>' +
        '<dt>开单版号</dt><dd>v' + o.base_version + '（冻结基线，不受他单合入/压实影响）</dd>' +
        '<dt>当前底图版号</dt><dd>v' + (state.status ? state.status.version : '?') + '</dd>' +
        '<dt>暂存坐标</dt><dd>' + o.staged_count + ' 格 / ' + o.batch_count + ' 批</dd>' +
        (o.merged_version != null ? '<dt>合入版号</dt><dd>v' + o.merged_version + '</dd>' : '') +
      '</dl>' +
      (o.staged_count > 0
        ? '<div class="staged-table-wrap"><table class="data"><thead><tr>' +
          '<th>坐标 (x,y)</th><th>索引</th><th>最终档码</th></tr></thead><tbody>' +
          rows + '</tbody></table></div>'
        : '<p class="muted">尚无暂存改动：在画布上绘制或用下方批量录入提交第一批。空单不能合入。</p>') +
      (o.status === 'active'
        ? '<div class="detail-actions">' +
          '<button class="btn btn-good" id="btnMergeSelected" type="button">原子合入底图</button>' +
          '<button class="btn btn-danger" id="btnVoidSelected" type="button">作废本单</button>' +
          '<button class="btn btn-ghost" id="btnReloadDetail" type="button">刷新明细</button>' +
          '</div>'
        : '<div class="detail-actions"><button class="btn btn-ghost" id="btnReloadDetail" type="button">刷新明细</button></div>');
    const mb = $('btnMergeSelected');
    if (mb) mb.addEventListener('click', () => mergeOrder(o.id));
    const vb = $('btnVoidSelected');
    if (vb) vb.addEventListener('click', () => voidOrder(o.id));
    $('btnReloadDetail').addEventListener('click', async () => {
      await loadOrderDetail();
      await loadCanvasView();
    });
  } catch (e) {
    slot.innerHTML = '<p class="muted">订单明细加载失败: ' + esc(e.message) + '</p>';
  }
}

function renderConflict(data) {
  const slot = $('orderDetail');
  const old = $('conflictBox');
  if (old) old.remove();
  const conflicts = data.conflicts || data.conflict_coordinates || [];
  const rows = conflicts.map((c) =>
    '<tr><td>(' + c.x + ',' + c.y + ')</td>' +
    '<td>v' + (c.last_version != null ? c.last_version : c.version) + '</td>' +
    '<td>' + esc(c.last_order_id || '-') + '</td></tr>').join('');
  const box = document.createElement('div');
  box.className = 'conflict-box';
  box.id = 'conflictBox';
  box.innerHTML =
    '<h4>⚠ 合入被拒：基线后他单改过本单坐标（底图未变，订单仍可查/作废/继续暂存后重试）</h4>' +
    '<div class="conflict-table"><table class="data"><thead><tr>' +
    '<th>冲突坐标 (x,y)</th><th>最后改它的版号</th><th>最后改它的单</th>' +
    '</tr></thead><tbody>' + rows + '</tbody></table></div>';
  slot.prepend(box);
  box.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

/* ---------------- canvas ---------------- */

const canvas = $('gridCanvas');
const ctx = canvas.getContext('2d');

function setView(view) {
  state.view = view;
  document.querySelectorAll('#viewSeg .seg-btn').forEach((b) => {
    b.classList.toggle('active', b.dataset.view === view);
  });
  loadCanvasView();
}

async function loadCanvasView() {
  try {
    if (state.view === 'order' && state.selectedId) {
      const data = await api('/api/orders/' + encodeURIComponent(state.selectedId) + '/rect');
      drawValues(data.values);
      $('hoverReadout').dataset.scope = 'order';
    } else {
      const data = await api('/api/map/rect');
      drawValues(data.values);
      $('hoverReadout').dataset.scope = 'base';
    }
    drawOverlays();
  } catch (e) {
    if (e.status === 409 && state.view === 'order') {
      logEvent('选中单已非在途，画布切回底图视图', 'warn');
      state.view = 'base';
      document.querySelectorAll('#viewSeg .seg-btn').forEach((b) =>
        b.classList.toggle('active', b.dataset.view === 'base'));
      await loadCanvasView();
    } else {
      toast('视图加载失败: ' + e.message, 'err');
    }
  }
}

function drawValues(rows) {
  const img = ctx.createImageData(GRID, GRID);
  for (let y = 0; y < GRID; y++) {
    const row = rows[y] || [];
    for (let x = 0; x < GRID; x++) {
      const v = Number(row[x] || 0);
      const [r, g, b] = colorRGB(v);
      const p = (y * GRID + x) * 4;
      img.data[p] = r; img.data[p + 1] = g; img.data[p + 2] = b; img.data[p + 3] = 255;
    }
  }
  ctx.putImageData(img, 0, 0);
}

function colorRGB(v) {
  if (v === 0) return [11, 15, 26];
  // Match gradeColor hsl roughly; compute HSL->RGB.
  const hue = ((v * 47 + 19) % 360) / 360;
  const sat = 0.72;
  const light = (48 + ((v * 13) % 18)) / 100;
  return hslToRgb(hue, sat, light);
}

function hslToRgb(h, s, l) {
  if (s === 0) { const v = Math.round(l * 255); return [v, v, v]; }
  const q = l < 0.5 ? l * (1 + s) : l + s - l * s;
  const p = 2 * l - q;
  const hue2rgb = (t) => {
    if (t < 0) t += 1;
    if (t > 1) t -= 1;
    if (t < 1 / 6) return p + (q - p) * 6 * t;
    if (t < 1 / 2) return q;
    if (t < 2 / 3) return p + (q - p) * (2 / 3 - t) * 6;
    return p;
  };
  return [
    Math.round(hue2rgb(h + 1 / 3) * 255),
    Math.round(hue2rgb(h) * 255),
    Math.round(hue2rgb(h - 1 / 3) * 255),
  ];
}

function drawOverlays() {
  // Pending batch cells: bright white-ish wash + outline.
  for (const [idx, v] of state.pending) {
    const x = idx % GRID, y = (idx / GRID) | 0;
    ctx.fillStyle = v === 0 ? 'rgba(248,113,113,0.55)' : 'rgba(255,255,255,0.42)';
    ctx.fillRect(x, y, 1, 1);
  }
  // Query rectangle marker.
  if (state.markRect) {
    const r = state.markRect;
    ctx.strokeStyle = '#22d3ee';
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 2]);
    ctx.strokeRect(r.x1 + 0.5, r.y1 + 0.5, r.x2 - r.x1, r.y2 - r.y1);
    ctx.setLineDash([]);
  }
  // Hover cell.
  if (state.hover) {
    ctx.strokeStyle = 'rgba(255,255,255,0.9)';
    ctx.lineWidth = 1;
    ctx.strokeRect(state.hover.x + 0.5, state.hover.y + 0.5, 1, 1);
  }
}

function cellFromEvent(e) {
  const rect = canvas.getBoundingClientRect();
  const x = Math.floor((e.clientX - rect.left) / rect.width * GRID);
  const y = Math.floor((e.clientY - rect.top) / rect.height * GRID);
  if (x < 0 || x >= GRID || y < 0 || y >= GRID) return null;
  return { x, y };
}

function paintAt(cell) {
  if (!state.selectedId) {
    toast('请先在右侧开新单或选择一张在途单，再绘制暂存', 'err');
    return;
  }
  const tool = $('paintTool').value;
  let v;
  if (tool === 'remove') {
    v = 0;
  } else {
    v = parseInt($('paintGrade').value, 10);
    if (!Number.isInteger(v) || v < 1 || v > 255) {
      toast('设档码必须是 1..255 的整数', 'err');
      return;
    }
  }
  const idx = cell.y * GRID + cell.x;
  state.pending.set(idx, v);
  updatePendingUI();
  drawOverlays();
  updateHoverReadout(cell, v);
}

function updateHoverReadout(cell, forcedV) {
  let v = forcedV;
  if (v === undefined) {
    const pending = state.pending.get(cell.y * GRID + cell.x);
    if (pending !== undefined) v = pending;
    else v = '?';
  }
  $('hoverReadout').textContent = '坐标 (' + cell.x + ', ' + cell.y + ') · 待批/当前档码 ' + v;
}

canvas.addEventListener('pointerdown', (e) => {
  if (e.button !== 0 && e.pointerType === 'mouse') return;
  const cell = cellFromEvent(e);
  if (!cell) return;
  state.dragging = true;
  state.lastCell = cell.y * GRID + cell.x;
  canvas.setPointerCapture(e.pointerId);
  paintAt(cell);
});
canvas.addEventListener('pointermove', (e) => {
  const cell = cellFromEvent(e);
  if (cell) {
    state.hover = cell;
    if (state.dragging) {
      const idx = cell.y * GRID + cell.x;
      if (idx !== state.lastCell) {
        state.lastCell = idx;
        paintAt(cell);
      } else {
        drawOverlays();
      }
    } else {
      drawOverlays();
      updateHoverReadout(cell);
    }
  }
});
canvas.addEventListener('pointerup', () => { state.dragging = false; });
canvas.addEventListener('pointercancel', () => { state.dragging = false; });
canvas.addEventListener('pointerleave', () => {
  state.hover = null;
  if (!state.dragging) drawOverlays();
});

function updatePendingUI() {
  $('pendingCount').textContent = '待批 ' + state.pending.size + ' 格';
  $('btnSubmitPending').disabled = state.pending.size === 0 || !state.selectedId;
}

/* ---------------- batch submissions ---------------- */

function changesFromPending() {
  return [...state.pending.entries()].map(([idx, v]) => ({
    x: idx % GRID, y: (idx / GRID) | 0, v,
  }));
}

async function submitBatch(changes, label) {
  if (!state.selectedId) { toast('请先选择在途单', 'err'); return false; }
  if (!Array.isArray(changes) || changes.length === 0) { toast('批次为空', 'err'); return false; }
  try {
    const res = await api('/api/orders/' + encodeURIComponent(state.selectedId) + '/stage', {
      method: 'POST',
      body: { changes, batch_id: batchId() },
    });
    logEvent('订单 ' + state.selectedId + ' 暂存 ' + res.accepted +
      ' 项（累计 ' + res.staged_count + ' 格 / ' + res.order.batch_count + ' 批）' +
      (res.idempotent ? '，幂等返回' : ''), 'ok');
    toast('已暂存本批 ' + res.accepted + ' 项 → ' + state.selectedId, 'ok');
    state.pending.clear();
    updatePendingUI();
    await refreshStatus(false);
    await loadOrderDetail();
    await loadCanvasView();
    return true;
  } catch (e) {
    handleBatchError(e, label);
    return false;
  }
}

function handleBatchError(e, label) {
  const d = e.data || {};
  if (d.error === 'DUPLICATE_COORDINATE') {
    const dups = d.duplicates || d.duplicate_coordinates || [];
    logEvent((label || '批次') + ' 被整批拒收：批内坐标重复 ' +
      dups.slice(0, 8).map((c) => '(' + c.x + ',' + c.y + ')').join(' ') +
      (dups.length > 8 ? ' …共' + dups.length : ''), 'err');
    toast('整批拒收：批内坐标重复（' + dups.length + ' 个），请修改后重提', 'err');
  } else if (d.error === 'OUT_OF_RANGE') {
    const oob = d.out_of_range || [];
    logEvent((label || '批次') + ' 被整批拒收：越界坐标 ' +
      oob.slice(0, 8).map((c) => '(' + c.x + ',' + c.y + ')').join(' ') +
      (oob.length > 8 ? ' …共' + oob.length : ''), 'err');
    toast('整批拒收：坐标越界（须在 0..127）', 'err');
  } else {
    logEvent((label || '暂存') + ' 失败: ' + e.message, 'err');
    toast('暂存失败: ' + e.message, 'err');
  }
}

$('btnSubmitPending').addEventListener('click', async () => {
  const changes = changesFromPending();
  await submitBatch(changes, '画布待批');
});

$('btnClearPending').addEventListener('click', () => {
  state.pending.clear();
  updatePendingUI();
  drawOverlays();
  toast('已清空本地待批（未提交，服务器无变化）');
});

$('btnRectBatch').addEventListener('click', async () => {
  const x1 = parseInt($('rectX1').value, 10);
  const y1 = parseInt($('rectY1').value, 10);
  const x2 = parseInt($('rectX2').value, 10);
  const y2 = parseInt($('rectY2').value, 10);
  const grade = parseInt($('rectGrade').value, 10);
  if ([x1, y1, x2, y2, grade].some((n) => !Number.isInteger(n))) {
    toast('矩形参数与档码必须是整数', 'err'); return;
  }
  if (grade < 0 || grade > 255) { toast('档码须在 0..255', 'err'); return; }
  const [ax, bx] = x1 <= x2 ? [x1, x2] : [x2, x1];
  const [ay, by] = y1 <= y2 ? [y1, y2] : [y2, y1];
  if (ax < 0 || ay < 0 || bx > 127 || by > 127) {
    toast('矩形坐标必须在 0..127 内', 'err'); return;
  }
  const changes = [];
  for (let y = ay; y <= by; y++)
    for (let x = ax; x <= bx; x++) changes.push({ x, y, v: grade });
  logEvent('矩形批量：(' + ax + ',' + ay + ')-(' + bx + ',' + by + ') 档码 ' + grade +
    '，共 ' + changes.length + ' 项，提交中…', 'info');
  await submitBatch(changes, '矩形批次');
});

$('btnManualBatch').addEventListener('click', async () => {
  const text = $('manualChanges').value;
  const lines = text.split(/\n+/).map((s) => s.trim()).filter(Boolean);
  if (lines.length === 0) { toast('请输入至少一行 x,y,档码', 'err'); return; }
  const changes = [];
  const bad = [];
  lines.forEach((line, i) => {
    const parts = line.split(/[,\s]+/).filter(Boolean);
    if (parts.length < 3) { bad.push('第' + (i + 1) + '行: ' + line); return; }
    const x = Number(parts[0]), y = Number(parts[1]), v = Number(parts[2]);
    if (![x, y, v].every(Number.isInteger)) { bad.push('第' + (i + 1) + '行非整数'); return; }
    changes.push({ x, y, v });
  });
  if (bad.length) { toast('文本格式错误：' + bad.slice(0, 3).join('；'), 'err'); return; }
  await submitBatch(changes, '文本批次');
});

/* ---------------- order lifecycle ---------------- */

$('btnOpenOrder').addEventListener('click', async () => {
  try {
    const data = await api('/api/orders', { method: 'POST', body: {} });
    const o = data.order;
    logEvent('开出新单 ' + o.id + '，绑定开单版号 v' + o.base_version, 'ok');
    toast('已开单 ' + o.id + '（基线 v' + o.base_version + '）', 'ok');
    await refreshStatus(false);
    await selectOrder(o.id);
  } catch (e) {
    logEvent('开单失败: ' + e.message, 'err');
    toast('开单失败: ' + e.message, 'err');
  }
});

$('orderList').addEventListener('click', async (e) => {
  const btn = e.target.closest('button[data-act]');
  const card = e.target.closest('.order-card');
  if (btn) {
    e.stopPropagation();
    const id = btn.dataset.id;
    const act = btn.dataset.act;
    if (act === 'select') await selectOrder(id);
    else if (act === 'merge') await mergeOrder(id);
    else if (act === 'void') await voidOrder(id);
    return;
  }
  if (card) await selectOrder(card.dataset.id);
});

async function mergeOrder(id) {
  try {
    const res = await api('/api/orders/' + encodeURIComponent(id) + '/merge', {
      method: 'POST', body: {},
    });
    logEvent('订单 ' + id + ' 合入成功：底图递增到版号 v' + res.merged_version +
      '（' + (res.applied_coordinates || 0) + ' 个坐标）' +
      (res.idempotent ? '；重复提交，返回原版号' : ''), 'ok');
    toast('合入成功，底图版号 → v' + res.merged_version, 'ok');
    await refreshStatus(false);
    if (state.selectedId === id) {
      await loadOrderDetail();
      // Merged order no longer has an order view; switch canvas to base.
      setView('base');
    }
  } catch (e) {
    const d = e.data || {};
    if (d.error === 'MERGE_CONFLICT') {
      logEvent('订单 ' + id + ' 合入冲突被拒：' + (d.conflict_count || 0) +
        ' 个坐标与基线后他单改动冲突；底图不变', 'err');
      toast('合入被拒：' + (d.conflict_count || 0) + ' 个冲突坐标（详见报告）', 'err');
      if (state.selectedId === id) {
        await loadOrderDetail();
        renderConflict(d);
      } else {
        // Select it so the user sees the report.
        await selectOrder(id);
        renderConflict(d);
      }
    } else if (d.error === 'EMPTY_ORDER') {
      logEvent('订单 ' + id + ' 空单拒合', 'warn');
      toast('空单拒合：请先暂存至少一条改动', 'err');
      if (state.selectedId !== id) await selectOrder(id);
    } else {
      logEvent('订单 ' + id + ' 合入失败: ' + e.message, 'err');
      toast('合入失败: ' + e.message, 'err');
    }
  }
}

async function voidOrder(id) {
  if (!window.confirm('确认作废订单 ' + id + ' ？作废后其暂存不会合入，且重启后仍为作废状态。')) return;
  try {
    const res = await api('/api/orders/' + encodeURIComponent(id) + '/void', {
      method: 'POST', body: {},
    });
    logEvent('订单 ' + id + ' 已作废' + (res.idempotent ? '（原本已是作废）' : ''), 'warn');
    toast('订单 ' + id + ' 已作废', 'ok');
    state.pending.clear();
    updatePendingUI();
    await refreshStatus(false);
    if (state.selectedId === id) await loadOrderDetail();
  } catch (e) {
    logEvent('作废失败: ' + e.message, 'err');
    toast('作废失败: ' + e.message, 'err');
  }
}

/* ---------------- rectangle query ---------------- */

function readQueryRect() {
  const nums = ['qX1', 'qY1', 'qX2', 'qY2'].map((id) => parseInt($(id).value, 10));
  if (nums.some((n) => !Number.isInteger(n))) throw new Error('矩形坐标必须是整数');
  let [x1, y1, x2, y2] = nums;
  if (x1 > x2) [x1, x2] = [x2, x1];
  if (y1 > y2) [y1, y2] = [y2, y1];
  if ([x1, y1, x2, y2].some((n) => n < 0 || n > 127))
    throw new Error('矩形坐标必须在 0..127 内');
  return { x1, y1, x2, y2 };
}

function renderQueryResult(data) {
  const box = $('queryResult');
  state.markRect = { x1: data.x1, y1: data.y1, x2: data.x2, y2: data.y2 };
  drawOverlays();
  const rows = data.grade_counts.map((g) =>
    '<tr class="' + (g.grade === 0 ? 'hl-zero' : '') + '">' +
    '<td><span style="display:inline-block;width:10px;height:10px;border-radius:2px;background:' +
    gradeColor(g.grade) + ';margin-right:6px;vertical-align:middle"></span>' +
    (g.grade === 0 ? '0 空（未设档/已拔除）' : '档码 ' + g.grade) + '</td>' +
    '<td>' + g.count + '</td></tr>').join('');
  box.innerHTML =
    '<div class="q-meta">' +
    (data.scope === 'order'
      ? '订单 ' + esc(data.order_id) + ' 时点（开单基线 v' + data.base_version + ' ＋本单暂存）'
      : '底图当前时点（版号 v' + data.version + '）') +
    ' · 矩形 (' + data.x1 + ',' + data.y1 + ')-(' + data.x2 + ',' + data.y2 +
    ') · ' + data.width + '×' + data.height + ' = ' + data.total + ' 格 · ' +
    data.grade_counts.length + ' 个档类</div>' +
    '<table class="counts-table"><thead><tr><th>档位</th><th>计数</th></tr></thead>' +
    '<tbody>' + rows + '</tbody></table>';
}

async function runQuery(scope) {
  let rect;
  try { rect = readQueryRect(); } catch (e) { toast(e.message, 'err'); return; }
  try {
    let data;
    const q = '?x1=' + rect.x1 + '&y1=' + rect.y1 + '&x2=' + rect.x2 + '&y2=' + rect.y2;
    if (scope === 'order') {
      if (!state.selectedId) { toast('请先选择在途单', 'err'); return; }
      data = await api('/api/orders/' + encodeURIComponent(state.selectedId) + '/rect' + q);
    } else {
      data = await api('/api/map/rect' + q);
    }
    renderQueryResult(data);
    logEvent('矩形查询[' + (scope === 'order' ? '单 ' + state.selectedId : '底图') +
      '] (' + rect.x1 + ',' + rect.y1 + ')-(' + rect.x2 + ',' + rect.y2 +
      ')，' + data.grade_counts.length + ' 档计数', 'info');
  } catch (e) {
    toast('查询失败: ' + e.message, 'err');
    $('queryResult').className = 'query-result';
    $('queryResult').textContent = '查询失败: ' + e.message;
  }
}

$('btnQueryBase').addEventListener('click', () => runQuery('base'));
$('btnQueryOrder').addEventListener('click', () => runQuery('order'));
$('btnClearRectMark').addEventListener('click', () => {
  state.markRect = null;
  drawOverlays();
  $('queryResult').className = 'query-result muted';
  $('queryResult').textContent = '已清除框选标记。';
});

/* ---------------- compaction / refresh / polling ---------------- */

$('btnCompact').addEventListener('click', async () => {
  const btn = $('btnCompact');
  btn.disabled = true;
  const before = state.status ? state.status.volume_bytes : 0;
  logEvent('开始在线压实持久卷（读写不中断）…', 'info');
  toast('压实中，期间读写照常…');
  const t0 = performance.now();
  try {
    const res = await api('/api/compact', { method: 'POST', body: {} });
    const ms = Math.round(performance.now() - t0);
    logEvent('压实完成：卷占用 ' + fmtBytes(res.volume_bytes_before) +
      ' → ' + fmtBytes(res.volume_bytes) + '（快照 ' + fmtBytes(res.snapshot_bytes) +
      '，WAL ' + res.wal_bytes + ' B），耗时 ' + ms + ' ms；在途单 ' +
      res.active_order_count + ' 张', 'ok');
    toast('压实完成：' + fmtBytes(res.volume_bytes_before) + ' → ' + fmtBytes(res.volume_bytes), 'ok');
    await refreshStatus(false);
  } catch (e) {
    logEvent('压实失败: ' + e.message, 'err');
    toast('压实失败: ' + e.message, 'err');
    btn.disabled = false;
  }
});

$('btnRefresh').addEventListener('click', async () => {
  await refreshStatus(false);
  if (state.selectedId) await loadOrderDetail();
  await loadCanvasView();
  toast('已刷新');
});

$('btnClearLog').addEventListener('click', () => { $('eventLog').innerHTML = ''; });

document.querySelectorAll('#viewSeg .seg-btn').forEach((b) => {
  b.addEventListener('click', () => {
    if (b.dataset.view === 'order' && !state.selectedId) {
      toast('请先选择一张在途单', 'err');
      return;
    }
    setView(b.dataset.view);
  });
});

$('autoPoll').addEventListener('change', (e) => {
  if (e.target.checked) startPolling();
  else stopPolling();
});

function startPolling() {
  stopPolling();
  state.pollTimer = setInterval(() => { refreshStatus(true); }, 3000);
}
function stopPolling() {
  if (state.pollTimer) clearInterval(state.pollTimer);
  state.pollTimer = null;
}

/* ---------------- TIFF scanner-package intake ---------------- */

$('tiffFile').addEventListener('change', syncTiffButton);

$('btnUploadTiff').addEventListener('click', async () => {
  if (!state.selectedId) { toast('请先选择一张在途单', 'err'); return; }
  const file = $('tiffFile').files[0];
  if (!file) { toast('请选择 TIFF 扫描包', 'err'); return; }
  const cap = parseInt($('tiffCap').value, 10);
  if (!Number.isInteger(cap) || cap < 16384) {
    toast('解压字节上限必须是 >=16384 的整数', 'err'); return;
  }
  const btn = $('btnUploadTiff');
  btn.disabled = true;
  $('tiffResult').className = 'query-result';
  $('tiffResult').textContent = '上传解析中（' + fmtBytes(file.size) + '）…';
  try {
    const path = '/api/orders/' + encodeURIComponent(state.selectedId) +
      '/tiff?decompress_cap=' + encodeURIComponent(cap);
    const res = await api(path, { method: 'POST', body: file });
    $('tiffResult').className = 'query-result ok-text';
    $('tiffResult').textContent =
      '已接收 ' + res.pages + ' 页（含档码 ' + res.pages_with_grades +
      ' 页，' + (res.endian || '') + '，压缩 ' + res.compression +
      '），解压 ' + res.decompressed_bytes + ' B；本单暂存 ' +
      res.staged_count + ' 格 / ' + res.batch_count + ' 批。';
    logEvent('扫描包已并入订单 ' + state.selectedId + '：' + res.pages +
      ' 页，暂存 ' + res.staged_count + ' 格', 'ok');
    toast('扫描包已暂存到 ' + state.selectedId, 'ok');
    await refreshStatus(false);
    await loadOrderDetail();
    await loadCanvasView();
  } catch (e) {
    const d = e.data || {};
    $('tiffResult').className = 'query-result err-text';
    $('tiffResult').textContent = '整件拒收：' + (d.error || 'ERROR') +
      '（页 ' + (d.page ?? 0) + '，字节 ' + (d.offset ?? 0) + '）— ' + e.message;
    logEvent('扫描包拒收：' + (d.error || '') + ' 页=' + (d.page ?? 0) +
      ' 偏移=' + (d.offset ?? 0), 'err');
    toast('扫描包被整件拒收，原暂存不变', 'err');
  } finally {
    syncTiffButton();
  }
});

/* ---------------- retention water mark + downloads ---------------- */

$('btnSetWater').addEventListener('click', async () => {
  const mark = parseInt($('waterMark').value, 10);
  if (!Number.isInteger(mark) || mark < 0) {
    toast('水位版号必须是非负整数', 'err'); return;
  }
  try {
    const r = await api('/api/retention/water-mark', {
      method: 'POST', body: { water_mark: mark },
    });
    logEvent('留存水位' + (r.idempotent ? '保持' : '上调到') + ' v' +
      r.water_mark, r.idempotent ? 'info' : 'ok');
    toast('水位 = v' + r.water_mark, 'ok');
    await refreshStatus(false);
  } catch (e) {
    toast('水位调整失败: ' + e.message, 'err');
    logEvent('水位调整失败: ' + e.message, 'err');
  }
});

$('btnDownload').addEventListener('click', async () => {
  const from = parseInt($('dlFrom').value, 10);
  const to = parseInt($('dlTo').value, 10);
  if (![from, to].every(Number.isInteger)) {
    toast('版号区间必须是整数', 'err'); return;
  }
  const url = '/api/retention/download?from=' + from + '&to=' + to;
  try {
    const res = await fetch(url);
    if (!res.ok) {
      let detail = {};
      try { detail = await res.json(); } catch { /* non-JSON */ }
      throw Object.assign(new Error(detail.message || ('HTTP ' + res.status)),
        { status: res.status, data: detail });
    }
    const blob = await res.blob();
    const pages = res.headers.get('X-Retained-Pages') || '';
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'retained-v' + from + '-v' + to + '.tif';
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 4000);
    logEvent('已流式下载留存包 v' + from + '..v' + to + '（' + pages +
      ' 页，' + fmtBytes(blob.size) + '）', 'ok');
    toast('下载完成：' + fmtBytes(blob.size), 'ok');
    await refreshStatus(false);
  } catch (e) {
    const d = e.data || {};
    if (d.error === 'VERSION_PURGED') {
      toast('版号已清退，无法下载（留存下限 v' + d.water_mark + '）', 'err');
      logEvent('下载拒绝：版号已清退 ' + (d.purged_versions || []).join(','), 'err');
    } else {
      toast('下载失败: ' + e.message, 'err');
      logEvent('下载失败: ' + e.message, 'err');
    }
  }
});

/* ---------------- boot ---------------- */

async function boot() {
  updatePendingUI();
  try {
    await refreshStatus(false);
    await loadCanvasView();
    logEvent('工作台已连接：底图初始 v0 全空，可开单抽检', 'ok');
    startPolling();
  } catch (e) {
    $('queryResult').textContent = '无法连接后端服务: ' + e.message;
    toast('无法连接后端: ' + e.message, 'err');
  }
}

boot();
