import {
  STALE_MS,
  ago,
  badge,
  batchGcBtn,
  batchStart,
  buildItemRows,
  buildRepoRows,
  classifyAge,
  classifyHeartbeat,
  configureThresholds,
  deriveMonitorSummary,
  esc,
  filterBatchesByKind,
  filterBatchesByQuery,
  fmtCost,
  fmtTok,
  isUpdateStale,
  itemTableHtml,
  kindBadge,
  laneSummaryCell,
  laneTableRows,
  mergeQueueRows,
  normalizeRepos,
  partitionBatches,
  readyToMergeLanes,
  renderAlertRecords,
  renderAlerts,
  renderCollectorBanner,
  renderDecisions,
  renderHealth,
  renderNotes,
  repoTableHtml,
  sessionBtn,
  shouldWarnCache,
  sortBatches,
  statusBadges,
  sumUsage,
  tokTitle,
  tokensCell,
} from './board_logic.js';
import { FEED_PAGE_SIZE, collectFeedEvents, feedDigest, renderFeed } from './board_feed.js';
import { renderHelp } from './board_help.js';

const params = new URLSearchParams(location.search);
const batchParam = params.get('batch');

const SORT_KEYS = ['start', 'age', 'tokens', 'lanes', 'kind'];
const SORT_LABELS = { start: 'started', age: 'activity', tokens: 'tokens', lanes: 'lanes', kind: 'kind' };
const KIND_VALUES = ['all', 'team', 'ship', 'agent'];
const VIEW_VALUES = ['batch', 'item', 'repo'];
const VIEW_LABELS = { batch: 'Runs', item: 'Items', repo: 'Repos' };

function readViewParams(p) {
  const sort = p.get('sort');
  const kind = p.get('kind');
  const view = p.get('view');
  return {
    batch: p.get('batch'),
    q: p.get('q') || '',
    sort: SORT_KEYS.includes(sort) ? sort : 'start',
    kind: KIND_VALUES.includes(kind) ? kind : 'all',
    view: VIEW_VALUES.includes(view) ? view : 'batch',
  };
}

function syncUrl() {
  const qs = new URLSearchParams();
  if (batchParam) qs.set('batch', batchParam);
  if (searchQuery) qs.set('q', searchQuery);
  if (sortKey !== 'start') qs.set('sort', sortKey);
  if (kindFilter !== 'all') qs.set('kind', kindFilter);
  if (viewMode !== 'batch') qs.set('view', viewMode);
  const s = qs.toString();
  history.replaceState(null, '', s ? '?' + s : location.pathname);
}

const view = readViewParams(params);

const openLanes = new Set();
const openTeams = new Set();
let completedOpen = true;
let healthOpen = true;
let helpOpen = false;
let kindFilter = view.kind;
let searchQuery = view.q;
let sortKey = view.sort;
let viewMode = view.view;
let rerender = null;
let ensureDetail = null;

const SSE_MAX_ERRORS = 3;
const SSE_BACKSTOP_TICKS = 7;

function connectEvents({ onIndex, onBatch }) {
  if (typeof EventSource === 'undefined') {
    return { active: () => false, close: () => {} };
  }
  let open = false;
  let errors = 0;
  let es;
  try {
    es = new EventSource('/events');
  } catch (_) {
    return { active: () => false, close: () => {} };
  }
  es.onopen = () => {
    open = true;
    errors = 0;
  };
  es.onerror = () => {
    open = false;
    errors += 1;
    if (errors >= SSE_MAX_ERRORS) {
      try { es.close(); } catch (_) {}
    }
  };
  const parse = ev => {
    try { return JSON.parse(ev.data); } catch (_) { return null; }
  };
  es.addEventListener('index', ev => {
    const d = parse(ev);
    if (d && onIndex) onIndex(d);
  });
  es.addEventListener('batch', ev => {
    const d = parse(ev);
    if (d && onBatch) onBatch(d);
  });
  return {
    active: () => open,
    close: () => { try { es.close(); } catch (_) {} },
  };
}

