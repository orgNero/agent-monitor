// DOM-level execution coverage for ui/board_ui.js and ui/brief_ui.js.
//
// No browser and no third-party dependency: a tiny hand-rolled shim stands in
// for document/location/history/window/fetch/setInterval/EventSource, installed
// before each module import and restored in `finally`. `innerHTML` strings are
// never parsed; element stubs are auto-vivified per id and asserted as strings.
// Every scenario imports a fresh module instance via a query-string cache bust,
// so module-level state (filters, listeners, timers) never leaks between cases.
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';

import { verifyChip } from '../ui/board_logic.js';

const SHIMMED_GLOBALS = ['document', 'location', 'history', 'window', 'fetch', 'setInterval', 'EventSource'];

const flush = () => new Promise(r => setImmediate(r));

let caseSeq = 0;

function makeClassList() {
  const set = new Set();
  return {
    add(...names) { names.forEach(n => set.add(n)); },
    remove(...names) { names.forEach(n => set.delete(n)); },
    contains(name) { return set.has(name); },
    toggle(name, force) {
      const want = force === undefined ? !set.has(name) : Boolean(force);
      if (want) set.add(name); else set.delete(name);
      return want;
    },
  };
}

function makeElement(id = '') {
  const listeners = new Map();
  const el = {
    id,
    _html: '',
    _text: '',
    value: '',
    href: '',
    style: {},
    dataset: {},
    classList: makeClassList(),
    focusCalls: 0,
    // Accessors, not plain fields: a plain `innerHTML` field silently swallows
    // the assignment while `textContent` writes would never be observable.
    get innerHTML() { return el._html; },
    set innerHTML(v) { el._html = String(v); },
    get textContent() { return el._text; },
    set textContent(v) { el._text = String(v); },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type, ev = {}) {
      (listeners.get(type) || []).forEach(fn => fn(ev));
    },
    focus() {
      el.focusCalls += 1;
      if (globalThis.document) globalThis.document.activeElement = el;
    },
    closest() { return null; },
  };
  return el;
}

// A click/keydown target that only answers to the selectors it stands for.
function makeStub({ dataset = {}, closestFor = [], text = null, html = null } = {}) {
  const el = makeElement();
  el.dataset = dataset;
  if (text != null) el.textContent = text;
  if (html != null) el.innerHTML = html;
  el.closest = sel => (closestFor.includes(sel) ? el : null);
  return el;
}

function response(status, statusText, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText,
    async text() {
      if (typeof body === 'string') return body;
      return body === undefined ? '' : JSON.stringify(body);
    },
    async json() {
      return typeof body === 'string' ? JSON.parse(body) : body;
    },
  };
}

function install({
  search = '',
  pathname = '/index.html',
  routes = {},
  pending = false,
  selectors = {},
  EventSourceClass,
} = {}) {
  const saved = SHIMMED_GLOBALS.map(k => [k, Object.getOwnPropertyDescriptor(globalThis, k)]);

  const elements = new Map();
  const selectorMap = new Map(Object.entries(selectors));
  const docListeners = new Map();
  const fetchCalls = [];
  const intervals = [];
  const urls = [];

  const getEl = id => {
    if (!elements.has(id)) elements.set(id, makeElement(id));
    return elements.get(id);
  };

  const documentShim = {
    title: '',
    activeElement: null,
    getElementById: getEl,
    querySelectorAll: sel => selectorMap.get(sel) || [],
    querySelector: sel => (selectorMap.get(sel) || [])[0] || null,
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    dispatch(type, ev = {}) {
      (docListeners.get(type) || []).forEach(fn => fn(ev));
    },
  };

  const fetchShim = url => {
    fetchCalls.push(String(url));
    if (pending) return new Promise(() => {});
    for (const key of Object.keys(routes)) {
      if (!String(url).startsWith(key)) continue;
      const route = routes[key];
      if (typeof route === 'function') return Promise.resolve(route(url));
      const status = route.status || 200;
      if (status !== 200) return Promise.resolve(response(status, route.statusText || 'Not Found'));
      return Promise.resolve(response(200, 'OK', route.body));
    }
    return Promise.resolve(response(404, 'Not Found'));
  };

  globalThis.document = documentShim;
  globalThis.location = { search, pathname };
  globalThis.history = { replaceState(_state, _title, url) { urls.push(url); } };
  // `window` must exist: board_ui's document click handler reads
  // window.getSelection() on every click that falls past the toolbar.
  globalThis.window = { getSelection: () => ({ toString: () => '' }) };
  globalThis.fetch = fetchShim;
  // Never schedule real timers: board_ui would keep the test worker alive.
  globalThis.setInterval = (fn, ms) => {
    intervals.push({ fn, ms });
    return intervals.length;
  };
  globalThis.EventSource = EventSourceClass;

  return {
    document: documentShim,
    el: getEl,
    elements,
    setSelector(sel, list) { selectorMap.set(sel, list); },
    fetchCalls,
    intervals,
    urls,
    restore() {
      for (const [k, desc] of saved) {
        if (desc) Object.defineProperty(globalThis, k, desc);
        else delete globalThis[k];
      }
    },
  };
}

