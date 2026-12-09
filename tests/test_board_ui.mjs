import { describe, it } from 'node:test';
import assert from 'node:assert/strict';

import {
  ALERT_RECORD_LABELS,
  HEALTH_POLL_STALE_MS,
  HEARTBEAT_WARN_SEC,
  LBL,
  STALE_MS,
  STATE_ORDER,
  STUCK_LANE_MS,
  TERMINAL_STATES,
  UPDATE_STALE_MS,
  aggregateActiveTokens,
  ago,
  badge,
  batchGcBtn,
  batchStart,
  briefCell,
  briefRel,
  buildItemRows,
  buildRepoRows,
  cachePctOf,
  classifyAge,
  classifyHeartbeat,
  configureThresholds,
  countStuckLanes,
  deriveMonitorSummary,
  effectiveBatch,
  enc,
  esc,
  extractItemIds,
  filterBatchesByKind,
  filterBatchesByQuery,
  fmtChange,
  fmtCost,
  fmtDur,
  fmtTok,
  hasCacheMetrics,
  historyRow,
  isLiveBatch,
  isUpdateStale,
  itemTableHtml,
  itemsCell,
  kindBadge,
  laneSummaryCell,
  laneTableRows,
  metaCell,
  normalizeRepos,
  partitionBatches,
  renderAlertRecords,
  renderAlerts,
  renderCollectorBanner,
  renderDecisions,
  renderHealth,
  renderNotes,
  repoTableHtml,
  sessionBtn,
  sessionCell,
  sessionGcBtn,
  shouldWarnCache,
  sortBatches,
  stateCell,
  statusBadges,
  sumUsage,
  tokTitle,
  tokensCell,
  worktreeRel,
  wtCell,
} from '../ui/board_logic.js';

import { readyToMergeLanes, mergeQueueRows } from '../ui/board_logic.js';
import { FEED_PAGE_SIZE, collectFeedEvents, feedDigest, renderFeed } from '../ui/board_feed.js';
import { HELP_LINKS, HELP_SECTIONS, renderHelp } from '../ui/board_help.js';

describe('constants alignment', () => {
  it('matches Python state thresholds and terminal states', () => {
    assert.equal(STALE_MS, 12 * 3600 * 1000);
    assert.equal(STUCK_LANE_MS, 15 * 60 * 1000);
    assert.equal(HEARTBEAT_WARN_SEC, 300);
    assert.equal(UPDATE_STALE_MS, 300000);
    assert.deepEqual([...TERMINAL_STATES].sort(), ['d', 'e', 'x']);
    assert.equal(LBL.a, 'reviewing');
    assert.ok(!TERMINAL_STATES.has('a'));
    assert.equal(STATE_ORDER.indexOf('a'), STATE_ORDER.indexOf('r') + 1);
    assert.equal(STATE_ORDER.length, Object.keys(LBL).length);
  });
});

describe('configureThresholds', () => {
  const now = Date.now();

  it('keeps defaults intact on invalid or missing input', () => {
    configureThresholds(null);
    configureThresholds(undefined);
    configureThresholds({});
    configureThresholds({ stale_ms: 0, stuck_ms: -1, heartbeat_warn_ms: 0 });
    configureThresholds({ stale_ms: 60000.5, stuck_ms: '5000', heartbeat_warn_ms: null });
    assert.equal(STALE_MS, 12 * 3600 * 1000);
    assert.equal(STUCK_LANE_MS, 15 * 60 * 1000);
    assert.equal(HEARTBEAT_WARN_SEC, 300);
    assert.equal(UPDATE_STALE_MS, 300000);
  });

  it('moves classification boundaries and restores on default re-emit', () => {
    configureThresholds({ stale_ms: 60000, stuck_ms: 5000, heartbeat_warn_ms: 60000 });
    assert.equal(STALE_MS, 60000);
    assert.equal(STUCK_LANE_MS, 5000);
    assert.equal(HEARTBEAT_WARN_SEC, 60);
    assert.equal(UPDATE_STALE_MS, 60000);
    // classifyAge: 1 rounded minute now exceeds the 5s stuck threshold (default 15m would not warn)
    assert.equal(classifyAge(now - 20000, false, now).warn, false);
    assert.equal(classifyAge(now - 30000, false, now).warn, true);
    // classifyHeartbeat: 61s exceeds the 60s warn threshold (default 300s would not warn)
    assert.equal(classifyHeartbeat(now - 30000, now).warn, false);
    assert.equal(classifyHeartbeat(now - 61000, now).warn, true);
    // isLiveBatch: 90s old batch is stale under the 60s threshold (default 12h would be live)
    assert.equal(isLiveBatch({ ts: now - 30000 }, undefined, now), true);
    assert.equal(isLiveBatch({ ts: now - 90000 }, undefined, now), false);
    // countStuckLanes: 6s lane is stuck under the 5s threshold
    assert.equal(countStuckLanes({ lanes: [{ id: 'A', state: 'r', at: now - 6000 }] }, now), 1);
    // Partial override: missing keys keep their current values
    configureThresholds({ stale_ms: 120000 });
    assert.equal(STALE_MS, 120000);
    assert.equal(STUCK_LANE_MS, 5000);
    assert.equal(HEARTBEAT_WARN_SEC, 60);
    // Re-emit defaults so later tests see the shipped values
    configureThresholds({ stale_ms: 12 * 3600 * 1000, stuck_ms: 15 * 60 * 1000, heartbeat_warn_ms: 300000 });
    assert.equal(STALE_MS, 12 * 3600 * 1000);
    assert.equal(STUCK_LANE_MS, 15 * 60 * 1000);
    assert.equal(HEARTBEAT_WARN_SEC, 300);
    assert.equal(UPDATE_STALE_MS, 300000);
  });
});

describe('legacy vs current usage & 7c1a983 cache-health regression', () => {
  it('formats token counts compactly', () => {
    assert.equal(fmtTok(0), '0');
    assert.equal(fmtTok(999), '999');
    assert.equal(fmtTok(1000), '1k');
    assert.equal(fmtTok(1550), '1.6k');
    assert.equal(fmtTok(125000), '125k');
    assert.equal(fmtTok(1000000), '1M');
    assert.equal(fmtTok(2450000), '2.45M');
    assert.equal(fmtTok(12500000), '12.5M');
  });

  it('does NOT warn on legacy 4-key usage records (raw or via sumUsage)', () => {
    const legacyRaw = { in: 12000, out: 3400, cache: 0, reasoning: 0 };
    assert.equal(cachePctOf(legacyRaw), 0);
    assert.equal(hasCacheMetrics(legacyRaw), false);
    assert.equal(shouldWarnCache(legacyRaw), false);
    const rawHtml = tokensCell(legacyRaw);
    assert.ok(!rawHtml.includes('tok-warn'), `unexpected warning in ${rawHtml}`);
    assert.ok(rawHtml.includes('12k'));
    assert.ok(rawHtml.includes('3.4k'));

    const legacyDoc = { usage: { ses_legacy: { lane: 'A', ...legacyRaw } } };
    const summed = sumUsage(legacyDoc, 'A');
    assert.ok(summed);
    assert.equal(summed.metrics, false);
    assert.equal(summed.cachePct, 0);
    assert.equal(hasCacheMetrics(summed), false);
    assert.equal(shouldWarnCache(summed), false);
    const sumHtml = tokensCell(summed);
    assert.ok(!sumHtml.includes('tok-warn'), `unexpected warning for summed legacy doc: ${sumHtml}`);
  });

  it('warns when telemetry is present and cache hit < 90%, and stays quiet at >= 90%', () => {
    const lowByFlag = { in: 2000, out: 500, cache: 1000, reasoning: 0, metrics: true };
    assert.equal(hasCacheMetrics(lowByFlag), true);
    assert.equal(shouldWarnCache(lowByFlag), true);
    assert.ok(tokensCell(lowByFlag).includes('<span class="tok-warn">⚠</span>'));

    const lowByPeak = { in: 1010, out: 200, cache: 8990, peak_ctx: 42000 };
    assert.ok(cachePctOf(lowByPeak) < 90);
    assert.equal(hasCacheMetrics(lowByPeak), true);
    assert.equal(shouldWarnCache(lowByPeak), true);
    assert.ok(tokensCell(lowByPeak).includes('<span class="tok-warn">⚠</span>'));

    const exact90 = { in: 1000, out: 200, cache: 9000, peak_ctx: 42000 };
    assert.equal(cachePctOf(exact90), 90);
    assert.equal(hasCacheMetrics(exact90), true);
    assert.equal(shouldWarnCache(exact90), false);
    assert.ok(!tokensCell(exact90).includes('tok-warn'));

    const highCache = { in: 500, out: 200, cache: 9500, steps: 12 };
    assert.equal(shouldWarnCache(highCache), false);
    assert.ok(!tokensCell(highCache).includes('tok-warn'));
  });

  it('warns unconditionally when cache_drops > 0 even at >= 90% cache hit', () => {
    const dropped = { in: 200, out: 100, cache: 9800, cache_drops: 1, cold_in: 5000 };
    assert.ok(cachePctOf(dropped) >= 90);
    assert.equal(shouldWarnCache(dropped), true);
    const html = tokensCell(dropped);
    assert.ok(html.includes('<span class="tok-warn">⚠</span>'));
    assert.ok(tokTitle(dropped).includes('cache drops 1 (+5k cold)'));

    const droppedWithFalseFlag = { in: 200, out: 100, cache: 9800, metrics: false, cache_drops: 2 };
    assert.equal(shouldWarnCache(droppedWithFalseFlag), true);
  });

  it('aggregates usage across sessions and per lane via sumUsage', () => {
    const doc = {
      usage: {
        s1: { lane: 'A', in: 1000, out: 400, cache: 9000, reasoning: 100, peak_ctx: 30000, cache_drops: 0, cold_in: 0, steps: 5 },
        s2: { lane: 'A', in: 500, out: 100, cache: 4500, reasoning: 50, peak_ctx: 50000, cache_drops: 1, cold_in: 2000, steps: 3 },
        s3: { lane: 'LEAD', in: 2000, out: 500, cache: 0, reasoning: 0 },
      },
    };
    const laneA = sumUsage(doc, 'A');
    assert.equal(laneA.in, 1500);
    assert.equal(laneA.out, 500);
    assert.equal(laneA.cache, 13500);
    assert.equal(laneA.reasoning, 150);
    assert.equal(laneA.sessions, 2);
    assert.equal(laneA.peak_ctx, 50000);
    assert.equal(laneA.cache_drops, 1);
    assert.equal(laneA.cold_in, 2000);
    assert.equal(laneA.steps, 8);
    assert.equal(laneA.metrics, true);
    assert.equal(laneA.cachePct, 90);

    const lead = sumUsage(doc, 'LEAD');
    assert.equal(lead.metrics, false);
    assert.equal(shouldWarnCache(lead), false);

    assert.equal(sumUsage(doc, 'MISSING'), null);
    assert.equal(sumUsage({ usage: { s0: { in: 0, out: 0, cache: 0, reasoning: 0 } } }), null);
    assert.equal(tokensCell(null), '<span class="dim">—</span>');
  });

  it('keeps aggregateActiveTokens metrics=false for legacy-only batches', () => {
    const legacyFromSum = sumUsage({ usage: { s1: { in: 4000, out: 1000, cache: 0, reasoning: 0 } } });
    const aggLegacy = aggregateActiveTokens([
      { tokens: { in: 2000, out: 500, cache: 0, reasoning: 0 } },
      { tokens: legacyFromSum },
    ]);
    assert.equal(aggLegacy.in, 6000);
    assert.equal(aggLegacy.out, 1500);
    assert.equal(aggLegacy.metrics, false);
    assert.equal(hasCacheMetrics(aggLegacy), false);
    assert.equal(shouldWarnCache(aggLegacy), false);

    const aggModern = aggregateActiveTokens([
      { tokens: { in: 2000, out: 500, cache: 1000, peak_ctx: 20000, steps: 4 } },
      { tokens: { in: 1000, out: 200, cache: 2000, peak_ctx: 60000, cache_drops: 1, cold_in: 1200, steps: 6 } },
    ]);
    assert.equal(aggModern.metrics, true);
    assert.equal(aggModern.peak_ctx, 60000);
    assert.equal(aggModern.cache_drops, 1);
    assert.equal(aggModern.cold_in, 1200);
    assert.equal(aggModern.steps, 10);
    assert.equal(shouldWarnCache(aggModern), true);
  });
});