function paintViewButtons() {
  document.querySelectorAll('[data-view-filter]').forEach(btn => {
    btn.classList.toggle('on', btn.dataset.viewFilter === viewMode);
  });
}

function tickAges() {
  const now = Date.now();
  document.querySelectorAll('.age[data-at]').forEach(el => {
    const res = classifyAge(+el.dataset.at, el.dataset.quiet === '1', now);
    el.textContent = res.text;
    el.classList.toggle('warn', res.warn);
  });
  document.querySelectorAll('.hb[data-hb]').forEach(el => {
    const res = classifyHeartbeat(+el.dataset.hb, now);
    el.textContent = res.text;
    el.classList.toggle('warn', res.warn);
  });
  document.querySelectorAll('[data-ago]').forEach(el => {
    const ts = +el.dataset.ago;
    if (!ts) return;
    el.textContent = ago(ts, now);
    if (el.dataset.live === '1') {
      el.classList.toggle('stale', isUpdateStale(ts, true, now));
    }
  });
}

function paintCollector(health) {
  const el = document.getElementById('collector');
  if (!el) return;
  el.innerHTML = renderCollectorBanner(health);
}

function initSingleBatch(batch) {
  document.getElementById('nav-all').style.display = '';
  document.getElementById('root').innerHTML = `
<div id="collector"></div>
<div class="wrap">
<table>
<thead><tr><th>#</th><th>Items</th><th>State</th><th>Brief</th><th>Branch</th><th>Worktree</th><th>Evidence</th><th>Note</th><th title="input / output tokens">Tokens</th><th>Session</th><th>Meta</th></tr></thead>
<tbody id="rows"><tr><td colspan="11" class="dim">waiting for status.json…</td></tr></tbody>
</table>
</div>
<div class="sec">
<h2 id="merge-queue-hdr">Ready to merge</h2>
<div class="wrap"><table>
<thead><tr><th>#</th><th>Items</th><th>Branch</th><th>Worktree</th><th>Evidence</th><th>Verify</th><th>Age</th><th>Merge</th></tr></thead>
<tbody id="merge-queue"><tr><td colspan="8" class="dim">waiting for status.json…</td></tr></tbody>
</table></div>
</div>
<div class="sec">
<h2>Decisions</h2>
<ul id="decisions"><li class="dim">none recorded</li></ul>
</div>
<div class="sec">
<h2>Standing notes</h2>
<ul id="notes"><li class="dim">none recorded</li></ul>
</div>`;

  let lastRaw = '', lastTs = 0, lastState = null, lastMulti = false, lastHealth = null;
  function renderSingle() {
    if (!lastState) return;
    document.getElementById('rows').innerHTML = laneTableRows(lastState, lastMulti, '', openLanes);
    const queue = readyToMergeLanes(lastState);
    document.getElementById('merge-queue-hdr').textContent = `Ready to merge (${queue.length})`;
    document.getElementById('merge-queue').innerHTML =
      mergeQueueRows(lastState, batch, Date.now()) || '<tr><td colspan="8" class="dim">none</td></tr>';
    tickAges();
  }
  rerender = renderSingle;

  async function tick() {
    try {
      const hr = await fetch('/health.json?t=' + Date.now(), { cache: 'no-store' });
      if (hr.ok) {
        lastHealth = await hr.json();
        paintCollector(lastHealth);
      }
    } catch (_) {}
    let raw, s;
    try {
      const r = await fetch(batch + '/status.json?t=' + Date.now(), { cache: 'no-store' });
      if (!r.ok) throw 0;
      raw = await r.text();
      s = JSON.parse(raw);
    } catch (_) {
      if (lastRaw !== '__err__') {
        lastRaw = '__err__';
        lastState = null;
        document.getElementById('meta').innerHTML = '<span class="stale">no status.json for ' + esc(batch) + '</span>';
        document.getElementById('age').textContent = '';
        document.getElementById('rows').innerHTML = '<tr><td colspan="11" class="dim">waiting…</td></tr>';
      }
      return;
    }
    const now = Date.now();
    lastTs = s.ts || 0;
    const stale = isUpdateStale(lastTs, !s.done, now);
    document.getElementById('age').innerHTML = stale
      ? '<span class="stale">' + esc(s.updated || '—') + ' (' + ago(lastTs, now) + ')</span>'
      : '<span class="dim">' + esc(s.updated || '—') + ' (' + ago(lastTs, now) + ')</span>';
    tickAges();
    if (raw === lastRaw) return;
    lastRaw = raw;
    lastState = s;
    const lanes = s.lanes || [];
    const repos = normalizeRepos(s);
    const repoKeys = Object.keys(repos);
    lastMulti = repoKeys.length > 1;
    const kind = s.kind || 'team';
    const titleSuffix = s.title ? ' — ' + s.title : '';
    document.title = (s.batch || '') + (s.done ? ' ✓' : '') + ' ' + lanes.map(l => l.id + ':' + l.state).join(' ');
    document.getElementById('title').innerHTML = kindBadge(kind) + esc((s.batch || batch) + titleSuffix + (s.done ? ' · complete' : ''));
    const totTok = sumUsage(s);
    const leadTok = sumUsage(s, 'LEAD');
    const tokSeg = totTok
      ? ` · tokens <span class="tok" title="${esc(tokTitle(totTok, leadTok ? `lead: ${fmtTok(leadTok.in)}/${fmtTok(leadTok.out)}` : ''))}">${esc(fmtTok(totTok.in))} in / ${esc(fmtTok(totTok.out))} out</span>`
      : '';
    document.getElementById('meta').innerHTML = (lastMulti
      ? repoKeys.map(r => esc(r) + (repos[r] ? ' (' + esc(repos[r]) + ')' : '')).join(' · ')
      : esc(s.repo || '—') + ' · base ' + esc(s.base || '—')) + tokSeg + ' · updated ';
    renderSingle();
    document.getElementById('decisions').innerHTML = renderDecisions(s.decisions);
    document.getElementById('notes').innerHTML = renderNotes(s.notes);
  }
  const events = connectEvents({
    onIndex: () => {},
    onBatch: d => { if (d.batch === batch) tick(); },
  });
  let beats = 0;
  tick();
  setInterval(() => {
    beats += 1;
    if (!events.active() || beats % SSE_BACKSTOP_TICKS === 0) tick();
  }, 1000);
}

