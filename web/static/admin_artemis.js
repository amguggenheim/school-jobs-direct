// ── admin_artemis.js ── Live search, bulk dig, historical dig, result card helpers

// ── Interrupted Dig Resume ──────────────────────────────────────────────

async function checkInterruptedDigs() {
  if (!adminKey) return;
  try {
    const resp = await fetch('/api/admin/interrupted-digs', {
      headers: { 'X-Admin-Key': adminKey },
    });
    if (!resp.ok) return;
    const data = await resp.json();
    const digs = data.interrupted || [];
    const container = document.getElementById('interrupted-digs');
    if (!container || !digs.length) {
      if (container) container.style.display = 'none';
      return;
    }
    container.style.display = 'block';
    container.innerHTML = digs.map(d => {
      const ago = d.started_at ? _timeAgo(d.started_at) : '';
      return `<div style="display:flex;align-items:center;gap:12px;padding:12px 16px;background:#fffbeb;border:1px solid #fde68a;border-radius:8px;margin-bottom:8px;">
        <div style="flex:1;min-width:0;">
          <div style="font-size:13px;font-weight:600;color:#92400e;">
            Interrupted dig — ${d.districts_done}/${d.districts_total} districts done, ${d.districts_remaining} remaining
          </div>
          <div style="font-size:11px;color:#b45309;margin-top:2px;">Job ${esc(d.job_id)}${ago ? ' · started ' + ago : ''}${d.auto_submit ? ' · auto-submit ON' : ''}</div>
        </div>
        <button onclick="resumeDig('${esc(d.job_id)}')" style="padding:6px 16px;background:#241f1c;color:#fff;border:none;border-radius:6px;font-size:13px;font-weight:600;cursor:pointer;white-space:nowrap;">
          Resume
        </button>
      </div>`;
    }).join('');
  } catch (_) { /* ignore */ }
}

function _timeAgo(ts) {
  const diff = Math.round(Date.now() / 1000 - ts);
  if (diff < 60) return 'just now';
  if (diff < 3600) return Math.floor(diff / 60) + 'm ago';
  if (diff < 86400) return Math.floor(diff / 3600) + 'h ago';
  return Math.floor(diff / 86400) + 'd ago';
}

