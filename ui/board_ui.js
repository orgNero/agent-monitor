import {
  STALE_MS,
  ago,
  badge,
  classifyAge,
  classifyHeartbeat,
  configureThresholds,
  deriveMonitorSummary,
  esc,
  filterBatchesByKind,
  fmtTok,
  isUpdateStale,
  kindBadge,
  laneSummaryCell,
  laneTableRows,
  mergeQueueRows,
  normalizeRepos,
  partitionBatches,
  readyToMergeLanes,
  renderAlertRecords,
  renderAlerts,
  renderDecisions,
  renderHealth,
  renderNotes,
  sessionBtn,
  shouldWarnCache,
  statusBadges,
  sumUsage,
  tokTitle,
  tokensCell,
} from './board_logic.js';

const params = new URLSearchParams(location.search);
const batchParam = params.get('batch');

const openLanes = new Set();
const openTeams = new Set();
let completedOpen = true;
let healthOpen = true;
let kindFilter = 'all';
let rerender = null;
let ensureDetail = null;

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

function initSingleBatch(batch) {
  document.getElementById('nav-all').style.display = '';
  document.getElementById('root').innerHTML = `
<div class="wrap">
<table>
<thead><tr><th>#</th><th>Items</th><th>State</th><th>Brief</th><th>Branch</th><th>Worktree</th><th>Evidence</th><th>Note</th><th title="input / output tokens">Tokens</th><th>Session</th></tr></thead>
<tbody id="rows"><tr><td colspan="10" class="dim">waiting for status.json…</td></tr></tbody>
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

  let lastRaw = '', lastTs = 0, lastState = null, lastMulti = false;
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
        document.getElementById('rows').innerHTML = '<tr><td colspan="10" class="dim">waiting…</td></tr>';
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
  tick();
  setInterval(tick, 1000);
}

function initMonitor() {
  document.getElementById('title').textContent = 'Workspace monitor';
  document.getElementById('root').innerHTML = `
<div id="kpi" class="kpi"></div>
<div id="alerts"></div>
<div id="health"></div>
<div id="sections"></div>`;

  const detailCache = new Map(); // batch -> {raw, doc}
  let lastIndex = null, lastRenderSig = '';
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
        <thead><tr><th>#</th><th>Items</th><th>State</th><th>Brief</th><th>Branch</th><th>Worktree</th><th>Evidence</th><th>Note</th><th title="input / output tokens">Tokens</th><th>Session</th></tr></thead>
        <tbody>${laneTableRows(doc, multi, b.batch, openLanes)}</tbody>
      </table></div>
      ${metaHtml}
    </div></td></tr>`;
  }

  function teamTable(list, liveGroup, sharedRepos, now) {
    if (!list.length) return '<div class="dim" style="font-size:12px">None.</div>';
    const rows = list.map(b => {
      const isOpen = openTeams.has(b.batch);
      const live = liveGroup;
      const repoKeys = Object.keys(b.repos || {});
      const reposHtml = repoKeys.length
        ? repoKeys.map(r => `<span class="repo-tag${live && sharedRepos.has(r) ? ' shared' : ''}" title="${esc((b.repos || {})[r] || r)}">${esc(r)}</span>`).join('')
        : '<span class="dim">—</span>';
      const itemsList = b.items || [];
      const itemsText = itemsList.length ? itemsList.join(', ') : (b.title || '—');
      const leads = (b.lead_sessions || []).map(sessionBtn).join(' ') || '—';
      const updStale = isUpdateStale(b.ts, live, now);
      return `<tr class="team-row${isOpen ? ' open' : ''}" data-team="${esc(b.batch)}" tabindex="0" aria-expanded="${isOpen ? 'true' : 'false'}">
<td class="id"><span class="chev">${isOpen ? '▾' : '▸'}</span>${kindBadge(b.kind)}${esc(b.batch)}<a class="open-link" href="/?batch=${encodeURIComponent(b.batch)}" title="open dedicated run view">↗</a></td>
<td>${statusBadges(b, live, now)}</td>
<td>${reposHtml}</td>
<td>${laneSummaryCell(b)}</td>
<td class="items-cell" title="${esc(itemsText)}">${esc(itemsText)}</td>
<td>${tokensCell(b.tokens)}</td>
<td style="white-space:nowrap"><span class="dim">${esc(b.updated || '—')}</span> <span class="${updStale ? 'stale' : 'dim'}" data-ago="${b.ts || 0}" data-live="${live ? 1 : 0}">${esc(ago(b.ts, now))}</span></td>
<td style="white-space:nowrap">${leads}</td>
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
    ]);
    if (!force && sig === lastRenderSig) {
      tickAges();
      return;
    }
    lastRenderSig = sig;

    const { repoOwners, sharedRepos, dupItems, totals, kindCounts, activeTok } = deriveMonitorSummary(active);

    const titleParts = ['b', 'w', 'r', 'x', 'd'].filter(k => totals[k]).map(k => k + ':' + totals[k]).join(' ');
    document.title = active.length
      ? `Monitor · ${active.length} active${titleParts ? ' (' + titleParts + ')' : ''}`
      : `Monitor · idle (${batches.length} runs)`;
    const activeBreakdown = ['team', 'ship', 'agent'].filter(k => kindCounts[k]).map(k => `${kindCounts[k]} ${k}`).join(', ');
    document.getElementById('meta').textContent =
      `${active.length} active${activeBreakdown ? ' (' + activeBreakdown + ')' : ''} · ${stale.length} stale · ${done.length} completed · updated `;
    document.getElementById('age').innerHTML = `<span class="dim">${esc(lastIndex.updated || '—')} (<span data-ago="${lastIndex.ts || 0}">${esc(ago(lastIndex.ts, now))}</span>)</span>`;

    const kpis = [`<div class="kpi-card"><span class="kpi-num">${active.length}</span><span class="dim">active run${active.length === 1 ? '' : 's'}</span></div>`];
    ['b', 'w', 'r', 'v', 'd', 'x', 'e', 'q'].forEach(k => {
      if (totals[k] > 0 || (active.length > 0 && (k === 'b' || k === 'r'))) {
        kpis.push(`<div class="kpi-card">${badge(k)}<span class="kpi-num">${totals[k]}</span></div>`);
      }
    });
    if (activeTok.in || activeTok.out) {
      const tokWarn = shouldWarnCache(activeTok);
      kpis.push(`<div class="kpi-card" title="${esc(tokTitle(activeTok))}">${tokWarn ? '<span class="tok-warn">⚠</span>' : ''}<span class="dim">tokens</span><span class="kpi-num">${esc(fmtTok(activeTok.in))}</span><span class="dim">/</span><span class="kpi-num">${esc(fmtTok(activeTok.out))}</span></div>`);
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

    const fActive = filterBatchesByKind(active, kindFilter);
    const fStale = filterBatchesByKind(stale, kindFilter);
    const fDone = filterBatchesByKind(done, kindFilter);

    let secHtml = `<div class="sec" style="margin-top:6px"><h2>Active runs (${fActive.length})</h2>${teamTable(fActive, true, sharedRepos, now)}</div>`;
    if (fStale.length) {
      secHtml += `<div class="sec"><h2>Stale / paused runs (${fStale.length})</h2>${teamTable(fStale, false, sharedRepos, now)}</div>`;
    }
    secHtml += `<div class="sec"><h2 class="sec-toggle" data-toggle-completed="1"><span>${completedOpen ? '▾' : '▸'}</span>Completed runs (${fDone.length})</h2>${completedOpen ? teamTable(fDone, false, sharedRepos, now) : ''}</div>`;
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
      paintHealth(Date.now());
      document.getElementById('meta').innerHTML = '<span class="stale">no batches.json — run `.team-status/board index`</span>';
      document.getElementById('age').textContent = '';
      return;
    }
    configureThresholds(idx.thresholds);
    lastIndex = idx;
    lastHealth = await healthReq;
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
  tick();
  setInterval(tick, 1500);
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
    if (rerender) rerender();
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

document.addEventListener('keydown', e => {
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