function initMonitor() {
  document.getElementById('title').textContent = 'Workspace monitor';
  document.getElementById('root').innerHTML = `
<div id="toolbar" class="filters" style="display:flex;margin:0 0 6px;align-items:center">
  <input id="search-q" type="search" placeholder="Search runs, items, sessions, notes… (/ to focus)" aria-label="Search runs" style="font:inherit;font-size:12px;color:#d7dae0;background:#171b23;border:1px solid #242935;border-radius:6px;padding:3px 9px;min-width:280px">
  <select id="sort-key" class="flt" aria-label="Sort runs">${SORT_KEYS.map(k => `<option value="${k}">${SORT_LABELS[k] || k}</option>`).join('')}</select>
  <div class="filters" role="group" aria-label="View">${VIEW_VALUES.map(v => `<button class="flt${viewMode === v ? ' on' : ''}" data-view-filter="${v}">${VIEW_LABELS[v]}</button>`).join('')}</div>
</div>
<div id="kpi" class="kpi"></div>
<div id="collector"></div>
<div id="alerts"></div>
<div id="health"></div>
<div id="feed"></div>
<div id="sections"></div>
<div id="help"></div>`;

  paintHelp();

  const searchInput = document.getElementById('search-q');
  const sortSelect = document.getElementById('sort-key');
  searchInput.value = searchQuery;
  sortSelect.value = sortKey;
  searchInput.addEventListener('input', () => {
    searchQuery = searchInput.value;
    syncUrl();
    if (rerender) rerender();
  });
  sortSelect.addEventListener('change', () => {
    sortKey = SORT_KEYS.includes(sortSelect.value) ? sortSelect.value : 'start';
    syncUrl();
    if (rerender) rerender();
  });

  document.getElementById('feed').addEventListener('click', e => {
    if (e.target.closest('[data-toggle-feed]')) {
      feedOpen = !feedOpen;
      if (rerender) rerender();
      return;
    }
    if (e.target.closest('[data-feed-more]')) {
      feedLimit += FEED_PAGE_SIZE;
      if (rerender) rerender();
    }
  });

  const detailCache = new Map(); // batch -> {raw, doc}
  let feedOpen = true, feedLimit = FEED_PAGE_SIZE;
  let lastIndex = null, lastRenderSig = '';

  function paintFeed(batches, now) {
    const el = document.getElementById('feed');
    if (!el) return;
    const events = collectFeedEvents(batches, now);
    el.innerHTML = renderFeed(events, { limit: feedLimit, now, open: feedOpen });
  }
  let lastHealth = null;

  function paintHealth(now) {
    const el = document.getElementById('health');
    if (!el) return;
    el.innerHTML = `<div class="sec"><h2 class="sec-toggle" data-toggle-health="1"><span>${healthOpen ? '▾' : '▸'}</span>Health</h2>` +
      (healthOpen ? `<div class="chips" style="align-items:center">${renderHealth(lastHealth, now)}</div>` : '') + `</div>`;
  }

  function teamDrawer(b) {
    const doc = b._doc || detailCache.get(b.batch)?.doc;
    if (!doc) {
      return `<tr class="team-drawer"><td colspan="8"><div class="drawer-box"><span class="dim">loading ${esc(b.batch)}…</span></div></td></tr>`;
    }
    const repos = normalizeRepos(doc);
    const repoKeys = Object.keys(repos);
    const multi = repoKeys.length > 1;
    const baseDesc = repoKeys.map(r => esc(r) + (repos[r] ? ' @ ' + esc(repos[r]) : '')).join(' · ') || '—';
    const dTok = sumUsage(doc);
    const lTok = sumUsage(doc, 'LEAD');
    const tokBar = dTok ? ` · tokens ${esc(fmtTok(dTok.in))} in / ${esc(fmtTok(dTok.out))} out` + (lTok ? ` (lead ${esc(fmtTok(lTok.in))}/${esc(fmtTok(lTok.out))})` : '') : '';
    const decs = doc.decisions || [];
    const notes = doc.notes || [];
    const metaHtml = (decs.length || notes.length) ? `<div class="drawer-meta">
      ${decs.length ? `<div><h3>Decisions (${decs.length})</h3><ul>${renderDecisions(decs)}</ul></div>` : ''}
      ${notes.length ? `<div><h3>Standing notes (${notes.length})</h3><ul>${renderNotes(notes)}</ul></div>` : ''}
    </div>` : '';
    return `<tr class="team-drawer"><td colspan="8"><div class="drawer-box">
      <div class="drawer-bar">
        <span>${baseDesc}${tokBar}</span>
        <a href="/?batch=${encodeURIComponent(b.batch)}">open full board ↗</a>
      </div>
      <div class="wrap"><table>
        <thead><tr><th>#</th><th>Items</th><th>State</th><th>Brief</th><th>Branch</th><th>Worktree</th><th>Evidence</th><th>Note</th><th title="input / output tokens">Tokens</th><th>Session</th><th>Meta</th></tr></thead>
        <tbody>${laneTableRows(doc, multi, b.batch, openLanes)}</tbody>
      </table></div>
      ${metaHtml}
    </div></td></tr>`;
  }

  function teamTable(list, liveGroup, sharedRepos, now, queryActive) {
    if (!list.length) {
      return `<div class="dim" style="font-size:12px">${queryActive ? 'no runs match' : 'None.'}</div>`;
    }
    const rows = list.map(b => {
      const isOpen = openTeams.has(b.batch);
      const live = liveGroup;
      const started = batchStart(b);
      const repoKeys = Object.keys(b.repos || {});
      const reposHtml = repoKeys.length
        ? repoKeys.map(r => `<span class="repo-tag${live && sharedRepos.has(r) ? ' shared' : ''}" title="${esc((b.repos || {})[r] || r)}">${esc(r)}</span>`).join('')
        : '<span class="dim">—</span>';
      const itemsList = b.items || [];
      const itemsText = itemsList.length ? itemsList.join(', ') : (b.title || '—');
      const leads = (b.lead_sessions || []).map(sessionBtn).join(' ') || '—';
      const gcBtn = b.done ? ' ' + batchGcBtn(b.batch) : '';
      const updStale = isUpdateStale(b.ts, live, now);
      return `<tr class="team-row${isOpen ? ' open' : ''}" data-team="${esc(b.batch)}" tabindex="0" aria-expanded="${isOpen ? 'true' : 'false'}">
<td class="id"${started ? ` title="started ${esc(new Date(started).toLocaleString())}"` : ''}><span class="chev">${isOpen ? '▾' : '▸'}</span>${kindBadge(b.kind)}${esc(b.batch)}<a class="open-link" href="/?batch=${encodeURIComponent(b.batch)}" title="open dedicated run view">↗</a></td>
<td>${statusBadges(b, live, now)}</td>
<td>${reposHtml}</td>
<td>${laneSummaryCell(b)}</td>
<td class="items-cell" title="${esc(itemsText)}">${esc(itemsText)}</td>
<td>${tokensCell(b.tokens, b)}</td>
<td style="white-space:nowrap"><span class="dim">${esc(b.updated || '—')}</span> <span class="${updStale ? 'stale' : 'dim'}" data-ago="${b.ts || 0}" data-live="${live ? 1 : 0}">${esc(ago(b.ts, now))}</span></td>
<td style="white-space:nowrap">${leads}${gcBtn}</td>
</tr>` + (isOpen ? teamDrawer(b) : '');
    }).join('');
    return `<div class="wrap"><table>
<thead><tr><th>Run</th><th>Status</th><th>Repos</th><th>Lanes / Activity</th><th>Items / Task</th><th title="input / output tokens">Tokens</th><th>Updated</th><th>Session</th></tr></thead>
<tbody>${rows}</tbody>
</table></div>`;
  }

  function renderMonitor(force) {
    if (!lastIndex) return;
    const now = Date.now();
    paintHealth(now);
    const { batches, active, stale, done } = partitionBatches(lastIndex.batches, detailCache, now);

    const sig = JSON.stringify([
      lastIndex.ts,
      batches.map(b => [b.batch, b.kind, b.ts, b.done, b.lane_count, b.states, b.note, b.tokens]),
      [...openTeams].sort(),
      [...openLanes].sort(),
      completedOpen,
      kindFilter,
      searchQuery,
      sortKey,
      viewMode,
      feedDigest(batches),
      feedLimit,
      feedOpen,
    ]);
    if (!force && sig === lastRenderSig) {
      tickAges();
      return;
    }
    lastRenderSig = sig;

    const { repoOwners, sharedRepos, dupItems, totals, kindCounts, activeTok } = deriveMonitorSummary(active);

    const titleParts = ['b', 'w', 'r', 'a', 'x', 'd'].filter(k => totals[k]).map(k => k + ':' + totals[k]).join(' ');
    document.title = active.length
      ? `Monitor · ${active.length} active${titleParts ? ' (' + titleParts + ')' : ''}`
      : `Monitor · idle (${batches.length} runs)`;
    const activeBreakdown = ['team', 'ship', 'agent'].filter(k => kindCounts[k]).map(k => `${kindCounts[k]} ${k}`).join(', ');
    document.getElementById('meta').textContent =
      `${active.length} active${activeBreakdown ? ' (' + activeBreakdown + ')' : ''} · ${stale.length} stale · ${done.length} completed · updated `;
    document.getElementById('age').innerHTML = `<span class="dim">${esc(lastIndex.updated || '—')} (<span data-ago="${lastIndex.ts || 0}">${esc(ago(lastIndex.ts, now))}</span>)</span>`;

    const kpis = [`<div class="kpi-card"><span class="kpi-num">${active.length}</span><span class="dim">active run${active.length === 1 ? '' : 's'}</span></div>`];
    ['b', 'w', 'r', 'a', 'v', 'd', 'x', 'e', 'q'].forEach(k => {
      if (totals[k] > 0 || (active.length > 0 && (k === 'b' || k === 'r'))) {
        kpis.push(`<div class="kpi-card">${badge(k)}<span class="kpi-num">${totals[k]}</span></div>`);
      }
    });
    if (activeTok.in || activeTok.out) {
      const tokWarn = shouldWarnCache(activeTok);
      kpis.push(`<div class="kpi-card" title="${esc(tokTitle(activeTok))}">${tokWarn ? '<span class="tok-warn">⚠</span>' : ''}<span class="dim">tokens</span><span class="kpi-num">${esc(fmtTok(activeTok.in))}</span><span class="dim">/</span><span class="kpi-num">${esc(fmtTok(activeTok.out))}</span>${activeTok.cost != null ? `<span class="dim"> · ≈${esc(fmtCost(activeTok.cost))}</span>` : ''}</div>`);
    }
    const allCounts = { all: batches.length, team: 0, ship: 0, agent: 0 };
    batches.forEach(b => { const k = b.kind || 'team'; if (k in allCounts) allCounts[k]++; });
    const flts = [['all', 'All'], ['team', 'Teams'], ['ship', 'Ship'], ['agent', 'Agents']].map(([k, lbl]) =>
      `<button class="flt${kindFilter === k ? ' on' : ''}" data-kind-filter="${k}">${lbl} (${allCounts[k]})</button>`
    ).join('');
    kpis.push(`<div class="filters">${flts}</div>`);
    document.getElementById('kpi').innerHTML = kpis.join('');

    document.getElementById('alerts').innerHTML =
      renderAlerts(dupItems, sharedRepos, repoOwners) + renderAlertRecords((lastIndex || {}).alerts, now);

    const queryActive = Boolean(searchQuery.trim());
    let secHtml;
    if (viewMode === 'item' || viewMode === 'repo') {
      const filtered = filterBatchesByQuery(filterBatchesByKind(batches, kindFilter), searchQuery);
      if (viewMode === 'item') {
        const rows = buildItemRows(filtered);
        secHtml = `<div class="sec" style="margin-top:6px"><h2>Items (${rows.length})</h2>${itemTableHtml(rows, queryActive, now)}</div>`;
      } else {
        const rows = buildRepoRows(filtered);
        secHtml = `<div class="sec" style="margin-top:6px"><h2>Repos (${rows.length})</h2>${repoTableHtml(rows, queryActive, sharedRepos)}</div>`;
      }
    } else {
      const fActive = sortBatches(filterBatchesByQuery(filterBatchesByKind(active, kindFilter), searchQuery), sortKey);
      const fStale = sortBatches(filterBatchesByQuery(filterBatchesByKind(stale, kindFilter), searchQuery), sortKey);
      // history reads newest-first even when running runs are pinned by start time
      const fDone = sortBatches(
        filterBatchesByQuery(filterBatchesByKind(done, kindFilter), searchQuery),
        sortKey === 'start' ? 'age' : sortKey,
      );
      secHtml = `<div class="sec" style="margin-top:6px"><h2>Active runs (${fActive.length})</h2>${teamTable(fActive, true, sharedRepos, now, queryActive)}</div>`;
      if (fStale.length) {
        secHtml += `<div class="sec"><h2>Stale / paused runs (${fStale.length})</h2>${teamTable(fStale, false, sharedRepos, now, queryActive)}</div>`;
      }
      secHtml += `<div class="sec"><h2 class="sec-toggle" data-toggle-completed="1"><span>${completedOpen ? '▾' : '▸'}</span>Completed runs (${fDone.length})</h2>${completedOpen ? teamTable(fDone, false, sharedRepos, now, queryActive) : ''}</div>`;
    }
    paintFeed(batches, now);
    document.getElementById('sections').innerHTML = secHtml;
    tickAges();
  }

  rerender = () => renderMonitor(true);
  ensureDetail = async bid => {
    try {
      const r = await fetch(bid + '/status.json?t=' + Date.now(), { cache: 'no-store' });
      if (!r.ok) return;
      const raw = await r.text();
      const prev = detailCache.get(bid);
      if (!prev || prev.raw !== raw) {
        detailCache.set(bid, { raw, doc: JSON.parse(raw) });
        renderMonitor(true);
      }
    } catch (_) {}
  };

  async function tick() {
    const healthReq = fetch('/health.json?t=' + Date.now(), { cache: 'no-store' })
      .then(r => (r.ok ? r.json() : null))
      .catch(() => null);
    let idx;
    try {
      const r = await fetch('/batches.json?t=' + Date.now(), { cache: 'no-store' });
      if (!r.ok) throw 0;
      idx = await r.json();
    } catch (_) {
      lastHealth = await healthReq;
      paintCollector(lastHealth);
      paintHealth(Date.now());
      document.getElementById('meta').innerHTML = '<span class="stale">no batches.json — run `.team-status/board index`</span>';
      document.getElementById('age').textContent = '';
      return;
    }
    configureThresholds(idx.thresholds);
    lastIndex = idx;
    lastHealth = await healthReq;
    paintCollector(lastHealth);
    const batches = idx.batches || [];
    const now = Date.now();
    const toFetch = batches.filter(b => {
      if (!b.done && (now - (b.ts || 0)) < STALE_MS) return true;
      if (openTeams.has(b.batch)) {
        const cached = detailCache.get(b.batch);
        return !cached || (cached.doc && cached.doc.ts !== b.ts);
      }
      return false;
    });
    await Promise.all(toFetch.map(async b => {
      try {
        const r = await fetch(b.batch + '/status.json?t=' + Date.now(), { cache: 'no-store' });
        if (!r.ok) return;
        const raw = await r.text();
        const prev = detailCache.get(b.batch);
        if (!prev || prev.raw !== raw) detailCache.set(b.batch, { raw, doc: JSON.parse(raw) });
      } catch (_) {}
    }));
    renderMonitor(false);
  }
  const events = connectEvents({
    onIndex: () => tick(),
    onBatch: d => { if (ensureDetail) ensureDetail(d.batch); },
  });
  let beats = 0;
  tick();
  setInterval(() => {
    beats += 1;
    if (!events.active() || beats % SSE_BACKSTOP_TICKS === 0) tick();
  }, 1500);
}

