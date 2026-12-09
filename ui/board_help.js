// EX-IDEA-025: curated, static help content for the workspace monitor.
// Pure module: imports only esc(), performs no DOM/fetch/timer work, and
// renderHelp(open) returns the same string for the same argument.
import { esc } from './board_logic.js';

export const HELP_SECTIONS = [
  {
    title: 'Run states',
    items: [
      ['q queued', 'not started yet; the lead decides when to start it'],
      ['b briefing', 'brief authoring in flight'],
      ['w brief-ready', 'brief READY (or BRIEF: direct); waiting for an implementer slot'],
      ['r implementing', 'implementation or active agent work in flight'],
      ['a reviewing', 'diff/code audit in flight (AUD lanes)'],
      ['v revising', 'revision or follow-up pass'],
      ['d done', 'implementation committed (or meta lane complete) — never used for finished briefs'],
      ['x failed', 'blocked or failed; reset with board retry LANE'],
      ['e merged', 'merged into a pair-merge or review branch'],
    ],
  },
  {
    title: 'Monitor controls',
    items: [
      ['Search box', '/ focuses it; Esc clears it when non-empty'],
      ['Sort select', 'started / activity / tokens / lanes / kind (started pins running runs by start time)'],
      ['View buttons', 'Runs / Items / Repos'],
      ['Kind pills', 'All / Teams / Ship / Agents'],
      ['Run row', 'click a run row to open the drawer with lanes, decisions and notes'],
      ['Lane / run row', 'click or press Enter/Space to expand event history'],
      ['Row focus', '↑/↓ move focus between run and lane rows'],
      ['Copy buttons', 'copy a full session id, or a `board gc` prune/retire command on done runs'],
      ['Sections', 'Completed and Health toggles'],
      ['URL', 'mirrors filter state so the current view is shareable'],
    ],
  },
  {
    title: 'board CLI',
    items: [
      ['monitor / serve [--restart] / stop', 'start or reuse the server and print URLs; stop it'],
      ['init / register', 'create a team run, or a ship/agent run'],
      ['agent start / update / done / fail', 'drive a standalone agent lifecycle; --done completes the run'],
      ['A=r / A=w / A=d:sha / A=e', 'set a lane state, optionally with evidence'],
      ['--batch / --repo / --lane / --session / --items / --brief / --worktree / --evidence / --note / --decision / --standing / --allow-overlap', 'flags that target and annotate commands'],
      ['check / health / doctor', 'read-only overlap, health and state validation'],
      ['show [--md] / verify-base / retry LANE / gc / project / pulse / usage', 'summary, base check, failed-lane reset, cleanup and telemetry'],
      ['gc [--older-than DAYS] [--session SID] [--batch ID]', 'archive old done batches, prune one session binding, or retire one done batch; open-batch owners are refused and archived batches stay readable under archive/'],
    ],
  },
];

export const HELP_LINKS = [
  ['README — full docs', 'https://github.com/orgNero/agent-monitor#readme'],
];

function sectionHtml(section) {
  const items = section.items
    .map(([term, desc]) => `<dt class="help-term">${esc(term)}</dt><dd class="help-desc">${esc(desc)}</dd>`)
    .join('');
  return `<section class="help-sec"><h3>${esc(section.title)}</h3><dl>${items}</dl></section>`;
}

export function renderHelp(open) {
  const links = HELP_LINKS
    .map(([label, href]) => `<a href="${esc(href)}" target="_blank" rel="noopener">${esc(label)}</a>`)
    .join(' · ');
  return `<div class="sec"><h2 class="sec-title"><button type="button" class="sec-toggle" data-toggle-help="1" aria-expanded="${open ? 'true' : 'false'}" aria-controls="help-body"><span aria-hidden="true">${open ? '▾' : '▸'}</span>Help</button></h2>` +
    `<div id="help-body" class="help-grid"${open ? '' : ' hidden'}>` +
    HELP_SECTIONS.map(sectionHtml).join('') +
    `<p class="help-links">${links}</p></div></div>`;
}
