// EX-IDEA-022: cross-run recent activity feed.
//
// Pure module: no DOM/fetch/timer work. It flattens the lane histories already
// present in each batch's loaded `status.json` (`batches[]._doc`) into one
// newest-first timeline. EX-IDEA-011 stores `type`/`actor`/`duration_ms` on new
// events; those fields win when present, with legacy derivation as the fallback.
import { ago, esc } from './board_logic.js';

export const FEED_PAGE_SIZE = 50;

const isNum = v => typeof v === 'number' && Number.isFinite(v);
const cmp = (a, b) => (a < b ? -1 : a > b ? 1 : 0);

function timeText(at, t) {
  if (t) return t;
  return at ? new Date(at).toTimeString().slice(0, 8) : '';
}

// `type` (EX-IDEA-011) is authoritative; a transition carrying only `changes`
// keeps today's `changes`-only classification for legacy render parity.
function eventKind(ev) {
  if (ev.kind) return ev.kind;
  const hasChanges = ev.changes && typeof ev.changes === 'object';
  if (ev.type) return ev.type === 'transition' && hasChanges && !ev.from ? 'changes' : ev.type;
  return hasChanges && !ev.from ? 'changes' : 'transition';
}

function changesText(changes) {
  if (!changes || typeof changes !== 'object') return '';
  return Object.entries(changes).map(([k, v]) => `${k}=${v}`).join(', ');
}

function eventText(kind, ev) {
  if (kind === 'init') return 'lane created';
  if (kind === 'pulse' || kind === 'decision' || kind === 'budget') return ev.text || '';
  if (kind === 'verify') {
    let text = `base ${ev.result || '?'}`;
    if (ev.reason) text += ` — ${ev.reason}`;
    return text;
  }
  if (kind === 'retry') return 'x → q';
  const changes = ev.changes && typeof ev.changes === 'object' ? ev.changes : null;
  if (kind === 'changes') return Object.keys(changes || {}).join(', ');
  const parts = [`${ev.from || '—'} → ${ev.state || '?'}`];
  const summary = changesText(changes);
  if (summary) parts.push(summary);
  return parts.join(' ');
}

function durationFor(hist, idx, ev) {
  if (isNum(ev.duration_ms)) return ev.duration_ms;
  const next = hist[idx + 1];
  if (next && isNum(ev.at) && isNum(next.at)) return Math.max(0, next.at - ev.at);
  return null;
}

function decisionRow(entry, laneId, batch, batchTitle, at) {
  return {
    at,
    t: entry.t || timeText(at),
    kind: 'decision',
    batch,
    batchTitle,
    lane: laneId,
    actor: entry.actor || '',
    text: entry.text || '',
    state: '',
    from: '',
    result: '',
    count: 1,
    lastAt: at,
    duration_ms: null,
  };
}

// Adjacent pulses for one lane collapse into the later row, mirroring
// digest._events(): the row carries `count` and the latest `lastAt`.
function collapsePulses(rows) {
  const out = [];
  rows.forEach(row => {
    const prev = out[out.length - 1];
    if (row.kind === 'pulse' && prev && prev.kind === 'pulse' &&
        prev.batch === row.batch && prev.lane === row.lane) {
      row.count = (prev.count || 1) + (row.count || 1);
      row.lastAt = isNum(row.at) ? row.at : prev.lastAt;
      out[out.length - 1] = row;
    } else {
      out.push(row);
    }
  });
  return out;
}

