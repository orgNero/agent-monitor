import { briefRel, enc, esc } from './board_logic.js';

const raw = new URLSearchParams(location.search).get('f') || '';
const rel = briefRel(raw);
const parts = rel ? rel.split('/') : [];
const display = parts.length ? parts[parts.length - 1] : 'brief';

document.title = display;
document.getElementById('name').textContent = rel || 'brief';

async function loadBrief() {
  if (!rel) {
    document.getElementById('body').innerHTML = '<em>invalid brief path</em>';
    return;
  }
  const primary = '/briefs/' + enc(rel);
  document.getElementById('src').href = primary;
  let r = await fetch(primary);
  if (r.status === 404 && parts.length === 1) {
    const arch = '/briefs/_archive/' + encodeURIComponent(parts[0]);
    const r2 = await fetch(arch);
    if (r2.ok) {
      r = r2;
      document.getElementById('src').href = arch;
      document.getElementById('name').textContent = '_archive/' + parts[0];
    }
  }
  if (!r.ok) throw new Error(r.status + ' ' + r.statusText);
  document.getElementById('body').textContent = await r.text();
}

loadBrief().catch(e => {
  document.getElementById('body').innerHTML = '<em>' + esc(e) + '</em>';
});