function paintHelp() {
  const el = document.getElementById('help');
  if (el) el.innerHTML = renderHelp(helpOpen);
}

function toggleLane(key) {
  if (openLanes.has(key)) openLanes.delete(key);
  else openLanes.add(key);
  if (rerender) rerender();
}

function toggleTeam(bid) {
  if (openTeams.has(bid)) {
    openTeams.delete(bid);
    if (rerender) rerender();
  } else {
    openTeams.add(bid);
    if (rerender) rerender();
    if (ensureDetail) ensureDetail(bid);
  }
}

document.addEventListener('click', e => {
  const b = e.target.closest('[data-copy]');
  if (b) {
    const text = b.dataset.copy, old = b.textContent;
    const done = () => { b.textContent = 'copied'; setTimeout(() => { b.textContent = old; }, 900); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, () => {});
    }
    return;
  }
  const flt = e.target.closest('[data-kind-filter]');
  if (flt) {
    kindFilter = flt.dataset.kindFilter;
    syncUrl();
    if (rerender) rerender();
    return;
  }
  const vf = e.target.closest('[data-view-filter]');
  if (vf) {
    const v = vf.dataset.viewFilter;
    if (VIEW_VALUES.includes(v) && v !== viewMode) {
      viewMode = v;
      syncUrl();
      paintViewButtons();
      if (rerender) rerender();
    }
    return;
  }
  const comp = e.target.closest('[data-toggle-completed]');
  if (comp) {
    completedOpen = !completedOpen;
    if (rerender) rerender();
    return;
  }
  const health = e.target.closest('[data-toggle-health]');
  if (health) {
    healthOpen = !healthOpen;
    if (rerender) rerender();
    return;
  }
  const help = e.target.closest('[data-toggle-help]');
  if (help) {
    helpOpen = !helpOpen;
    paintHelp();
    const btn = document.querySelector('[data-toggle-help]');
    if (btn) btn.focus({ preventScroll: true });
    return;
  }
  if (e.target.closest('a,button')) return;
  if (window.getSelection && window.getSelection().toString()) return;
  const lrow = e.target.closest('tr.lane-row[data-lane-key]');
  if (lrow) {
    toggleLane(lrow.dataset.laneKey);
    return;
  }
  const trow = e.target.closest('tr.team-row[data-team]');
  if (trow) {
    toggleTeam(trow.dataset.team);
  }
});

