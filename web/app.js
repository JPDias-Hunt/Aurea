'use strict';
/* Ledger web client. Plain JS, no build step, no external requests.
   All DOM is built with textContent (never innerHTML), so stored data can't inject markup. */

// ───────────────────────────────────────────────────────────── utilities
const S = { token: null, user: null, households: [], hid: null, currency: 'USD', role: 'viewer',
            accounts: [], cats: [], month: curMonth(), reportTab: 'overview', scope: 'all' };

const store = {
  get(k) { try { return JSON.parse(localStorage.getItem(k)); } catch { return null; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* private mode */ } },
  del(k) { try { localStorage.removeItem(k); } catch { /* ignore */ } },
};

function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  let value;
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (k === 'value') value = v;
    else if (v === true) e.setAttribute(k, '');
    else e.setAttribute(k, v);
  }
  for (const c of kids.flat(Infinity)) {
    if (c == null || c === false) continue;
    e.append(c.nodeType ? c : document.createTextNode(String(c)));
  }
  if (value !== undefined) e.value = value;
  return e;
}
const SVGNS = 'http://www.w3.org/2000/svg';
function svg(tag, attrs, ...kids) {
  const e = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
  for (const c of kids.flat()) if (c != null) e.append(c.nodeType ? c : document.createTextNode(String(c)));
  return e;
}