describe('cost, budgets & burn-rate (EX-IDEA-008)', () => {
  it('sumUsage sums cost only when records carry it; legacy stays key-neutral', () => {
    const legacy = sumUsage({ usage: { s1: { lane: 'A', in: 1000, out: 400 } } });
    assert.equal('cost' in legacy, false);
    const priced = sumUsage({
      usage: {
        s1: { lane: 'A', in: 1000000, out: 0, cost: 3.0 },
        s2: { lane: 'A', in: 500000, out: 0, cost: 1.5 },
      },
    });
    assert.equal(priced.cost, 4.5);
    const mixed = sumUsage({
      usage: {
        s1: { lane: 'A', in: 1000, out: 0, cost: 0.25 },
        s2: { lane: 'A', in: 2000, out: 0 },
      },
    });
    assert.equal(mixed.cost, 0.25);
    assert.equal('cost' in sumUsage({ usage: { s1: { lane: 'A', in: 1, out: 0 } } }), false);
  });

  it('fmtCost formats dollars with 2dp at >=1 and 4dp below', () => {
    assert.equal(fmtCost(4.5), '$4.50');
    assert.equal(fmtCost(1), '$1.00');
    assert.equal(fmtCost(0.25), '$0.2500');
    assert.equal(fmtCost(0.0012), '$0.0012');
    assert.equal(fmtCost(undefined), '—');
    assert.ok(tokTitle({ in: 1000, out: 0, cost: 2.5 }).includes('cost ≈ $2.50'));
  });

  it('aggregateActiveTokens sums cost only when any batch row carries it', () => {
    const agg = aggregateActiveTokens([
      { tokens: { in: 1000, out: 0, cost: 1.25 } },
      { tokens: { in: 2000, out: 0 } },
    ]);
    assert.equal(agg.cost, 1.25);
    const legacyAgg = aggregateActiveTokens([{ tokens: { in: 1000, out: 0 } }]);
    assert.equal('cost' in legacyAgg, false);
  });

  it('tokensCell renders budget badges (dim <80, warn >=80, err-pill >=100) and burn', () => {
    const tok = { in: 8400, out: 0 };
    const dim = tokensCell(tok, { budget: 20000 });
    assert.ok(dim.includes('<span class="dim" title="tokens">42%</span>'), dim);
    const warn = tokensCell(tok, { budget: 10000 });
    assert.ok(warn.includes('<span class="tok-warn" title="tokens">84%</span>'), warn);
    const hard = tokensCell({ in: 12000, out: 0 }, { budget: 10000 });
    assert.ok(hard.includes('<span class="warn-pill" title="tokens">120%</span>'), hard);
    // Cost badge only when the tokens rollup carries cost
    assert.equal(tokensCell(tok, { budget_cost: 5 }).includes('cost'), false);
    const costBadge = tokensCell({ ...tok, cost: 6 }, { budget_cost: 5 });
    assert.ok(costBadge.includes('<span class="warn-pill" title="cost">120%</span>'), costBadge);
    // Burn suffix + tooltip; eta in minutes
    const burn = tokensCell(tok, { burn: { rate: 12.3, eta_ms: 120000 } });
    assert.ok(burn.includes(' · 12.3 tok/s'), burn);
    assert.ok(burn.includes('burn 12.3 tok/s'), burn);
    assert.ok(burn.includes('eta 2m'), burn);
    // Legacy single-arg call stays neutral (no budget badges, no burn suffix)
    const legacy = tokensCell({ in: 1000, out: 0 });
    assert.ok(!legacy.includes('tok/s') && !legacy.includes('warn-pill')
      && !legacy.includes('title="tokens"'), legacy);
  });

  it('ALERT_RECORD_LABELS carries budget entries', () => {
    assert.deepEqual(ALERT_RECORD_LABELS['budget-warn'], ['BUDGET 80%', 'warn']);
    assert.deepEqual(ALERT_RECORD_LABELS['budget-hard'], ['BUDGET EXCEEDED', 'err']);
    const html = renderAlertRecords([
      { batch: 'b1', lane: 'ALL', kind: 'team', reason: 'budget-hard', since: Date.now() },
    ]);
    assert.ok(html.includes('BUDGET EXCEEDED'), html);
  });
});

describe('thresholds, staleness & formatting', () => {
  const NOW = 1_700_000_000_000;

  it('classifies lane age with 15m warning threshold and quiet terminal states', () => {
    assert.deepEqual(classifyAge(NOW - 20_000, false, NOW), { minutes: 0, text: '', warn: false });
    assert.deepEqual(classifyAge(NOW - 14 * 60_000, false, NOW), { minutes: 14, text: '14m', warn: false });
    assert.deepEqual(classifyAge(NOW - 15 * 60_000, false, NOW), { minutes: 15, text: '15m', warn: true });
    assert.deepEqual(classifyAge(NOW - 45 * 60_000, true, NOW), { minutes: 45, text: '45m', warn: false });
  });

  it('classifies heartbeat with 300s warning threshold', () => {
    assert.deepEqual(classifyHeartbeat(NOW + 5000, NOW), { seconds: 0, text: '0s', warn: false });
    assert.deepEqual(classifyHeartbeat(NOW - 59_000, NOW), { seconds: 59, text: '59s', warn: false });
    assert.deepEqual(classifyHeartbeat(NOW - 60_000, NOW), { seconds: 60, text: '1m', warn: false });
    assert.deepEqual(classifyHeartbeat(NOW - 299_000, NOW), { seconds: 299, text: '5m', warn: false });
    assert.deepEqual(classifyHeartbeat(NOW - 300_000, NOW), { seconds: 300, text: '5m', warn: true });
  });

  it('detects stale updates at 5m boundary only when live', () => {
    assert.equal(isUpdateStale(NOW - 300_000, true, NOW), false);
    assert.equal(isUpdateStale(NOW - 300_001, true, NOW), true);
    assert.equal(isUpdateStale(NOW - 600_000, false, NOW), false);
    assert.equal(isUpdateStale(0, true, NOW), false);
  });

  it('classifies live batches at 12h boundary and respects done=true', () => {
    assert.equal(isLiveBatch({ done: false, ts: NOW - STALE_MS + 1 }, null, NOW), true);
    assert.equal(isLiveBatch({ done: false, ts: NOW - STALE_MS }, null, NOW), false);
    assert.equal(isLiveBatch({ done: true, ts: NOW }, null, NOW), false);
    assert.equal(isLiveBatch({ done: false, ts: 0 }, { done: false, ts: NOW - 1000 }, NOW), true);
    assert.equal(isLiveBatch({ done: false, ts: NOW }, { done: true, ts: NOW }, NOW), false);
  });

  it('counts stuck lanes excluding terminal states d/e/x', () => {
    const doc = {
      lanes: [
        { id: 'A', state: 'r', at: NOW - 15 * 60_000 }, // stuck
        { id: 'B', state: 'b', at: NOW - 14 * 60_000 }, // ok
        { id: 'C', state: 'd', at: NOW - 60 * 60_000 }, // terminal
        { id: 'D', state: 'e', at: NOW - 60 * 60_000 }, // terminal
        { id: 'E', state: 'x', at: NOW - 60 * 60_000 }, // terminal
        { id: 'F', state: 'v', at: NOW - 20 * 60_000 }, // stuck
      ],
    };
    assert.equal(countStuckLanes(doc, NOW), 2);
  });

  it('renders statusBadges for active/stale/done, failed count, and stuck lanes', () => {
    const activeHtml = statusBadges({
      batch: 'b1',
      done: false,
      states: { r: 1, x: 2 },
      _doc: { lanes: [{ id: 'A', state: 'r', at: NOW - 20 * 60_000 }] },
    }, true, NOW);
    assert.ok(activeHtml.includes('s-active'));
    assert.ok(activeHtml.includes('2 failed'));
    assert.ok(activeHtml.includes('1 stuck ≥15m'));

    const staleHtml = statusBadges({
      batch: 'b2',
      done: false,
      states: { r: 1 },
      _doc: { lanes: [{ id: 'A', state: 'r', at: NOW - 20 * 60_000 }] },
    }, false, NOW);
    assert.ok(staleHtml.includes('s-stale'));
    assert.ok(!staleHtml.includes('stuck'));

    const doneHtml = statusBadges({ batch: 'b3', done: true, states: { d: 1 } }, false, NOW);
    assert.ok(doneHtml.includes('s-done'));
  });

  it('formats relative times (ago) and durations (fmtDur)', () => {
    assert.equal(ago(0, NOW), '');
    assert.equal(ago(NOW - 20_000, NOW), 'now');
    assert.equal(ago(NOW - 5 * 60_000, NOW), '5m ago');
    assert.equal(ago(NOW - 60 * 60_000, NOW), '1h ago');
    assert.equal(ago(NOW - 95 * 60_000, NOW), '1h 35m ago');
    assert.equal(ago(NOW - 48 * 3600_000, NOW), '2d ago');

    assert.equal(fmtDur(0), '');
    assert.equal(fmtDur(999), '');
    assert.equal(fmtDur(5000), '+5s');
    assert.equal(fmtDur(60_000), '+1m');
    assert.equal(fmtDur(65_000), '+1m 5s');
    assert.equal(fmtDur(3600_000), '+1h');
    assert.equal(fmtDur(3660_000), '+1h 1m');
  });
});