function isEditableTarget(el) {
  if (!el || !el.closest) return false;
  if (el.closest('input, textarea, select')) return true;
  return Boolean(el.isContentEditable);
}

document.addEventListener('keydown', e => {
  const searchBox = document.getElementById('search-q');
  const inSearchBox = Boolean(searchBox) && e.target === searchBox;

  if (e.key === 'Escape') {
    if (inSearchBox && searchQuery) {
      searchQuery = '';
      searchBox.value = '';
      syncUrl();
      if (rerender) rerender();
    }
    if (helpOpen) {
      helpOpen = false;
      paintHelp();
      if (e.target.closest && e.target.closest('#help')) {
        const btn = document.querySelector('[data-toggle-help]');
        if (btn) btn.focus({ preventScroll: true });
      }
    }
    return;
  }

  if (isEditableTarget(e.target)) return;

  if (e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey) {
    if (searchBox) {
      e.preventDefault();
      searchBox.focus();
    }
    return;
  }

  if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
    const rows = [...document.querySelectorAll('tr.team-row, tr.lane-row')];
    if (!rows.length) return;
    e.preventDefault();
    const cur = rows.indexOf(document.activeElement);
    const step = e.key === 'ArrowDown' ? 1 : -1;
    const next = cur === -1
      ? (step === 1 ? rows[0] : rows[rows.length - 1])
      : rows[(cur + step + rows.length) % rows.length];
    if (next) next.focus();
    return;
  }

  if (e.key !== 'Enter' && e.key !== ' ') return;
  if (e.target.closest('a,button')) return;
  const lrow = e.target.closest('tr.lane-row[data-lane-key]');
  if (lrow) {
    e.preventDefault();
    const key = lrow.dataset.laneKey;
    toggleLane(key);
    const next = [...document.querySelectorAll('tr.lane-row')].find(r => r.dataset.laneKey === key);
    if (next) next.focus();
    return;
  }
  const trow = e.target.closest('tr.team-row[data-team]');
  if (trow) {
    e.preventDefault();
    const bid = trow.dataset.team;
    toggleTeam(bid);
    const next = [...document.querySelectorAll('tr.team-row')].find(r => r.dataset.team === bid);
    if (next) next.focus();
  }
});

if (batchParam) initSingleBatch(batchParam);
else initMonitor();