// Import a fresh board_ui/brief_ui instance; drains the bootstrap tick.
async function load(file) {
  caseSeq += 1;
  await import('../ui/' + file + '?case=' + caseSeq);
  await flush();
  await flush();
}

function liveIndex(batch = {}) {
  const ts = Date.now() - 1000;
  return {
    ts,
    updated: 'just now',
    batches: [{
      batch: 'B1',
      kind: 'team',
      ts,
      done: false,
      items: ['BUG-1'],
      repo: 'r',
      base: 'main',
      title: 'Run one',
      ...batch,
    }],
  };
}

function laneStatus(overrides = {}) {
  const ts = Date.now() - 1000;
  return {
    batch: 'B1',
    ts,
    done: false,
    repo: 'r',
    base: 'main',
    lanes: [{ id: 'L1', state: 'w', items: 'BUG-1' }],
    ...overrides,
  };
}

function monitorRoutes({ index = liveIndex(), status = laneStatus(), health = {} } = {}) {
  return {
    '/health.json': { body: health },
    '/batches.json': { body: index },
    'B1/status.json': { body: status },
  };
}

describe('board_ui monitor (DOM shim)', () => {
  it('paints the skeleton and reads URL state before any fetch resolves', async () => {
    const h = install({ search: '?view=item&sort=tokens&q=BUG&kind=team', pending: true });
    try {
      await load('board_ui.js');
      assert.equal(h.el('title').textContent, 'Workspace monitor');
      const root = h.el('root').innerHTML;
      assert.match(root, /id="search-q"/);
      assert.match(root, /id="sort-key"/);
      assert.match(root, /id="kpi"/);
      assert.match(root, /id="sections"/);
      assert.match(root, /class="flt on" data-view-filter="item"/);
      assert.equal(h.el('search-q').value, 'BUG');
      assert.equal(h.el('sort-key').value, 'tokens');
      assert.match(h.el('help').innerHTML, /Run states/);
      assert.match(h.el('help').innerHTML, /aria-expanded="false"/);
      assert.equal(h.intervals.length, 1);
      assert.equal(h.intervals[0].ms, 1500);
      assert.equal(h.fetchCalls.length, 2);
      assert.match(h.fetchCalls[0], /^\/health\.json\?t=/);
      assert.match(h.fetchCalls[1], /^\/batches\.json\?t=/);
    } finally {
      h.restore();
    }
  });

  it('renders a live run in item view', async () => {
    const h = install({ search: '?view=item&sort=age', routes: monitorRoutes() });
    try {
      await load('board_ui.js');
      assert.equal(h.document.title, 'Monitor · 1 active (w:1)');
      assert.match(h.el('meta').textContent, /^1 active \(1 team\)/);
      assert.match(h.el('kpi').innerHTML, /kpi-card/);
      assert.match(h.el('kpi').innerHTML, /data-kind-filter="all"/);
      assert.match(h.el('sections').innerHTML, /<h2>Items \(1\)<\/h2>/);
      assert.notEqual(h.el('feed').innerHTML, '');
      assert.match(h.el('health').innerHTML, /Health/);
      assert.match(h.el('age').innerHTML, /data-ago=/);
    } finally {
      h.restore();
    }
  });

  it('rewrites the URL from search, sort, kind and view state', async () => {
    const h = install({ search: '?view=item&sort=tokens&kind=team', pending: true });
    try {
      await load('board_ui.js');
      const q = h.el('search-q');
      q.value = 'abc';
      q.dispatch('input');
      assert.equal(h.urls.at(-1), '?q=abc&sort=tokens&kind=team&view=item');
      q.value = '';
      q.dispatch('input');
      assert.equal(h.urls.at(-1), '?sort=tokens&kind=team&view=item');
      const sort = h.el('sort-key');
      sort.value = 'start';
      sort.dispatch('change');
      h.document.dispatch('click', { target: makeStub({ dataset: { kindFilter: 'all' }, closestFor: ['[data-kind-filter]'] }) });
      h.document.dispatch('click', { target: makeStub({ dataset: { viewFilter: 'batch' }, closestFor: ['[data-view-filter]'] }) });
      // All values back at defaults -> the pathname, not a query string.
      assert.equal(h.urls.at(-1), '/index.html');
    } finally {
      h.restore();
    }
  });

  it('applies view and kind clicks', async () => {
    const h = install({ search: '?kind=team', routes: monitorRoutes() });
    try {
      await load('board_ui.js');
      const viewStubs = ['batch', 'item', 'repo'].map(v =>
        makeStub({ dataset: { viewFilter: v }, closestFor: ['[data-view-filter]'] }));
      h.setSelector('[data-view-filter]', viewStubs);
      const [batchBtn, , repoBtn] = viewStubs;

      h.document.dispatch('click', { target: repoBtn });
      assert.match(h.urls.at(-1), /view=repo/);
      assert.match(h.el('sections').innerHTML, /<h2>Repos \(1\)<\/h2>/);
      assert.ok(repoBtn.classList.contains('on'));
      assert.ok(!batchBtn.classList.contains('on'));

      h.document.dispatch('click', { target: batchBtn });
      h.document.dispatch('click', { target: makeStub({ dataset: { kindFilter: 'ship' }, closestFor: ['[data-kind-filter]'] }) });
      assert.match(h.urls.at(-1), /kind=ship/);
      assert.doesNotMatch(h.urls.at(-1), /view=/);
      assert.match(h.el('sections').innerHTML, /Active runs \(0\)/);
    } finally {
      h.restore();
    }
  });

  it('focuses search on "/" and guards editable targets and arrow navigation', async () => {
    const h = install({ search: '', pending: true });
    try {
      await load('board_ui.js');
      const searchEl = h.el('search-q');
      const plain = makeStub();

      let prevented = false;
      h.document.dispatch('keydown', { key: '/', target: plain, preventDefault: () => { prevented = true; } });
      assert.equal(searchEl.focusCalls, 1);
      assert.equal(h.document.activeElement, searchEl);
      assert.equal(prevented, true);

      prevented = false;
      const editable = makeStub({ closestFor: ['input, textarea, select'] });
      h.document.dispatch('keydown', { key: '/', target: editable, preventDefault: () => { prevented = true; } });
      assert.equal(searchEl.focusCalls, 1);
      assert.equal(prevented, false);

      prevented = false;
      const contentEditable = makeStub();
      contentEditable.isContentEditable = true;
      h.document.dispatch('keydown', { key: '/', target: contentEditable, preventDefault: () => { prevented = true; } });
      assert.equal(searchEl.focusCalls, 1);
      assert.equal(prevented, false);

      // No rows registered: arrow keys are a no-op, not a throw.
      prevented = false;
      assert.doesNotThrow(() => h.document.dispatch('keydown', { key: 'ArrowDown', target: plain, preventDefault: () => { prevented = true; } }));
      assert.equal(prevented, false);

      const rowA = makeElement('rowA');
      const rowB = makeElement('rowB');
      h.setSelector('tr.team-row, tr.lane-row', [rowA, rowB]);

      h.document.dispatch('keydown', { key: 'ArrowDown', target: plain, preventDefault: () => {} });
      assert.equal(h.document.activeElement, rowA);
      h.document.dispatch('keydown', { key: 'ArrowDown', target: plain, preventDefault: () => {} });
      assert.equal(h.document.activeElement, rowB);
      h.document.dispatch('keydown', { key: 'ArrowUp', target: plain, preventDefault: () => {} });
      assert.equal(h.document.activeElement, rowA);
      h.document.dispatch('keydown', { key: 'ArrowUp', target: plain, preventDefault: () => {} });
      assert.equal(h.document.activeElement, rowB);
    } finally {
      h.restore();
    }
  });

  it('opens a team drawer and fetches its detail', async () => {
    const h = install({ search: '', routes: monitorRoutes() });
    try {
      await load('board_ui.js');
      const row = makeStub({ dataset: { team: 'B1' }, closestFor: ['tr.team-row[data-team]'] });
      h.document.dispatch('click', { target: row });
      assert.ok(h.fetchCalls.some(u => u.startsWith('B1/status.json?t=')));
      await flush();
      await flush();
      assert.match(h.el('sections').innerHTML, /team-drawer/);
    } finally {
      h.restore();
    }
  });

  it('paints the NO COLLECTOR banner from health.json', async () => {
    const h = install({
      search: '',
      routes: monitorRoutes({ health: { collector: { state: 'off', live_batches: 1 } } }),
    });
    try {
      await load('board_ui.js');
      assert.match(h.el('collector').innerHTML, /NO COLLECTOR:/);
    } finally {
      h.restore();
    }
  });

  it('reports a missing batches.json', async () => {
    const h = install({
      search: '',
      routes: { '/health.json': { body: {} }, '/batches.json': { status: 404 } },
    });
    try {
      await load('board_ui.js');
      assert.match(h.el('meta').innerHTML, /no batches\.json/);
    } finally {
      h.restore();
    }
  });
});