describe('batch derivation, overlap detection & filtering', () => {
  const NOW = 1_700_000_000_000;

  it('normalizes repos and partitions batches into active, stale, and done', () => {
    assert.deepEqual(normalizeRepos({ repo: 'agent-monitor', base: 'main@abc' }), { 'agent-monitor': 'main@abc' });
    assert.deepEqual(normalizeRepos({ repos: { a: 'main', b: 'dev' }, repo: 'ignored' }), { a: 'main', b: 'dev' });

    const detailMap = new Map([
      ['b-active', { doc: { batch: 'b-active', kind: 'team', done: false, ts: NOW - 1000, repo: 'repo-a', base: 'main', lanes: [{ id: 'A', state: 'r', items: 'BUG-1' }] } }],
    ]);
    const raw = [
      { batch: 'b-active', ts: NOW - 5000, done: false },
      { batch: 'b-stale', ts: NOW - STALE_MS - 1000, done: false, kind: 'ship' },
      { batch: 'b-done', ts: NOW - 1000, done: true, kind: 'agent' },
    ];
    const part = partitionBatches(raw, detailMap, NOW);
    assert.equal(part.batches.length, 3);
    assert.deepEqual(part.active.map(b => b.batch), ['b-active']);
    assert.deepEqual(part.stale.map(b => b.batch), ['b-stale']);
    assert.deepEqual(part.done.map(b => b.batch), ['b-done']);
    assert.deepEqual(part.active[0].states, { r: 1 });
    assert.equal(effectiveBatch({ batch: 'x' }, null).kind, 'team');
  });

  it('detects shared repos and duplicate claimed items across team/ship/agent runs', () => {
    const active = [
      { batch: 't1', kind: 'team', repos: { 'repo-a': 'main', 'repo-b': 'main' }, items: ['BUG-1', 'BUG-2'], states: { r: 2 } },
      { batch: 's1', kind: 'ship', repos: { 'repo-a': 'main' }, items: ['BUG-2'], states: { b: 1 } },
      { batch: 'a1', kind: 'agent', repos: { 'repo-b': 'main' }, items: ['EX-IDEA-9'], states: { r: 1 } },
    ];
    const summary = deriveMonitorSummary(active);
    assert.deepEqual([...summary.sharedRepos].sort(), ['repo-a', 'repo-b']);
    assert.equal(summary.dupItems.length, 1);
    assert.equal(summary.dupItems[0][0], 'BUG-2');
    assert.deepEqual(summary.dupItems[0][1].map(b => b.batch), ['t1', 's1']);
    assert.equal(summary.totals.r, 3);
    assert.equal(summary.totals.b, 1);
    assert.deepEqual(summary.kindCounts, { team: 1, ship: 1, agent: 1 });

    const alerts = renderAlerts(summary.dupItems, summary.sharedRepos, summary.repoOwners);
    assert.ok(alerts.includes('ITEM CONFLICT:'));
    assert.ok(alerts.includes('BUG-2 claimed by [team] t1, [ship] s1'));
    assert.ok(alerts.includes('SHARED REPO:'));
    assert.ok(alerts.includes('repo-a active in [team] t1, [ship] s1'));
    assert.ok(alerts.includes('repo-b active in [team] t1, [agent] a1'));
  });

  it('emits no alerts for disjoint runs and filters by kind', () => {
    const active = [
      { batch: 't1', kind: 'team', repos: { 'repo-a': 'main' }, items: ['BUG-1'], states: { r: 1 } },
      { batch: 'a1', kind: 'agent', repos: { 'repo-b': 'main' }, items: ['BUG-2'], states: { r: 1 } },
      { batch: 't2', repos: { 'repo-c': 'main' }, items: ['BUG-3'], states: { q: 1 } },
    ];
    const summary = deriveMonitorSummary(active);
    assert.equal(summary.sharedRepos.size, 0);
    assert.equal(summary.dupItems.length, 0);
    assert.equal(renderAlerts(summary.dupItems, summary.sharedRepos, summary.repoOwners), '');

    assert.equal(filterBatchesByKind(active, 'all').length, 3);
    assert.deepEqual(filterBatchesByKind(active, 'team').map(b => b.batch), ['t1', 't2']);
    assert.deepEqual(filterBatchesByKind(active, 'agent').map(b => b.batch), ['a1']);
    assert.deepEqual(filterBatchesByKind(active, 'ship'), []);
  });
  it('counts reviewing (a) lanes in the monitor totals', () => {
    const summary = deriveMonitorSummary([
      { batch: 'audit', kind: 'team', repos: {}, items: [], states: { a: 2 } },
    ]);
    assert.equal(summary.totals.a, 2);
    assert.equal(summary.totals.r, 0);
  });
});

describe('filterBatchesByQuery', () => {
  const mk = over => ({
    batch: 'b1', kind: 'team', title: '', note: '', evidence: '',
    items: [], repos: {}, lead_sessions: [], ...over,
  });

  it('passes through empty, whitespace-only and null queries as a copy', () => {
    const list = [mk({ batch: 'a' }), mk({ batch: 'b' })];
    for (const q of ['', '   ', null, undefined]) {
      const out = filterBatchesByQuery(list, q);
      assert.deepEqual(out.map(b => b.batch), ['a', 'b']);
      assert.notEqual(out, list, 'must return a new array, not the input');
    }
    assert.deepEqual(filterBatchesByQuery(null, 'x'), []);
  });

  it('matches batch id, kind, title, note, evidence, items, repos and lead sessions (index fields only)', () => {
    const list = [
      mk({
        batch: '20261207-0820', kind: 'team', title: 'Search filters', note: 'fix the board',
        evidence: 'smoke test', items: ['EX-IDEA-005'], repos: { 'agent-monitor': 'main' },
        lead_sessions: ['ses-lead-1'],
      }),
      mk({ batch: 'other', kind: 'ship', title: 'Unrelated', items: ['BUG-9'], repos: { 'other-repo': 'dev' } }),
    ];
    assert.deepEqual(filterBatchesByQuery(list, '20261207').map(b => b.batch), ['20261207-0820']);
    assert.deepEqual(filterBatchesByQuery(list, 'ship').map(b => b.batch), ['other']);
    assert.deepEqual(filterBatchesByQuery(list, 'fix the').map(b => b.batch), ['20261207-0820']);
    assert.deepEqual(filterBatchesByQuery(list, 'smoke').map(b => b.batch), ['20261207-0820']);
    assert.deepEqual(filterBatchesByQuery(list, 'ex-idea').map(b => b.batch), ['20261207-0820']);
    assert.deepEqual(filterBatchesByQuery(list, 'agent-monitor').map(b => b.batch), ['20261207-0820']);
    assert.deepEqual(filterBatchesByQuery(list, 'ses-lead').map(b => b.batch), ['20261207-0820']);
    assert.deepEqual(filterBatchesByQuery(list, 'other-repo').map(b => b.batch), ['other']);
  });

  it('is case-insensitive and trims the query', () => {
    const list = [mk({ batch: 'Alpha', title: 'MixedCase Title' })];
    assert.deepEqual(filterBatchesByQuery(list, 'alpha').map(b => b.batch), ['Alpha']);
    assert.deepEqual(filterBatchesByQuery(list, 'ALPHA').map(b => b.batch), ['Alpha']);
    assert.deepEqual(filterBatchesByQuery(list, '  mixedcase  ').map(b => b.batch), ['Alpha']);
    assert.deepEqual(filterBatchesByQuery(list, 'MIXED CASE TITLE').map(b => b.batch), []);
  });

  it('matches lane id, note, session/sessions and brief via _doc', () => {
    const list = [
      mk({
        batch: 'with-doc',
        _doc: {
          lanes: [
            { id: 'implementer', note: 'worktree mode', session: 'ses-abc', brief: '/x/prompts/EX-IDEA-005.md' },
            { id: 'reviewer', note: 'diff audit', sessions: ['ses-xyz'] },
          ],
        },
      }),
      mk({ batch: 'no-doc', lead_sessions: ['ses-index-only'] }),
    ];
    assert.deepEqual(filterBatchesByQuery(list, 'implementer').map(b => b.batch), ['with-doc']);
    assert.deepEqual(filterBatchesByQuery(list, 'diff audit').map(b => b.batch), ['with-doc']);
    assert.deepEqual(filterBatchesByQuery(list, 'ses-abc').map(b => b.batch), ['with-doc']);
    assert.deepEqual(filterBatchesByQuery(list, 'ses-xyz').map(b => b.batch), ['with-doc']);
    assert.deepEqual(filterBatchesByQuery(list, 'ex-idea-005').map(b => b.batch), ['with-doc']);
    // index-only batches (no _doc) still match via lead_sessions
    assert.deepEqual(filterBatchesByQuery(list, 'ses-index-only').map(b => b.batch), ['no-doc']);
  });

  it('returns an empty array on no match', () => {
    const list = [mk({ batch: 'a', title: 'hello' }), mk({ batch: 'b', items: ['BUG-1'] })];
    assert.deepEqual(filterBatchesByQuery(list, 'zzz-no-match'), []);
  });

  it('keeps HTML-metacharacter queries inert data (esc() renders them safely)', () => {
    const XSS = '<script>alert(1)</script>" onclick="alert(2)" &<>';
    const list = [mk({ batch: 'a', title: XSS })];
    const hits = filterBatchesByQuery(list, XSS);
    assert.equal(hits.length, 1);
    const html = esc(hits[0].title);
    assert.ok(!html.includes('<script>'));
    assert.ok(!html.includes('" onclick="'));
    assert.deepEqual(filterBatchesByQuery(list, XSS + 'nope'), []);
  });
});