async function resumeDig(jobId) {
  if (!adminKey) return;
  const btn = event.target;
  btn.disabled = true;
  btn.textContent = 'Resuming…';

  try {
    const resp = await fetch(`/api/admin/bulk-dig/${jobId}/resume`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
    });
    if (resp.status === 403) { showKeyForm('Invalid admin key.'); return; }
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ detail: 'HTTP ' + resp.status }));
      alert('Resume failed: ' + (err.detail || 'unknown'));
      btn.disabled = false;
      btn.textContent = 'Resume';
      return;
    }
    const data = await resp.json();
    const newJobId = data.job_id;

    // Replace the interrupted banner with a progress board
    const container = document.getElementById('interrupted-digs');
    container.innerHTML = `
      <div style="background:#f5f0eb;border:1px solid #d6cbbf;border-radius:10px;padding:20px 24px;">
        <div style="font-size:14px;font-weight:700;color:#0f172a;margin-bottom:12px;">Resumed Dig — ${data.remaining} districts remaining</div>
        <div style="background:#d6cbbf;border-radius:6px;height:6px;overflow:hidden;margin-bottom:6px;">
          <div id="resume-pb-fill" style="width:0%;height:100%;background:#241f1c;transition:width 0.4s ease;border-radius:6px;"></div>
        </div>
        <div style="display:flex;justify-content:space-between;margin-bottom:12px;">
          <div id="resume-pb-header" style="font-size:13px;color:#64748b;">Starting…</div>
          <div id="resume-pb-elapsed" style="font-size:13px;color:#94a3b8;font-variant-numeric:tabular-nums;"></div>
        </div>
        <details>
          <summary style="font-size:12px;font-weight:600;color:#475569;cursor:pointer;padding:4px 0;">Live Log</summary>
          <pre id="resume-log" style="background:#0f172a;color:#d6cbbf;border-radius:8px;padding:14px 16px;font-size:12px;font-family:'SF Mono',Monaco,Consolas,monospace;max-height:300px;overflow-y:auto;margin:6px 0 0;line-height:1.5;white-space:pre-wrap;word-break:break-word;"></pre>
        </details>
      </div>`;

    // Poll the new job
    const startedAt = Date.now() / 1000;
    const elapsedEl = document.getElementById('resume-pb-elapsed');
    const _elapsedTimer = setInterval(() => {
      const s = Math.round(Date.now() / 1000 - startedAt);
      const mm = String(Math.floor(s / 60)).padStart(2, '0');
      const ss = String(s % 60).padStart(2, '0');
      if (elapsedEl) elapsedEl.textContent = mm + ':' + ss;
    }, 1000);

    const logEl = document.getElementById('resume-log');
    let lastLogLen = 0;
    const poll = setInterval(async () => {
      try {
        const r = await fetch(`/api/admin/bulk-dig/${newJobId}`, {
          headers: { 'X-Admin-Key': adminKey },
        });
        if (!r.ok) return;
        const job = await r.json();

        if (logEl && job.log && job.log.length > lastLogLen) {
          logEl.textContent += job.log.slice(lastLogLen).join('\n') + '\n';
          logEl.scrollTop = logEl.scrollHeight;
          lastLogLen = job.log.length;
        }

        const done = job.districts_done || 0;
        const total = job.districts_total || 1;
        const pct = Math.round((done / total) * 100);
        const pbFill = document.getElementById('resume-pb-fill');
        const pbHeader = document.getElementById('resume-pb-header');
        if (pbFill) pbFill.style.width = pct + '%';

        if (job.status === 'done') {
          clearInterval(poll);
          clearInterval(_elapsedTimer);
          if (pbFill) pbFill.style.background = '#16a34a';
          const totalPdfs = Object.values(job.summary || {}).reduce((s, v) => s + (v.total || 0), 0);
          if (pbHeader) pbHeader.textContent = `Resumed dig complete — ${totalPdfs} PDFs found across ${total} districts`;
        } else if (job.status === 'error') {
          clearInterval(poll);
          clearInterval(_elapsedTimer);
          if (pbFill) pbFill.style.background = '#dc2626';
          if (pbHeader) pbHeader.textContent = 'Resumed dig failed';
        } else {
          if (pbHeader) pbHeader.textContent = `Running — ${done} / ${total} districts complete`;
        }
      } catch (_) { /* keep polling */ }
    }, 2500);

  } catch (e) {
    alert('Resume failed: ' + e.message);
    btn.disabled = false;
    btn.textContent = 'Resume';
  }
}

// Check on page load (after admin key is set)
if (typeof window._checkInterruptedOnReady === 'undefined') {
  window._checkInterruptedOnReady = true;
  // Wait a tick for adminKey to be set by admin_core.js
  setTimeout(checkInterruptedDigs, 500);
}

// ── Artemis Live Search ─────────────────────────────────────────────────

let _artPollTimer = null;
let _artLastLogLen = 0;