describe('board_ui SSE', () => {
  it('closes after three errors and reacts to index/batch events', async () => {
    const instances = [];
    class FakeEventSource {
      constructor(url) {
        this.url = url;
        this.listeners = {};
        this.closed = 0;
        instances.push(this);
      }
      addEventListener(type, fn) {
        if (!this.listeners[type]) this.listeners[type] = [];
        this.listeners[type].push(fn);
      }
      close() { this.closed += 1; }
    }
    const h = install({
      search: '',
      routes: {
        '/health.json': { body: {} },
        '/batches.json': { body: { ts: Date.now(), updated: 'x', batches: [] } },
        'B1/status.json': { body: laneStatus() },
      },
      EventSourceClass: FakeEventSource,
    });
    try {
      await load('board_ui.js');
      assert.equal(instances.length, 1);
      assert.equal(instances[0].url, '/events');
      const es = instances[0];

      es.onerror();
      es.onerror();
      assert.equal(es.closed, 0);
      es.onerror();
      assert.equal(es.closed, 1);

      let before = h.fetchCalls.length;
      es.listeners.index[0]({ data: '{"ts":1}' });
      await flush();
      assert.ok(h.fetchCalls.length > before);

      before = h.fetchCalls.length;
      es.listeners.batch[0]({ data: '{"batch":"B1"}' });
      await flush();
      assert.ok(h.fetchCalls.slice(before).some(u => u.startsWith('B1/status.json?t=')));

      before = h.fetchCalls.length;
      es.listeners.batch[0]({ data: 'not json' });
      await flush();
      assert.equal(h.fetchCalls.length, before);
    } finally {
      h.restore();
    }
  });

  it('falls back to interval polling when the EventSource constructor throws', async () => {
    class ThrowingEventSource {
      constructor() { throw new Error('no SSE here'); }
    }
    const h = install({ search: '', routes: monitorRoutes(), EventSourceClass: ThrowingEventSource });
    try {
      await load('board_ui.js');
      assert.equal(h.intervals.length, 1);
      assert.equal(h.intervals[0].ms, 1500);
      const before = h.fetchCalls.length;
      h.intervals[0].fn();
      await flush();
      assert.ok(h.fetchCalls.length > before);
    } finally {
      h.restore();
    }
  });
});