describe('sortBatches', () => {
  const mk = over => ({ batch: 'b', ts: 0, kind: 'team', lane_count: 0, tokens: null, ...over });

  it('sorts by age (ts desc) with batch-ID asc tiebreak', () => {
    const list = [
      mk({ batch: 'b2', ts: 100 }),
      mk({ batch: 'b1', ts: 200 }),
      mk({ batch: 'b3', ts: 200 }),
      mk({ batch: 'b0' }),
    ];
    assert.deepEqual(sortBatches(list, 'age').map(b => b.batch), ['b1', 'b3', 'b2', 'b0']);
  });

  it('defaults to start order (created asc) so running runs keep their slot', () => {
    const list = [
      mk({ batch: 'c', created: 300, ts: 900 }),
      mk({ batch: 'a', created: 100, ts: 100 }),
      mk({ batch: 'b', created: 200, ts: 500 }),
    ];
    assert.deepEqual(sortBatches(list, 'start').map(b => b.batch), ['a', 'b', 'c']);
    assert.deepEqual(sortBatches(list).map(b => b.batch), ['a', 'b', 'c']);
    assert.deepEqual(sortBatches(list, null).map(b => b.batch), ['a', 'b', 'c']);
  });

  it('keeps start order stable when only last-activity ts changes', () => {
    const before = [
      mk({ batch: 'a', created: 100, ts: 100 }),
      mk({ batch: 'b', created: 200, ts: 200 }),
    ];
    const after = [
      mk({ batch: 'a', created: 100, ts: 900 }),
      mk({ batch: 'b', created: 200, ts: 250 }),
    ];
    assert.deepEqual(sortBatches(before, 'start').map(b => b.batch), ['a', 'b']);
    assert.deepEqual(sortBatches(after, 'start').map(b => b.batch), ['a', 'b']);
  });

  it('appends a newly created run below older ones', () => {
    const list = [
      mk({ batch: 'new', created: 300 }),
      mk({ batch: 'old', created: 100 }),
    ];
    assert.deepEqual(sortBatches(list, 'start').map(b => b.batch), ['old', 'new']);
  });

  it('falls back to batch-ID asc when created is missing', () => {
    const list = [
      mk({ batch: 'b2', ts: 300 }),
      mk({ batch: 'b1', ts: 100 }),
      mk({ batch: 'b3', ts: 200 }),
    ];
    assert.deepEqual(sortBatches(list, 'start').map(b => b.batch), ['b1', 'b2', 'b3']);
  });

  it('derives start order from the batch ID for runs without a created stamp', () => {
    const list = [
      mk({ batch: 'team-20261208-1042' }),
      mk({ batch: 'team-20261208-0930' }),
      mk({ batch: 'ship-20261208-1015' }),
    ];
    assert.deepEqual(
      sortBatches(list, 'start').map(b => b.batch),
      ['team-20261208-0930', 'ship-20261208-1015', 'team-20261208-1042'],
    );
    assert.equal(batchStart({ batch: 'team-20261208-1042' }), new Date(2026, 11, 8, 10, 42).getTime());
    assert.equal(batchStart({ batch: 'team-20261208-1042', created: 77 }), 77);
    assert.equal(batchStart({ batch: 'no-timestamp-here' }), 0);
    assert.equal(batchStart({ batch: 'team-99999999-9999' }), 0);
    assert.equal(batchStart(null), 0);
  });

  it('sorts by tokens (in+out desc) with batch-ID asc tiebreak', () => {
    const list = [
      mk({ batch: 'a', tokens: { in: 100, out: 50 } }),
      mk({ batch: 'b', tokens: { in: 1000, out: 0 } }),
      mk({ batch: 'c', tokens: null }),
      mk({ batch: 'd', tokens: { in: 1000, out: 0 } }),
    ];
    assert.deepEqual(sortBatches(list, 'tokens').map(b => b.batch), ['b', 'd', 'a', 'c']);
  });

  it('derives token totals from _doc usage via sumUsage when present', () => {
    const list = [
      mk({ batch: 'x', _doc: { usage: { s1: { in: 500, out: 200 } } } }),
      mk({ batch: 'y', tokens: { in: 900, out: 900 } }),
    ];
    assert.deepEqual(sortBatches(list, 'tokens').map(b => b.batch), ['y', 'x']);
  });

  it('sorts by lane count desc with batch-ID asc tiebreak', () => {
    const list = [
      mk({ batch: 'a', lane_count: 2 }),
      mk({ batch: 'b', lane_count: 5 }),
      mk({ batch: 'c', lane_count: 5 }),
      mk({ batch: 'd', lane_count: 0 }),
    ];
    assert.deepEqual(sortBatches(list, 'lanes').map(b => b.batch), ['b', 'c', 'a', 'd']);
  });

  it('sorts by kind asc with batch-ID asc tiebreak', () => {
    const list = [
      mk({ batch: 'z', kind: 'team' }),
      mk({ batch: 'y', kind: 'agent' }),
      mk({ batch: 'x', kind: 'ship' }),
      mk({ batch: 'w', kind: 'agent' }),
    ];
    assert.deepEqual(sortBatches(list, 'kind').map(b => b.batch), ['w', 'y', 'x', 'z']);
  });

  it('falls back to start for unknown or missing keys and never mutates the input', () => {
    const list = [
      mk({ batch: 'b1', ts: 100, created: 200 }),
      mk({ batch: 'b2', ts: 300, created: 100 }),
      mk({ batch: 'b3', ts: 300, created: 300 }),
    ];
    const snapshot = list.map(b => b.batch);
    assert.deepEqual(sortBatches(list, 'bogus').map(b => b.batch), ['b2', 'b1', 'b3']);
    assert.deepEqual(sortBatches(list).map(b => b.batch), ['b2', 'b1', 'b3']);
    assert.deepEqual(sortBatches(list, null).map(b => b.batch), ['b2', 'b1', 'b3']);
    assert.deepEqual(list.map(b => b.batch), snapshot, 'input array must not be mutated');
    assert.deepEqual(sortBatches([], 'start'), []);
    assert.deepEqual(sortBatches(null, 'tokens'), []);
  });
});

describe('extractItemIds', () => {
  it('extracts single and multiple IDs with uppercase prefixes', () => {
    assert.deepEqual(extractItemIds('fix BUG-186 now'), ['BUG-186']);
    assert.deepEqual(extractItemIds('BUG-1 and EX-IDEA-9'), ['BUG-1', 'EX-IDEA-9']);
    assert.deepEqual(extractItemIds('EX-IDEA-009'), ['EX-IDEA-009']);
  });

  it('expands ", N" continuations', () => {
    assert.deepEqual(extractItemIds('BUG-186, 187, 188'), ['BUG-186', 'BUG-187', 'BUG-188']);
    assert.deepEqual(extractItemIds('EX-IDEA-1, 2'), ['EX-IDEA-1', 'EX-IDEA-2']);
  });

  it('returns sorted unique IDs', () => {
    assert.deepEqual(extractItemIds('BUG-2, BUG-1 BUG-2 BUG-1'), ['BUG-1', 'BUG-2']);
  });

  it('requires an uppercase prefix and a word boundary (parity with DEFAULT_ITEM_RE)', () => {
    assert.deepEqual(extractItemIds('bug-186'), []);
    assert.deepEqual(extractItemIds('fooBUG-1'), []);
    assert.deepEqual(extractItemIds('no ids here'), []);
  });

  it('is null/empty safe', () => {
    assert.deepEqual(extractItemIds(null), []);
    assert.deepEqual(extractItemIds(undefined), []);
    assert.deepEqual(extractItemIds(''), []);
  });
});

describe('buildItemRows', () => {
  const mk = over => ({
    batch: 'b', kind: 'team', ts: 0, updated: '', done: false,
    states: {}, evidence: '', items: [], ...over,
  });

  it('returns one row per item with a single owner', () => {
    const rows = buildItemRows([mk({ batch: 't1', items: ['BUG-1'] })]);
    assert.equal(rows.length, 1);
    assert.equal(rows[0].item, 'BUG-1');
    assert.equal(rows[0].owners.length, 1);
    assert.equal(rows[0].owners[0].batch, 't1');
    assert.equal(rows[0].owners[0].kind, 'team');
    assert.deepEqual(rows[0].owners[0].laneIds, []);
  });

  it('merges duplicate claims into one row with all owners', () => {
    const rows = buildItemRows([
      mk({ batch: 't1', kind: 'team', items: ['BUG-2'] }),
      mk({ batch: 's1', kind: 'ship', items: ['BUG-2'] }),
    ]);
    assert.equal(rows.length, 1);
    assert.deepEqual(rows[0].owners.map(o => o.batch), ['t1', 's1']);
    assert.deepEqual(rows[0].owners.map(o => o.kind), ['team', 'ship']);
  });

  it('attributes lanes via _doc.lanes[].items', () => {
    const rows = buildItemRows([mk({
      batch: 't1',
      items: ['BUG-1', 'BUG-2'],
      _doc: { lanes: [{ id: 'A', items: 'BUG-1' }, { id: 'B', items: 'BUG-2 and BUG-1' }] },
    })]);
    assert.deepEqual(rows.find(r => r.item === 'BUG-1').owners[0].laneIds, ['A', 'B']);
    assert.deepEqual(rows.find(r => r.item === 'BUG-2').owners[0].laneIds, ['B']);
  });

  it('sorts rows by item ID asc and does not mutate the input', () => {
    const input = [
      mk({ batch: 't1', items: ['BUG-2', 'EX-IDEA-9'] }),
      mk({ batch: 't2', items: ['BUG-1'] }),
    ];
    const snapshot = JSON.stringify(input);
    const rows = buildItemRows(input);
    assert.deepEqual(rows.map(r => r.item), ['BUG-1', 'BUG-2', 'EX-IDEA-9']);
    assert.equal(JSON.stringify(input), snapshot, 'input must not be mutated');
  });

  it('handles null/empty input', () => {
    assert.deepEqual(buildItemRows(null), []);
    assert.deepEqual(buildItemRows([]), []);
  });
});