async function triggerArtemis() {
  if (!adminKey) return;
  const district = (document.getElementById('art-district').value || '').trim();
  const yearsBack = document.getElementById('art-years').value;

  if (!district) {
    document.getElementById('art-district').focus();
    return;
  }

  const btn      = document.getElementById('art-btn');
  const statusEl = document.getElementById('art-status');
  const logWrap  = document.getElementById('art-log-wrap');
  const logEl    = document.getElementById('art-log');
  const resultsEl = document.getElementById('art-results');
  const listEl   = document.getElementById('art-results-list');
  const countEl  = document.getElementById('art-count');
  const elapsedEl = document.getElementById('art-elapsed');
  const dlAllBtn = document.getElementById('art-download-all');

  btn.disabled = true;
  btn.textContent = 'Running...';
  statusEl.textContent = 'Starting Artemis...';
  logWrap.style.display = 'block';
  logEl.textContent = '';
  resultsEl.style.display = 'none';
  listEl.innerHTML = '';
  dlAllBtn.style.display = 'none';
  document.getElementById('art-progress-wrap').style.display = 'block';
  document.getElementById('art-progress-fill').style.width = '0%';
  document.getElementById('art-progress-fill').style.background = '#241f1c';
  _artLastLogLen = 0;
  if (_artPollTimer) clearInterval(_artPollTimer);

  let jobId;
  try {
    const resp = await fetch('/api/admin/artemis-run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify({ district, years_back: parseInt(yearsBack) }),
    });
    if (resp.status === 403) { showKeyForm('Invalid admin key.'); return; }
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();
    jobId = data.job_id;
  } catch (e) {
    statusEl.textContent = 'Failed to start: ' + esc(e.message);
    btn.disabled = false;
    btn.textContent = 'Run Artemis';
    return;
  }

  let lastResultCount = 0;

  _artPollTimer = setInterval(async () => {
    try {
      const r = await fetch(`/api/admin/artemis-log/${jobId}`, {
        headers: { 'X-Admin-Key': adminKey }
      });
      if (!r.ok) return;
      const job = await r.json();

      statusEl.textContent = job.progress || '...';
      elapsedEl.textContent = job.elapsed || '';

      // Progress bar mapping
      const prog = job.progress || '';
      const _pct = {
        'Starting':  5,
        'Matched':   8,
        'Scout: NCTQ': 12,
        'Scout: BoardDocs': 25,
        'Scout: Diligent': 25,
        'Scout: BoardBook': 25,
        'Scout: Wayback': 45,
        'Scout: DuckDuckGo': 60,
        'Scout: Direct': 75,
        'Scoring': 85,
        'Done': 100,
      };
      const pct = Object.entries(_pct).find(([k]) => prog.includes(k))?.[1] ?? null;
      if (pct !== null) document.getElementById('art-progress-fill').style.width = pct + '%';

      // Append new log lines
      const lines = job.log_lines || [];
      if (lines.length > _artLastLogLen) {
        const newLines = lines.slice(_artLastLogLen);
        logEl.textContent += newLines.join('\n') + '\n';
        logEl.scrollTop = logEl.scrollHeight;
        _artLastLogLen = lines.length;
      }

      // Re-render sorted result cards (backend returns top 10 by score)
      const results = job.results || [];
      if (results.length !== lastResultCount) {
        resultsEl.style.display = results.length > 0 ? 'block' : 'none';
        listEl.innerHTML = results.map(r => _artResultCard(r, district)).join('');
        countEl.textContent = results.length + ' result' + (results.length === 1 ? '' : 's') + ' (ranked by score)';
        if (results.filter(r => r.is_pdf).length > 1) {
          dlAllBtn.style.display = 'inline-block';
        }
        lastResultCount = results.length;
      }

      if (job.status === 'done' || job.status === 'error') {
        clearInterval(_artPollTimer);
        _artPollTimer = null;
        btn.disabled = false;
        btn.textContent = 'Run Artemis';

        const fill = document.getElementById('art-progress-fill');
        fill.style.width = '100%';

        if (job.status === 'error') {
          fill.style.background = '#dc2626';
          statusEl.textContent = 'Failed: ' + esc(job.error || 'unknown error');
          return;
        }

        fill.style.background = '#16a34a';
        if (results.length === 0) {
          fill.style.background = '#94a3b8';
          statusEl.textContent = 'No salary documents found. Try a different district or increase the year range.';
        }
      }
    } catch (e) { /* ignore transient poll errors */ }
  }, 2000);
}