describe('board_ui click paths', () => {
  it('ignores copy clicks when navigator.clipboard is unavailable', async () => {
    const h = install({ search: '', pending: true });
    try {
      await load('board_ui.js');
      const btn = makeStub({ dataset: { copy: 'board --batch B1 L1=e' }, closestFor: ['[data-copy]'], text: 'orig' });
      assert.doesNotThrow(() => h.document.dispatch('click', { target: btn }));
      assert.equal(btn.textContent, 'orig');
    } finally {
      h.restore();
    }
  });
});

describe('board_ui single-batch view', () => {
  it('paints the waiting skeleton and then the lane title', async () => {
    const h = install({ search: '?batch=B1', routes: monitorRoutes() });
    try {
      await load('board_ui.js');
      const root = h.el('root').innerHTML;
      assert.match(root, /waiting for status\.json…/);
      assert.match(root, /Ready to merge/);
      assert.equal(h.intervals.length, 1);
      assert.equal(h.intervals[0].ms, 1000);
      assert.match(h.el('rows').innerHTML, /data-lane-key="L1"/);
      assert.equal(h.document.title, 'B1 L1:w');
    } finally {
      h.restore();
    }
  });

  it('fills the merge queue from done lanes with evidence', async () => {
    const status = laneStatus({
      lanes: [
        { id: 'L1', state: 'w', items: 'BUG-1' },
        { id: 'A1', state: 'd', items: 'BUG-1', evidence: 'sha' },
      ],
    });
    const h = install({ search: '?batch=B1', routes: monitorRoutes({ status }) });
    try {
      await load('board_ui.js');
      assert.match(h.el('rows').innerHTML, /data-lane-key="L1"/);
      assert.match(h.el('rows').innerHTML, /data-lane-key="A1"/);
      assert.equal(h.el('merge-queue-hdr').textContent, 'Ready to merge (1)');
    } finally {
      h.restore();
    }
  });

  it('toggles a lane row with Enter', async () => {
    const status = laneStatus({
      lanes: [
        { id: 'L1', state: 'w', items: 'BUG-1' },
        { id: 'A1', state: 'd', items: 'BUG-1', evidence: 'sha' },
      ],
    });
    const h = install({ search: '?batch=B1', routes: monitorRoutes({ status }) });
    try {
      await load('board_ui.js');
      const lane = makeStub({ dataset: { laneKey: 'L1' }, closestFor: ['tr.lane-row[data-lane-key]'] });
      h.setSelector('tr.lane-row', []);

      let prevented = false;
      h.document.dispatch('keydown', { key: 'Enter', target: lane, preventDefault: () => { prevented = true; } });
      assert.equal(prevented, true);
      assert.match(h.el('rows').innerHTML, /data-lane-key="L1" tabindex="0" aria-expanded="true"/);
      h.document.dispatch('keydown', { key: 'Enter', target: lane, preventDefault: () => {} });
      assert.match(h.el('rows').innerHTML, /data-lane-key="L1" tabindex="0" aria-expanded="false"/);
    } finally {
      h.restore();
    }
  });

  it('reports a missing status.json', async () => {
    const h = install({
      search: '?batch=B1',
      routes: { '/health.json': { body: {} }, 'B1/status.json': { status: 404 } },
    });
    try {
      await load('board_ui.js');
      assert.match(h.el('meta').innerHTML, /no status\.json for B1/);
      assert.match(h.el('rows').innerHTML, /waiting…/);
    } finally {
      h.restore();
    }
  });
});