describe('buildRepoRows', () => {
  const mk = over => ({ batch: 'b', kind: 'team', repos: {}, ...over });

  it('collects base pins from the repos map (multi-base repo keeps both)', () => {
    const rows = buildRepoRows([
      mk({ batch: 't1', repos: { 'repo-a': 'main@111' } }),
      mk({ batch: 't2', repos: { 'repo-a': 'main@222' } }),
    ]);
    assert.equal(rows.length, 1);
    assert.deepEqual([...rows[0].bases].sort(), ['main@111', 'main@222']);
    assert.equal(rows[0].lanes.length, 0);
    assert.equal(rows[0].merged, 0);
  });

  it('attributes lanes via lane.repo with sole-repo and multi-repo fallbacks', () => {
    const rows = buildRepoRows([mk({
      batch: 't1',
      repos: { 'repo-a': 'main', 'repo-b': 'dev' },
      _doc: { lanes: [
        { id: 'A', repo: 'repo-b', state: 'r', branch: 'team/a', worktree: '/x/.worktrees/wb' },
        { id: 'B', state: 'd' },
      ] },
    })]);
    const a = rows.find(r => r.repo === 'repo-a');
    const b = rows.find(r => r.repo === 'repo-b');
    assert.deepEqual(a.lanes.map(l => l.laneId), ['B']);
    assert.deepEqual(b.lanes.map(l => l.laneId), ['A', 'B']);
    assert.equal(b.lanes[0].branch, 'team/a');
    assert.equal(b.lanes[0].worktree, '/x/.worktrees/wb');
  });

  it('falls back to the batch sole repo for lanes without repo', () => {
    const rows = buildRepoRows([mk({
      batch: 't1',
      repos: { 'repo-a': 'main' },
      _doc: { lanes: [{ id: 'A', state: 'r' }] },
    })]);
    assert.equal(rows.length, 1);
    assert.deepEqual(rows[0].lanes.map(l => l.laneId), ['A']);
  });

  it('counts merge status as state-e lanes over total', () => {
    const rows = buildRepoRows([mk({
      batch: 't1',
      repos: { 'repo-a': 'main' },
      _doc: { lanes: [
        { id: 'A', state: 'e' },
        { id: 'B', state: 'd' },
        { id: 'C', state: 'r' },
      ] },
    })]);
    assert.equal(rows[0].merged, 1);
    assert.equal(rows[0].lanes.length, 3);
  });

  it('sorts by repo name asc and does not mutate the input', () => {
    const input = [
      mk({ batch: 't1', repos: { 'repo-b': 'main', 'repo-a': 'main' } }),
      mk({ batch: 't2', repos: { 'repo-c': 'dev' } }),
    ];
    const snapshot = JSON.stringify(input);
    const rows = buildRepoRows(input);
    assert.deepEqual(rows.map(r => r.repo), ['repo-a', 'repo-b', 'repo-c']);
    assert.equal(JSON.stringify(input), snapshot, 'input must not be mutated');
  });

  it('handles null/empty input', () => {
    assert.deepEqual(buildRepoRows(null), []);
    assert.deepEqual(buildRepoRows([]), []);
  });
});

describe('item/repo table rendering', () => {
  const XSS = '<script>alert(1)</script>" onclick="alert(2)" &<>';
  const assertSafe = (html, label) => {
    assert.ok(!html.includes('<script>'), `${label} leaked <script>: ${html}`);
    assert.ok(!html.includes('" onclick="'), `${label} leaked attribute injection: ${html}`);
  };

  it('renders hostile item rows safely', () => {
    const rows = buildItemRows([{
      batch: XSS, kind: XSS, ts: 1, updated: XSS, evidence: XSS,
      items: [XSS],
      _doc: { lanes: [{ id: XSS, items: XSS }] },
    }]);
    const html = itemTableHtml(rows, true, 1_700_000_000_000);
    assertSafe(html, 'itemTableHtml');
    assert.ok(!html.includes('warn-pill'), 'single-owner row must not carry a runs pill');
  });

  it('shows the N-runs pill only for multi-owner items', () => {
    const rows = buildItemRows([
      { batch: 't1', kind: 'team', items: ['BUG-1'], states: {}, ts: 1 },
      { batch: 's1', kind: 'ship', items: ['BUG-1'], states: {}, ts: 2 },
    ]);
    const html = itemTableHtml(rows, false, 1_700_000_000_000);
    assert.ok(html.includes('warn-pill">2 runs</span>'));
    assert.ok(html.includes('/?batch=t1'));
    assert.ok(html.includes('/?batch=s1'));
  });

  it('renders hostile repo rows safely', () => {
    const rows = buildRepoRows([{
      batch: XSS,
      repos: { [XSS]: XSS },
      _doc: { lanes: [{ id: XSS, state: XSS, branch: XSS, worktree: '/x/.worktrees/' + XSS, repo: XSS }] },
    }]);
    const html = repoTableHtml(rows, true, new Set([XSS]));
    assertSafe(html, 'repoTableHtml');
    assert.ok(html.includes('repo-tag shared'));
  });

  it('renders empty-group messages mirroring teamTable', () => {
    assert.ok(itemTableHtml([], true).includes('no items match'));
    assert.ok(itemTableHtml([], false).includes('None.'));
    assert.ok(repoTableHtml([], true).includes('no repos match'));
    assert.ok(repoTableHtml([], false).includes('None.'));
  });
});

describe('renderAlertRecords', () => {
  const now = 1_700_000_000_000;

  it('renders nothing for empty or missing alert lists', () => {
    assert.equal(renderAlertRecords(undefined, now), '');
    assert.equal(renderAlertRecords(null, now), '');
    assert.equal(renderAlertRecords([], now), '');
  });

  it('renders one alert div per record with reason-specific class, label, and age', () => {
    const html = renderAlertRecords([
      { batch: 't1', lane: 'A', kind: 'team', reason: 'stuck', since: now - 20 * 60 * 1000 },
      { batch: 't1', lane: 'B', kind: 'team', reason: 'heartbeat', since: now - 10 * 60 * 1000 },
      { batch: 's2', lane: 'A', kind: 'ship', reason: 'dead-session', since: now - 30 * 60 * 1000 },
    ], now);
    assert.equal(html.split('<div class="alert').length - 1, 3);
    assert.ok(html.includes('<div class="alert warn"><b>STUCK:</b> [team] t1/A (20m ago)</div>'));
    assert.ok(html.includes('<div class="alert warn"><b>HEARTBEAT STALE:</b> [team] t1/B (10m ago)</div>'));
    assert.ok(html.includes('<div class="alert err"><b>DEAD SESSION:</b> [ship] s2/A (30m ago)</div>'));
  });

  it('defaults kind to team, omits age without since, and falls back for unknown reasons', () => {
    const html = renderAlertRecords([
      { batch: 't1', lane: 'A', reason: 'stuck' },
      { batch: 't2', lane: 'B', kind: 'agent', reason: 'weird', since: now - 5 * 60 * 1000 },
    ], now);
    assert.ok(html.includes('<div class="alert warn"><b>STUCK:</b> [team] t1/A</div>'));
    assert.ok(html.includes('<div class="alert warn"><b>ALERT:</b> [agent] t2/B (5m ago)</div>'));
  });

  it('escapes batch, lane, and kind (XSS-safe)', () => {
    const XSS = '<script>alert(1)</script>" onclick="alert(2)" &<>';
    const html = renderAlertRecords(
      [{ batch: XSS, lane: XSS, kind: XSS, reason: 'dead-session', since: now - 60 * 1000 }],
      now,
    );
    assert.ok(!html.includes('<script>'));
    assert.ok(!html.includes('" onclick="'));
    assert.ok(html.includes('&lt;script&gt;'));
  });
});