function _artResultCard(r, district) {
  const scoreColor = r.score >= 500 ? '#16a34a' : r.score >= 250 ? '#ca8a04' : '#94a3b8';
  const scoreBg    = r.score >= 500 ? '#f0fdf4' : r.score >= 250 ? '#fefce8' : '#f5f0eb';
  const scoreBorder = r.score >= 500 ? '#86efac' : r.score >= 250 ? '#fde68a' : '#d6cbbf';
  const sourceTag  = {
    nctq: '📚 NCTQ', boarddocs: '📋 BoardDocs', diligent: '📋 Diligent',
    boardbook: '📖 BoardBook', wayback: '📼 Wayback', ddg: '🦆 DDG',
    direct: '🌐 Direct', google: '🔎 Google',
  }[r.source] || esc(r.source);
  const pdfBadge = r.is_pdf ? '<span style="font-size:10px;background:#f0f4f8;border:1px solid #aac4d8;color:#4a7a9e;border-radius:3px;padding:1px 5px;font-weight:600;margin-left:4px;">PDF</span>' : '';
  const title = r.title || r.filename || r.url;
  const shortUrl = r.url.length > 70 ? r.url.slice(0, 70) + '...' : r.url;
  const yearBadge = r.year ? `<span style="font-size:10px;background:#f0f9ff;border:1px solid #bae6fd;color:#0369a1;border-radius:3px;padding:1px 5px;font-weight:600;margin-left:4px;">${esc(String(r.year))}</span>` : '';

  return `<div style="background:#fff;border:1px solid ${scoreBorder};border-radius:8px;padding:12px 14px;display:flex;gap:12px;align-items:flex-start;">
    <div style="min-width:46px;text-align:center;background:${scoreBg};border:1px solid ${scoreBorder};border-radius:6px;padding:4px 0;">
      <div style="font-size:16px;font-weight:700;color:${scoreColor};line-height:1;">${r.score}</div>
      <div style="font-size:9px;color:#94a3b8;text-transform:uppercase;letter-spacing:.3px;">score</div>
    </div>
    <div style="flex:1;min-width:0;">
      <div style="font-size:13px;font-weight:600;color:#241f1c;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(String(title).slice(0,100))}${pdfBadge}${yearBadge}</div>
      <div style="font-size:11px;color:#94a3b8;margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" title="${esc(r.url)}">${esc(shortUrl)}</div>
      <div style="margin-top:6px;font-size:10.5px;color:#94a3b8;">${sourceTag}</div>
    </div>
    <div style="display:flex;flex-direction:column;gap:6px;flex-shrink:0;">
      <a href="${esc(r.url)}" target="_blank" rel="noopener"
        style="font-size:12px;padding:5px 12px;background:#f5f0eb;border:1px solid #d6cbbf;border-radius:5px;color:#374151;text-decoration:none;font-weight:600;white-space:nowrap;">
        View
      </a>
      ${r.is_pdf ? `<button onclick="huntDownload(${JSON.stringify(r.url)}, this)"
        style="font-size:12px;padding:5px 12px;background:#1d4ed8;color:#fff;border:none;border-radius:5px;cursor:pointer;font-weight:600;white-space:nowrap;">
        Download
      </button>` : ''}
      <button onclick="huntSave(${JSON.stringify(esc(r.url))}, ${JSON.stringify(esc(district))}, '', this)"
        style="font-size:12px;padding:5px 12px;background:#241f1c;color:#fff;border:none;border-radius:5px;cursor:pointer;font-weight:600;white-space:nowrap;">
        Save
      </button>
    </div>
  </div>`;
}

async function downloadAllArtemis() {
  if (!adminKey) return;
  const cards = document.querySelectorAll('#art-results-list a[href], #art-results-list button');
  const btn = document.getElementById('art-download-all');
  const results = _artemisResults();
  if (!results.length) return;

  btn.disabled = true;
  const total = results.length;
  let done = 0;

  for (const r of results) {
    if (!r.is_pdf) { done++; continue; }
    btn.textContent = `Downloading ${done + 1}/${total}...`;
    try {
      const resp = await fetch(
        `/api/admin/proxy-pdf?url=${encodeURIComponent(r.url)}`,
        { headers: { 'X-Admin-Key': adminKey } }
      );
      if (resp.ok) {
        const blob = await resp.blob();
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        const cd = resp.headers.get('Content-Disposition') || '';
        const match = cd.match(/filename="([^"]+)"/);
        a.download = match ? match[1] : (r.url.split('/').pop().split('?')[0] || 'document.pdf');
        a.click();
        URL.revokeObjectURL(a.href);
      }
    } catch (e) { /* skip failed downloads */ }
    done++;
    // Small delay between downloads so browser doesn't choke
    await new Promise(resolve => setTimeout(resolve, 500));
  }

  btn.textContent = `Downloaded ${done}/${total}`;
  btn.style.background = '#16a34a';
  btn.disabled = false;
}

function _artemisResults() {
  // Parse results from the last poll data stored on the list element
  const listEl = document.getElementById('art-results-list');
  const cards = listEl.querySelectorAll('div[style*="background:#fff"]');
  const results = [];
  cards.forEach(card => {
    const viewLink = card.querySelector('a[href]');
    const isPdf = !!card.querySelector('button[onclick*="huntDownload"]');
    if (viewLink) {
      results.push({ url: viewLink.href, is_pdf: isPdf });
    }
  });
  return results;
}