describe('brief_ui', () => {
  it('renders an active brief', async () => {
    const h = install({
      search: '?f=BUG-1.md',
      routes: { '/briefs/BUG-1.md': { body: 'BODY TEXT' } },
    });
    try {
      await load('brief_ui.js');
      assert.equal(h.document.title, 'BUG-1.md');
      assert.equal(h.el('name').textContent, 'BUG-1.md');
      assert.equal(h.el('src').href, '/briefs/BUG-1.md');
      assert.equal(h.el('body').textContent, 'BODY TEXT');
    } finally {
      h.restore();
    }
  });

  it('falls back to the archive copy', async () => {
    const h = install({
      search: '?f=BUG-1.md',
      routes: {
        '/briefs/BUG-1.md': { status: 404 },
        '/briefs/_archive/BUG-1.md': { body: 'ARCHIVED BODY' },
      },
    });
    try {
      await load('brief_ui.js');
      assert.equal(h.el('name').textContent, '_archive/BUG-1.md');
      assert.equal(h.el('src').href, '/briefs/_archive/BUG-1.md');
      assert.equal(h.el('body').textContent, 'ARCHIVED BODY');
      assert.deepEqual(h.fetchCalls, ['/briefs/BUG-1.md', '/briefs/_archive/BUG-1.md']);
    } finally {
      h.restore();
    }
  });

  it('does not try the archive for multi-segment paths', async () => {
    const h = install({
      search: '?f=sub%2FBUG-1.md',
      routes: { '/briefs/sub/BUG-1.md': { status: 404 } },
    });
    try {
      await load('brief_ui.js');
      assert.equal(h.fetchCalls.length, 1);
      assert.equal(h.el('body').innerHTML, '<em>Error: 404 Not Found</em>');
    } finally {
      h.restore();
    }
  });

  it('keeps the primary name when the archive misses too', async () => {
    const h = install({
      search: '?f=BUG-1.md',
      routes: {
        '/briefs/BUG-1.md': { status: 404 },
        '/briefs/_archive/BUG-1.md': { status: 404 },
      },
    });
    try {
      await load('brief_ui.js');
      assert.equal(h.el('name').textContent, 'BUG-1.md');
      assert.equal(h.el('body').innerHTML, '<em>Error: 404 Not Found</em>');
    } finally {
      h.restore();
    }
  });

  it('rejects empty and traversal brief paths', async () => {
    for (const search of ['?f=', '?f=..%2Fetc%2Fpasswd']) {
      const h = install({ search });
      try {
        await load('brief_ui.js');
        assert.equal(h.document.title, 'brief');
        assert.equal(h.el('body').innerHTML, '<em>invalid brief path</em>');
        assert.equal(h.fetchCalls.length, 0);
      } finally {
        h.restore();
      }
    }
  });
});