function pad(n) { return String(n).padStart(2, '0'); }
function curMonth() { const d = new Date(); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}`; }
function todayISO() { const d = new Date(); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; }
function shiftMonth(ym, delta) {
  const [y, m] = ym.split('-').map(Number); const i = y * 12 + (m - 1) + delta;
  return `${Math.floor(i / 12)}-${pad(i % 12 + 1)}`;
}
function monthBounds(ym) {
  const [y, m] = ym.split('-').map(Number);
  return [`${ym}-01`, `${ym}-${pad(new Date(y, m, 0).getDate())}`];
}
function monthLabel(ym, short) {
  const [y, m] = ym.split('-').map(Number);
  return new Intl.DateTimeFormat(undefined, { month: short ? 'short' : 'long', year: short ? '2-digit' : 'numeric' })
    .format(new Date(y, m - 1, 1));
}
function fmtDate(iso, opts) {
  const [y, m, d] = iso.split('-').map(Number);
  return new Intl.DateTimeFormat(undefined, opts || { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' })
    .format(new Date(y, m - 1, d));
}
function fmt(cents) {
  try { return new Intl.NumberFormat(undefined, { style: 'currency', currency: S.currency }).format(cents / 100); }
  catch { return (cents / 100).toFixed(2); }
}
function fmtCompact(cents) {
  return new Intl.NumberFormat(undefined, { notation: 'compact', maximumFractionDigits: 1 }).format(cents / 100);
}
function money(cents, cls) { return h('span', { class: `num ${cls || ''}` }, fmt(cents)); }
function pct(v) { return v == null ? '—' : `${v > 0 ? '+' : ''}${v}%`; }

/** "12,34", "1.234,56", "1,234.56", "12.5" -> cents (NaN when invalid). */
function parseMoney(str) {
  let s = String(str ?? '').trim().replace(/\s/g, '').replace(/[^\d.,-]/g, '');
  if (!s) return NaN;
  const neg = s.startsWith('-'); s = s.replace(/-/g, '');
  if (!s) return NaN;
  const dec = Math.max(s.lastIndexOf(','), s.lastIndexOf('.'));
  let int = s, frac = '';
  if (dec >= 0 && s.length - dec - 1 <= 2 && s.length - dec - 1 >= 1) { int = s.slice(0, dec); frac = s.slice(dec + 1); }
  int = int.replace(/[.,]/g, '') || '0';
  const cents = parseInt(int, 10) * 100 + parseInt((frac + '00').slice(0, 2), 10);
  if (!Number.isSafeInteger(cents) || cents > 1e12) return NaN;
  return neg ? -cents : cents;
}
const centsToInput = (c) => (c == null ? '' : (c / 100).toFixed(2));

function uuid() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const b = crypto.getRandomValues(new Uint8Array(16)); b[6] = (b[6] & 15) | 64; b[8] = (b[8] & 63) | 128;
  const x = [...b].map((v) => v.toString(16).padStart(2, '0')).join('');
  return `${x.slice(0, 8)}-${x.slice(8, 12)}-${x.slice(12, 16)}-${x.slice(16, 20)}-${x.slice(20)}`;
}

function toast(msg, kind) {
  const t = h('div', { class: `toast ${kind || ''}` }, msg);
  $('#toasts').append(t); setTimeout(() => t.remove(), kind === 'error' ? 6000 : 3000);
}
function $(sel, root) { return (root || document).querySelector(sel); }
const canWrite = () => S.role !== 'viewer';
const isAdmin = () => S.role === 'admin' || S.role === 'owner';

// ───────────────────────────────────────────────────────────── API
async function api(path, { method = 'GET', body, query, form, raw } = {}) {
  const url = new URL(path, location.origin);
  for (const [k, v] of Object.entries(query || {})) if (v != null && v !== '') url.searchParams.set(k, v);
  const headers = {};
  if (S.token) headers.Authorization = `Bearer ${S.token}`;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  let res;
  try {
    res = await fetch(url, { method, headers, body: form ?? (body !== undefined ? JSON.stringify(body) : undefined) });
  } catch {
    const e = new Error('Cannot reach the server.'); e.network = true; throw e;
  }
  if (res.status === 401 && S.token && !path.includes('/auth/login')) { logout(); throw new Error('Session expired. Please sign in again.'); }
  if (raw) return res;
  if (res.status === 204) return null;
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    const er = data && data.error ? data.error : {};
    let msg = er.message || `Request failed (${res.status})`;
    if (er.details && er.details.length) msg += ' ' + er.details.map((d) => `${d.field}: ${d.message}`).join('; ');
    if (er.request_id) msg += ` (ref ${er.request_id})`;
    const e = new Error(msg); e.code = er.code; e.status = res.status; e.data = er; throw e;
  }
  return data;
}
const H = (p) => `/api/h/${S.hid}${p}`;

// ───────────────────────────────────────────────────────────── offline outbox (new transactions)
const Outbox = {
  key() { return `fm.outbox.${S.hid}`; },
  list() { return store.get(this.key()) || []; },
  add(op) { const l = this.list(); l.push(op); store.set(this.key(), l); },
  async flush() {
    if (this.busy || !S.hid) return 0;
    this.busy = true; let sent = 0;
    try {
      for (;;) {
        const batch = this.list().slice(0, 50);
        if (!batch.length) break;
        const { results } = await api(H('/sync/push'), { method: 'POST', body: { ops: batch } });
        const done = new Set();
        for (const r of results) {
          done.add(r.op_id);
          if (r.status === 'ok') sent++;
          else toast(`A queued transaction was rejected: ${r.message || r.status}`, 'error');
        }
        store.set(this.key(), this.list().filter((o) => !done.has(o.op_id)));
      }
    } catch (e) { if (!e.network) toast(e.message, 'error'); } finally { this.busy = false; updatePending(); }
    return sent;
  },
};
function updatePending() {
  const n = S.hid ? Outbox.list().length : 0; const el = $('#pending');
  if (el) { el.textContent = n ? `${n} waiting to sync` : ''; el.hidden = !n; }
}

// ───────────────────────────────────────────────────────────── forms
function openForm({ title, fields, values = {}, submit = 'Save', onSubmit, extra = [], note }) {
  return new Promise((resolve) => {
    const dlg = h('dialog', { 'aria-label': title });
    const err = h('div', { class: 'error small', role: 'alert' });
    const inputs = {}; const wraps = {};
    const build = (f) => {
      const v = values[f.name];
      let el;
      if (f.type === 'select') {
        el = h('select', { name: f.name }, (f.options || []).map(([val, lab]) => h('option', { value: val }, lab)));
        el.value = v ?? ''; if (el.value !== String(v ?? '')) el.selectedIndex = 0;
      } else if (f.type === 'checkbox') {
        el = h('input', { type: 'checkbox', name: f.name }); el.checked = !!v;
      } else if (f.type === 'money') {
        el = h('input', { type: 'text', inputmode: 'decimal', name: f.name, value: centsToInput(v), autocomplete: 'off', placeholder: '0.00' });
      } else {
        el = h('input', { type: f.type || 'text', name: f.name, value: v ?? '', maxlength: f.maxlength, min: f.min, max: f.max,
          autocomplete: f.autocomplete || 'off', required: f.required, minlength: f.minlength });
      }
      inputs[f.name] = el;
      const wrap = f.type === 'checkbox' ? h('label', { class: 'check' }, el, f.label)
        : h('label', { class: 'field' }, f.label, el, f.hint ? h('span', { class: 'small' }, f.hint) : null);
      wraps[f.name] = wrap; return wrap;
    };
    const api_ = { setOptions(name, options) {
      const el = inputs[name]; const cur = el.value;
      el.replaceChildren(...options.map(([val, lab]) => h('option', { value: val }, lab)));
      el.value = cur; if (el.value !== cur) el.selectedIndex = 0;
    } };
    const read = () => {
      const out = {};
      for (const f of fields) {
        const el = inputs[f.name];
        if (f.type === 'checkbox') out[f.name] = el.checked;
        else if (f.type === 'money') {
          if (el.value.trim() === '') { if (f.required) throw new Error(`${f.label} is required.`); out[f.name] = null; continue; }
          const c = parseMoney(el.value); if (Number.isNaN(c)) throw new Error(`${f.label}: enter an amount like 12.50.`);
          out[f.name] = c;
        } else if (f.type === 'number') out[f.name] = el.value === '' ? null : Number(el.value);
        else if (f.type === 'select' || f.type === 'date') out[f.name] = el.value === '' ? null : el.value;
        else out[f.name] = el.value;
      }
      return out;
    };
    const submitBtn = h('button', { class: 'btn primary', type: 'submit' }, submit);
    const form = h('form', { method: 'dialog' },
      h('h2', null, title), note ? h('p', { class: 'muted small' }, note) : null,
      fields.map(build), err,
      h('div', { class: 'actions' },
        extra.map((x) => h('button', { type: 'button', class: `btn ${x.class || ''} left`, onclick: async () => {
          try { await x.onClick(); dlg.close('done'); } catch (e) { err.textContent = e.message; } } }, x.label)),
        h('button', { type: 'button', class: 'btn', onclick: () => dlg.close() }, 'Cancel'), submitBtn));
    form.addEventListener('submit', async (ev) => {
      ev.preventDefault(); err.textContent = ''; submitBtn.disabled = true;
      try { await onSubmit(read()); dlg.close('done'); } catch (e) { err.textContent = e.message; submitBtn.disabled = false; }
    });
    for (const f of fields) if (f.onChange) inputs[f.name].addEventListener('change', () => f.onChange(inputs[f.name].value, api_));
    for (const f of fields) if (f.onChange) f.onChange(inputs[f.name].value, api_);
    dlg.append(form); document.body.append(dlg);
    dlg.addEventListener('close', () => { const ok = dlg.returnValue === 'done'; dlg.remove(); resolve(ok); });
    dlg.showModal();
    const first = Object.values(inputs).find((i) => i.type !== 'checkbox'); if (first) first.focus();
  });
}
function confirmBox(title, message, label = 'Delete') {
  return openForm({ title, note: message, fields: [], submit: label, onSubmit: async () => {} });
}

// ───────────────────────────────────────────────────────────── reference data helpers
async function loadMeta() {
  const [a, c] = await Promise.all([api(H('/accounts'), { query: { limit: 500 } }), api(H('/categories'), { query: { limit: 500 } })]);
  S.accounts = a.items; S.cats = c.items;
}
const acctName = (id) => (S.accounts.find((a) => a.id === id) || {}).name || '—';
function catName(id) {
  const c = S.cats.find((x) => x.id === id); if (!c) return 'Uncategorized';
  const p = c.parent_id && S.cats.find((x) => x.id === c.parent_id);
  return p ? `${p.name} › ${c.name}` : c.name;
}
function accountOptions(includeId) {
  return S.accounts.filter((a) => !a.archived || a.id === includeId).map((a) => [a.id, a.name + (a.private ? ' (private)' : '')]);
}
function catOptions(kind, { none = 'Uncategorized', leafOnly = false } = {}) {
  const out = none ? [['', none]] : [];
  const tops = S.cats.filter((c) => c.kind === kind && !c.parent_id).sort((a, b) => a.name.localeCompare(b.name));
  for (const t of tops) {
    out.push([t.id, t.name]);
    if (!leafOnly) for (const s of S.cats.filter((c) => c.parent_id === t.id).sort((a, b) => a.name.localeCompare(b.name))) out.push([s.id, `${t.name} › ${s.name}`]);
  }
  return out;
}

// ───────────────────────────────────────────────────────────── charts
function barChart(rows) {
  const W = 760, Hh = 210, L = 46, B = 26, T = 8, R = 6;
  const max = Math.max(1, ...rows.flatMap((r) => [r.income_cents, r.expense_cents]));
  const y = (v) => T + (Hh - T - B) * (1 - v / max);
  const gw = (W - L - R) / rows.length; const bw = Math.min(20, gw / 2.8);
  const s = svg('svg', { class: 'chart', viewBox: `0 0 ${W} ${Hh}`, role: 'img', 'aria-label': 'Income and expenses by month' });
  for (const f of [0, .5, 1]) {
    s.append(svg('line', { class: 'grid', x1: L, x2: W - R, y1: y(max * f), y2: y(max * f) }), svg('text', { x: L - 6, y: y(max * f) + 4, 'text-anchor': 'end' }, fmtCompact(max * f)));
  }
  rows.forEach((r, i) => {
    const cx = L + gw * i + gw / 2;
    for (const [k, dx, color] of [['income_cents', -bw - 1, 'var(--income)'], ['expense_cents', 1, 'var(--expense)']]) {
      const top = y(r[k]);
      s.append(svg('rect', { x: cx + dx, y: top, width: bw, height: Math.max(0, Hh - B - top), rx: 3, fill: color },
        svg('title', null, `${monthLabel(r.month)}: ${k === 'income_cents' ? 'income' : 'expenses'} ${fmt(r[k])}`)));
    }
    s.append(svg('text', { x: cx, y: Hh - 8, 'text-anchor': 'middle' }, monthLabel(r.month, true)));
  });
  return h('div', null, s, h('div', { class: 'legend' },
    h('span', null, h('i', { style: 'background:var(--income)' }), 'Income'), h('span', null, h('i', { style: 'background:var(--expense)' }), 'Expenses')));
}
function lineChart(points) {
  const W = 640, Hh = 200, L = 52, B = 26, T = 10, R = 26;
  const vals = points.map((p) => p.value); const lo = Math.min(0, ...vals), hi = Math.max(1, ...vals);
  const x = (i) => L + (W - L - R) * (points.length === 1 ? .5 : i / (points.length - 1));
  const y = (v) => T + (Hh - T - B) * (1 - (v - lo) / (hi - lo));
  const s = svg('svg', { class: 'chart', viewBox: `0 0 ${W} ${Hh}`, role: 'img', 'aria-label': 'Projected balance by month' });
  for (const f of [lo, 0, hi]) s.append(svg('line', { class: 'grid', x1: L, x2: W - R, y1: y(f), y2: y(f) }), svg('text', { x: L - 6, y: y(f) + 4, 'text-anchor': 'end' }, fmtCompact(f)));
  s.append(svg('polyline', { points: points.map((p, i) => `${x(i)},${y(p.value)}`).join(' '), fill: 'none', stroke: 'var(--accent)', 'stroke-width': 2.5, 'stroke-linejoin': 'round' }));
  points.forEach((p, i) => {
    s.append(svg('circle', { cx: x(i), cy: y(p.value), r: 4, fill: p.value < 0 ? 'var(--bad)' : 'var(--accent)' }, svg('title', null, `${p.label}: ${fmt(p.value)}`)));
    if (points.length <= 13 || i % 2 === 0) s.append(svg('text', { x: x(i), y: Hh - 8, 'text-anchor': 'middle' }, p.label));
  });
  return s;
}
function bar(value, total, over) {
  const p = total > 0 ? Math.min(100, value / total * 100) : (value > 0 ? 100 : 0);
  const cls = over ? 'bar over' : (total > 0 && value / total >= .8 ? 'bar warn' : 'bar');
  const i = h('i'); i.style.width = `${p}%`;
  return h('div', { class: cls, role: 'progressbar', 'aria-valuenow': Math.round(p), 'aria-valuemin': 0, 'aria-valuemax': 100 }, i);
}

// ───────────────────────────────────────────────────────────── shared UI pieces
function monthNav() {
  return h('div', { class: 'row' },
    h('button', { class: 'btn small', 'aria-label': 'Previous month', onclick: () => { S.month = shiftMonth(S.month, -1); route(); } }, '‹'),
    h('strong', { style: 'min-width:9ch;text-align:center' }, monthLabel(S.month)),
    h('button', { class: 'btn small', 'aria-label': 'Next month', onclick: () => { S.month = shiftMonth(S.month, 1); route(); } }, '›'));
}
function pageHead(title, ...right) { return h('div', { class: 'topbar' }, h('h1', null, title), h('div', { class: 'row' }, right)); }
function empty(msg, action) { return h('div', { class: 'empty' }, h('p', null, msg), action || null); }
function seg(options, current, onPick) {
  return h('div', { class: 'seg', role: 'group' }, options.map(([v, l]) => h('button', { type: 'button', 'aria-pressed': String(v === current), onclick: () => onPick(v) }, l)));
}
async function guarded(fn) { try { await fn(); } catch (e) { toast(e.message, 'error'); } }

// ───────────────────────────────────────────────────────────── transaction dialog
async function txDialog(tx) {
  const editing = !!tx; const kind0 = tx ? tx.kind : 'expense';
  const usable = S.accounts.filter((a) => !a.archived);
  const lastOk = usable.find((a) => a.id === store.get('fm.lastAccount'));
  const defAcct = tx ? tx.account_id : (lastOk || usable.find((a) => !a.private) || usable[0] || {}).id;
  const accountsSel = accountOptions(tx && tx.account_id);
  if (!accountsSel.length) { toast('Create an account first (Manage → Accounts).', 'error'); location.hash = '#/manage'; return; }
  const ok = await openForm({
    title: editing ? 'Edit transaction' : 'New transaction', submit: editing ? 'Save' : 'Add',
    values: { kind: kind0, amount_cents: tx && tx.amount_cents, date: tx ? tx.date : todayISO(), account_id: defAcct, category_id: tx && tx.category_id, description: tx ? tx.description : '' },
    fields: [
      { name: 'kind', label: 'Type', type: 'select', options: [['expense', 'Expense'], ['income', 'Income']],
        onChange: (v, a) => a.setOptions('category_id', catOptions(v)) },
      { name: 'amount_cents', label: 'Amount', type: 'money', required: true },
      { name: 'date', label: 'Date', type: 'date', required: true },
      { name: 'account_id', label: 'Account', type: 'select', options: accountsSel },
      { name: 'category_id', label: 'Category', type: 'select', options: catOptions(kind0) },
      { name: 'description', label: 'Description', maxlength: 200 },
    ],
    extra: editing ? [{ label: 'Delete', class: 'danger', onClick: async () => { await api(H(`/transactions/${tx.id}`), { method: 'DELETE' }); toast('Deleted'); } }] : [],
    onSubmit: async (v) => {
      if (!(v.amount_cents > 0)) throw new Error('Amount must be greater than zero.');
      store.set('fm.lastAccount', v.account_id);
      if (editing) { await api(H(`/transactions/${tx.id}`), { method: 'PATCH', body: v }); toast('Saved'); return; }
      Outbox.add({ op_id: uuid(), table: 'transactions', op: 'upsert', id: uuid(), base_version: null, data: v });
      updatePending();
      const sent = await Outbox.flush();
      toast(sent ? 'Added' : 'Saved on this device — will sync when online');
    },
  });
  if (ok) route();
}

function txRow(t, pending) {
  const name = t.description || catName(t.category_id);
  return h('div', { class: 'tx', role: 'button', tabindex: 0, onclick: () => { if (!pending && canWrite()) txDialog(t); },
    onkeydown: (e) => { if (e.key === 'Enter' && !pending && canWrite()) txDialog(t); } },
  h('div', { class: 'title' }, name, ' ', pending ? h('span', { class: 'badge pending' }, 'pending') : null,
    t.recurring_id ? h('span', { class: 'badge' }, 'recurring') : null),
  h('div', { class: 'meta' }, [t.description ? catName(t.category_id) : null, acctName(t.account_id)].filter(Boolean).join(' · ')),
  h('div', { class: `amt num ${t.kind}` }, (t.kind === 'income' ? '+' : '−'), fmt(t.amount_cents)));
}

// ───────────────────────────────────────────────────────────── views
const views = {};

views.dashboard = async () => {
  const [d1, d2] = monthBounds(S.month);
  const [sum, bal, bud, series, fc, recent] = await Promise.all([
    api(H('/reports/summary'), { query: { from: d1, to: d2 } }), api(H('/balances')),
    api(H('/reports/budget'), { query: { month: S.month } }), api(H('/reports/monthly'), { query: { months: 6, end: S.month } }),
    api(H('/reports/forecast'), { query: { months: 6 } }), api(H('/transactions'), { query: { limit: 6, date_from: d1, date_to: d2 } })]);
  const stat = (label, v, cls) => h('div', { class: 'card stat' }, h('div', { class: 'label' }, label), h('div', { class: `value num ${cls || ''}` }, fmt(v)));
  const neg = fc.months.find((m) => m.negative);
  return h('div', null, pageHead('Overview', monthNav(), canWrite() ? h('button', { class: 'btn primary', onclick: () => txDialog() }, '+ Transaction') : null),
    h('div', { class: 'grid' }, stat('Income', sum.income_cents, 'income'), stat('Expenses', sum.expense_cents, 'expense'),
      stat('Net', sum.net_cents, sum.net_cents < 0 ? 'neg' : ''), stat('Total balance', bal.total_cents, bal.total_cents < 0 ? 'neg' : '')),
    h('div', { class: 'card' }, h('h2', null, 'Last 6 months'), series.every((r) => !r.income_cents && !r.expense_cents) ? empty('No activity yet.') : barChart(series)),
    h('div', { class: 'grid', style: 'margin-top:1rem' },
      h('div', { class: 'card' }, h('h2', null, 'Budgets', h('a', { href: '#/budgets', class: 'small' }, 'Manage')),
        bud.items.length ? bud.items.slice(0, 5).map((i) => h('div', { class: 'stack', style: 'margin-bottom:.7rem' },
          h('div', { class: 'row between' }, h('span', null, i.category), h('span', { class: 'small muted num' }, `${fmt(i.spent_cents)} / ${fmt(i.budget_cents)}`)),
          bar(i.spent_cents, i.budget_cents, i.status === 'over'))) : empty('No budgets for this month.', h('a', { href: '#/budgets' }, 'Set one up'))),
      h('div', { class: 'card' }, h('h2', null, 'Forecast', h('a', { href: '#/reports', class: 'small', onclick: () => { S.reportTab = 'forecast'; } }, 'Details')),
        neg ? h('p', { class: 'neg small' }, `Balance is projected to go negative in ${monthLabel(neg.month)}.`) : null,
        lineChart(fc.months.map((m) => ({ label: monthLabel(m.month, true), value: m.end_balance_cents }))))),
    h('div', { class: 'card' }, h('h2', null, 'Recent transactions', h('a', { href: '#/transactions', class: 'small' }, 'All')),
      recent.items.length ? recent.items.map((t) => txRow(t)) : empty('Nothing recorded this month.')));
};

views.transactions = async () => {
  const f = S.txFilter || (S.txFilter = { account_id: '', category_id: '', kind: '', q: '' });
  const [d1, d2] = monthBounds(S.month); const PAGE = 50;
  const list = h('div'); const more = h('button', { class: 'btn', style: 'margin-top:.75rem' }, 'Load more');
  let offset = 0;
  const pending = Outbox.list().filter((o) => o.table === 'transactions');
  const load = async () => {
    const r = await api(H('/transactions'), { query: { date_from: d1, date_to: d2, limit: PAGE, offset, account_id: f.account_id, category_id: f.category_id, kind: f.kind, q: f.q } });
    let last = list.dataset.last || '';
    if (offset === 0) { list.replaceChildren(); last = ''; if (!r.items.length && !pending.length) list.append(empty('No transactions match.')); }
    for (const t of r.items) { if (t.date !== last) { list.append(h('div', { class: 'day' }, fmtDate(t.date))); last = t.date; } list.append(txRow(t)); }
    list.dataset.last = last; offset += r.items.length; more.hidden = offset >= r.total;
  };
  more.onclick = () => guarded(load);
  let timer; const reload = () => { offset = 0; guarded(load); };
  const sel = (name, opts) => { const s = h('select', { 'aria-label': name, onchange: (e) => { f[name] = e.target.value; reload(); } }, opts.map(([v, l]) => h('option', { value: v }, l))); s.value = f[name]; return s; };
  const search = h('input', { type: 'search', placeholder: 'Search description', value: f.q, 'aria-label': 'Search', oninput: (e) => { clearTimeout(timer); timer = setTimeout(() => { f.q = e.target.value; reload(); }, 250); } });
  const cats = [['', 'All categories'], ...catOptions('expense', { none: null }), ...catOptions('income', { none: null }).map(([v, l]) => [v, `${l} (income)`])];
  const node = h('div', null, pageHead('Transactions', monthNav(), canWrite() ? h('button', { class: 'btn primary', onclick: () => txDialog() }, '+ Add') : null),
    h('div', { class: 'row', style: 'margin-bottom:1rem' }, search, sel('account_id', [['', 'All accounts'], ...S.accounts.map((a) => [a.id, a.name])]), sel('category_id', cats), sel('kind', [['', 'Income & expense'], ['income', 'Income'], ['expense', 'Expense']])),
    h('div', { class: 'card' }, pending.length ? [h('div', { class: 'day' }, 'Waiting to sync'), pending.map((o) => txRow({ ...o.data, kind: o.data.kind, amount_cents: o.data.amount_cents }, true))] : null, list, more));
  await load(); return node;
};

views.budgets = async () => {
  const [d1, d2] = monthBounds(S.month);
  const [bud, sum, list] = await Promise.all([api(H('/reports/budget'), { query: { month: S.month } }),
    api(H('/reports/summary'), { query: { from: d1, to: d2, scope: 'shared' } }), api(H('/budgets'), { query: { month: S.month, limit: 500 } })]);
  const byCat = Object.fromEntries(list.items.map((b) => [b.category_id, b]));
  const spent = {}; for (const t of sum.expenses_by_category) { if (t.category_id) spent[t.category_id] = t.total_cents; for (const c of t.children) spent[c.category_id] = c.total_cents; }
  const row = (c, sub) => {
    const b = byCat[c.id]; const sp = spent[c.id] || 0;
    const input = h('input', { class: 'num', inputmode: 'decimal', placeholder: 'No budget', value: b ? centsToInput(b.amount_cents) : '', disabled: !isAdmin(), 'aria-label': `Budget for ${c.name}`,
      onchange: () => guarded(async () => {
        const v = input.value.trim();
        if (v === '') { if (b) await api(H(`/budgets/${b.id}`), { method: 'DELETE' }); }
        else { const cents = parseMoney(v); if (!(cents >= 0)) throw new Error('Enter an amount like 250.00'); b ? await api(H(`/budgets/${b.id}`), { method: 'PATCH', body: { amount_cents: cents } }) : await api(H('/budgets'), { method: 'POST', body: { category_id: c.id, month: S.month, amount_cents: cents } }); }
        route();
      }) });
    return h('div', { class: `brow ${sub ? 'sub' : ''}` }, h('div', null, c.name, h('div', { class: 'small muted' }, b ? `${fmt(sp)} of ${fmt(b.amount_cents)}` : `${fmt(sp)} spent`)),
      b ? bar(sp, b.amount_cents, sp > b.amount_cents) : h('span', { class: 'nobar' }), input);
  };
  const tops = S.cats.filter((c) => c.kind === 'expense' && !c.parent_id).sort((a, b) => a.name.localeCompare(b.name));
  const prev = shiftMonth(S.month, -1);
  return h('div', null, pageHead('Budgets', monthNav(), isAdmin() ? h('button', { class: 'btn', onclick: () => guarded(async () => {
    const r = await api(H('/budgets/copy'), { method: 'POST', query: { source: prev, target: S.month } }); toast(`Copied ${r.copied} budget(s) from ${monthLabel(prev)}`); route(); }) }, `Copy from ${monthLabel(prev, true)}`) : null),
  h('div', { class: 'grid' }, h('div', { class: 'card stat' }, h('div', { class: 'label' }, 'Budgeted'), h('div', { class: 'value num' }, fmt(bud.total_budget_cents))),
    h('div', { class: 'card stat' }, h('div', { class: 'label' }, 'Spent (budgeted)'), h('div', { class: 'value num' }, fmt(bud.total_spent_cents))),
    h('div', { class: 'card stat' }, h('div', { class: 'label' }, 'Remaining'), h('div', { class: `value num ${bud.total_remaining_cents < 0 ? 'neg' : ''}` }, fmt(bud.total_remaining_cents)))),
  h('div', { class: 'card' }, h('p', { class: 'muted small' }, 'Budgets track shared accounts. A budget on a category also covers its subcategories, so set it on either the parent or its subcategories, not both.'),
    tops.length ? tops.map((t) => [row(t), S.cats.filter((c) => c.parent_id === t.id).sort((a, b) => a.name.localeCompare(b.name)).map((c) => row(c, true))]) : empty('Create expense categories first.', h('a', { href: '#/manage' }, 'Go to Manage'))));
};

const FREQ = { daily: 'day', weekly: 'week', monthly: 'month', yearly: 'year' };
const freqText = (r) => (r.interval === 1 ? { daily: 'Daily', weekly: 'Weekly', monthly: 'Monthly', yearly: 'Yearly' }[r.frequency] : `Every ${r.interval} ${FREQ[r.frequency]}s`);
async function recurringDialog(r) {
  const kind0 = r ? r.kind : 'expense';
  const ok = await openForm({ title: r ? 'Edit recurring transaction' : 'New recurring transaction',
    note: 'A start date in the past will create the missed transactions the next time processing runs.',
    values: r || { kind: 'expense', frequency: 'monthly', interval: 1, start_date: todayISO(), account_id: (S.accounts.find((a) => !a.archived) || {}).id, active: true },
    fields: [
      { name: 'kind', label: 'Type', type: 'select', options: [['expense', 'Expense'], ['income', 'Income']], onChange: (v, a) => a.setOptions('category_id', catOptions(v)) },
      { name: 'amount_cents', label: 'Amount', type: 'money', required: true },
      { name: 'account_id', label: 'Account', type: 'select', options: accountOptions(r && r.account_id) },
      { name: 'category_id', label: 'Category', type: 'select', options: catOptions(kind0) },
      { name: 'description', label: 'Description', maxlength: 200 },
      { name: 'frequency', label: 'Repeats', type: 'select', options: [['daily', 'Daily'], ['weekly', 'Weekly'], ['monthly', 'Monthly'], ['yearly', 'Yearly']] },
      { name: 'interval', label: 'Every N periods', type: 'number', min: 1, max: 366 },
      { name: 'start_date', label: 'Start date', type: 'date', required: true },
      { name: 'end_date', label: 'End date (optional)', type: 'date' },
      { name: 'active', label: 'Active', type: 'checkbox' }],
    extra: r ? [{ label: 'Delete', class: 'danger', onClick: () => api(H(`/recurring/${r.id}`), { method: 'DELETE' }) }] : [],
    onSubmit: async (v) => { if (!(v.amount_cents > 0)) throw new Error('Amount must be greater than zero.'); v.interval = v.interval || 1;
      if (r) await api(H(`/recurring/${r.id}`), { method: 'PATCH', body: v }); else await api(H('/recurring'), { method: 'POST', body: v }); } });
  if (ok) route();
}
views.recurring = async () => {
  const { items } = await api(H('/recurring'), { query: { limit: 500 } });
  return h('div', null, pageHead('Recurring', canWrite() ? [h('button', { class: 'btn', onclick: () => guarded(async () => { const r = await api(H('/recurring/process'), { method: 'POST' }); toast(`Processed: ${r.created} new transaction(s)`); route(); }) }, 'Run now'),
    h('button', { class: 'btn primary', onclick: () => recurringDialog() }, '+ New')] : null),
  h('div', { class: 'card' }, h('p', { class: 'muted small' }, 'The server generates these automatically on schedule, including any that were missed while it was offline.'),
    items.length ? h('div', { class: 'scroll-x' }, h('table', null, h('thead', null, h('tr', null, ['What', 'Account', 'Schedule', 'Next', 'Amount'].map((t, i) => h('th', { class: i === 4 ? 'right' : '' }, t)))),
      h('tbody', null, items.map((r) => h('tr', { style: canWrite() ? 'cursor:pointer' : '', onclick: () => canWrite() && recurringDialog(r) },
        h('td', null, r.description || catName(r.category_id), r.active ? null : [' ', h('span', { class: 'badge' }, r.end_date ? 'finished' : 'paused')]),
        h('td', null, acctName(r.account_id)), h('td', null, freqText(r)), h('td', null, r.active ? fmtDate(r.next_due, { day: 'numeric', month: 'short', year: 'numeric' }) : '—'),
        h('td', { class: `right num ${r.kind}` }, (r.kind === 'income' ? '+' : '−') + fmt(r.amount_cents))))))) : empty('No recurring transactions yet.')));
};

function breakdown(rows, total) {
  if (!rows.length) return empty('Nothing in this period.');
  return rows.map((t) => {
    const head = h('div', { class: 'brow' }, h('span', null, t.name), bar(t.total_cents, total), h('span', { class: 'num' }, fmt(t.total_cents), ' ', h('span', { class: 'small muted' }, `${Math.round(t.share * 100)}%`)));
    return t.children.length ? h('details', null, h('summary', { style: 'list-style:none;cursor:pointer' }, head),
      t.children.map((c) => h('div', { class: 'brow sub' }, h('span', null, c.name), h('span'), h('span', { class: 'num' }, fmt(c.total_cents)))),
      t.direct_cents ? h('div', { class: 'brow sub muted' }, h('span', null, `${t.name} (other)`), h('span'), h('span', { class: 'num' }, fmt(t.direct_cents))) : null) : head;
  });
}
views.reports = async () => {
  const tab = S.reportTab; const scopeSel = h('select', { 'aria-label': 'Accounts', onchange: (e) => { S.scope = e.target.value; route(); } }, [['all', 'All my accounts'], ['shared', 'Shared only'], ['mine', 'My private only']].map(([v, l]) => h('option', { value: v }, l)));
  scopeSel.value = S.scope;
  const head = pageHead('Reports', scopeSel);
  const tabs = h('div', { style: 'margin-bottom:1rem;overflow-x:auto' }, seg([['overview', 'Overview'], ['compare', 'Compare'], ['trends', 'Trends'], ['forecast', 'Forecast']], tab, (v) => { S.reportTab = v; route(); }));
  let body;
  if (tab === 'overview') {
    const [d1, d2] = monthBounds(S.month); const r = await api(H('/reports/summary'), { query: { from: d1, to: d2, scope: S.scope } });
    body = h('div', null, h('div', { class: 'row between', style: 'margin-bottom:1rem' }, monthNav()),
      h('div', { class: 'grid' }, h('div', { class: 'card stat' }, h('div', { class: 'label' }, 'Income'), h('div', { class: 'value num income' }, fmt(r.income_cents))),
        h('div', { class: 'card stat' }, h('div', { class: 'label' }, 'Expenses'), h('div', { class: 'value num expense' }, fmt(r.expense_cents))),
        h('div', { class: 'card stat' }, h('div', { class: 'label' }, 'Net'), h('div', { class: `value num ${r.net_cents < 0 ? 'neg' : ''}` }, fmt(r.net_cents)))),
      h('div', { class: 'grid', style: 'margin-top:1rem' }, h('div', { class: 'card' }, h('h2', null, 'Expenses by category'), breakdown(r.expenses_by_category, r.expense_cents)),
        h('div', { class: 'card' }, h('h2', null, 'Income by category'), breakdown(r.income_by_category, r.income_cents))));
  } else if (tab === 'compare') {
    const a = S.cmpA || shiftMonth(curMonth(), -1), b = S.cmpB || curMonth();
    const r = await api(H('/reports/compare'), { query: { a, b, scope: S.scope } });
    const mi = (val, key) => h('input', { type: 'month', value: val, 'aria-label': key, onchange: (e) => { if (/^\d{4}-\d{2}$/.test(e.target.value)) { S[key] = e.target.value; route(); } } });
    const tbl = (title, rows) => h('div', { class: 'card' }, h('h2', null, title), rows.length ? h('div', { class: 'scroll-x' }, h('table', null, h('thead', null, h('tr', null, h('th', null, 'Category'), h('th', { class: 'right' }, monthLabel(a, true)), h('th', { class: 'right' }, monthLabel(b, true)), h('th', { class: 'right' }, 'Change'), h('th', { class: 'right' }, '%'))),
      h('tbody', null, rows.map((x) => h('tr', null, h('td', null, x.name), h('td', { class: 'right num' }, fmt(x.a_cents)), h('td', { class: 'right num' }, fmt(x.b_cents)), h('td', { class: 'right num' }, (x.delta_cents > 0 ? '+' : '') + fmt(x.delta_cents)), h('td', { class: 'right num muted' }, pct(x.delta_pct))))))) : empty('No data.'));
    const t = r.totals;
    body = h('div', null, h('div', { class: 'row', style: 'margin-bottom:1rem' }, mi(a, 'cmpA'), h('span', { class: 'muted' }, 'vs'), mi(b, 'cmpB')),
      h('div', { class: 'card' }, h('table', null, h('thead', null, h('tr', null, h('th', null, ''), h('th', { class: 'right' }, monthLabel(a, true)), h('th', { class: 'right' }, monthLabel(b, true)), h('th', { class: 'right' }, 'Change'), h('th', { class: 'right' }, '%'))),
        h('tbody', null, [['Income', 'income_cents'], ['Expenses', 'expense_cents'], ['Net', 'net_cents']].map(([l, k]) => h('tr', null, h('td', null, l), h('td', { class: 'right num' }, fmt(t[k].a_cents)), h('td', { class: 'right num' }, fmt(t[k].b_cents)), h('td', { class: 'right num' }, (t[k].delta_cents > 0 ? '+' : '') + fmt(t[k].delta_cents)), h('td', { class: 'right num muted' }, pct(t[k].delta_pct))))))),
      h('div', { class: 'grid', style: 'margin-top:1rem' }, tbl('Expenses', r.expense_by_category), tbl('Income', r.income_by_category)));
  } else if (tab === 'trends') {
    const rows = await api(H('/reports/monthly'), { query: { months: 12, scope: S.scope } });
    body = h('div', { class: 'card' }, h('h2', null, 'Last 12 months'), barChart(rows), h('div', { class: 'scroll-x', style: 'margin-top:1rem' }, h('table', null, h('thead', null, h('tr', null, ['Month', 'Income', 'Expenses', 'Net'].map((x, i) => h('th', { class: i ? 'right' : '' }, x)))),
      h('tbody', null, rows.slice().reverse().map((m) => h('tr', null, h('td', null, monthLabel(m.month)), h('td', { class: 'right num income' }, fmt(m.income_cents)), h('td', { class: 'right num expense' }, fmt(m.expense_cents)), h('td', { class: `right num ${m.net_cents < 0 ? 'neg' : ''}` }, fmt(m.net_cents))))))));
  } else {
    const n = S.fcMonths || 6; const f = await api(H('/reports/forecast'), { query: { months: n, scope: S.scope } });
    const A = f.assumptions;
    body = h('div', null, h('div', { class: 'row', style: 'margin-bottom:1rem' }, seg([[3, '3 mo'], [6, '6 mo'], [12, '12 mo'], [24, '24 mo']], n, (v) => { S.fcMonths = v; route(); })),
      h('div', { class: 'card' }, h('h2', null, 'Projected balance'), h('p', { class: 'muted small' }, `Starting from ${fmt(f.starting_balance_cents)} today.`), lineChart(f.months.map((m) => ({ label: monthLabel(m.month, true), value: m.end_balance_cents }))),
        h('div', { class: 'scroll-x', style: 'margin-top:1rem' }, h('table', null, h('thead', null, h('tr', null, ['Month', 'Recurring in', 'Recurring out', 'Estimated in', 'Estimated out', 'End balance'].map((x, i) => h('th', { class: i ? 'right' : '' }, x)))),
          h('tbody', null, f.months.map((m) => h('tr', null, h('td', null, monthLabel(m.month)), h('td', { class: 'right num' }, fmt(m.recurring_income_cents + m.scheduled_income_cents)), h('td', { class: 'right num' }, fmt(m.recurring_expense_cents + m.scheduled_expense_cents)),
            h('td', { class: 'right num muted' }, fmt(m.estimated_income_cents)), h('td', { class: 'right num muted' }, fmt(m.estimated_expense_cents)), h('td', { class: `right num ${m.negative ? 'neg' : ''}` }, fmt(m.end_balance_cents)))))))),
      h('p', { class: 'muted small' }, A.history_months_used ? `Recurring and already-scheduled items are exact. "Estimated" is the average of your last ${A.history_months_used} month(s) of other activity (${fmt(A.avg_monthly_variable_income_cents)} in, ${fmt(A.avg_monthly_variable_expense_cents)} out per month).` : 'Not enough history yet to estimate day-to-day spending, so only recurring and scheduled items are projected.'));
  }
  return h('div', null, head, tabs, body);
};

async function accountDialog(a) {
  const ok = await openForm({ title: a ? 'Edit account' : 'New account', values: a || { type: 'checking', opening_balance_cents: 0 },
    fields: [{ name: 'name', label: 'Name', required: true, maxlength: 80 },
      { name: 'type', label: 'Type', type: 'select', options: [['checking', 'Checking'], ['savings', 'Savings'], ['cash', 'Cash'], ['credit_card', 'Credit card'], ['investment', 'Investment'], ['other', 'Other']] },
      { name: 'opening_balance_cents', label: 'Opening balance', type: 'money', hint: 'Use a negative number for credit cards or debt.' },
      ...(a ? [{ name: 'archived', label: 'Archived (hide from new transactions)', type: 'checkbox' }]
        : [{ name: 'private', label: 'Private — only I can see this account', type: 'checkbox' }])],
    extra: a ? [{ label: 'Delete', class: 'danger', onClick: async () => { if (!confirm('Delete this account and ALL its transactions?')) throw new Error('Cancelled'); await api(H(`/accounts/${a.id}`), { method: 'DELETE' }); } }] : [],
    onSubmit: async (v) => { v.opening_balance_cents = v.opening_balance_cents || 0; if (a) await api(H(`/accounts/${a.id}`), { method: 'PATCH', body: v }); else await api(H('/accounts'), { method: 'POST', body: v }); } });
  if (ok) { await loadMeta(); route(); }
}
async function categoryDialog(c, parent, kindHint) {
  const kind = c ? c.kind : (parent ? parent.kind : kindHint);
  const ok = await openForm({ title: c ? 'Edit category' : (parent ? `New subcategory of ${parent.name}` : `New ${kind} category`), values: c || {},
    fields: [{ name: 'name', label: 'Name', required: true, maxlength: 80 }],
    extra: c ? [{ label: 'Delete', class: 'danger', onClick: () => api(H(`/categories/${c.id}`), { method: 'DELETE' }) }] : [],
    onSubmit: async (v) => { if (c) await api(H(`/categories/${c.id}`), { method: 'PATCH', body: { name: v.name } }); else await api(H('/categories'), { method: 'POST', body: { name: v.name, kind, parent_id: parent ? parent.id : null } }); } });
  if (ok) { await loadMeta(); route(); }
}
views.manage = async () => {
  const [bal, members] = await Promise.all([api(H('/balances')), api(H('/members'))]);
  const balOf = Object.fromEntries(bal.items.map((b) => [b.account_id, b.balance_cents]));
  const catBlock = (kind, title) => h('div', { class: 'card' }, h('h2', null, title, isAdmin() ? h('button', { class: 'btn small', onclick: () => categoryDialog(null, null, kind) }, '+ Add') : null),
    S.cats.filter((c) => c.kind === kind && !c.parent_id).sort((a, b) => a.name.localeCompare(b.name)).map((c) => h('div', null,
      h('div', { class: 'row between', style: 'padding:.3rem 0' }, h('strong', null, c.name), isAdmin() ? h('span', { class: 'row' }, h('button', { class: 'btn small', onclick: () => categoryDialog(null, c) }, '+ Sub'), h('button', { class: 'btn small', onclick: () => categoryDialog(c) }, 'Edit')) : null),
      S.cats.filter((s) => s.parent_id === c.id).sort((a, b) => a.name.localeCompare(b.name)).map((s) => h('div', { class: 'row between muted', style: 'padding:.2rem 0 .2rem 1.2rem' }, s.name, isAdmin() ? h('button', { class: 'btn small', onclick: () => categoryDialog(s) }, 'Edit') : null)))));
  const hh = S.households.find((x) => x.id === S.hid);
  const editHousehold = async () => {
    const ok = await openForm({ title: 'Household settings', values: { name: hh.name, currency: hh.currency },
      fields: [{ name: 'name', label: 'Name', required: true, maxlength: 80 },
        { name: 'currency', label: 'Currency (3-letter code)', required: true, maxlength: 3, hint: 'e.g. BRL, USD, EUR. Changes how amounts are displayed; it does not convert existing amounts.' }],
      onSubmit: async (v) => { const r = await api(H(''), { method: 'PATCH', body: { name: v.name, currency: v.currency.toUpperCase() } }); hh.name = r.name; hh.currency = r.currency; S.currency = r.currency; } });
    if (ok) { renderShell(); route(); }
  };
  return h('div', null, pageHead('Manage'),
    h('div', { class: 'card' }, h('h2', null, 'Household', isAdmin() ? h('button', { class: 'btn small', onclick: editHousehold }, 'Edit') : null),
      h('p', null, hh.name, ' · ', h('strong', null, hh.currency), h('span', { class: 'muted small' }, ' — amounts are shown in this currency'))),
    h('div', { class: 'card' }, h('h2', null, 'Accounts', h('button', { class: 'btn small', onclick: () => accountDialog() }, '+ Add')),
      S.accounts.length ? S.accounts.map((a) => h('div', { class: 'row between', style: 'padding:.4rem 0;border-bottom:1px solid var(--line)' },
        h('div', null, a.name, ' ', a.private ? h('span', { class: 'badge' }, 'private') : null, a.archived ? h('span', { class: 'badge' }, 'archived') : null, h('div', { class: 'small muted' }, a.type.replace('_', ' '))),
        h('div', { class: 'row' }, money(balOf[a.id] || 0, (balOf[a.id] || 0) < 0 ? 'neg' : ''), (a.private ? a.owner_user_id === S.user.id : isAdmin()) ? h('button', { class: 'btn small', onclick: () => accountDialog(a) }, 'Edit') : null))) : empty('No accounts yet — add one to start recording transactions.')),
    h('div', { class: 'grid', style: 'margin-top:1rem' }, catBlock('expense', 'Expense categories'), catBlock('income', 'Income categories')),
    h('div', { class: 'card' }, h('h2', null, 'Household members', isAdmin() ? h('button', { class: 'btn small', onclick: async () => { const ok = await openForm({ title: 'Add member', note: 'They must already have an account on this server.', fields: [{ name: 'email', label: 'Email', type: 'email', required: true }, { name: 'role', label: 'Role', type: 'select', options: [['member', 'Member — add & edit transactions'], ['viewer', 'Viewer — read only'], ['admin', 'Admin — also manage accounts, budgets, members']] }], onSubmit: (v) => api(H('/members'), { method: 'POST', body: v }) }); if (ok) route(); } }, '+ Add') : null),
      members.map((m) => h('div', { class: 'row between', style: 'padding:.4rem 0' }, h('div', null, m.name, m.user_id === S.user.id ? ' (you)' : '', h('div', { class: 'small muted' }, m.email)),
        h('div', { class: 'row' }, m.role === 'owner' || !isAdmin() || m.user_id === S.user.id ? h('span', { class: 'badge' }, m.role) : h('select', { 'aria-label': `Role of ${m.name}`, onchange: (e) => guarded(async () => { await api(H(`/members/${m.user_id}`), { method: 'PATCH', body: { role: e.target.value } }); toast('Role updated'); }) }, ['viewer', 'member', 'admin'].map((r) => h('option', { value: r, selected: r === m.role }, r))),
          m.role !== 'owner' && (isAdmin() || m.user_id === S.user.id) ? h('button', { class: 'btn small danger', onclick: () => guarded(async () => { if (!confirm(m.user_id === S.user.id ? 'Leave this household?' : `Remove ${m.name}?`)) return; await api(H(`/members/${m.user_id}`), { method: 'DELETE' }); if (m.user_id === S.user.id) location.reload(); else route(); }) }, m.user_id === S.user.id ? 'Leave' : 'Remove') : null)))),
    h('div', { class: 'card' }, h('h2', null, 'Account'), h('div', { class: 'row' },
      h('button', { class: 'btn', onclick: async () => { await openForm({ title: 'Change password', fields: [{ name: 'current_password', label: 'Current password', type: 'password', required: true, autocomplete: 'current-password' }, { name: 'new_password', label: 'New password (10+ characters)', type: 'password', required: true, minlength: 10, autocomplete: 'new-password' }], onSubmit: async (v) => { await api('/api/auth/password', { method: 'POST', body: v }); logout(); } }); } }, 'Change password'),
      h('button', { class: 'btn', onclick: () => guarded(async () => { await api('/api/auth/logout-all', { method: 'POST' }); logout(); }) }, 'Sign out everywhere'),
      h('button', { class: 'btn', onclick: logout }, 'Sign out'))));
};

views.data = async () => {
  const acctSel = h('select', { 'aria-label': 'Default account' }, S.accounts.filter((a) => !a.archived).map((a) => h('option', { value: a.id }, a.name)));
  const file = h('input', { type: 'file', accept: '.csv,text/csv', 'aria-label': 'CSV file' });
  const dateFmt = h('select', { 'aria-label': 'Date format' }, [['%Y-%m-%d', '2026-03-31'], ['%d/%m/%Y', '31/03/2026'], ['%m/%d/%Y', '03/31/2026']].map(([v, l]) => h('option', { value: v }, l)));
  const dec = h('select', { 'aria-label': 'Decimal separator' }, [['.', '1,234.56'], [',', '1.234,56']].map(([v, l]) => h('option', { value: v }, l)));
  const result = h('div', { class: 'stack' });
  const run = (dry) => guarded(async () => {
    if (!file.files[0]) throw new Error('Choose a CSV file first.');
    const fd = new FormData(); fd.append('file', file.files[0]);
    const r = await api(H('/csv/import'), { method: 'POST', form: fd, query: { date_format: dateFmt.value, decimal: dec.value, default_account_id: acctSel.value, dry_run: dry } });
    result.replaceChildren(h('div', { class: 'card' }, h('h3', null, r.dry_run ? 'Preview (nothing saved)' : 'Import finished'),
      h('p', null, `${r.imported} to import · ${r.duplicates_skipped} already present · ${r.categories_created} new categories · ${r.error_count} problem row(s)`),
      r.errors.length ? h('ul', { class: 'small' }, r.errors.map((e) => h('li', null, `Line ${e.line}: ${e.message}`))) : null));
    if (!dry) { await loadMeta(); }
  });
  const exp = () => guarded(async () => {
    const res = await api(H('/csv/export'), { raw: true }); if (!res.ok) throw new Error('Export failed');
    const url = URL.createObjectURL(await res.blob()); const a = h('a', { href: url, download: `transactions-${todayISO()}.csv` }); document.body.append(a); a.click(); a.remove(); URL.revokeObjectURL(url);
  });
  return h('div', null, pageHead('Import & export'),
    h('div', { class: 'card' }, h('h2', null, 'Export'), h('p', { class: 'muted small' }, 'Every transaction you can see, as a CSV that opens in Excel, Google Sheets or LibreOffice.'), h('button', { class: 'btn primary', onclick: exp }, 'Download CSV')),
    canWrite() ? h('div', { class: 'card' }, h('h2', null, 'Import'), h('p', { class: 'muted small' }, 'Columns: date, amount (required); type, account, category, subcategory, description (optional). Without a type column, negative amounts are expenses. Rows already in the app are skipped, so re-importing is safe.'),
      h('div', { class: 'stack' }, file, h('div', { class: 'row' }, h('label', { class: 'field' }, 'Account when none given', acctSel), h('label', { class: 'field' }, 'Dates', dateFmt), h('label', { class: 'field' }, 'Numbers', dec)),
        h('div', { class: 'row' }, h('button', { class: 'btn', onclick: () => run(true) }, 'Preview'), h('button', { class: 'btn primary', onclick: () => run(false) }, 'Import')), result)) : null);
};

views.more = async () => h('div', null, pageHead('More'), h('div', { class: 'card' }, ['recurring', 'manage', 'data'].map((k) => h('p', null, h('a', { href: `#/${k}` }, NAV.find((n) => n[0] === k)[1])))));