// ── Historical Dig ────────────────────────────────────────────────────

const _DIG_DISTRICTS = [
  { district: 'Denver Public Schools',    domain: 'dpsk12.org',                  boarddocs_url: 'https://go.boarddocs.com/co/dpsk12/Board.nsf' },
  { district: 'Jeffco Public Schools',    domain: 'jeffcopublicschools.org',      boarddocs_url: 'https://go.boarddocs.com/co/jeffco/Board.nsf' },
  { district: 'Douglas County SD',        domain: 'dcsdk12.org',                 boarddocs_url: 'https://go.boarddocs.com/co/dcsd/Board.nsf' },
  { district: 'Cherry Creek Schools',     domain: 'cherrycreekschools.org',       boarddocs_url: 'https://go.boarddocs.com/co/chcr/Board.nsf' },
  { district: 'Aurora Public Schools',    domain: 'aurorak12.org',               boarddocs_url: 'https://go.boarddocs.com/co/aps/Board.nsf' },
  { district: 'Adams 12 Five Star',       domain: 'adams12.org',                 boarddocs_url: 'https://go.boarddocs.com/co/adams12/Board.nsf' },
  { district: 'St. Vrain Valley SD',      domain: 'svvsd.org',                   boarddocs_url: 'https://go.boarddocs.com/co/svvsd/Board.nsf' },
  { district: 'Boulder Valley SD',        domain: 'bvsd.org',                    boarddocs_url: 'https://go.boarddocs.com/co/bvsd/Board.nsf' },
  { district: 'Poudre School District',   domain: 'psdschools.org',              boarddocs_url: 'https://go.boarddocs.com/co/psd/Board.nsf' },
  { district: 'Greeley-Evans District 6', domain: 'greeleyschools.org',          boarddocs_url: 'https://go.boarddocs.com/co/greeley/Board.nsf' },
  { district: 'Falcon SD 49',             domain: 'd49.org',                     boarddocs_url: 'https://go.boarddocs.com/co/d49/Board.nsf' },
  { district: 'Colorado Springs SD 11',   domain: 'd11.org',                     boarddocs_url: 'https://go.boarddocs.com/co/d11/Board.nsf' },
  { district: 'Academy SD 20',            domain: 'asd20.org',                   boarddocs_url: 'https://go.boarddocs.com/co/asd20/Board.nsf' },
  { district: 'Mesa County Valley SD 51', domain: 'd51schools.org',              boarddocs_url: 'https://go.boarddocs.com/co/mesa/Board.nsf' },
  { district: 'Brighton SD 27J',          domain: 'sd27j.org',                   boarddocs_url: 'https://go.boarddocs.com/co/sd27j/Board.nsf' },
  { district: 'Pueblo County SD 70',      domain: 'district70.org',              boarddocs_url: 'https://go.boarddocs.com/co/pueblo70/Board.nsf' },
  { district: 'Thompson School District', domain: 'tsd.org',                     boarddocs_url: 'https://go.boarddocs.com/co/tsd/Board.nsf' },
  { district: 'Pueblo City Schools D60',  domain: 'pueblod60.org',               boarddocs_url: 'https://go.boarddocs.com/co/pueblo60/Board.nsf' },
  { district: 'Harrison SD 2',            domain: 'hsd2.org',                    boarddocs_url: 'https://go.boarddocs.com/co/hsd2/Board.nsf' },
  { district: 'Weld RE-4 (Windsor)',      domain: 'weldre4.org',                 boarddocs_url: 'https://go.boarddocs.com/co/wre4/Board.nsf' },
];

// Populate district checkboxes on page load (Historical Dig)
(function () {
  const wrap = document.getElementById('dig-district-list');
  if (!wrap) return;
  _DIG_DISTRICTS.forEach(d => {
    const lbl = document.createElement('label');
    lbl.style.cssText = 'display:flex;align-items:center;gap:7px;cursor:pointer;';
    lbl.innerHTML = `<input type="checkbox" checked data-district='${JSON.stringify(d).replace(/'/g,"&#39;")}' style="width:13px;height:13px;"> ${d.district}`;
    wrap.appendChild(lbl);
  });
})();