describe('verifyChip', () => {
  it('renders each verification state', () => {
    assert.equal(verifyChip(null), '<span class="b s-pulse">never verified</span>');
    assert.equal(
      verifyChip({ verify: { result: 'ok', reason: 'a<b' } }),
      '<span class="b s-verify-ok" title="a&lt;b">verify ok</span>',
    );
    assert.equal(
      verifyChip({ verify: { result: 'moved' } }),
      '<span class="b s-verify-moved">verify moved</span>',
    );
    assert.equal(
      verifyChip({ verify: { result: 'weird' } }),
      '<span class="b s-pulse">verify unknown</span>',
    );
  });
});

describe('board_ui gc copy buttons (IDEA-050)', () => {
  it('renders gc commands only for completed runs', async () => {
    const index = liveIndex({ done: true, lead_sessions: ['ses_lead'] });
    const status = laneStatus({
      done: true,
      lanes: [{ id: 'L1', state: 'e', items: 'BUG-1', session: 'ses_lane' }],
    });
    const h = install({ search: '', routes: monitorRoutes({ index, status }) });
    try {
      await load('board_ui.js');
      const html = h.el('sections').innerHTML;
      assert.match(html, /Completed runs \(1\)/);
      assert.match(html, /data-copy="board gc --batch B1"/);
      assert.match(html, /class="copy gc"/);
      // no session gc until the completed run drawer is opened
      assert.ok(!html.includes('data-copy="board gc --session'));
      const row = makeStub({ dataset: { team: 'B1' }, closestFor: ['tr.team-row[data-team]'] });
      h.document.dispatch('click', { target: row });
      await flush();
      await flush();
      assert.match(h.el('sections').innerHTML, /data-copy="board gc --session ses_lane"/);
    } finally {
      h.restore();
    }
  });

  it('copies a gc command on click without navigating or fetching', async () => {
    const h = install({ search: '', pending: true });
    const writes = [];
    const navDesc = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
    Object.defineProperty(globalThis, 'navigator', {
      configurable: true,
      value: { clipboard: { writeText: text => { writes.push(text); return Promise.resolve(); } } },
    });
    const savedTimeout = globalThis.setTimeout;
    globalThis.setTimeout = () => 0;
    try {
      await load('board_ui.js');
      const beforeFetch = h.fetchCalls.length;
      const beforeUrls = h.urls.length;
      const btn = makeStub({
        dataset: { copy: 'board gc --session ses_done' },
        closestFor: ['[data-copy]'],
        text: 'gc',
      });
      assert.doesNotThrow(() => h.document.dispatch('click', { target: btn }));
      await flush();
      assert.deepEqual(writes, ['board gc --session ses_done']);
      assert.equal(btn.textContent, 'copied');
      assert.equal(h.fetchCalls.length, beforeFetch, 'copy must not fetch');
      assert.equal(h.urls.length, beforeUrls, 'copy must not navigate');
    } finally {
      globalThis.setTimeout = savedTimeout;
      if (navDesc) Object.defineProperty(globalThis, 'navigator', navDesc);
      else delete globalThis.navigator;
      h.restore();
    }
  });
});
