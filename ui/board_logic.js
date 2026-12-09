export const LBL = {
  q: 'queued',
  b: 'briefing',
  w: 'brief-ready',
  r: 'implementing',
  a: 'reviewing',
  v: 'revising',
  d: 'done',
  x: 'failed',
  e: 'merged',
};

export const STATE_ORDER = ['b', 'w', 'r', 'a', 'v', 'q', 'x', 'd', 'e'];
export let STALE_MS = 12 * 3600 * 1000;
export let STUCK_LANE_MS = 15 * 60 * 1000;
export let HEARTBEAT_WARN_SEC = 300;
export let UPDATE_STALE_MS = 300000;
export const TERMINAL_STATES = new Set(['d', 'e', 'x']);

export function configureThresholds(t) {
  if (!t || typeof t !== 'object') return;
  const posInt = v => Number.isInteger(v) && v > 0;
  if (posInt(t.stale_ms)) STALE_MS = t.stale_ms;
  if (posInt(t.stuck_ms)) STUCK_LANE_MS = t.stuck_ms;
  if (posInt(t.heartbeat_warn_ms)) {
    HEARTBEAT_WARN_SEC = t.heartbeat_warn_ms / 1000;
    UPDATE_STALE_MS = t.heartbeat_warn_ms;
  }
}

export function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
  }[c]));
}

export function enc(p) {
  return String(p).split('/').map(encodeURIComponent).join('/');
}