// Populate district checkboxes for Bulk Dig Discovery
(function () {
  const wrap = document.getElementById('bd-district-list');
  if (!wrap) return;
  _DIG_DISTRICTS.forEach(d => {
    const lbl = document.createElement('label');
    lbl.style.cssText = 'display:flex;align-items:center;gap:7px;cursor:pointer;font-size:13px;';
    lbl.innerHTML = `<input type="checkbox" checked data-bd-district="${esc(d.district)}" style="width:13px;height:13px;"> ${esc(d.district)}`;
    wrap.appendChild(lbl);
  });
})();

function toggleBulkDigAll() {
  const boxes = document.querySelectorAll('#bd-district-list input[type=checkbox]');
  const allChecked = [...boxes].every(cb => cb.checked);
  boxes.forEach(cb => cb.checked = !allChecked);
  document.getElementById('bd-toggle-btn').textContent = allChecked ? 'Select All' : 'Deselect All';
}

// ── Bulk Dig Discovery ──────────────────────────────────────────────────

let _bdPollTimer = null;
let _bdLastLogLen = 0;
let _bdRenderedDistricts = new Set();

async function triggerBulkDig() {
  if (!adminKey) return;

  const checked = [...document.querySelectorAll('#bd-district-list input[type=checkbox]:checked')];
  if (!checked.length) { alert('Select at least one district'); return; }

  const districts = checked.map(cb => cb.getAttribute('data-bd-district'));
  const yearsBack = document.getElementById('bd-years').value;

  const btn       = document.getElementById('bd-btn');
  const statusEl  = document.getElementById('bd-status');
  const elapsedEl = document.getElementById('bd-elapsed');
  const logWrap   = document.getElementById('bd-log-wrap');
  const logEl     = document.getElementById('bd-log');
  const resultsEl = document.getElementById('bd-results');

  btn.disabled = true;
  btn.textContent = 'Running...';
  document.getElementById('bd-progress-wrap').style.display = 'block';
  document.getElementById('bd-progress-fill').style.width = '0%';
  document.getElementById('bd-progress-fill').style.background = '#241f1c';
  statusEl.textContent = 'Starting Bulk Dig...';
  elapsedEl.textContent = '';
  logWrap.style.display = 'block';
  logEl.textContent = '';
  resultsEl.style.display = 'block';
  resultsEl.innerHTML = '';
  _bdLastLogLen = 0;
  _bdRenderedDistricts = new Set();
  if (_bdPollTimer) clearInterval(_bdPollTimer);

  let jobId;
  try {
    const resp = await fetch('/api/admin/bulk-discover', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify({ districts, years_back: parseInt(yearsBack) }),
    });
    if (resp.status === 403) { showKeyForm('Invalid admin key.'); return; }
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();
    jobId = data.job_id;
  } catch (e) {
    statusEl.textContent = 'Failed to start: ' + esc(e.message);
    btn.disabled = false;
    btn.textContent = 'Run Bulk Dig';
    return;
  }

  _bdPollTimer = setInterval(async () => {
    try {
      const r = await fetch(`/api/admin/bulk-discover/${jobId}`, {
        headers: { 'X-Admin-Key': adminKey },
      });
      if (!r.ok) return;
      const job = await r.json();

      // Progress
      const done = job.districts_done || 0;
      const total = job.districts_total || 1;
      const pct = Math.round((done / total) * 100);
      document.getElementById('bd-progress-fill').style.width = pct + '%';
      elapsedEl.textContent = job.elapsed || '';

      const cur = job.current_district;
      statusEl.textContent = job.status === 'done'
        ? `Complete — ${done} districts scanned`
        : job.status === 'error'
          ? 'Failed: ' + esc(job.error || 'unknown')
          : `${done} / ${total} districts — ${cur ? esc(cur) : 'starting...'}`;

      // Log lines
      const lines = job.log_lines || [];
      if (lines.length > _bdLastLogLen) {
        logEl.textContent += lines.slice(_bdLastLogLen).join('\n') + '\n';
        logEl.scrollTop = logEl.scrollHeight;
        _bdLastLogLen = lines.length;
      }

      // Render new district result blocks
      const rbd = job.results_by_district || {};
      for (const [dname, results] of Object.entries(rbd)) {
        if (_bdRenderedDistricts.has(dname)) continue;
        _bdRenderedDistricts.add(dname);
        _renderBulkDigDistrict(resultsEl, dname, results);
      }

      if (job.status === 'done' || job.status === 'error') {
        clearInterval(_bdPollTimer);
        _bdPollTimer = null;
        btn.disabled = false;
        btn.textContent = 'Run Bulk Dig';

        const fill = document.getElementById('bd-progress-fill');
        fill.style.width = '100%';
        fill.style.background = job.status === 'done' ? '#16a34a' : '#dc2626';
      }
    } catch (_) { /* ignore transient poll errors */ }
  }, 2500);
}