export function collectFeedEvents(batches, now = Date.now()) {
  const rows = [];
  (Array.isArray(batches) ? batches : []).forEach(b => {
    if (!b || typeof b !== 'object') return;
    const doc = b._doc;
    if (!doc || typeof doc !== 'object') return;
    const batch = b.batch || doc.batch || '';
    const batchTitle = b.title || doc.title || batch;
    const docAt = isNum(doc.ts) ? doc.ts : (isNum(b.ts) ? b.ts : 0);
    const decisions = Array.isArray(doc.decisions) ? doc.decisions : [];
    const lanes = Array.isArray(doc.lanes) ? doc.lanes : [];

    lanes.forEach(lane => {
      if (!lane || typeof lane !== 'object') return;
      const laneId = lane.id || '';
      const hist = Array.isArray(lane.history) ? lane.history : [];
      if (hist.length) {
        hist.forEach((ev, idx) => {
          if (!ev || typeof ev !== 'object') return;
          const at = isNum(ev.at) ? ev.at : docAt;
          const kind = eventKind(ev);
          rows.push({
            at,
            t: timeText(at, ev.t),
            kind,
            batch,
            batchTitle,
            lane: laneId,
            actor: ev.actor || lane.session || '',
            text: eventText(kind, ev),
            state: ev.state || '',
            from: ev.from || '',
            result: ev.result || '',
            count: 1,
            lastAt: at,
            duration_ms: durationFor(hist, idx, ev),
            idx: rows.length,
          });
        });
      } else {
        // Legacy lane without history: its decisions only live in doc.decisions.
        decisions
          .filter(d => d && typeof d === 'object' && d.lane === laneId)
          .forEach(d => {
            rows.push(decisionRow(d, laneId, batch, batchTitle, docAt));
            rows[rows.length - 1].idx = rows.length - 1;
          });
      }
    });

    // Batch-level decisions (no lane) are always batch rows.
    decisions
      .filter(d => d && typeof d === 'object' && !d.lane)
      .forEach(d => {
        rows.push(decisionRow(d, '', batch, batchTitle, docAt));
        rows[rows.length - 1].idx = rows.length - 1;
      });
  });

  const collapsed = collapsePulses(rows);
  collapsed.sort((a, b) =>
    (b.at - a.at) || cmp(a.batch, b.batch) || cmp(a.lane, b.lane) || (a.idx - b.idx));
  return collapsed;
}

export function feedDigest(batches) {
  return (Array.isArray(batches) ? batches : [])
    .filter(b => b && typeof b === 'object' && b._doc && typeof b._doc === 'object')
    .map(b => {
      const doc = b._doc;
      let historyLen = 0;
      let lastAt = 0;
      (Array.isArray(doc.lanes) ? doc.lanes : []).forEach(lane => {
        if (!lane || typeof lane !== 'object' || !Array.isArray(lane.history)) return;
        historyLen += lane.history.length;
        lane.history.forEach(ev => {
          if (ev && isNum(ev.at) && ev.at > lastAt) lastAt = ev.at;
        });
      });
      const decisionsLen = Array.isArray(doc.decisions) ? doc.decisions.length : 0;
      const docAt = isNum(doc.ts) ? doc.ts : (isNum(b.ts) ? b.ts : 0);
      return `${b.batch || doc.batch || ''}:${docAt}:${historyLen}:${lastAt}:${decisionsLen}`;
    })
    .join('|');
}

export function renderFeed(events, options = {}) {
  const list = Array.isArray(events) ? events : [];
  const limit = Number.isInteger(options.limit) && options.limit > 0 ? options.limit : FEED_PAGE_SIZE;
  const now = isNum(options.now) ? options.now : Date.now();
  const open = options.open !== false;
  const shown = list.slice(0, limit);

  const rows = shown.map(row => {
    const kind = row.kind || 'transition';
    const stamp = isNum(row.at) && row.at > 0 ? ago(row.at, now) : (row.t || '');
    const count = row.count > 1 ? ` ×${row.count}` : '';
    return `<li class="feed-row feed-${esc(kind)}">` +
      `<div class="feed-meta">` +
      `<span class="feed-badge feed-badge-${esc(kind)}">${esc(kind)}</span>` +
      `<span class="feed-batch">${esc(row.batch || '')}</span>` +
      `<span class="feed-lane">${esc(row.lane || '—')}</span>` +
      `<span class="feed-actor">${esc(row.actor || '—')}</span>` +
      `<span class="feed-at">${esc(stamp)}</span>` +
      `</div><div class="feed-text">${esc(row.text || '')}${esc(count)}</div></li>`;
  }).join('');

  const body = rows
    ? `<ul class="feed-list" id="feed-body">${rows}</ul>`
    : `<ul class="feed-list" id="feed-body"><li class="feed-row feed-empty dim">No activity yet</li></ul>`;
  const more = list.length > limit
    ? `<button class="flt feed-more" data-feed-more="1">Show more (${list.length - limit})</button>`
    : '';
  return `<div class="sec feed-sec"><h2>` +
    `<button class="sec-toggle" data-toggle-feed="1" aria-expanded="${open ? 'true' : 'false'}" aria-controls="feed-body">` +
    `${open ? '▾' : '▸'}</button>Recent activity (${list.length})</h2>` +
    (open ? body + more : '') + `</div>`;
}