export function briefRel(p) {
  if (p == null) return '';
  const s = String(p).replace(/\\/g, '/').replace(/^\.\//, '');
  if (!s || s.split('/').some(x => x === '..')) return '';
  const m = s.match(/(?:^|\/)prompts\/(.+)$/);
  const raw = m ? m[1] : (s.startsWith('/') ? s.split('/').pop() : s);
  const parts = raw.split('/').filter(Boolean);
  if (!parts.length || parts.some(x => x === '.' || x === '..')) return '';
  return parts.join('/');
}

export function worktreeRel(w) {
  if (!w) return '';
  const norm = String(w).replace(/\\/g, '/').replace(/^\.\//, '');
  const m = norm.match(/(?:^|\/)\.worktrees\/(.+)$/);
  if (!m) return '';
  const parts = m[1].replace(/\/$/, '').split('/').filter(Boolean);
  if (!parts.length || parts.some(x => x === '.' || x === '..')) return '';
  return parts.join('/');
}

export function ago(ts, now = Date.now()) {
  if (!ts) return '';
  const m = Math.round((now - ts) / 60000);
  if (m < 1) return 'now';
  if (m < 60) return m + 'm ago';
  const h = Math.floor(m / 60), rm = m % 60;
  if (h < 24) return h + 'h' + (rm ? ' ' + rm + 'm' : '') + ' ago';
  return Math.floor(h / 24) + 'd ago';
}

export function fmtDur(ms) {
  if (!ms || ms < 1000) return '';
  const s = Math.round(ms / 1000);
  if (s < 60) return '+' + s + 's';
  const m = Math.floor(s / 60), rs = s % 60;
  if (m < 60) return '+' + m + 'm' + (rs ? ' ' + rs + 's' : '');
  const h = Math.floor(m / 60), rm = m % 60;
  return '+' + h + 'h' + (rm ? ' ' + rm + 'm' : '');
}

export function classifyAge(atMs, quiet = false, now = Date.now()) {
  const minutes = Math.round((now - Number(atMs || 0)) / 60000);
  return {
    minutes,
    text: minutes < 1 ? '' : minutes + 'm',
    warn: minutes >= (STUCK_LANE_MS / 60000) && !quiet,
  };
}

export function classifyHeartbeat(hbMs, now = Date.now()) {
  const seconds = Math.max(0, Math.round((now - Number(hbMs || 0)) / 1000));
  return {
    seconds,
    text: seconds < 60 ? (seconds + 's') : (Math.round(seconds / 60) + 'm'),
    warn: seconds >= HEARTBEAT_WARN_SEC,
  };
}

export function isUpdateStale(ts, live, now = Date.now()) {
  return Boolean(live && ts && (now - ts) > UPDATE_STALE_MS);
}

export function isLiveBatch(b, detailDoc, now = Date.now()) {
  if (!b) return false;
  const doc = detailDoc !== undefined ? detailDoc : b._doc;
  const done = doc ? Boolean(doc.done) : Boolean(b.done);
  if (done) return false;
  const ts = (doc && doc.ts) || b.ts || 0;
  return (now - ts) < STALE_MS;
}

export function countStuckLanes(doc, now = Date.now()) {
  if (!doc || !Array.isArray(doc.lanes)) return 0;
  return doc.lanes.filter(l => {
    const quiet = TERMINAL_STATES.has(l.state);
    return !quiet && l.at && (now - l.at) >= STUCK_LANE_MS;
  }).length;
}

export function fmtTok(n) {
  const v = Number(n) || 0;
  if (v >= 1e6) return (v / 1e6).toFixed(v >= 10e6 ? 1 : 2).replace(/\.0+$/, '') + 'M';
  if (v >= 1e3) return (v / 1e3).toFixed(v >= 100e3 ? 0 : 1).replace(/\.0$/, '') + 'k';
  return String(v);
}

export function sumUsage(doc, laneId) {
  const u = doc && doc.usage;
  if (!u || typeof u !== 'object') return null;
  let tin = 0, tout = 0, tcache = 0, treas = 0, count = 0;
  let peak = 0, drops = 0, cold = 0, steps = 0, hasPeak = false, hasMetrics = false;
  let cost = 0, hasCost = false;
  Object.entries(u).forEach(([, rec]) => {
    if (!rec || typeof rec !== 'object') return;
    if (laneId !== undefined && rec.lane !== laneId) return;
    tin += Number(rec.in) || 0;
    tout += Number(rec.out) || 0;
    tcache += Number(rec.cache) || 0;
    treas += Number(rec.reasoning) || 0;
    if (rec.peak_ctx != null) { peak = Math.max(peak, Number(rec.peak_ctx) || 0); hasPeak = true; hasMetrics = true; }
    if (rec.cache_drops != null) { drops += Number(rec.cache_drops) || 0; hasMetrics = true; }
    if (rec.cold_in != null) { cold += Number(rec.cold_in) || 0; hasMetrics = true; }
    if (rec.steps != null) { steps += Number(rec.steps) || 0; hasMetrics = true; }
    if (rec.cost != null) { cost += Number(rec.cost) || 0; hasCost = true; }
    count++;
  });
  if (!count || (tin === 0 && tout === 0 && tcache === 0 && treas === 0)) return null;
  const cachePct = (tin + tcache) > 0 ? 100 * tcache / (tin + tcache) : null;
  const out = {
    in: tin,
    out: tout,
    cache: tcache,
    reasoning: treas,
    sessions: count,
    peak_ctx: hasPeak ? peak : 0,
    cache_drops: drops,
    cold_in: cold,
    steps: steps,
    metrics: hasMetrics,
    cachePct: cachePct,
  };
  if (hasCost) out.cost = Math.round(cost * 1e6) / 1e6;
  return out;
}

export function fmtCost(v) {
  const n = Number(v);
  if (!isFinite(n)) return '—';
  return '$' + (Math.abs(n) >= 1 ? n.toFixed(2) : n.toFixed(4));
}

export function cachePctOf(tok) {
  if (!tok) return null;
  if (tok.cachePct != null) return tok.cachePct;
  const denom = (Number(tok.in) || 0) + (Number(tok.cache) || 0);
  return denom > 0 ? 100 * (Number(tok.cache) || 0) / denom : null;
}

export function hasCacheMetrics(tok) {
  if (!tok) return false;
  if (typeof tok.metrics === 'boolean') return tok.metrics;
  return tok.peak_ctx != null || tok.cache_drops != null || tok.cold_in != null || tok.steps != null;
}

export function shouldWarnCache(tok) {
  if (!tok) return false;
  const cp = cachePctOf(tok);
  return (Number(tok.cache_drops) || 0) > 0 || (hasCacheMetrics(tok) && cp != null && cp < 90);
}

export function tokTitle(tok, extra) {
  if (!tok) return '';
  const parts = [`in: ${(Number(tok.in) || 0).toLocaleString()}`, `out: ${(Number(tok.out) || 0).toLocaleString()}`];
  if (tok.cache) parts.push(`cache read: ${(Number(tok.cache) || 0).toLocaleString()}`);
  const cp = cachePctOf(tok);
  if (cp != null) parts.push(`cache hit ${cp.toFixed(1)}%`);
  if (tok.peak_ctx) parts.push(`peak ctx ${fmtTok(tok.peak_ctx)}`);
  if (tok.cache_drops) parts.push(`cache drops ${tok.cache_drops}${tok.cold_in ? ` (+${fmtTok(tok.cold_in)} cold)` : ''}`);
  if (tok.steps) parts.push(`steps ${tok.steps}`);
  if (tok.reasoning) parts.push(`reasoning: ${(Number(tok.reasoning) || 0).toLocaleString()}`);
  if (tok.cost != null) parts.push(`cost ≈ ${fmtCost(tok.cost)}`);
  if (tok.sessions > 1) parts.push(`${tok.sessions} sessions`);
  if (extra) parts.push(extra);
  return parts.join(' · ');
}

export function aggregateActiveTokens(activeBatches) {
  const activeTok = {
    in: 0,
    out: 0,
    cache: 0,
    reasoning: 0,
    peak_ctx: 0,
    cache_drops: 0,
    cold_in: 0,
    steps: 0,
    metrics: false,
  };
  let cost = 0, hasCost = false;
  (activeBatches || []).forEach(b => {
    const t = b && b.tokens;
    if (!t) return;
    activeTok.in += Number(t.in) || 0;
    activeTok.out += Number(t.out) || 0;
    activeTok.cache += Number(t.cache) || 0;
    activeTok.reasoning += Number(t.reasoning) || 0;
    if (t.cost != null) { cost += Number(t.cost) || 0; hasCost = true; }
    if (hasCacheMetrics(t)) {
      activeTok.metrics = true;
      if (t.peak_ctx != null) activeTok.peak_ctx = Math.max(activeTok.peak_ctx, Number(t.peak_ctx) || 0);
      if (t.cache_drops != null) activeTok.cache_drops += Number(t.cache_drops) || 0;
      if (t.cold_in != null) activeTok.cold_in += Number(t.cold_in) || 0;
      if (t.steps != null) activeTok.steps += Number(t.steps) || 0;
    }
  });
  if (hasCost) activeTok.cost = Math.round(cost * 1e6) / 1e6;
  return activeTok;
}

export function normalizeRepos(doc) {
  if (!doc) return {};
  if (doc.repos && Object.keys(doc.repos).length) return doc.repos;
  if (doc.repo) return { [doc.repo]: doc.base || '' };
  return {};
}

export function effectiveBatch(b, detailDoc) {
  if (!detailDoc) return { ...b, kind: b.kind || 'team' };
  const lanes = detailDoc.lanes || [];
  const states = {};
  lanes.forEach(l => { states[l.state] = (states[l.state] || 0) + 1; });
  const repos = normalizeRepos(detailDoc);
  return {
    ...b,
    kind: detailDoc.kind || b.kind || 'team',
    title: detailDoc.title || b.title || '',
    done: Boolean(detailDoc.done),
    ts: detailDoc.ts || b.ts || 0,
    updated: detailDoc.updated || b.updated || '',
    repos,
    lane_count: lanes.length,
    states,
    note: lanes.length === 1 ? (lanes[0].note || '') : (b.note || ''),
    evidence: lanes.length === 1 ? (lanes[0].evidence || '') : (b.evidence || ''),
    tokens: sumUsage(detailDoc) || b.tokens || null,
    _doc: detailDoc,
  };
}

function lookupDetail(detailMap, batchId) {
  if (!detailMap) return undefined;
  const entry = detailMap instanceof Map ? detailMap.get(batchId) : detailMap[batchId];
  if (!entry) return undefined;
  return entry.doc !== undefined ? entry.doc : entry;
}

export function partitionBatches(rawBatches, detailMap, now = Date.now()) {
  const batches = (rawBatches || []).map(b => effectiveBatch(b, lookupDetail(detailMap, b.batch)));
  const active = [], stale = [], done = [];
  batches.forEach(b => {
    if (b.done) done.push(b);
    else if (isLiveBatch(b, b._doc, now)) active.push(b);
    else stale.push(b);
  });
  return { batches, active, stale, done };
}

export function deriveMonitorSummary(activeBatches) {
  const repoOwners = new Map();
  const itemOwners = new Map();
  const totals = { b: 0, w: 0, r: 0, a: 0, v: 0, q: 0, d: 0, x: 0, e: 0 };
  const kindCounts = { team: 0, ship: 0, agent: 0 };
  const list = activeBatches || [];
  const activeTok = aggregateActiveTokens(list);
  list.forEach(b => {
    const k = b.kind || 'team';
    if (k in kindCounts) kindCounts[k]++;
    Object.keys(b.repos || {}).forEach(r => {
      if (!repoOwners.has(r)) repoOwners.set(r, []);
      repoOwners.get(r).push(b);
    });
    (b.items || []).forEach(it => {
      if (!itemOwners.has(it)) itemOwners.set(it, []);
      itemOwners.get(it).push(b);
    });
    Object.entries(b.states || {}).forEach(([sk, v]) => {
      if (sk in totals) totals[sk] += v;
    });
  });
  const sharedRepos = new Set(
    [...repoOwners.entries()].filter(([, bs]) => bs.length > 1).map(([r]) => r)
  );
  const dupItems = [...itemOwners.entries()].filter(([, bs]) => bs.length > 1);
  return { repoOwners, itemOwners, sharedRepos, dupItems, totals, kindCounts, activeTok };
}

export function filterBatchesByKind(list, kindFilter) {
  const arr = list || [];
  if (!kindFilter || kindFilter === 'all') return arr.slice();
  return arr.filter(b => (b.kind || 'team') === kindFilter);
}

export function filterBatchesByQuery(list, query) {
  const arr = list || [];
  const q = String(query == null ? '' : query).trim().toLowerCase();
  if (!q) return arr.slice();
  return arr.filter(b => {
    const parts = [b.batch, b.kind, b.title, b.note, b.evidence];
    if (Array.isArray(b.items)) parts.push(...b.items);
    parts.push(...Object.keys(b.repos || {}));
    if (Array.isArray(b.lead_sessions)) parts.push(...b.lead_sessions);
    const doc = b._doc;
    if (doc && Array.isArray(doc.lanes)) {
      doc.lanes.forEach(l => {
        if (!l || typeof l !== 'object') return;
        parts.push(l.id, l.note, l.brief, l.session);
        if (Array.isArray(l.sessions)) parts.push(...l.sessions);
      });
    }
    return parts.some(p => p != null && String(p).toLowerCase().includes(q));
  });
}

// Port of agent_monitor/state.py DEFAULT_ITEM_RE (same regex, global flag).
const ITEM_RE = /\b([A-Z]{2,}(?:-[A-Z0-9]+)*)-(\d+)((?:\s*,\s*\d+)*)\b/g;

// Port of extract_item_ids() (state.py): sorted unique "PREFIX-NUM" ids with
// ", N" continuations expanded; prefix uppercased.
export function extractItemIds(text) {
  if (!text) return [];
  const ids = new Set();
  ITEM_RE.lastIndex = 0;
  let m;
  while ((m = ITEM_RE.exec(String(text))) !== null) {
    const prefix = m[1].toUpperCase();
    ids.add(prefix + '-' + m[2]);
    for (const extra of (m[3] || '').match(/\d+/g) || []) {
      ids.add(prefix + '-' + extra);
    }
  }
  return Array.from(ids).sort();
}

// One row per item ID over the given (already kind/query-filtered) effective
// batches: all owners, lane attribution via _doc.lanes[].items, no mutation.
export function buildItemRows(batches) {
  const rows = new Map();
  (batches || []).forEach(b => {
    const kind = b.kind || 'team';
    const laneClaims = [];
    if (b._doc && Array.isArray(b._doc.lanes)) {
      b._doc.lanes.forEach(l => {
        if (!l || typeof l !== 'object') return;
        const ids = extractItemIds(l.items);
        if (ids.length) laneClaims.push({ id: l.id, ids: new Set(ids) });
      });
    }
    (b.items || []).forEach(it => {
      const laneIds = laneClaims.filter(c => c.ids.has(it)).map(c => c.id);
      if (!rows.has(it)) rows.set(it, { item: it, owners: [] });
      rows.get(it).owners.push({
        batch: b.batch,
        kind,
        ts: b.ts || 0,
        updated: b.updated || '',
        done: Boolean(b.done),
        states: b.states || {},
        evidence: b.evidence || '',
        laneIds,
      });
    });
  });
  return Array.from(rows.values()).sort((a, b) => (a.item < b.item ? -1 : a.item > b.item ? 1 : 0));
}

// One row per repo over the given effective batches: base pins from the repos
// map, attributed lanes (lane.repo → sole repo → all repos), merged = state-e
// count. No mutation.
export function buildRepoRows(batches) {
  const rows = new Map();
  const ensure = repo => {
    if (!rows.has(repo)) rows.set(repo, { repo, bases: new Set(), lanes: [] });
    return rows.get(repo);
  };
  (batches || []).forEach(b => {
    const repos = b.repos || {};
    const repoKeys = Object.keys(repos);
    repoKeys.forEach(r => {
      const row = ensure(r);
      if (repos[r]) row.bases.add(repos[r]);
    });
    const lanes = (b._doc && Array.isArray(b._doc.lanes)) ? b._doc.lanes : [];
    lanes.forEach(l => {
      if (!l || typeof l !== 'object') return;
      const targets = l.repo ? [l.repo] : repoKeys;
      targets.forEach(r => {
        ensure(r).lanes.push({
          batch: b.batch,
          laneId: l.id || '',
          state: l.state || 'q',
          branch: l.branch || '',
          worktree: l.worktree || '',
        });
      });
    });
  });
  const out = Array.from(rows.values());
  out.forEach(r => { r.merged = r.lanes.filter(l => l.state === 'e').length; });
  out.sort((a, b) => (a.repo < b.repo ? -1 : a.repo > b.repo ? 1 : 0));
  return out;
}

export function itemTableHtml(rows, queryActive, now = Date.now()) {
  if (!rows.length) {
    return `<div class="dim" style="font-size:12px">${queryActive ? 'no items match' : 'None.'}</div>`;
  }
  const body = rows.map(r => {
    const owners = r.owners.map(o =>
      `${kindBadge(o.kind)}<a href="/?batch=${encodeURIComponent(o.batch)}">${esc(o.batch)}</a>`
    ).join(' · ');
    const laneIds = [...new Set(r.owners.flatMap(o => o.laneIds || []))];
    const lanesHtml = laneIds.length ? laneIds.map(id => esc(id)).join(', ') : '—';
    const chips = r.owners
      .flatMap(o => Object.entries(o.states || {}).filter(([, n]) => n))
      .map(([st, n]) => `<span class="chip s-${esc(st)}" title="${esc(LBL[st] || st)}">${esc(n)} ${esc(LBL[st] || st)}</span>`)
      .join('');
    const evidence = [...new Set(r.owners.map(o => o.evidence).filter(Boolean))].map(esc).join(' · ') || '—';
    const newest = r.owners.reduce((mx, o) => Math.max(mx, o.ts || 0), 0);
    const liveOwner = r.owners.some(o => !o.done);
    const pill = r.owners.length > 1 ? `<span class="warn-pill">${r.owners.length} runs</span>` : '';
    return `<tr>
<td class="id"><b>${esc(r.item)}</b>${pill}</td>
<td>${owners}</td>
<td>${lanesHtml}</td>
<td><div class="chips">${chips || '<span class="dim">—</span>'}</div></td>
<td class="ev">${evidence}</td>
<td style="white-space:nowrap"><span class="dim" data-ago="${newest}" data-live="${liveOwner ? 1 : 0}">${esc(ago(newest, now))}</span></td>
</tr>`;
  }).join('');
  return `<div class="wrap"><table>
<thead><tr><th>Item</th><th>Owners</th><th>Lanes</th><th>States</th><th>Evidence</th><th>Age</th></tr></thead>
<tbody>${body}</tbody>
</table></div>`;
}

export function repoTableHtml(rows, queryActive, sharedRepos) {
  if (!rows.length) {
    return `<div class="dim" style="font-size:12px">${queryActive ? 'no repos match' : 'None.'}</div>`;
  }
  const body = rows.map(r => {
    const shared = sharedRepos && sharedRepos.has(r.repo);
    const bases = [...r.bases].filter(Boolean).map(esc).join(', ') || '—';
    const branches = [...new Set(r.lanes.map(l => l.branch).filter(Boolean))].map(esc).join(', ') || '—';
    const wts = [...new Set(r.lanes.map(l => l.worktree).filter(Boolean))].map(w => wtCell({ worktree: w })).join(' ') || '—';
    const chips = r.lanes.map(l =>
      `<span class="chip s-${esc(l.state)}" title="${esc(l.batch + ' · ' + l.laneId + ' (' + (LBL[l.state] || l.state) + ')')}">${esc(l.laneId)}:${esc(l.state)}</span>`
    ).join('');
    return `<tr>
<td><span class="repo-tag${shared ? ' shared' : ''}">${esc(r.repo)}</span></td>
<td>${bases}</td>
<td>${branches}</td>
<td>${wts}</td>
<td><div class="chips">${chips || '<span class="dim">—</span>'}</div></td>
<td>${r.merged}/${r.lanes.length}</td>
</tr>`;
  }).join('');
  return `<div class="wrap"><table>
<thead><tr><th>Repo</th><th>Base</th><th>Branches</th><th>Worktrees</th><th>Lanes</th><th>Merge</th></tr></thead>
<tbody>${body}</tbody>
</table></div>`;
}

function batchTokenTotal(b) {
  const t = (b._doc && sumUsage(b._doc)) || b.tokens;
  return t ? (Number(t.in) || 0) + (Number(t.out) || 0) : 0;
}

export function batchStart(b) {
  // Immutable start time used for ordering: the `created` stamp written at registration,
  // falling back to the <prefix>-YYYYmmdd-HHMM batch ID for runs from before the stamp.
  const created = (b || {}).created;
  if (typeof created === 'number' && created > 0) return created;
  const m = /(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})/.exec((b || {}).batch || '');
  if (!m) return 0;
  const [y, mo, d, h, mi] = m.slice(1).map(Number);
  if (mo < 1 || mo > 12 || d < 1 || d > 31 || h > 23 || mi > 59) return 0;
  return new Date(y, mo - 1, d, h, mi).getTime() || 0;
}

export function sortBatches(list, sortKey) {
  const arr = (list || []).slice();
  const key = sortKey === 'age' || sortKey === 'tokens' || sortKey === 'lanes' || sortKey === 'kind'
    ? sortKey : 'start';
  const byId = (a, b) => (a.batch < b.batch ? -1 : a.batch > b.batch ? 1 : 0);
  // `start` orders by immutable start time so running runs keep their slot and new
  // runs only ever append below; `ts` (last activity) would reorder rows on every write.
  const byStart = (a, b) => batchStart(a) - batchStart(b) || byId(a, b);
  if (key === 'tokens') {
    const totals = new Map(arr.map(b => [b, batchTokenTotal(b)]));
    arr.sort((a, b) => totals.get(b) - totals.get(a) || byId(a, b));
  } else if (key === 'lanes') {
    arr.sort((a, b) => (b.lane_count || 0) - (a.lane_count || 0) || byId(a, b));
  } else if (key === 'kind') {
    arr.sort((a, b) => {
      const ka = a.kind || 'team', kb = b.kind || 'team';
      if (ka !== kb) return ka < kb ? -1 : 1;
      return byId(a, b);
    });
  } else if (key === 'age') {
    arr.sort((a, b) => (b.ts || 0) - (a.ts || 0) || byId(a, b));
  } else {
    arr.sort(byStart);
  }
  return arr;
}

export function kindBadge(k) {
  const kk = k || 'team';
  return `<span class="kind k-${esc(kk)}">${esc(kk)}</span>`;
}

export function badge(st) {
  return `<span class="b s-${esc(st)}">${esc(LBL[st] || st)}</span>`;
}

export function stateCell(l, s) {
  const at = l.at || (s && s.ts) || 0;
  const quiet = TERMINAL_STATES.has(l.state);
  const hb = l.heartbeat_at || 0;
  const actHtml = (!quiet && l.activity)
    ? `<div class="act" title="${esc(l.activity)}">▸ ${esc(l.activity)}${hb ? `<span class="hb" data-hb="${esc(hb)}"></span>` : ''}</div>`
    : '';
  return `<span class="b s-${esc(l.state)}">${esc(LBL[l.state] || l.state)}</span>` +
    `<span class="age" data-at="${esc(at)}" data-quiet="${quiet ? 1 : 0}"></span>` + actHtml;
}

export function metaCell(l) {
  if (!l) return '<span class="dim">—</span>';
  const chips = [];
  if (l.priority) {
    const pri = String(l.priority);
    const known = new Set(['p0', 'p1', 'p2', 'p3']).has(pri);
    chips.push(`<span class="chip${known ? ' ' + pri : ''}">${esc(pri)}</span>`);
  }
  if (l.estimate) chips.push(`<span class="chip">${esc(l.estimate)}</span>`);
  const tags = Array.isArray(l.tags) ? l.tags : (l.tags ? String(l.tags).split(',') : []);
  tags.filter(t => t).forEach(t => chips.push(`<span class="chip">#${esc(t)}</span>`));
  if (l.owner) chips.push(`<span class="chip">@${esc(l.owner)}</span>`);
  if (l.merge_status) chips.push(`<span class="chip ms">${esc(l.merge_status)}</span>`);
  return chips.length ? `<div class="chips">${chips.join('')}</div>` : '<span class="dim">—</span>';
}

export function briefCell(l) {
  if (!l || !l.brief) return '—';
  if (l.brief === 'direct') return '<span class="dim">direct</span>';
  const rel = briefRel(l.brief);
  const name = (rel || String(l.brief)).split('/').pop();
  if (!rel) return `<span class="brief" title="${esc(l.brief)}">${esc(name.replace(/\.md$/, ''))}</span>`;
  return `<a class="brief" href="/brief.html?f=${encodeURIComponent(rel)}" target="_blank" rel="noopener" title="${esc(l.brief)}">${esc(name.replace(/\.md$/, ''))}</a>`;
}

export function itemsCell(l, s, multi) {
  const showRepo = l.repo && (multi || l.repo !== (s && s.repo));
  return (showRepo ? `<span class="repo-tag">${esc(l.repo)}</span>` : '') + esc(l.items);
}

export function wtCell(l) {
  if (!l || !l.worktree) return '—';
  const w = String(l.worktree).replace(/\\/g, '/').replace(/^\.\//, '');
  const rel = worktreeRel(l.worktree);
  const label = w.replace(/\/$/, '').split('/').pop();
  if (!rel) return `<span class="wt" title="${esc(l.worktree)}">${esc(label)}</span>`;
  return `<a class="wt" href="/worktrees/${enc(rel)}/" target="_blank" rel="noopener" title="${esc(l.worktree)}">${esc(label)}</a>`;
}

export function sessionBtn(sid) {
  if (!sid) return '—';
  return `<button class="copy" data-copy="${esc(sid)}" title="copy ${esc(sid)}">${esc(String(sid).slice(0, 12))}…</button>`;
}

export function sessionGcBtn(sid) {
  return `<button class="copy gc" data-copy="board gc --session ${esc(sid)}" title="copy prune command">gc</button>`;
}

export function batchGcBtn(batch) {
  return `<button class="copy gc" data-copy="board gc --batch ${esc(batch)}" title="copy retire command">gc</button>`;
}

export function sessionCell(l, done) {
  const sid = l && l.session;
  const btn = sessionBtn(sid);
  return done && sid ? btn + ' ' + sessionGcBtn(sid) : btn;
}

export function tokensCell(tok, row) {
  if (!tok) return '<span class="dim">—</span>';
  const warn = shouldWarnCache(tok);
  const mark = warn ? '<span class="tok-warn">⚠</span>' : '';
  const r = row && typeof row === 'object' ? row : null;
  const used = (Number(tok.in) || 0) + (Number(tok.out) || 0);
  const titleParts = [tokTitle(tok)];
  const badges = [];
  const budgetPct = (limit, value, label) => {
    const pct = Math.round(100 * value / limit);
    const cls = pct >= 100 ? 'warn-pill' : (pct >= 80 ? 'tok-warn' : 'dim');
    badges.push(`<span class="${cls}" title="${esc(label)}">${pct}%</span>`);
    titleParts.push(`${label}: ${pct}% of budget`);
  };
  if (r) {
    if (typeof r.budget === 'number' && r.budget > 0) budgetPct(r.budget, used, 'tokens');
    if (typeof r.budget_cost === 'number' && r.budget_cost > 0 && tok.cost != null) {
      budgetPct(r.budget_cost, Number(tok.cost) || 0, 'cost');
    }
    if (r.burn && r.burn.rate > 0) {
      titleParts.push(`burn ${r.burn.rate} tok/s`);
      if (r.burn.eta_ms != null) titleParts.push(`eta ${Math.round(r.burn.eta_ms / 60000)}m`);
    }
  }
  const burnTxt = r && r.burn && r.burn.rate > 0 ? ` · ${r.burn.rate} tok/s` : '';
  return `<span class="tok" title="${esc(titleParts.join(' · '))}">${mark}<span class="tok-in">${esc(fmtTok(tok.in))}</span><span class="tok-sep">/</span><span class="tok-out">${esc(fmtTok(tok.out))}</span></span>${badges.join(' ')}${burnTxt ? `<span class="dim">${esc(burnTxt)}</span>` : ''}`;
}

export function fmtChange(k, v, doc) {
  if (v === '') return `<span class="hist-kv"><span class="hist-k">${esc(k)}</span><span class="dim">(cleared)</span></span>`;
  let val;
  if (k === 'brief') val = briefCell({ brief: v });
  else if (k === 'worktree') val = wtCell({ worktree: v });
  else if (k === 'session') {
    const u = doc && doc.usage && doc.usage[v];
    const uHtml = u ? `<span class="tok-chip" title="${esc(tokTitle(u))}">(${esc(fmtTok(u.in))}/${esc(fmtTok(u.out))})</span>` : '';
    val = sessionBtn(v) + uHtml;
  } else {
    val = esc(v);
  }
  return `<span class="hist-kv"><span class="hist-k">${esc(k)}</span>${val}</span>`;
}

export function historyRow(l, s) {
  const hist = Array.isArray(l.history) ? l.history : [];
  let body;
  if (hist.length) {
    let prevAt = 0;
    const items = hist.map((ev, idx) => {
      const dur = ev.duration_ms != null
        ? fmtDur(ev.duration_ms)
        : (idx > 0 && ev.at && prevAt ? fmtDur(ev.at - prevAt) : '');
      if (ev.at) prevAt = ev.at;
      const t = ev.t || (ev.at ? new Date(ev.at).toTimeString().slice(0, 8) : '—');
      const type = ev.type || ev.kind || (ev.from ? 'transition' : '');
      let main = '';
      if (type === 'init') {
        main = `${badge(ev.state || 'q')} <span class="dim">lane created</span>`;
      } else if (type === 'decision') {
        main = `<span class="b s-dec">decision</span> <span>${esc(ev.text || '')}</span>`;
      } else if (type === 'pulse') {
        main = `<span class="b s-pulse">pulse</span> <span class="dim">${esc(ev.text || '')}</span>`;
      } else if (type === 'verify') {
        main = `<span class="b s-pulse">verify</span> <span class="dim">base ${esc(ev.result || '?')}</span>` +
          (ev.reason ? ` <span class="dim">${esc(ev.reason)}</span>` : '');
      } else if ((type === 'transition' || type === 'retry') && ev.from) {
        main = `${badge(ev.from)} <span class="dim">→</span> ${badge(ev.state)}`;
      } else {
        main = `${badge(ev.state)} <span class="dim">updated</span>`;
      }
      const ch = ev.changes && typeof ev.changes === 'object'
        ? Object.entries(ev.changes).map(([k, v]) => fmtChange(k, v, s)).join('')
        : '';
      return `<li class="hist-item"><span class="hist-t">${esc(t)}</span>` +
        `<span class="hist-dur">${esc(dur)}</span>${main}` +
        (ev.actor ? `<span class="dim">· ${esc(ev.actor)}</span>` : '') +
        (ch ? `<span class="hist-changes">${ch}</span>` : '') + `</li>`;
    }).join('');
    body = `<div class="hist-hdr">Event history (${hist.length})</div><ul class="hist-list">${items}</ul>`;
  } else {
    const decs = ((s && s.decisions) || []).filter(x => x.lane === l.id);
    const items = decs.map(x => `<li class="hist-item"><span class="hist-t">${esc(x.t || '—')}</span>` +
      `<span class="hist-dur"></span><span class="b s-dec">decision</span> <span>${esc(x.text || '')}</span></li>`).join('');
    body = `<div class="hist-hdr">Event history</div>` +
      (items ? `<ul class="hist-list">${items}</ul>` : '') +
      `<div class="dim" style="font-size:12px${items ? ';margin-top:6px' : ''}">No event history recorded for this lane (legacy batch).</div>`;
  }
  return `<tr class="hist-row" data-hist="${esc(l.id)}"><td colspan="11"><div class="hist-box">${body}</div></td></tr>`;
}

export function laneTableRows(s, multiRepo, batchKey, openLanes = new Set()) {
  const lanes = (s && s.lanes) || [];
  return lanes.map(l => {
    const key = batchKey ? batchKey + ':' + l.id : l.id;
    const isOpen = openLanes.has(key);
    const ltok = sumUsage(s, l.id);
    return `<tr class="lane-row${isOpen ? ' open' : ''}" data-lane-key="${esc(key)}" tabindex="0" aria-expanded="${isOpen ? 'true' : 'false'}">
<td class="id"><span class="chev">${isOpen ? '▾' : '▸'}</span>${esc(l.id)}</td>
<td class="items">${itemsCell(l, s, multiRepo)}</td>
<td>${stateCell(l, s)}</td>
<td>${briefCell(l)}</td>
<td class="branch">${esc(l.branch || '—')}</td>
<td>${wtCell(l)}</td>
<td class="ev">${esc(l.evidence || '—')}</td>
<td class="note">${esc(l.note || '')}</td>
<td>${tokensCell(ltok)}</td>
<td>${sessionCell(l, Boolean(s && s.done))}</td>
<td class="meta">${metaCell(l)}</td>
</tr>` + (isOpen ? historyRow(l, s) : '');
  }).join('') || '<tr><td colspan="11" class="dim">no lanes</td></tr>';
}

export function laneSummaryCell(b) {
  if (b.kind === 'agent') {
    const lane = b._doc && b._doc.lanes && b._doc.lanes[0];
    const st = lane ? lane.state : (Object.keys(b.states || {})[0] || 'r');
    const note = lane ? (lane.note || lane.evidence || '') : (b.note || b.evidence || '');
    return `<div class="chips" style="align-items:center">${badge(st)}` +
      (note ? `<span class="agent-note" title="${esc(note)}">${esc(note)}</span>` : '') + '</div>';
  }
  if (b._doc && Array.isArray(b._doc.lanes)) {
    return '<div class="chips">' + b._doc.lanes.map(l =>
      `<span class="chip s-${esc(l.state)}" title="${esc(l.id + ': ' + l.items + ' (' + (LBL[l.state] || l.state) + (l.activity ? ' · ' + l.activity : '') + ')')}">${esc(l.id)}:${esc(l.state)}</span>`
    ).join('') + '</div>';
  }
  const st = b.states || {};
  const parts = STATE_ORDER.filter(k => st[k]).map(k =>
    `<span class="chip s-${esc(k)}" title="${esc(LBL[k] || k)}">${esc(st[k])} ${esc(LBL[k] || k)}</span>`
  );
  return parts.length ? '<div class="chips">' + parts.join('') + '</div>' : '<span class="dim">—</span>';
}

export function statusBadges(b, live, now = Date.now()) {
  let html = b.done
    ? '<span class="b s-done">done</span>'
    : live
      ? '<span class="b s-active">active</span>'
      : '<span class="b s-stale" title="open >12h; close with: board --batch ' + esc(b.batch) + ' --done">stale</span>';
  const failCnt = (b.states && b.states.x) || 0;
  if (failCnt) html += `<span class="warn-pill">${esc(failCnt)} failed</span>`;
  if (live && b._doc && Array.isArray(b._doc.lanes)) {
    const stuck = countStuckLanes(b._doc, now);
    if (stuck) html += `<span class="warn-pill">${stuck} stuck ≥15m</span>`;
  }
  return html;
}

export const ALERT_RECORD_LABELS = {
  'dead-session': ['DEAD SESSION', 'err'],
  heartbeat: ['HEARTBEAT STALE', 'warn'],
  stuck: ['STUCK', 'warn'],
  'budget-warn': ['BUDGET 80%', 'warn'],
  'budget-hard': ['BUDGET EXCEEDED', 'err'],
};

export function renderAlertRecords(alerts, now = Date.now()) {
  const list = Array.isArray(alerts) ? alerts : [];
  return list.map(a => {
    const rec = a && typeof a === 'object' ? a : {};
    const [label, cls] = ALERT_RECORD_LABELS[rec.reason] || ['ALERT', 'warn'];
    const age = rec.since ? ago(rec.since, now) : '';
    return `<div class="alert ${cls}"><b>${esc(label)}:</b> [${esc(rec.kind || 'team')}] ` +
      `${esc(rec.batch)}/${esc(rec.lane)}${age ? ' (' + esc(age) + ')' : ''}</div>`;
  }).join('');
}

export function renderAlerts(dupItems, sharedRepos, repoOwners) {
  const alertHtml = [];
  if (dupItems && dupItems.length) {
    alertHtml.push('<div class="alert err"><b>ITEM CONFLICT:</b> ' +
      dupItems.map(([it, bs]) => `${esc(it)} claimed by ${bs.map(b => `[${esc(b.kind || 'team')}] ${esc(b.batch)}`).join(', ')}`).join(' · ') + '</div>');
  }
  if (sharedRepos && sharedRepos.size) {
    alertHtml.push('<div class="alert warn"><b>SHARED REPO:</b> ' +
      [...sharedRepos].map(r => `${esc(r)} active in ${(repoOwners.get(r) || []).map(b => `[${esc(b.kind || 'team')}] ${esc(b.batch)}`).join(', ')}`).join(' · ') +
      ' — keep files disjoint &amp; verify base HEAD before merging/committing</div>');
  }
  return alertHtml.join('');
}

export const HEALTH_POLL_STALE_MS = 120000;

export function renderHealth(h, now = Date.now()) {
  if (!h || typeof h !== 'object') {
    return '<span class="dim">health unavailable</span>';
  }
  const parts = [];
  const srv = h.server || {};
  if (srv.alive) {
    parts.push(`<span class="b s-active">server up${srv.port ? ' · :' + esc(srv.port) : ''}</span>`);
  } else if (srv.pid) {
    parts.push('<span class="warn-pill" title="stale pid file; fix with: board serve --restart">server stale pid file — board serve --restart</span>');
  } else {
    parts.push('<span class="warn-pill" title="fix with: board serve --restart">server not running — board serve --restart</span>');
  }
  for (const w of (Array.isArray(h.watchers) ? h.watchers : [])) {
    const name = esc(w && w.name ? w.name : 'watcher');
    if (!w || !w.running) {
      parts.push(`<span class="warn-pill" title="fix with: ${esc(w && w.name ? w.name : 'watcher')} start">${name} stopped</span>`);
    } else if (!w.last_poll_ms || (now - w.last_poll_ms) > HEALTH_POLL_STALE_MS) {
      const age = w.last_poll_ms ? ' (' + esc(ago(w.last_poll_ms, now)) + ')' : '';
      parts.push(`<span class="warn-pill">${name} last poll stale${age}</span>`);
    }
  }
  if (h.lock && h.lock.contended) {
    parts.push('<span class="warn-pill" title="a writer holds the board lock; state updates may block">lock contended</span>');
  }
  const links = h.links || {};
  for (const key of ['briefs', 'worktrees']) {
    const l = links[key];
    if (l && l.broken) {
      parts.push(`<span class="warn-pill" title="symlink target is missing; fix with: board serve --restart">${esc(key)} link broken</span>`);
    }
  }
  return parts.join('');
}

export function renderCollectorBanner(h, now = Date.now()) {
  if (!h || typeof h !== 'object') return '';
  const c = h.collector;
  if (!c || typeof c !== 'object') return '';
  const state = typeof c.state === 'string' ? c.state : '';
  const liveBatches = Number(c.live_batches) || 0;
  const running = Array.isArray(c.running) ? c.running.filter(Boolean) : [];
  const unbound = Array.isArray(c.unbound) ? c.unbound.filter(u => u && typeof u === 'object') : [];
  const unboundCount = Number(c.unbound_count) || 0;
  const fix = typeof c.fix === 'string' ? c.fix : '';
  const out = [];
  if ((state === 'off' || state === 'stale') && liveBatches > 0) {
    const who = running.length ? ' (' + running.map(esc).join(', ') + ')' : '';
    const polled = c.last_poll_ms ? 'last poll ' + esc(ago(c.last_poll_ms, now)) : 'no poll recorded';
    const why = state === 'stale'
      ? `harness watcher is wedged (${polled})`
      : 'no harness watcher is running for this workspace';
    out.push(`<div class="alert err"><b>NO COLLECTOR:</b> ${why}${who} — ` +
      `${esc(liveBatches)} live batch${liveBatches === 1 ? '' : 'es'}: lane activity and tokens will not update.` +
      (fix ? ` fix: <code>${esc(fix)}</code>` : '') + '</div>');
  }
  if (unboundCount > 0) {
    const names = unbound.map(u => esc(u.lane)).join(', ');
    const hidden = unboundCount - unbound.length;
    const more = hidden > 0 ? ` (+${esc(hidden)} more)` : '';
    out.push(`<div class="alert err"><b>UNBOUND LANE:</b> ${names || '—'}${more} — ` +
      'running with no recorded session, so no watcher can report its activity or tokens.' +
      (fix && state === 'on' ? ` fix: <code>${esc(fix)}</code>` : '') + '</div>');
  }
  return out.join('');
}

export function renderDecisions(decisions) {
  const d = decisions || [];
  return d.length
    ? d.map(x => `<li><span class="t">${esc(x.t)}</span>${x.lane ? '<b>' + esc(x.lane) + '</b> · ' : ''}${esc(x.text)}</li>`).join('')
    : '<li class="dim">none recorded</li>';
}

export function renderNotes(notes) {
  const n = notes || [];
  return n.length
    ? n.map(x => `<li>${esc(x.text)}</li>`).join('')
    : '<li class="dim">none recorded</li>';
}

export function readyToMergeLanes(doc) {
  const lanes = (doc && Array.isArray(doc.lanes)) ? doc.lanes : [];
  return lanes
    .filter(l => l.state === 'd' && l.evidence)
    .sort((a, b) => (a.at || 0) - (b.at || 0));
}

export function verifyChip(l) {
  const v = l && l.verify;
  if (!v || typeof v !== 'object') return '<span class="b s-pulse">never verified</span>';
  const title = v.reason ? ` title="${esc(v.reason)}"` : '';
  if (v.result === 'ok') return `<span class="b s-verify-ok"${title}>verify ok</span>`;
  if (v.result === 'moved') return `<span class="b s-verify-moved"${title}>verify moved</span>`;
  return `<span class="b s-pulse"${title}>verify unknown</span>`;
}

export function mergeQueueRows(doc, batch, now = Date.now()) {
  const lanes = readyToMergeLanes(doc);
  if (!lanes.length) return '';
  const multi = Boolean(doc && doc.repos && Object.keys(doc.repos).length > 1);
  return lanes.map(l => {
    const cmd = `board --batch ${batch} ${l.id}=e`;
    return `<tr>
<td class="id">${esc(l.id)}</td>
<td class="items">${itemsCell(l, doc, multi)}</td>
<td class="branch">${esc(l.branch || '—')}</td>
<td>${wtCell(l)}</td>
<td class="ev">${esc(l.evidence)}</td>
<td>${verifyChip(l)}</td>
<td><span class="dim" data-ago="${esc(l.at || 0)}">${esc(ago(l.at, now))}</span></td>
<td><button class="copy" data-copy="${esc(cmd)}" title="copy merge command">${esc(cmd)}</button></td>
</tr>`;
  }).join('');
}