function _renderBulkDigDistrict(container, districtName, results) {
  const count = results.length;
  const bestScore = count > 0 ? Math.max(...results.map(r => r.score || 0)) : 0;

  const section = document.createElement('details');
  section.open = true;
  section.style.cssText = 'margin-bottom:12px;';

  const summary = document.createElement('summary');
  summary.style.cssText = 'font-size:14px;font-weight:600;color:#0f172a;cursor:pointer;padding:8px 12px;background:#f5f0eb;border:1px solid #d6cbbf;border-radius:8px;list-style:none;display:flex;align-items:center;gap:8px;';
  summary.innerHTML = `<span style="flex:1;">${esc(districtName)}</span>` +
    (count > 0
      ? `<span style="font-size:12px;color:#64748b;font-weight:500;">${count} result${count !== 1 ? 's' : ''} · best: ${bestScore}</span>`
      : `<span style="font-size:12px;color:#94a3b8;font-weight:500;font-style:italic;">No salary documents found</span>`);
  section.appendChild(summary);

  if (count > 0) {
    const list = document.createElement('div');
    list.style.cssText = 'display:flex;flex-direction:column;gap:8px;padding:10px 0 0;';
    list.innerHTML = results.map(r => _artResultCard(r, districtName)).join('');
    section.appendChild(list);
  }

  container.appendChild(section);
}

async function startHistoricalDig() {
  if (!adminKey) { alert('Admin key required'); return; }

  const checked = [...document.querySelectorAll('#dig-district-list input[type=checkbox]:checked')];
  if (!checked.length) { alert('Select at least one district'); return; }

  const districts = checked.map(cb => JSON.parse(cb.getAttribute('data-district')));

  const yearSel = document.getElementById('dig-years').value;
  let years;
  if (yearSel === 'all')    years = [2020,2021,2022,2023,2024,2025,2026];
  else if (yearSel === 'recent') years = [2023,2024,2025,2026];
  else years = [parseInt(yearSel)];

  const source = 'both';
  const autoSubmit = document.getElementById('dig-auto-submit').checked;

  const btn = document.getElementById('dig-btn');
  btn.disabled = true;
  btn.textContent = 'Digging…';

  // Show & reset board
  const board = document.getElementById('dig-board');
  const logEl  = document.getElementById('dig-log');
  board.style.display = 'block';
  logEl.textContent = '';
  document.getElementById('dig-pb-fill').style.width = '0%';
  document.getElementById('dig-pb-header').textContent = 'Starting…';
  document.getElementById('dig-pb-elapsed').textContent = '';
  _renderDigRows(districts, null, {}, autoSubmit);

  // Flip log toggle icon when <details> opens/closes
  const details = document.getElementById('dig-log-details');
  const toggleIcon = document.getElementById('dig-log-toggle-icon');
  details.addEventListener('toggle', () => {
    toggleIcon.textContent = details.open ? '▼' : '▶';
  });

  const startedAt = Date.now() / 1000;

  // Elapsed timer
  const elapsedEl = document.getElementById('dig-pb-elapsed');
  const _elapsedTimer = setInterval(() => {
    const s = Math.round(Date.now() / 1000 - startedAt);
    const mm = String(Math.floor(s / 60)).padStart(2, '0');
    const ss = String(s % 60).padStart(2, '0');
    elapsedEl.textContent = mm + ':' + ss;
  }, 1000);

  try {
    const startResp = await fetch('/api/admin/bulk-dig', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify({ districts, years, source, auto_submit: autoSubmit }),
    });
    if (!startResp.ok) throw new Error('HTTP ' + startResp.status);
    const { job_id } = await startResp.json();

    // Poll for progress every 2.5 s
    let lastLogLen = 0;
    await new Promise((resolve, reject) => {
      const poll = setInterval(async () => {
        try {
          const r = await fetch(`/api/admin/bulk-dig/${job_id}`, {
            headers: { 'X-Admin-Key': adminKey },
          });
          if (!r.ok) return;
          const job = await r.json();

          // Append new log lines (raw log inside <details>)
          if (job.log && job.log.length > lastLogLen) {
            logEl.textContent += job.log.slice(lastLogLen).join('\n') + '\n';
            logEl.scrollTop = logEl.scrollHeight;
            lastLogLen = job.log.length;
          }

          // Update progress board on every poll
          _updateDigBoard(job, districts, autoSubmit);

          if (job.status === 'done') {
            clearInterval(poll);
            resolve();
          } else if (job.status === 'error') {
            clearInterval(poll);
            logEl.textContent += `\nERROR: ${job.error}\n`;
            reject(new Error(job.error));
          }
        } catch (_) { /* keep polling */ }
      }, 2500);
    });

    btn.textContent = 'Dig complete ✓';
    btn.style.background = '#16a34a';
  } catch (e) {
    logEl.textContent += `\nFailed: ${e.message}\n`;
    btn.textContent = 'Start Dig';
    btn.disabled = false;
  } finally {
    clearInterval(_elapsedTimer);
  }
}