describe('XSS escaping & path traversal hardening', () => {
  const XSS = '<script>alert(1)</script>" onclick="alert(2)" &<>';

  it('escapes HTML special characters and encodes URL path segments', () => {
    const out = esc(XSS);
    assert.ok(!out.includes('<script>'));
    assert.ok(!out.includes('"'));
    assert.ok(out.includes('&lt;script&gt;alert(1)&lt;/script&gt;&quot; onclick=&quot;alert(2)&quot; &amp;&lt;&gt;'));
    assert.equal(esc(null), '');
    assert.equal(enc('a b/c?d'), 'a%20b/c%3Fd');
  });

  it('validates briefRel and rejects traversal paths', () => {
    assert.equal(briefRel('/mnt/c/Users/x/prompts/EX-IDEA-045.md'), 'EX-IDEA-045.md');
    assert.equal(briefRel('C:\\Users\\x\\prompts\\sub\\BUG-1.md'), 'sub/BUG-1.md');
    assert.equal(briefRel('./BUG-1.md'), 'BUG-1.md');
    assert.equal(briefRel('/tmp/some/BUG-1.md'), 'BUG-1.md');
    assert.equal(briefRel('../secret.md'), '');
    assert.equal(briefRel('\\..\\x'), '');
    assert.equal(briefRel('..\\x'), '');
    assert.equal(briefRel('/prompts/../secret.md'), '');
    assert.equal(briefRel('sub/./secret.md'), '');
    assert.equal(briefRel('.'), '');
    assert.equal(briefRel('..'), '');
    assert.equal(briefRel(''), '');
  });

  it('validates worktreeRel and rejects traversal paths', () => {
    assert.equal(worktreeRel('/home/u/repos/.worktrees/agent-monitor/20261206/EX-IDEA-045/'), 'agent-monitor/20261206/EX-IDEA-045');
    assert.equal(worktreeRel('C:\\repos\\.worktrees\\foo\\bar'), 'foo/bar');
    assert.equal(worktreeRel('/home/u/repos/plain-dir'), '');
    assert.equal(worktreeRel('/home/u/repos/.worktrees/foo/../secret'), '');
  });

  it('renders safe HTML without raw XSS payloads across all cell and section renderers', () => {
    const assertSafe = (html, label) => {
      assert.ok(!html.includes('<script>'), `${label} leaked <script>: ${html}`);
      assert.ok(!html.includes('" onclick="'), `${label} leaked attribute injection: ${html}`);
    };

    assertSafe(briefCell({ brief: '../secret.md' }), 'briefCell traversal');
    assert.ok(!briefCell({ brief: '../secret.md' }).includes('<a '));
    assertSafe(briefCell({ brief: '\\..\\x' }), 'briefCell backslash traversal');
    assert.ok(!briefCell({ brief: '\\..\\x' }).includes('<a '));
    assertSafe(briefCell({ brief: XSS }), 'briefCell xss');
    assert.equal(briefCell({ brief: 'direct' }), '<span class="dim">direct</span>');
    assert.equal(briefCell({}), '—');

    assertSafe(wtCell({ worktree: '/home/u/.worktrees/' + XSS }), 'wtCell xss');
    assert.ok(!wtCell({ worktree: '/home/u/.worktrees/a/../b' }).includes('<a '));
    assert.equal(wtCell({}), '—');

    const doc = {
      repo: 'repo-main',
      ts: 1_700_000_000_000,
      lanes: [{
        id: 'A',
        repo: XSS,
        items: XSS,
        state: 'r',
        activity: XSS,
        heartbeat_at: 1_700_000_000_000,
        brief: '/x/prompts/' + XSS + '.md',
        branch: XSS,
        worktree: '/x/.worktrees/' + XSS,
        evidence: XSS,
        note: XSS,
        session: XSS,
        history: [
          { t: '12:00:00', at: 1_700_000_000_000, kind: 'init', state: 'q', type: 'init', actor: XSS },
          { t: '12:01:00', at: 1_700_000_060_000, from: 'q', state: 'r', changes: { note: XSS, brief: '../secret.md', session: XSS, cleared_k: '' } },
          { t: '12:02:00', at: 1_700_000_120_000, kind: 'decision', type: 'decision', actor: XSS, text: XSS },
          { t: '12:03:00', at: 1_700_000_180_000, kind: 'pulse', type: 'pulse', actor: XSS, text: XSS },
        ],
      }],
      decisions: [{ t: '12:00', lane: XSS, text: XSS }],
      notes: [{ text: XSS }],
      usage: { [XSS]: { lane: 'A', in: 100, out: 50, cache: 0, reasoning: 0 } },
    };

    assertSafe(itemsCell(doc.lanes[0], doc, true), 'itemsCell');
    assertSafe(stateCell(doc.lanes[0], doc), 'stateCell');
    assertSafe(sessionCell(doc.lanes[0]), 'sessionCell');
    assertSafe(sessionBtn(XSS), 'sessionBtn');
    assertSafe(kindBadge(XSS), 'kindBadge');
    assertSafe(badge(XSS), 'badge');
    assertSafe(fmtChange('note', XSS, doc), 'fmtChange');
    assertSafe(historyRow(doc.lanes[0], doc), 'historyRow');
    assertSafe(historyRow({ id: 'LEGACY' }, doc), 'historyRow legacy');
    assertSafe(laneTableRows(doc, true, 'batch1', new Set(['batch1:A'])), 'laneTableRows open');
    assertSafe(laneSummaryCell({ kind: 'team', _doc: doc }), 'laneSummaryCell team');
    assertSafe(laneSummaryCell({ kind: 'agent', _doc: doc }), 'laneSummaryCell agent');
    assertSafe(renderDecisions(doc.decisions), 'renderDecisions');
    assertSafe(renderNotes(doc.notes), 'renderNotes');

    const conflictBatch = { batch: XSS, kind: XSS };
    assertSafe(
      renderAlerts([[XSS, [conflictBatch, conflictBatch]]], new Set([XSS]), new Map([[XSS, [conflictBatch, conflictBatch]]])),
      'renderAlerts',
    );
  });
});

describe('renderHealth', () => {
  const now = 1_700_000_000_000;
  const base = () => ({
    ts: now,
    server: { pid: null, alive: false, port: null, listening: false },
    watchers: [],
    lock: { contended: false },
    state: { bytes: 0, files: 0, index_age_ms: null },
    links: { briefs: { present: false, broken: false }, worktrees: { present: false, broken: false } },
  });

  it('is null-safe and renders a dim placeholder', () => {
    assert.ok(renderHealth(null, now).includes('health unavailable'));
    assert.ok(renderHealth(undefined, now).includes('health unavailable'));
    assert.ok(renderHealth({}, now).includes('server not running'));
  });

  it('shows a server-not-running badge with restart hint when stopped', () => {
    const html = renderHealth(base(), now);
    assert.ok(html.includes('server not running'));
    assert.ok(html.includes('board serve --restart'));
  });

  it('shows a stale-pid-file badge when the pid file outlives the process', () => {
    const h = base();
    h.server = { pid: 4242, alive: false, port: 8765, listening: false };
    const html = renderHealth(h, now);
    assert.ok(html.includes('server stale pid file'));
    assert.ok(html.includes('board serve --restart'));
  });

  it('shows server-up with port when alive', () => {
    const h = base();
    h.server = { pid: 4242, alive: true, port: 8765, listening: true };
    const html = renderHealth(h, now);
    assert.ok(html.includes('server up'));
    assert.ok(html.includes('8765'));
    assert.ok(!html.includes('not running'));
  });

  it('warns on stopped watchers with a start hint', () => {
    const h = base();
    h.watchers = [{ name: 'opencode-watcher', pid: null, running: false, last_poll_ms: null }];
    const html = renderHealth(h, now);
    assert.ok(html.includes('opencode-watcher stopped'));
    assert.ok(html.includes('opencode-watcher start'));
  });

  it('warns when a running watcher has a stale or missing last poll', () => {
    const h = base();
    h.watchers = [
      { name: 'codex-watcher', pid: 1, running: true, last_poll_ms: now - HEALTH_POLL_STALE_MS - 1000 },
      { name: 'codex-watcher', pid: 2, running: true, last_poll_ms: null },
    ];
    const html = renderHealth(h, now);
    assert.equal(html.split('last poll stale').length - 1, 2);
    // A fresh poll is healthy
    const h2 = base();
    h2.watchers = [{ name: 'codex-watcher', pid: 1, running: true, last_poll_ms: now - 5000 }];
    assert.ok(!renderHealth(h2, now).includes('last poll stale'));
  });

  it('warns on contended lock and broken links', () => {
    const h = base();
    h.lock = { contended: true };
    h.links = { briefs: { present: true, broken: true }, worktrees: { present: true, broken: false } };
    const html = renderHealth(h, now);
    assert.ok(html.includes('lock contended'));
    assert.ok(html.includes('briefs link broken'));
    assert.ok(!html.includes('worktrees link broken'));
  });

  it('escapes watcher names and link keys (XSS-safe)', () => {
    const XSS = '<script>alert(1)</script>" onclick="alert(2)" &<>';
    const h = base();
    h.watchers = [{ name: XSS, pid: null, running: false, last_poll_ms: null }];
    const html = renderHealth(h, now);
    assert.ok(!html.includes('<script>'));
    assert.ok(!html.includes('" onclick="alert(2)"'));
    assert.ok(html.includes('&lt;script&gt;'));
    // Payload is path-free by contract; renderHealth never emits '/'-joined targets
    assert.ok(!html.includes('/home/'));
  });
});

describe('renderCollectorBanner', () => {
  const now = 1_700_000_000_000;
  const collector = over => ({ state: 'off', running: [], last_poll_ms: null, live_batches: 0, live_lanes: 0, unbound: [], unbound_count: 0, fix: '', ...over });

  it('is empty when missing, idle, or healthy', () => {
    assert.equal(renderCollectorBanner(null, now), '');
    assert.equal(renderCollectorBanner(undefined, now), '');
    assert.equal(renderCollectorBanner({}, now), '');
    assert.equal(renderCollectorBanner({ collector: collector({ state: 'idle' }) }, now), '');
    assert.equal(renderCollectorBanner({ collector: collector({ state: 'on' }) }, now), '');
  });

  it('stays silent for off with no live batch', () => {
    assert.equal(renderCollectorBanner({ collector: collector({ state: 'off' }) }, now), '');
  });

  it('banners no-collector with the fix command for off', () => {
    const html = renderCollectorBanner({ collector: collector({
      state: 'off', live_batches: 1, fix: 'adapters/opencode_watcher.py start --board .team-status/board',
    }) }, now);
    assert.ok(html.includes('NO COLLECTOR'));
    assert.ok(html.includes('no harness watcher'));
    assert.ok(html.includes('opencode_watcher.py start'));
    assert.ok(html.includes('class="alert err"'));
  });

  it('banners a wedged watcher for stale', () => {
    const html = renderCollectorBanner({ collector: collector({
      state: 'stale', live_batches: 2, running: ['opencode-watcher'],
      last_poll_ms: now - 120_000, fix: 'adapters/opencode_watcher.py stop --board .team-status/board && adapters/opencode_watcher.py start --board .team-status/board',
    }) }, now);
    assert.ok(html.includes('NO COLLECTOR'));
    assert.ok(html.includes('wedged'));
    assert.ok(html.includes('2m ago'));
    assert.ok(html.includes('stop --board'));
  });

  it('names unbound lanes with the binding command', () => {
    const html = renderCollectorBanner({ collector: collector({
      state: 'on', live_batches: 1, live_lanes: 2,
      unbound: [{ batch: 'B1', lane: 'A' }, { batch: 'B1', lane: 'B' }],
      unbound_count: 5,
      fix: 'board --batch B1 --session A <child-session-id>',
    }) }, now);
    assert.ok(html.includes('UNBOUND LANE'));
    assert.ok(html.includes('A, B'));
    assert.ok(html.includes('+3 more'));
    assert.ok(html.includes('board --batch B1 --session A'));
    assert.ok(!html.includes('NO COLLECTOR'));
  });

  it('escapes hostile batch, lane, and fix strings', () => {
    const XSS = '<script>alert(1)</script>" onclick="alert(2)" &<>';
    const html = renderCollectorBanner({ collector: collector({
      state: 'off', live_batches: 1, unbound: [{ batch: XSS, lane: XSS }],
      unbound_count: 1, fix: XSS,
    }) }, now);
    assert.ok(!html.includes('<script>'));
    assert.ok(!html.includes('" onclick="alert(2)"'));
    assert.ok(html.includes('&lt;script&gt;'));
  });
});

