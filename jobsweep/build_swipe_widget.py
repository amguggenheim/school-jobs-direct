"""Build the swipe-deck chat widget: ``jobsweep/swipe_widget.html``.

Seeds the widget with the near misses (``other_leadership``) from the latest
sweep output (``data/jobsweep/latest.json``) and writes a compact,
self-contained widget fragment. The widget is presented in chat with
``widget.create_html_file_widget``; its decision state lives in the chat
widget bridge (``window.hatchWidget.getState`` / ``setState``), so Juno can
read Aaron's swipes directly with ``widget.state`` — no export step for him.

Decision keys are computed here with the real
:func:`jobsweep.filters.normalize_title`, so a widget decision merges cleanly
into ``data/jobsweep_decisions.json`` (same key space as
``jobsweep.apply_decisions``).

Usage: ``python -m jobsweep.build_swipe_widget`` from the repo root.
Re-run after every sweep — the widget is a snapshot of one run's near misses.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from jobsweep.families import FAMILY_ORDER, TARGET_FAMILIES  # noqa: E402
from jobsweep.filters import normalize_title  # noqa: E402

LATEST = REPO / "data" / "jobsweep" / "latest.json"
OUT = REPO / "jobsweep" / "swipe_widget.html"

# 1 MB is the widget hard limit; the widget must stay far under it.
SIZE_CAP = 1_000_000

TEMPLATE = """<style>
.sw-wrap{box-sizing:border-box;max-width:560px;margin:0 auto;color:var(--hatch-widget-text);font-size:15px;line-height:1.45}
.sw-wrap *{box-sizing:border-box}
.sw-head h2{margin:0 0 4px;font-size:18px;line-height:1.3}
.sw-note{margin:0 0 10px;color:var(--hatch-widget-muted);font-size:13px}
.sw-progress{height:6px;background:var(--hatch-widget-surface-muted);border-radius:3px;overflow:hidden;margin:8px 0 4px}
.sw-progress>div{height:100%;background:var(--hatch-widget-accent);transition:width .2s ease}
.sw-count{font-size:13px;color:var(--hatch-widget-muted);margin:0 0 10px}
.sw-card{background:var(--hatch-widget-surface);border:1px solid var(--hatch-widget-border);border-radius:12px;padding:16px 18px;box-shadow:var(--hatch-widget-shadow);position:relative;touch-action:none;cursor:grab;user-select:none;-webkit-user-select:none;overflow-wrap:anywhere}
.sw-card.dragging{cursor:grabbing;transition:none}
.sw-card.fly{transition:transform .25s ease,opacity .25s ease}
.sw-card h3{margin:0 0 6px;font-size:19px;line-height:1.25}
.sw-meta{color:var(--hatch-widget-muted);font-size:13px;margin:4px 0}
.sw-meta span{margin-right:10px}
.sw-salary{font-weight:700;color:var(--hatch-widget-text)}
.sw-why{font-style:italic;color:var(--hatch-widget-muted);border-top:1px solid var(--hatch-widget-border);margin-top:10px;padding-top:10px;font-size:14px}
.sw-link{margin:10px 0 0;font-size:14px}
.sw-link a{color:var(--hatch-widget-accent)}
.sw-stamp{position:absolute;top:14px;font-weight:700;font-size:12px;letter-spacing:.1em;padding:3px 10px;border:2px solid;border-radius:6px;opacity:0;pointer-events:none;text-transform:uppercase}
.sw-stamp.yes{right:14px;color:#166534;border-color:#166534;transform:rotate(8deg)}
.sw-stamp.no{left:14px;color:#8a1c12;border-color:#8a1c12;transform:rotate(-8deg)}
.sw-next{font-size:13px;color:var(--hatch-widget-muted);margin:8px 2px 0}
.sw-actions{display:flex;gap:8px;margin-top:12px}
.sw-actions button{flex:1;padding:10px 0;border-radius:10px;font:inherit;font-weight:700;cursor:pointer}
.sw-no{background:var(--hatch-widget-surface);color:var(--hatch-widget-text);border:1px solid var(--hatch-widget-border)}
.sw-skip{background:transparent;color:var(--hatch-widget-muted);border:1px solid transparent}
.sw-yes{background:var(--hatch-widget-accent);color:var(--hatch-widget-on-accent);border:1px solid transparent}
.sw-actions button:focus-visible,.sw-btns button:focus-visible,.sw-sum select:focus-visible{outline:2px solid var(--hatch-widget-focus);outline-offset:2px}
.sw-hint{font-size:12px;color:var(--hatch-widget-muted);text-align:center;margin:8px 0 0}
.sw-sum table{width:100%;border-collapse:collapse;font-size:13px}
.sw-sum th,.sw-sum td{text-align:left;padding:6px 4px;border-bottom:1px solid var(--hatch-widget-border);vertical-align:top;overflow-wrap:anywhere}
.sw-sum select{font:inherit;color:var(--hatch-widget-text);background:var(--hatch-widget-surface);border:1px solid var(--hatch-widget-border);border-radius:6px;padding:2px 4px;max-width:150px}
.sw-btns{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
.sw-btns button{padding:8px 12px;border-radius:8px;font:inherit;cursor:pointer;background:var(--hatch-widget-surface);color:var(--hatch-widget-text);border:1px solid var(--hatch-widget-border)}
.sw-btns button.primary{background:var(--hatch-widget-accent);color:var(--hatch-widget-on-accent);border-color:transparent}
.sw-done{font-size:14px;color:var(--hatch-widget-muted)}
</style>
<div class="sw-wrap">
  <div class="sw-head">
    <h2>Near misses &mdash; swipe the maybes</h2>
    <p class="sw-note">__CARD_COUNT__ leadership roles that missed your list, from the Dec 7 sweep. Your swipes save automatically and go straight to Juno &mdash; nothing to export.</p>
  </div>
  <div class="sw-progress" aria-hidden="true"><div id="swBar" style="width:0%"></div></div>
  <p class="sw-count" id="swCount"></p>
  <div id="swDeck"></div>
  <div class="sw-actions" id="swActions">
    <button type="button" class="sw-no" id="swNo" aria-label="Not a target (left arrow)">&times; No</button>
    <button type="button" class="sw-skip" id="swSkip" aria-label="Skip for now (down arrow)">Skip</button>
    <button type="button" class="sw-yes" id="swYes" aria-label="Target (right arrow)">&#10003; Yes</button>
  </div>
  <p class="sw-hint">Drag the card, or use &larr; No &middot; &rarr; Yes &middot; &darr; Skip.</p>
  <div class="sw-sum" id="swSummary" hidden></div>
</div>
<script type="application/json" id="sw-seed">__SEED_JSON__</script>
<script>
'use strict';
/* Swipe deck over one sweep's near misses. Decisions live ONLY in the chat
   widget bridge (getState/setState) — no browser storage, no export step.
   State shape: { decisions: { <normalized title>: {
     verdict: 'yes' | 'no' | 'skip', family: <family key or null>,
     title, district, url, reason, bucket } } }.
   'yes'/'no' are recorded; 'skip' is recorded too, so a skipped card does
   not come back in this pass — revisit it from the summary. */
const SEED = JSON.parse(document.getElementById('sw-seed').textContent);
const FAMILY_ORDER = __FAMILY_ORDER_JSON__;
const FAMILY_LABEL = __FAMILY_LABEL_JSON__;
const $ = s => document.querySelector(s);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const safeUrl = u => /^https?:\\/\\//i.test(String(u || '')) ? String(u) : '';
const ACR = new Set(['AP','ELA','EL','ELL','ELLS','ESL','ELD','MLL','CLD','CLDE','DEI','MTSS','HS','MS','TOSA','CPS','DPS','OSD','IB','SPED','ECE','CTE','PK','ADM','ISL','STEM','K-8','K-12','6-12','PLC','LEP','ESOL','II','III','IV','RTI','SEL','AVID']);
function niceTitle(t){t=String(t||'').trim();const letters=t.replace(/[^A-Za-z]/g,'');const caps=letters.replace(/[^A-Z]/g,'').length;
  if(!letters||caps/letters.length<.6)return t;
  return t.toLowerCase().replace(/[a-z0-9][a-z0-9'\\-]*/g,(w,i)=>{const U=w.toUpperCase();if(ACR.has(U))return U;if(i>0&&/^(of|and|for|the|to|in|a|an|at|or)$/.test(w))return w;return w[0].toUpperCase()+w.slice(1)})}
function fmtDate(s){if(!s)return'';const m=String(s).match(/^(\\d{4})-(\\d{2})-(\\d{2})/);if(!m)return String(s);return (+m[2])+'/'+(+m[3])+'/'+m[1].slice(2)}
function guessFamily(r){const t=((r.title||'')+' '+(r.reason||'')).toLowerCase();
  if(/assistant principal|\\bap\\b/.test(t))return 'ap';
  if(/tosa/.test(t))return 'tosa_admin';
  if(/dean|disciplin|house leader|student support|\\bculture\\b|climate|restorative/.test(t))return 'discipline_culture';
  if(/coach|instructional leader|facilitator/.test(t))return 'coaching';
  if(/equity|\\bdei\\b|diversity|belonging/.test(t))return 'equity';
  if(/english|\\bela\\b|literacy|reading|language arts/.test(t))return 'english_ci';
  return ''}
/* The bridge may be absent if the fragment is previewed outside chat; fall
   back to in-memory state so the deck still works for a look. */
const bridge = (window.hatchWidget && typeof window.hatchWidget.getState === 'function') ? window.hatchWidget : null;
let memState = { decisions: {} };
let state = bridge ? window.hatchWidget.getState({ decisions: {} }) : memState;
if (!state || typeof state !== 'object' || !state.decisions || typeof state.decisions !== 'object') state = { decisions: {} };
let idx = 0;
function queue(){ return SEED.filter(c => !state.decisions[c.key]); }
function save(){
  const next = { decisions: state.decisions };
  if (bridge) window.hatchWidget.setState(next); else memState = next;
  render();
}
window.addEventListener('hatch-widget-state', e => {
  const s = e && e.detail && e.detail.state;
  if (s && typeof s === 'object'){ state = s; if (!state.decisions || typeof state.decisions !== 'object') state.decisions = {}; if (idx > queue().length) idx = queue().length; render(); }
});
function decide(v){
  const q = queue(); const c = q[idx]; if (!c) return;
  state.decisions[c.key] = { verdict: v, title: c.title, district: c.district, url: c.url || '', reason: c.reason || '', bucket: c.bucket || '', family: v === 'yes' ? (guessFamily(c) || null) : null };
  save();
}
function render(){
  const q = queue();
  const decided = Object.keys(state.decisions).length;
  const total = SEED.length;
  const done = idx >= q.length;
  $('#swBar').style.width = total ? Math.round(decided / total * 100) + '%' : '100%';
  $('#swCount').textContent = done ? decided + ' decided' : Math.min(idx + 1, q.length) + ' of ' + q.length + ' \u00b7 ' + decided + ' decided';
  const deck = $('#swDeck'), act = $('#swActions'), sum = $('#swSummary');
  if (done){ deck.innerHTML = ''; act.style.display = 'none'; renderSummary(); return; }
  act.style.display = ''; sum.hidden = true;
  const c = q[idx];
  const where = [c.school, c.area && c.area !== c.school ? c.area : ''].filter(Boolean).join(' \u00b7 ');
  const sal = c.salary ? String(c.salary).slice(0, 160) : '';
  const next = q[idx + 1];
  deck.innerHTML = '<div class="sw-card" id="swCard">'
    + '<div class="sw-stamp yes" id="stampYes">Yes \u00b7 target</div>'
    + '<div class="sw-stamp no" id="stampNo">No</div>'
    + '<h3>' + esc(niceTitle(c.title)) + '</h3>'
    + '<div class="sw-meta"><span>' + esc(c.district) + '</span></div>'
    + (where ? '<div class="sw-meta"><span>' + esc(where) + '</span></div>' : '')
    + '<div class="sw-meta">' + (c.posted_date ? '<span>Posted ' + esc(fmtDate(c.posted_date)) + '</span>' : '') + (sal ? '<span class="sw-salary">' + esc(sal) + '</span>' : '') + '</div>'
    + '<p class="sw-why">Why it\u2019s a near miss: ' + esc(c.reason || 'leadership role outside your target list') + '</p>'
    + (safeUrl(c.url) ? '<p class="sw-link"><a href="' + esc(c.url) + '" target="_blank" rel="noopener">View the posting &rarr;</a></p>' : '')
    + '</div>'
    + (next ? '<div class="sw-next">Up next: ' + esc(niceTitle(next.title)) + ' \u2014 ' + esc(next.district) + '</div>' : '<div class="sw-next">Last one.</div>');
  bindSwipe($('#swCard'));
}
function bindSwipe(card){
  let x0 = 0, y0 = 0, dx = 0, drag = false;
  card.addEventListener('pointerdown', e => { if (e.target.closest('a')) return; drag = true; x0 = e.clientX; y0 = e.clientY; dx = 0; card.classList.add('dragging'); try { card.setPointerCapture(e.pointerId); } catch (err) {} });
  card.addEventListener('pointermove', e => { if (!drag) return; dx = e.clientX - x0; const dy = e.clientY - y0; if (Math.abs(dy) > Math.abs(dx) * 1.5) dx = 0;
    card.style.transform = 'translate(' + dx + 'px,' + (dy * 0.2) + 'px) rotate(' + (dx * 0.05) + 'deg)';
    $('#stampYes').style.opacity = Math.max(0, Math.min(1, dx / 90)); $('#stampNo').style.opacity = Math.max(0, Math.min(1, -dx / 90)); });
  const end = () => { if (!drag) return; drag = false; card.classList.remove('dragging');
    if (dx > 110){ fly(card, 1); return; } if (dx < -110){ fly(card, -1); return; }
    card.style.transform = ''; $('#stampYes').style.opacity = 0; $('#stampNo').style.opacity = 0; };
  card.addEventListener('pointerup', end); card.addEventListener('pointercancel', end);
  function fly(el, dir){ el.classList.add('fly'); el.style.transform = 'translate(' + (dir * 120) + 'vw,0) rotate(' + (dir * 20) + 'deg)'; el.style.opacity = '0'; setTimeout(() => decide(dir > 0 ? 'yes' : 'no'), 260); }
}
function exportDecisions(){
  return { reviewed_at: new Date().toISOString(), decisions: Object.values(state.decisions).filter(d => d.verdict !== 'skip').map(d => ({ title: d.title, verdict: d.verdict === 'yes' ? 'target' : 'other', family: d.verdict === 'yes' ? (d.family || null) : null, bucket: d.bucket || '', reason: d.reason || '', url: d.url || '' })) };
}
function renderSummary(){
  const sum = $('#swSummary'); sum.hidden = false;
  const items = Object.values(state.decisions);
  const yes = items.filter(d => d.verdict === 'yes').length;
  const no = items.filter(d => d.verdict === 'no').length;
  const skipped = items.filter(d => d.verdict === 'skip');
  const famOpts = d => [''].concat(FAMILY_ORDER).map(f => '<option value="' + esc(f) + '"' + ((d.family || '') === f ? ' selected' : '') + '>' + esc(f ? (FAMILY_LABEL[f] || f) : 'Other targets') + '</option>').join('');
  const rows = items.filter(d => d.verdict !== 'skip').map(d => '<tr><td>' + esc(niceTitle(d.title)) + '</td><td>' + (d.verdict === 'yes' ? '\u2713 Target' : '\u2715 Other') + '</td><td>' + (d.verdict === 'yes' ? '<select data-k="' + esc(Object.keys(state.decisions).find(k => state.decisions[k] === d)) + '" aria-label="Family for ' + esc(d.title) + '">' + famOpts(d) + '</select>' : '\u2014') + '</td></tr>').join('');
  sum.innerHTML = '<h2 style="font-size:17px;margin:16px 0 4px">Your decisions <small style="color:var(--hatch-widget-muted)">' + items.length + ' (' + yes + ' yes \u00b7 ' + no + ' no' + (skipped.length ? ' \u00b7 ' + skipped.length + ' skipped' : '') + ')</small></h2>'
    + '<p class="sw-done">Yes means \u201ctarget\u201d on the next sweep, in the family shown \u2014 change it here if the guess is wrong. No means \u201cother\u201d: the title stays a near miss. Juno already has these \u2014 nothing to send.</p>'
    + (items.filter(d => d.verdict !== 'skip').length ? '<table><thead><tr><th>Title</th><th>Decision</th><th>Family (targets)</th></tr></thead><tbody>' + rows + '</tbody></table>' : '<p class="sw-done">No decisions yet \u2014 swipe through the near misses first.</p>')
    + '<div class="sw-btns">'
    + '<button type="button" class="primary" id="swCopy">Copy decisions</button>'
    + (skipped.length ? '<button type="button" id="swRevisit">Revisit skipped (' + skipped.length + ')</button>' : '')
    + '<button type="button" id="swClear">Start over</button>'
    + '</div>';
  sum.querySelectorAll('select').forEach(sel => sel.addEventListener('change', () => {
    const d = state.decisions[sel.dataset.k]; if (d){ d.family = sel.value || null; save(); }
  }));
  const copyBtn = $('#swCopy');
  if (copyBtn) copyBtn.addEventListener('click', () => {
    const t = JSON.stringify(exportDecisions(), null, 2);
    const done = ok => { copyBtn.textContent = ok ? 'Copied' : 'Copy blocked'; setTimeout(() => { copyBtn.textContent = 'Copy decisions'; }, 1800); };
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(t).then(() => done(true)).catch(() => done(false));
    else done(false);
  });
  const rev = $('#swRevisit');
  if (rev) rev.addEventListener('click', () => { Object.keys(state.decisions).forEach(k => { if (state.decisions[k].verdict === 'skip') delete state.decisions[k]; }); idx = 0; save(); });
  const clr = $('#swClear');
  if (clr) clr.addEventListener('click', () => { state.decisions = {}; idx = 0; save(); });
}
$('#swYes').addEventListener('click', () => decide('yes'));
$('#swNo').addEventListener('click', () => decide('no'));
$('#swSkip').addEventListener('click', () => decide('skip'));
document.addEventListener('keydown', e => {
  if (!$('#swSummary').hidden) return;
  if (/^(SELECT|INPUT|TEXTAREA)$/.test((document.activeElement && document.activeElement.tagName) || '')) return;
  if (e.key === 'ArrowRight'){ decide('yes'); e.preventDefault(); }
  else if (e.key === 'ArrowLeft'){ decide('no'); e.preventDefault(); }
  else if (e.key === 'ArrowDown' || e.key === ' '){ decide('skip'); e.preventDefault(); }
});
render();
</script>
"""


def _seed_cards(latest: dict) -> list[dict]:
    """Near misses, newest first, with only the fields the widget shows."""
    rows = sorted(
        latest.get("other_leadership", []),
        key=lambda r: str(r.get("posted_date") or ""),
        reverse=True,
    )
    cards = []
    for row in rows:
        title = str(row.get("title") or "")
        key = normalize_title(title)
        if not key:
            continue
        salary = row.get("salary")
        cards.append(
            {
                "key": key,
                "title": title,
                "district": str(row.get("district") or ""),
                "school": row.get("school"),
                "area": row.get("area"),
                "posted_date": row.get("posted_date"),
                "salary": str(salary) if salary else None,
                "url": row.get("url"),
                "reason": str(row.get("target_reason") or ""),
                "bucket": str(row.get("bucket") or ""),
            }
        )
    return cards


def main() -> int:
    latest = json.loads(LATEST.read_text(encoding="utf-8"))
    cards = _seed_cards(latest)
    if not cards:
        print("no near misses in latest.json — nothing to build")
        return 1
    labels = {key: entry["label"] for key, entry in TARGET_FAMILIES.items()}
    seed_json = json.dumps(cards, ensure_ascii=False).replace("<", "\\u003c")
    html = (
        TEMPLATE.replace("__CARD_COUNT__", str(len(cards)))
        .replace("__SEED_JSON__", seed_json)
        .replace("__FAMILY_ORDER_JSON__", json.dumps(list(FAMILY_ORDER)))
        .replace("__FAMILY_LABEL_JSON__", json.dumps(labels))
    )
    OUT.write_text(html, encoding="utf-8")
    size = OUT.stat().st_size
    dupes = len(cards) - len({c["key"] for c in cards})
    print(f"wrote {OUT} ({size} bytes, {len(cards)} cards, {dupes} duplicate title keys)")
    if size >= SIZE_CAP:
        print(f"ERROR: widget is over the 1 MB cap ({size} bytes)")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