// Update the visual progress board from a poll response
function _updateDigBoard(job, districts, autoSubmit) {
  const total = job.districts_total || districts.length;
  const done  = job.districts_done || 0;
  const pct   = total > 0 ? Math.round((done / total) * 100) : 0;

  // Progress bar
  document.getElementById('dig-pb-fill').style.width = pct + '%';

  // Header text
  const isDone = job.status === 'done';
  const isErr  = job.status === 'error';
  if (isDone) {
    const total_pdfs = Object.values(job.summary || {}).reduce((s, v) => s + (v.total||0), 0);
    document.getElementById('dig-pb-header').textContent =
      `Dig complete — ${total_pdfs} PDF${total_pdfs !== 1 ? 's' : ''} found across ${total} district${total !== 1 ? 's' : ''}`;
    document.getElementById('dig-pb-fill').style.background = '#16a34a';
  } else if (isErr) {
    document.getElementById('dig-pb-header').textContent = 'Dig failed';
    document.getElementById('dig-pb-fill').style.background = '#dc2626';
  } else {
    document.getElementById('dig-pb-header').textContent =
      `Running — ${done} / ${total} district${total !== 1 ? 's' : ''} complete`;
  }

  _renderDigRows(districts, job.current_district, job.summary || {}, autoSubmit, isDone || isErr);
}

// Render per-district status rows
function _renderDigRows(districts, currentDistrict, summary, autoSubmit, allDone) {
  const container = document.getElementById('dig-pb-districts');
  const rows = districts.map(d => {
    const name = d.district;
    const counts = summary[name];
    const isCurrent = !allDone && currentDistrict === name;
    const isDone = !!counts;

    let icon, iconColor, bg, statusText;
    if (isDone) {
      const total = counts.total || 0;
      icon = '✓'; iconColor = '#16a34a'; bg = '#f0fdf4';
      statusText = total > 0
        ? `${total} PDF${total !== 1 ? 's' : ''}${autoSubmit ? ` · Q: ${counts.queued||0}` : ''}`
        : 'No PDFs found';
    } else if (isCurrent) {
      icon = '◌'; iconColor = '#6b8fa8'; bg = '#f0f4f8';
      statusText = 'Scanning…';
    } else {
      icon = '·'; iconColor = '#cbd5e1'; bg = '#f5f0eb';
      statusText = 'Pending';
    }

    return `<div style="display:flex;align-items:center;gap:10px;padding:7px 10px;background:${bg};border-radius:6px;font-size:12px;">
      <span style="color:${iconColor};font-size:15px;width:16px;text-align:center;flex-shrink:0;line-height:1;">${icon}</span>
      <span style="font-weight:600;color:#241f1c;flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(name)}</span>
      <span style="color:#64748b;white-space:nowrap;font-size:11px;">${statusText}</span>
    </div>`;
  });
  container.innerHTML = rows.join('');
}