describe('merge-readiness queue', () => {
  const now = 1_700_000_000_000;

  it('readyToMergeLanes filters to done lanes with evidence, oldest first', () => {
    const doc = {
      lanes: [
        { id: 'A', state: 'd', evidence: 'aaa1111', at: now - 3600_000 },
        { id: 'B', state: 'r', evidence: '', at: now - 7200_000 },
        { id: 'C', state: 'd', evidence: '', at: now - 1000 },
        { id: 'D', state: 'd', evidence: 'bbb2222', at: now - 60_000 },
        { id: 'E', state: 'e', evidence: 'ccc3333', at: now - 5000 },
      ],
    };
    assert.deepEqual(readyToMergeLanes(doc).map(l => l.id), ['A', 'D']);
    assert.deepEqual(readyToMergeLanes(null), []);
    assert.deepEqual(readyToMergeLanes({}), []);
    assert.deepEqual(readyToMergeLanes({ lanes: 'nope' }), []);
  });

  it('mergeQueueRows emits verify chips for ok/moved/unknown/never, sorted by age', () => {
    const doc = {
      lanes: [
        { id: 'A', state: 'd', evidence: 'aaa', at: now - 100, verify: { result: 'ok', reason: '' } },
        { id: 'B', state: 'd', evidence: 'bbb', at: now - 200, verify: { result: 'moved', reason: 'base moved after registration' } },
        { id: 'C', state: 'd', evidence: 'ccc', at: now - 300, verify: { result: 'unknown', reason: 'no base registered' } },
        { id: 'D', state: 'd', evidence: 'ddd', at: now - 400 },
        { id: 'Z', state: 'r', evidence: 'zzz', at: now - 500 },
      ],
    };
    const html = mergeQueueRows(doc, 'B1', now);
    assert.ok(html.includes('s-verify-ok'));
    assert.ok(html.includes('s-verify-moved'));
    assert.ok(html.includes('verify unknown'));
    assert.ok(html.includes('never verified'));
    assert.ok(!html.includes('>Z<'));
    assert.ok(html.indexOf('D') < html.indexOf('A'), 'oldest lane first');
    assert.ok(html.includes('data-copy="board --batch B1 A=e"'));
    assert.ok(html.includes('aaa'));
  });

  it('mergeQueueRows escapes XSS payloads', () => {
    const XSS = '<script>alert(1)</script>" onclick="alert(2)" &<>';
    const doc = {
      lanes: [{
        id: XSS, state: 'd', evidence: XSS, at: now, branch: XSS,
        worktree: '/x/.worktrees/' + XSS,
        verify: { result: 'ok', reason: XSS },
      }],
    };
    const html = mergeQueueRows(doc, XSS, now);
    assert.ok(!html.includes('<script>'), 'leaked <script>');
    assert.ok(!html.includes('" onclick="'), 'leaked attribute injection');
    assert.ok(html.includes('&lt;script&gt;'));
  });

  it('mergeQueueRows returns empty string for empty docs', () => {
    assert.equal(mergeQueueRows(null, 'B', now), '');
    assert.equal(mergeQueueRows({}, 'B', now), '');
    assert.equal(mergeQueueRows({ lanes: [] }, 'B', now), '');
  });

  it('historyRow renders verify events', () => {
    const lane = {
      id: 'A',
      history: [
        { t: '12:00:00', at: now, kind: 'verify', result: 'ok' },
        { t: '12:01:00', at: now + 60_000, kind: 'verify', result: 'moved' },
      ],
    };
    const html = historyRow(lane, {});
    assert.ok(html.includes('>verify</span>'));
    assert.ok(html.includes('base ok'));
    assert.ok(html.includes('base moved'));
  });
});