// ───────────────────────────────────────────────────────────── shell, routing, auth
const NAV = [['dashboard', 'Overview', 1], ['transactions', 'Transactions', 1], ['budgets', 'Budgets', 1], ['reports', 'Reports', 1],
  ['recurring', 'Recurring'], ['manage', 'Manage'], ['data', 'Import & export']];

function renderShell() {
  const hhSel = h('select', { 'aria-label': 'Household', onchange: async (e) => {
    if (e.target.value === '__new') { e.target.value = S.hid; const ok = await openForm({ title: 'New household', fields: [{ name: 'name', label: 'Name', required: true }, { name: 'currency', label: 'Currency (ISO code)', required: true, maxlength: 3, hint: 'e.g. USD, EUR, BRL' }], values: { currency: S.currency },
      onSubmit: async (v) => { const hh = await api('/api/households', { method: 'POST', body: v }); S.households.push({ ...hh }); await switchHousehold(hh.id); } }); return; }
    await switchHousehold(e.target.value); } },
  S.households.map((x) => h('option', { value: x.id }, x.name)), h('option', { value: '__new' }, '+ New household…'));
  hhSel.value = S.hid;
  const link = (n) => h('a', { href: `#/${n[0]}`, 'data-r': n[0] }, n[1]);
  $('#app').replaceChildren(h('div', { class: 'shell' },
    h('aside', { class: 'side' }, h('div', { class: 'brand' }, 'Ledger'), h('nav', null, NAV.map(link)), h('div', { class: 'spacer' }),
      h('div', { class: 'small muted', style: 'padding:0 .6rem' }, S.user.name, h('br'), S.user.email)),
    h('main', { class: 'main' }, h('div', { class: 'topbar' }, h('div', { class: 'who' }, hhSel, h('span', { class: 'badge' }, S.role)),
      h('div', { class: 'row' }, h('span', { id: 'pending', class: 'badge pending', hidden: true }), h('span', { id: 'offline', class: 'badge bad', hidden: true }, 'offline'))),
    h('div', { id: 'view' })),
    h('nav', { class: 'tabbar', 'aria-label': 'Main' }, [...NAV.filter((n) => n[2]).map(link), h('a', { href: '#/more', 'data-r': 'more' }, 'More')])));
  updatePending(); updateOnline();
}
function updateOnline() { const el = $('#offline'); if (el) el.hidden = navigator.onLine; }
async function switchHousehold(id) {
  S.hid = id; store.set('fm.hid', id); const hh = S.households.find((x) => x.id === id); S.currency = hh.currency; S.role = hh.role;
  await loadMeta(); S.txFilter = null; renderShell(); route(); Outbox.flush();
}
let routeSeq = 0;
async function route() {
  if (!S.token || !$('#view')) return;
  const name = (location.hash.replace(/^#\//, '') || 'dashboard').split('?')[0]; const view = views[name] ? name : 'dashboard'; const seq = ++routeSeq;
  document.querySelectorAll('[data-r]').forEach((a) => (a.dataset.r === view || (view !== 'dashboard' && ['recurring', 'manage', 'data'].includes(view) && a.dataset.r === 'more') ? a.setAttribute('aria-current', 'page') : a.removeAttribute('aria-current')));
  const root = $('#view'); root.replaceChildren(h('div', { class: 'loading' }, 'Loading…'));
  try { const node = await views[view](); if (seq === routeSeq) root.replaceChildren(node); window.scrollTo(0, 0); }
  catch (e) { if (seq === routeSeq) root.replaceChildren(h('div', { class: 'card' }, h('p', { class: 'error' }, e.network ? 'Cannot reach the server. Check your connection.' : e.message), h('button', { class: 'btn', onclick: route }, 'Retry'))); }
}
function logout() {
  S.token = null; S.user = null; store.del('fm.token'); S.hid = null; showAuth();
}
function showAuth(mode = 'login', msg) {
  const reg = mode === 'register';
  const form = h('form', { onsubmit: async (e) => {
    e.preventDefault(); const f = new FormData(e.target); const btn = $('button', e.target); btn.disabled = true; err.textContent = '';
    try {
      const r = await api(reg ? '/api/auth/register' : '/api/auth/login', { method: 'POST', body: { email: f.get('email'), password: f.get('password'), ...(reg ? { name: f.get('name') } : {}) } });
      S.token = r.token; store.set('fm.token', r.token); await enter();
    } catch (ex) { err.textContent = ex.message; btn.disabled = false; }
  } },
  reg ? h('label', { class: 'field' }, 'Your name', h('input', { name: 'name', required: true, maxlength: 80, autocomplete: 'name' })) : null,
  h('label', { class: 'field' }, 'Email', h('input', { name: 'email', type: 'email', required: true, autocomplete: 'username' })),
  h('label', { class: 'field' }, reg ? 'Password (10+ characters)' : 'Password', h('input', { name: 'password', type: 'password', required: true, minlength: reg ? 10 : 1, autocomplete: reg ? 'new-password' : 'current-password' })),
  h('button', { class: 'btn primary', type: 'submit' }, reg ? 'Create account' : 'Sign in'));
  const err = h('p', { class: 'error small', role: 'alert' }, msg || '');
  $('#app').replaceChildren(h('div', { class: 'auth' }, h('div', { class: 'card' }, h('h1', null, 'Ledger'), h('p', { class: 'muted' }, reg ? 'Create your account on this server.' : 'Sign in to your household finances.'), form, err,
    h('p', { class: 'small' }, reg ? 'Already registered? ' : 'New here? ', h('a', { href: '#', onclick: (e) => { e.preventDefault(); showAuth(reg ? 'login' : 'register'); } }, reg ? 'Sign in' : 'Create an account')))));
}
async function enter() {
  const me = await api('/api/auth/me'); S.user = me; S.households = me.households;
  const saved = store.get('fm.hid'); const hh = S.households.find((x) => x.id === saved) || S.households[0];
  S.hid = hh.id; S.currency = hh.currency; S.role = hh.role; store.set('fm.hid', hh.id);
  await loadMeta(); renderShell(); route(); Outbox.flush();
}

window.addEventListener('hashchange', route);
window.addEventListener('online', () => { updateOnline(); Outbox.flush().then((n) => { if (n) { toast(`Synced ${n} transaction(s)`); route(); } }); });
window.addEventListener('offline', updateOnline);
document.addEventListener('visibilitychange', () => { if (!document.hidden && S.token) Outbox.flush(); });

(async function boot() {
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
  S.token = store.get('fm.token');
  if (!S.token) return showAuth();
  try { await enter(); } catch (e) { if (e.network) { $('#app').replaceChildren(h('div', { class: 'auth' }, h('div', { class: 'card' }, h('h1', null, 'Ledger'), h('p', null, 'Cannot reach the server.'), h('button', { class: 'btn primary', onclick: () => location.reload() }, 'Retry')))); } else showAuth(); }
})();