describe('help section (EX-IDEA-025)', () => {
  it('renders a collapsed toggle by default and expands with aria state', () => {
    const closed = renderHelp(false);
    assert.ok(closed.includes('data-toggle-help="1"'));
    assert.ok(closed.includes('aria-expanded="false"'));
    assert.ok(closed.includes('aria-controls="help-body"'));
    assert.ok(closed.includes('<div id="help-body" class="help-grid" hidden>'));
    const open = renderHelp(true);
    assert.ok(open.includes('aria-expanded="true"'));
    assert.ok(open.includes('<div id="help-body" class="help-grid">'));
    assert.ok(!open.includes('help-grid" hidden'));
  });

  it('documents every canonical run-state code exactly once', () => {
    const section = HELP_SECTIONS.find(s => s.title === 'Run states');
    assert.ok(section, 'Run states section exists');
    assert.equal(section.items.length, 9);
    const reviewing = section.items.find(([term]) => term === 'a reviewing');
    assert.ok(reviewing, 'documents the a reviewing state');
    assert.match(reviewing[1], /audit/i);
    const html = renderHelp(true);
    for (const [code, label] of Object.entries(LBL)) {
      assert.ok(html.includes(`${code} ${label}`), `missing ${code} ${label}`);
    }
    const codes = section.items.map(([term]) => term.split(' ')[0]).sort();
    assert.deepEqual(codes, Object.keys(LBL).sort());
  });

  it('keeps sections and links well formed', () => {
    for (const section of HELP_SECTIONS) {
      assert.equal(typeof section.title, 'string');
      assert.ok(section.title.length > 0);
      for (const item of section.items) {
        assert.ok(Array.isArray(item));
        assert.equal(item.length, 2);
        assert.ok(typeof item[0] === 'string' && item[0].length > 0);
        assert.ok(typeof item[1] === 'string' && item[1].length > 0);
      }
    }
    for (const [label, href] of HELP_LINKS) {
      assert.ok(label.length > 0);
      assert.match(href, /^https:\/\//);
    }
    const html = renderHelp(true);
    for (const [label] of HELP_LINKS) {
      assert.ok(html.includes(`>${label}</a>`));
    }
    assert.ok(html.includes('target="_blank" rel="noopener"'));
  });

  it('is pure: identical input yields byte-identical output', () => {
    assert.equal(renderHelp(true), renderHelp(true));
    assert.equal(renderHelp(false), renderHelp(false));
  });

  it('escapes injected help content (XSS negative control)', () => {
    HELP_SECTIONS.push({
      title: '<script>x</script>',
      items: [['<b>t</b>', '<i>d</i>']],
    });
    try {
      const html = renderHelp(true);
      assert.ok(html.includes('&lt;script&gt;'));
      assert.ok(!html.includes('<script>'));
      assert.ok(!html.includes('<b>'));
      assert.ok(!html.includes('<i>'));
    } finally {
      HELP_SECTIONS.pop();
    }
  });
});

describe('structured history events (EX-IDEA-011)', () => {
  const START = 1_700_000_000_000;

  it('prefers stored duration_ms and renders the actor', () => {
    const lane = {
      id: 'A',
      history: [
        { t: '12:00:00', at: START, kind: 'init', type: 'init', actor: 'lead', state: 'q' },
        {
          t: '12:01:30', at: START + 90_000, type: 'transition', actor: 'ses_impl',
          from: 'q', state: 'r', duration_ms: 90_000,
        },
      ],
    };
    const html = historyRow(lane, {});
    assert.ok(html.includes('<span class="hist-dur">+1m 30s</span>'));
    assert.ok(html.includes('· ses_impl'));
    assert.ok(html.includes('· lead'));
    assert.ok(!html.includes('duration_ms'));
  });

  it('stored duration wins over the pulse-distorted derivation', () => {
    const lane = {
      id: 'A',
      history: [
        { at: START, kind: 'init', type: 'init', state: 'q' },
        { at: START + 5_000, state: 'r', from: 'q', type: 'transition' },
        { at: START + 6_000, kind: 'pulse', type: 'pulse', text: 'mid' },
        { at: START + 65_000, state: 'd', from: 'r', type: 'transition', duration_ms: 60_000 },
      ],
    };
    const html = historyRow(lane, {});
    const items = html.split('<li class="hist-item">');
    assert.ok(items[4].includes('<span class="hist-dur">+1m</span>'));
    assert.ok(!items[4].includes('+59s'));
  });

  it('renders retry events as from → state transitions', () => {
    const lane = {
      id: 'A',
      history: [
        { kind: 'retry', from: 'x', state: 'q', at: START },
      ],
    };
    const html = historyRow(lane, {});
    assert.ok(html.includes('<span class="b s-x">failed</span> <span class="dim">→</span> <span class="b s-q">queued</span>'));
    assert.ok(!html.includes('updated'));
  });

  it('legacy events without structured fields keep derivation and kind inference', () => {
    const lane = {
      id: 'A',
      history: [
        { t: '12:00:00', at: START, kind: 'init', state: 'q' },
        { t: '12:00:30', at: START + 30_000, from: 'q', state: 'r' },
        { t: '12:01:00', at: START + 60_000, kind: 'decision', text: 'ship it' },
      ],
    };
    const html = historyRow(lane, {});
    assert.ok(html.includes('lane created'));
    assert.ok(html.includes('<span class="hist-dur">+30s</span>'));
    assert.ok(html.includes('s-dec">decision</span>'));
    assert.ok(html.includes('ship it'));
    assert.ok(!html.includes('· '));
  });
});

describe('lane metadata (EX-IDEA-012)', () => {
  const XSS = '<script>alert(1)</script>" onclick="alert(2)" &<>';

  it('metaCell renders priority, estimate, tags, owner and merge status', () => {
    const html = metaCell({
      priority: 'p1', estimate: '2h', tags: ['ui', 'cli'],
      owner: 'alice', merge_status: 'verified',
    });
    assert.ok(html.startsWith('<div class="chips">'));
    assert.ok(html.includes('<span class="chip p1">p1</span>'));
    assert.ok(html.includes('>2h</span>'));
    assert.ok(html.includes('>#ui</span>'));
    assert.ok(html.includes('>#cli</span>'));
    assert.ok(html.includes('>@alice</span>'));
    assert.ok(html.includes('<span class="chip ms">verified</span>'));
  });

  it('legacy or empty lanes render an em dash', () => {
    assert.equal(metaCell({}), '<span class="dim">—</span>');
    assert.equal(metaCell(null), '<span class="dim">—</span>');
    assert.equal(metaCell({ tags: [] }), '<span class="dim">—</span>');
  });

  it('laneTableRows emits the Meta cell last and widens the history colspan', () => {
    const doc = { lanes: [{ id: 'A', items: 'BUG-1', state: 'r', priority: 'p0', owner: 'alice' }] };
    const html = laneTableRows(doc, false, 'b1');
    assert.ok(html.includes('<td class="meta">'));
    assert.equal((html.match(/<td/g) || []).length, 11);
    assert.ok(laneTableRows({ lanes: [] }, false, 'b1').includes('<td colspan="11" class="dim">no lanes</td>'));
    assert.ok(historyRow({ id: 'A', history: [] }, doc).includes('colspan="11"'));
  });

  it('escapes metadata payloads without interpolating classes', () => {
    const html = metaCell({
      priority: XSS, estimate: XSS, tags: [XSS], owner: XSS, merge_status: XSS,
    });
    assert.ok(!html.includes('<script>'));
    assert.ok(!html.includes('" onclick="'));
    assert.ok(!html.includes('chip ' + XSS));
    assert.ok(html.includes('&lt;script&gt;'));
    assert.ok(html.includes('chip ms'));
    assert.ok(html.includes('>#'));
  });
});

describe('recent activity feed (EX-IDEA-022)', () => {
  const NOW = 1_700_000_000_000;
  const batch = (id, doc, ts = doc.ts) => ({ batch: id, ts, _doc: doc });

  it('sorts newest first with deterministic batch/lane/index tie-breaks', () => {
    const batches = [
      batch('b-two', {
        ts: NOW,
        lanes: [{ id: 'A', history: [{ at: NOW, kind: 'init', state: 'q' }] }],
      }),
      batch('a-one', {
        ts: NOW,
        lanes: [
          { id: 'B', history: [{ at: NOW, kind: 'init', state: 'q' }] },
          { id: 'A', history: [{ at: NOW, kind: 'init', state: 'q' }] },
        ],
      }),
      batch('c-new', {
        ts: NOW,
        lanes: [{ id: 'A', history: [{ at: NOW + 5000, kind: 'init', state: 'q' }] }],
      }),
    ];
    const events = collectFeedEvents(batches, NOW);
    assert.deepEqual(
      events.map(e => `${e.batch}:${e.lane}`),
      ['c-new:A', 'a-one:A', 'a-one:B', 'b-two:A'],
    );
    assert.equal(FEED_PAGE_SIZE, 50);
  });

  it('collapses adjacent pulses for one lane into a single counted row', () => {
    const events = collectFeedEvents([
      batch('b', {
        ts: NOW,
        lanes: [{
          id: 'A',
          session: 'ses_a',
          history: [
            { at: NOW, kind: 'pulse', text: 'p1' },
            { at: NOW + 1000, kind: 'pulse', text: 'p2' },
            { at: NOW + 2000, kind: 'pulse', text: 'p3' },
          ],
        }],
      }),
    ], NOW);
    assert.equal(events.length, 1);
    assert.equal(events[0].kind, 'pulse');
    assert.equal(events[0].count, 3);
    assert.equal(events[0].lastAt, NOW + 2000);
    assert.equal(events[0].at, NOW + 2000);
    assert.equal(events[0].text, 'p3');
  });

  it('reads decisions once: lane history wins, legacy and batch rows still render', () => {
    const events = collectFeedEvents([
      batch('b', {
        ts: NOW,
        lanes: [
          { id: 'A', history: [{ at: NOW, kind: 'decision', text: 'history dec' }] },
          { id: 'B', history: [] },
        ],
        decisions: [
          { t: '12:00', lane: 'A', text: 'duplicate dec' },
          { t: '12:01', lane: 'B', text: 'legacy dec' },
          { t: '12:02', lane: '', text: 'batch dec' },
        ],
      }),
    ], NOW);
    const texts = events.map(e => e.text);
    assert.deepEqual(texts, ['batch dec', 'history dec', 'legacy dec']);
    assert.ok(!texts.includes('duplicate dec'));
    assert.equal(events.find(e => e.text === 'batch dec').lane, '');
  });

  it('derives kinds and text with type/actor preference and legacy fallbacks', () => {
    const lane = {
      id: 'A',
      session: 'ses_lane',
      history: [
        { at: NOW, from: 'r', state: 'a' },
        { at: NOW + 1, changes: { session: 'ses_child' } },
        { at: NOW + 2, kind: 'verify' },
        { at: NOW + 3, kind: 'retry', from: 'x', state: 'q' },
        { at: NOW + 4, kind: 'pulse' },
        { at: NOW + 5, type: 'transition', changes: { note: 'x' } },
        { at: NOW + 6, type: 'transition', actor: 'ses_event', from: 'w', state: 'r' },
        { at: NOW + 7, from: 'w', state: 'r', changes: { branch: 'topic' } },
      ],
    };
    const events = collectFeedEvents([batch('b', { ts: NOW, lanes: [lane] })], NOW);
    const byAt = new Map(events.map(e => [e.at, e]));
    assert.equal(byAt.get(NOW).kind, 'transition');
    assert.equal(byAt.get(NOW).text, 'r → a');
    assert.equal(byAt.get(NOW).actor, 'ses_lane');
    assert.equal(byAt.get(NOW + 1).kind, 'changes');
    assert.equal(byAt.get(NOW + 1).text, 'session');
    assert.equal(byAt.get(NOW + 2).kind, 'verify');
    assert.equal(byAt.get(NOW + 2).text, 'base ?');
    assert.equal(byAt.get(NOW + 3).kind, 'retry');
    assert.equal(byAt.get(NOW + 3).text, 'x → q');
    assert.equal(byAt.get(NOW + 5).kind, 'changes');
    assert.equal(byAt.get(NOW + 5).text, 'note');
    assert.equal(byAt.get(NOW + 6).kind, 'transition');
    assert.equal(byAt.get(NOW + 6).actor, 'ses_event');
    assert.equal(byAt.get(NOW + 6).text, 'w → r');
    assert.equal(byAt.get(NOW + 7).text, 'w → r branch=topic');
  });

  it('caps rows at the page limit and expands with show more', () => {
    const events = collectFeedEvents([
      batch('b', {
        ts: NOW,
        lanes: [{
          id: 'A',
          history: Array.from({ length: 60 }, (_, i) => ({ at: NOW + i, kind: 'init', state: 'q' })),
        }],
      }),
    ], NOW);
    assert.equal(events.length, 60);
    const paged = renderFeed(events, { limit: 50, now: NOW });
    assert.equal((paged.match(/<li class="feed-row/g) || []).length, 50);
    assert.ok(paged.includes('data-feed-more="1"'));
    assert.ok(paged.includes('Show more (10)'));
    const full = renderFeed(events, { limit: 60, now: NOW });
    assert.equal((full.match(/<li class="feed-row/g) || []).length, 60);
    assert.ok(!full.includes('data-feed-more'));
  });

  it('escapes every interpolated feed field (XSS negative control)', () => {
    const XSS = '<img src=x onerror="alert(1)"><script>bad()</script>';
    const events = collectFeedEvents([
      batch(XSS, {
        ts: NOW,
        lanes: [{
          id: XSS,
          session: XSS,
          history: [{ at: NOW, kind: 'pulse', text: XSS, actor: XSS }],
        }],
        decisions: [{ t: '12:00', lane: '', text: XSS }],
      }),
    ], NOW);
    const html = renderFeed(events, { now: NOW });
    assert.ok(!html.includes('<img'));
    assert.ok(!html.includes('<script>'));
    assert.ok(html.includes('&lt;img'));
    assert.ok(html.includes('&lt;script&gt;'));
  });

  it('digest changes when a lane history grows and stays stable otherwise', () => {
    const doc = { ts: NOW, lanes: [{ id: 'A', history: [{ at: NOW, kind: 'init', state: 'q' }] }], decisions: [] };
    const batches = [batch('b', doc)];
    const before = feedDigest(batches);
    assert.equal(feedDigest(batches), before);
    assert.equal(feedDigest([{ batch: 'no-doc' }]), '');
    doc.lanes[0].history.push({ at: NOW + 1000, kind: 'pulse', text: 'tick' });
    assert.notEqual(feedDigest(batches), before);
  });

  it('renders a collapsed header and an empty state', () => {
    const collapsed = renderFeed([], { open: false, now: NOW });
    assert.ok(collapsed.includes('aria-expanded="false"'));
    assert.ok(!collapsed.includes('<ul class="feed-list"'));
    const empty = renderFeed([], { now: NOW });
    assert.ok(empty.includes('No activity yet'));
    assert.ok(empty.includes('Recent activity (0)'));
  });
});

describe('gc copy buttons (IDEA-050)', () => {
  it('sessionCell appends a gc button only for done runs', () => {
    const lane = { id: 'A', session: 'ses_abc' };
    const active = sessionCell(lane);
    assert.ok(active.includes('data-copy="ses_abc"'));
    assert.ok(!active.includes('board gc --session'));
    const done = sessionCell(lane, true);
    assert.ok(done.includes('data-copy="ses_abc"'));
    assert.ok(done.includes('data-copy="board gc --session ses_abc"'));
    assert.ok(done.includes('class="copy gc"'));
    // no session -> no bogus prune command
    assert.ok(!sessionCell({ id: 'B' }, true).includes('board gc --session'));
    assert.ok(!sessionCell(null, true).includes('board gc --session'));
  });

  it('laneTableRows emits gc commands only when the batch is done', () => {
    const doc = { batch: 'B1', done: true, ts: 1, lanes: [{ id: 'A', state: 'e', session: 'ses_a' }] };
    assert.ok(laneTableRows(doc, false, 'B1').includes('data-copy="board gc --session ses_a"'));
    doc.done = false;
    assert.ok(!laneTableRows(doc, false, 'B1').includes('board gc --session'));
  });

  it('batchGcBtn and sessionGcBtn emit exact CLI commands', () => {
    assert.equal(
      batchGcBtn('B1'),
      '<button class="copy gc" data-copy="board gc --batch B1" title="copy retire command">gc</button>',
    );
    assert.equal(
      sessionGcBtn('ses_a'),
      '<button class="copy gc" data-copy="board gc --session ses_a" title="copy prune command">gc</button>',
    );
  });

  it('escapes XSS payloads in gc commands', () => {
    const XSS = '<script>alert(1)</script>" onclick="alert(2)"';
    for (const html of [batchGcBtn(XSS), sessionGcBtn(XSS), sessionCell({ id: 'A', session: XSS }, true)]) {
      assert.ok(!html.includes('<script>'), html);
      assert.ok(!html.includes('" onclick="'), html);
      assert.ok(html.includes('&lt;script&gt;'), html);
    }
  });
});
