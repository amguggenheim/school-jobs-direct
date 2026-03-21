// ── admin_salary.js ── CBA hunt, salary extraction, grid editing, detail view, lanes, rules, history

// ── Dirty state tracking (Feature 1) ─────────────────────────────────────
let _detailDirty = false;

// ── Double-save guard (Feature 2) ────────────────────────────────────────
let _saveInProgress = false;

// ── Undo stack (Feature 4) ───────────────────────────────────────────────
let _undoStack = [];
const _UNDO_MAX = 50;

function _pushUndo(entry) {
  _undoStack.push(entry);
  if (_undoStack.length > _UNDO_MAX) _undoStack.shift();
  _updateUndoBtn();
}

function _performUndo() {
  if (!_undoStack.length) return;
  const entry = _undoStack.pop();
  if (entry.type === 'cell') {
    const td = entry.td;
    if (td && td.parentElement) {
      td.dataset.amt = entry.oldAmt;
      const span = td.querySelector('.cell-value');
      if (span) span.textContent = entry.oldAmt > 0 ? '$' + entry.oldAmt.toLocaleString() : '—';
      td.className = td.className.replace(/cell-\w+/g, '').trim();
      td.classList.add(entry.oldClass || 'cell-ok');
    }
  } else if (entry.type === 'row-delete') {
    const tbody = document.querySelector('#salary-pivot-container table.salary-pivot tbody');
    if (tbody && entry.html) {
      const temp = document.createElement('tbody');
      temp.innerHTML = entry.html;
      const row = temp.firstElementChild;
      if (row) {
        if (entry.index < tbody.children.length) {
          tbody.insertBefore(row, tbody.children[entry.index]);
        } else {
          tbody.appendChild(row);
        }
      }
    }
  }
  _updateUndoBtn();
}

function _updateUndoBtn() {
  const btn = document.getElementById('undo-btn');
  if (!btn) return;
  btn.textContent = _undoStack.length ? `Undo (${_undoStack.length})` : 'Undo';
  btn.disabled = !_undoStack.length;
}

// Keyboard shortcut: Ctrl+Z / Cmd+Z
document.addEventListener('keydown', function(e) {
  if ((e.ctrlKey || e.metaKey) && e.key === 'z' && !e.shiftKey) {
    // Only undo when detail view is visible and not focused on an input
    const detailView = document.getElementById('salary-detail-view');
    if (detailView && detailView.style.display !== 'none') {
      const tag = (document.activeElement?.tagName || '').toLowerCase();
      if (tag !== 'input' && tag !== 'textarea') {
        e.preventDefault();
        _performUndo();
      }
    }
  }
});

// Warn on unsaved changes when leaving page
window.addEventListener('beforeunload', function(e) {
  if (_detailDirty) {
    e.preventDefault();
    e.returnValue = '';
  }
});

// ── Extraction cancel state ───────────────────────────────────────────────
let _salaryExtractSim = null;    // simulated progress interval
let _salaryExtractPoll = null;   // polling interval
let _cbaExtractAbort = null;     // AbortController for CBA fetch
let _cbaExtractSim = null;       // simulated progress interval

function cancelSalaryExtract() {
  if (_salaryExtractSim) { clearInterval(_salaryExtractSim); _salaryExtractSim = null; }
  if (_salaryExtractPoll) { clearInterval(_salaryExtractPoll); _salaryExtractPoll = null; }
  document.getElementById('extraction-loading').style.display = 'none';
  const btn = document.getElementById('extract-btn');
  if (btn) { btn.disabled = false; btn.textContent = 'Extract with Gemini'; }
  showToast('Extraction cancelled', 'info');
}

function cancelCBAExtract() {
  if (_cbaExtractAbort) { _cbaExtractAbort.abort(); _cbaExtractAbort = null; }
  if (_cbaExtractSim) { clearInterval(_cbaExtractSim); _cbaExtractSim = null; }
  document.getElementById('cba-extract-loading').style.display = 'none';
  const btn = document.getElementById('cba-extract-btn');
  if (btn) { btn.disabled = false; btn.textContent = 'Extract Rules'; }
  showToast('CBA extraction cancelled', 'info');
}

// Toast fallback for admin context (app.js not loaded)
if (typeof showToast === 'undefined') {
  window.showToast = (message, type = 'info') => {
    const prefix = type === 'error' ? '❌ ' : type === 'success' ? '✓ ' : 'ℹ ';
    console.log(prefix + message);
  };
}

// CBA & Schedules — loaded lazily when tab is first opened
let _cbaDistricts = null;
let _cbaSourceUrls = {};  // district_name → [{school_year, source_url}, ...]

async function loadCBATab() {
  tabLoaded.cba = true;
  // Load districts and source URLs in parallel
  await Promise.all([loadCBADistricts(), loadCBASourceUrls()]);
  await searchCBA();
}

async function loadCBASourceUrls() {
  try {
    const resp = await fetch('/api/admin/salary-source-urls?key=' + encodeURIComponent(adminKey));
    if (!resp.ok) return;
    const data = await resp.json();
    _cbaSourceUrls = data.source_urls || {};
  } catch(e) {
    // Non-fatal — cards will just not show direct links
  }
}

async function loadCBADistricts() {
  if (_cbaDistricts) return _cbaDistricts;
  const loadingEl = document.getElementById('cba-loading');
  if (loadingEl) loadingEl.style.display = 'block';
  try {
    const resp = await fetch('/api/districts');
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();
    // /api/districts returns a plain array
    const rows = Array.isArray(data) ? data : (data.districts || []);
    _cbaDistricts = rows.map(d => ({
      name: d.name || d.district_name || '',
      region: d.region || '',
      job_board_url: d.url || '',
    })).filter(d => d.name);
  } catch(e) {
    _cbaDistricts = [];
    const errEl = document.getElementById('cba-error');
    if (errEl) { errEl.textContent = 'Could not load districts: ' + e.message; errEl.style.display = 'block'; }
  } finally {
    if (loadingEl) loadingEl.style.display = 'none';
  }
  return _cbaDistricts;
}

async function searchCBA() {
  const q = (document.getElementById('cba-search-input')?.value || '').trim().toLowerCase();
  const resultsDiv = document.getElementById('cba-results');
  const list = document.getElementById('cba-results-list');
  const empty = document.getElementById('cba-empty');
  const countEl = document.getElementById('cba-count');
  const errEl = document.getElementById('cba-error');
  if (errEl) errEl.style.display = 'none';

  let districts;
  try {
    districts = await loadCBADistricts();
  } catch(e) {
    return;
  }

  const matches = q
    ? districts.filter(d =>
        d.name.toLowerCase().includes(q) ||
        (d.region||'').toLowerCase().includes(q))
    : districts;

  if (matches.length === 0) {
    if (resultsDiv) resultsDiv.style.display = 'none';
    if (empty) empty.style.display = 'block';
    return;
  }

  if (empty) empty.style.display = 'none';
  if (resultsDiv) resultsDiv.style.display = 'block';
  if (countEl) countEl.textContent = matches.length + ' district' + (matches.length === 1 ? '' : 's');

  list.innerHTML = matches.map(d => {
    const nameEnc = encodeURIComponent(d.name);
    const storedDocs = _cbaSourceUrls[d.name] || [];
    // Build direct-link buttons for each stored source URL, most recent first
    const directLinks = storedDocs.slice().sort((a,b) => b.school_year.localeCompare(a.school_year)).map(doc => {
      const url = doc.source_url.startsWith('/api/')
        ? doc.source_url + '?key=' + encodeURIComponent(adminKey)
        : doc.source_url;
      return `<a href="${esc(url)}" target="_blank" rel="noopener"
        style="font-size:12px;padding:4px 10px;background:#f0fdf4;border:1px solid #86efac;border-radius:4px;color:#166534;text-decoration:none;white-space:nowrap;font-weight:600;">
        📄 ${esc(doc.school_year)}
      </a>`;
    }).join('');

    return `
    <div style="background:white;border:1px solid #d6cbbf;border-radius:8px;padding:14px;${storedDocs.length ? 'border-color:#bbf7d0;' : ''}">
      <div style="font-weight:600;color:#332e2a;margin-bottom:2px;font-size:14px;">${esc(d.name)}</div>
      <div style="font-size:12px;color:#888;margin-bottom:10px;">${d.region ? esc(d.region) : '&nbsp;'}</div>
      ${storedDocs.length ? `<div style="margin-bottom:8px;display:flex;flex-wrap:wrap;gap:5px;"><span style="font-size:11px;color:#166534;font-weight:600;align-self:center;">Stored:</span>${directLinks}</div>` : ''}
      <div style="display:flex;flex-wrap:wrap;gap:6px;">
        <a href="https://www.google.com/search?q=${nameEnc}+collective+bargaining+agreement+PDF" target="_blank" rel="noopener"
          style="font-size:12px;padding:4px 10px;background:#f5f0eb;border:1px solid #d6cbbf;border-radius:4px;color:#374151;text-decoration:none;white-space:nowrap;">
          Search CBA
        </a>
        <a href="https://www.google.com/search?q=${nameEnc}+salary+schedule+2025+2026+PDF" target="_blank" rel="noopener"
          style="font-size:12px;padding:4px 10px;background:#f5f0eb;border:1px solid #d6cbbf;border-radius:4px;color:#374151;text-decoration:none;white-space:nowrap;">
          Salary Schedule
        </a>
        <a href="https://www.nctq.org/contract-database/search?searchTerm=${nameEnc}" target="_blank" rel="noopener"
          style="font-size:12px;padding:4px 10px;background:#fefce8;border:1px solid #fef08a;border-radius:4px;color:#92400e;text-decoration:none;white-space:nowrap;font-weight:600;">
          NCTQ
        </a>
        ${d.job_board_url ? `<a href="${esc(d.job_board_url)}" target="_blank" rel="noopener"
          style="font-size:12px;padding:4px 10px;background:#f0f9ff;border:1px solid #bae6fd;border-radius:4px;color:#0369a1;text-decoration:none;white-space:nowrap;">
          Job Board
        </a>` : ''}
      </div>
    </div>`;
  }).join('');
}

// ── Artemis ───────────────────────────────────────────────────────────────

async function huntDownload(url, btn) {
  if (!adminKey) return;
  btn.disabled = true;
  btn.textContent = '…';
  try {
    const resp = await fetch(
      `/api/admin/proxy-pdf?url=${encodeURIComponent(url)}`,
      { headers: { 'X-Admin-Key': adminKey } }
    );
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const blob = await resp.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    // Use Content-Disposition filename if present, else derive from URL
    const cd = resp.headers.get('Content-Disposition') || '';
    const match = cd.match(/filename="([^"]+)"/);
    a.download = match ? match[1] : (url.split('/').pop().split('?')[0] || 'document.pdf');
    a.click();
    URL.revokeObjectURL(a.href);
    btn.textContent = '✓ Done';
    btn.style.background = '#16a34a';
  } catch (e) {
    btn.textContent = '✗ Err';
    btn.disabled = false;
  }
}

async function huntSave(url, district, year, btn) {
  if (!adminKey) return;
  btn.disabled = true;
  btn.textContent = '…';
  try {
    const r = await fetch(
      `/api/admin/salary-wizard/district/${encodeURIComponent(district)}/source-url`,
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
        body: JSON.stringify({ school_year: year, source_url: url }),
      }
    );
    if (!r.ok) throw new Error('HTTP ' + r.status);
    btn.textContent = '✓ Saved';
    btn.style.background = '#16a34a';
    // Refresh the district cards so the new green link appears
    tabLoaded.cba = false;
    await loadCBASourceUrls();
    await searchCBA();
  } catch (e) {
    btn.textContent = '✗ Err';
    btn.disabled = false;
  }
}

// ── Salary Wizard — PDF extraction ───────────────────────────────────────
let _lastExtractionResult = null;

function onPdfFilesChosen(input) {
  const n = input.files.length;
  document.getElementById('pdf-filename').textContent =
    n === 0 ? 'Choose PDF(s)…' : n === 1 ? input.files[0].name : `${n} PDFs selected`;
  document.getElementById('extract-btn').textContent =
    n > 1 ? `Extract ${n} PDFs` : 'Extract with Gemini';
}

// ── CBA Rules Extraction ───────────────────────────────────────────────

let _cbaFormattedNotes = '';   // holds the last formatted notes block

async function extractCBARules() {
  const fileInput = document.getElementById('cba-upload');
  if (!fileInput.files.length) { alert('Choose a CBA PDF first.'); return; }
  if (!adminKey) { alert('Enter your admin key first.'); return; }

  const loadEl = document.getElementById('cba-extract-loading');
  const errEl  = document.getElementById('cba-extract-error');
  const btn    = document.getElementById('cba-extract-btn');
  const resultEl = document.getElementById('cba-extraction-result');

  const statusEl  = document.getElementById('cba-status-text');
  const pctEl     = document.getElementById('cba-pct-text');
  const barEl     = document.getElementById('cba-progress-bar');
  const setProgress = (pct, label) => {
    if (barEl)    barEl.style.width = pct + '%';
    if (pctEl)    pctEl.textContent  = pct + '%';
    if (statusEl) statusEl.textContent = label;
  };

  loadEl.style.display = 'block';
  errEl.style.display  = 'none';
  resultEl.style.display = 'none';
  btn.disabled = true;
  btn.textContent = 'Extracting…';
  setProgress(5, 'Uploading PDF to Gemini…');

  // Simulate progress during Gemini processing (crawls to 85% then waits)
  let _simPct = 5;
  _cbaExtractSim = setInterval(() => {
    if (_simPct < 85) {
      _simPct += _simPct < 30 ? 5 : _simPct < 60 ? 3 : 1;
      const label = _simPct < 20 ? 'Uploading PDF to Gemini…'
                  : _simPct < 50 ? 'PDF uploaded — Gemini processing…'
                  : 'Gemini analysing contract…';
      setProgress(_simPct, label);
    }
  }, 800);

  try {
    _cbaExtractAbort = new AbortController();
    const fd = new FormData();
    fd.append('file', fileInput.files[0]);
    const resp = await fetch('/api/admin/cba-rules-extract', {
      method: 'POST',
      headers: { 'X-Admin-Key': adminKey },
      body: fd,
      signal: _cbaExtractAbort.signal,
    });
    clearInterval(_cbaExtractSim); _cbaExtractSim = null; _cbaExtractAbort = null;
    setProgress(95, 'Parsing results…');
    if (!resp.ok) {
      const msg = await resp.text();
      throw new Error(msg || resp.statusText);
    }
    const data = await resp.json();
    setProgress(100, 'Done');
    _renderCBAResult(data);
  } catch (err) {
    if (_cbaExtractSim) { clearInterval(_cbaExtractSim); _cbaExtractSim = null; }
    _cbaExtractAbort = null;
    if (err.name === 'AbortError') return; // cancelled by user
    setProgress(0, '');
    errEl.innerHTML = 'CBA extraction failed: ' + err.message + ' <button onclick="this.parentElement.style.display=\'none\';extractCBARules()" style="margin-left:8px;padding:3px 12px;font-size:12px;background:#3a5a78;color:#fff;border:none;border-radius:4px;cursor:pointer;">Retry</button>';
    errEl.style.display = 'block';
  } finally {
    loadEl.style.display = 'none';
    btn.disabled = false;
    btn.textContent = 'Extract Rules';
  }
}

function _renderCBAResult(data) {
  const rules = data.rules || {};
  const meta  = data.meta  || {};
  const conf  = data.extraction_confidence || {};

  document.getElementById('cba-result-district').textContent =
    [meta.district, meta.effective_years].filter(Boolean).join(' · ');

  // Build field cards
  const fields = [
    { label: 'Max Entry Credit', key: 'max_entry_experience',
      fmt: r => r.v != null ? `${r.v} years` : null },
    { label: 'Hard-to-Fill Max Entry Credit', key: 'hard_to_fill_max_experience',
      fmt: r => r.v != null ? `${r.v} years` + (r.roles?.length ? ` (${r.roles.join(', ')})` : '') : null },
    { label: 'New Hire Placement', key: 'new_hire_placement',
      fmt: r => {
        const parts = [];
        if (r.max_experience_credited != null) parts.push(`Max ${r.max_experience_credited} yrs credited`);
        if (r.out_of_field_credit_pct != null) parts.push(`Out-of-field: ${r.out_of_field_credit_pct}% credit`);
        if (r.notes) parts.push(r.notes);
        return parts.length ? parts.join(' · ') : null;
      }},
    { label: 'Bilingual/EL Stipend', key: 'bilingual_stipend',
      fmt: r => r.v != null ? `$${Number(r.v).toLocaleString()}/yr` : null },
    { label: "Master's Stipend", key: 'masters_stipend',
      fmt: r => r.v != null ? `$${Number(r.v).toLocaleString()}/yr` : null },
    { label: 'Hard-to-Fill Stipend', key: 'hard_to_fill_stipend',
      fmt: r => r.v != null ? `$${Number(r.v).toLocaleString()}/yr` + (r.roles?.length ? ` (${r.roles.join(', ')})` : '') : null },
    { label: 'Hiring Bonus', key: 'hiring_bonus',
      fmt: r => r.v != null ? `$${Number(r.v).toLocaleString()} (one-time)` : null },
  ];

  const esc2 = s => String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');

  let fieldsHtml = fields.map(f => {
    const r = rules[f.key] || {};
    const val = f.fmt(r);
    if (!val) return '';
    const citation = r.c ? `<div style="font-size:11px;color:#6b5c4d;margin-top:4px;line-height:1.4;font-style:italic;">"${esc2(r.c)}"</div>` : '';
    return `<div style="border:1px solid #d6cbbf;border-radius:6px;padding:8px 10px;background:white;">
      <div style="font-size:11px;font-weight:700;color:#553c9a;text-transform:uppercase;letter-spacing:.4px;margin-bottom:3px;">${f.label}</div>
      <div style="font-size:13px;font-weight:600;color:#2d3748;">${esc2(val)}</div>
      ${citation}
    </div>`;
  }).join('');

  // Longevity bonuses
  const longevity = rules.longevity_bonuses || [];
  if (longevity.length) {
    const rows = longevity.map(b => {
      const recur = b.recurring ? 'recurring' : 'one-time';
      const typ = b.type === 'percent' ? `${b.amount}%` : `$${Number(b.amount).toLocaleString()}`;
      return `<div style="font-size:12px;color:#333;padding:3px 0;">• After ${b.years_threshold} yrs: +${typ}/yr (${recur})${b.c ? ` <span style="color:#6b5c4d;font-style:italic;">"${esc2(b.c)}"</span>` : ''}</div>`;
    }).join('');
    fieldsHtml += `<div style="border:1px solid #d6cbbf;border-radius:6px;padding:8px 10px;background:white;grid-column:1/-1;">
      <div style="font-size:11px;font-weight:700;color:#553c9a;text-transform:uppercase;letter-spacing:.4px;margin-bottom:6px;">Longevity Bonuses</div>
      ${rows}
    </div>`;
  }

  // Other direct stipends
  const others = rules.other_direct_stipends || [];
  if (others.length) {
    const rows = others.map(s => {
      const val2 = s.is_pct ? `${s.v}% of base` : `$${Number(s.v).toLocaleString()}/yr`;
      return `<div style="font-size:12px;color:#333;padding:3px 0;">• ${esc2(s.name)}: +${val2}${s.c ? ` <span style="color:#6b5c4d;font-style:italic;">"${esc2(s.c)}"</span>` : ''}</div>`;
    }).join('');
    fieldsHtml += `<div style="border:1px solid #d6cbbf;border-radius:6px;padding:8px 10px;background:white;grid-column:1/-1;">
      <div style="font-size:11px;font-weight:700;color:#553c9a;text-transform:uppercase;letter-spacing:.4px;margin-bottom:6px;">Other Stipends</div>
      ${rows}
    </div>`;
  }

  if (!fieldsHtml) {
    fieldsHtml = '<div style="color:#6b5c4d;font-size:13px;grid-column:1/-1;">No direct compensation rules found in this document.</div>';
  }

  document.getElementById('cba-result-fields').innerHTML = fieldsHtml;

  // Confidence
  const overall = conf.overall || 'unknown';
  const color = overall === 'high' ? '#276749' : overall === 'medium' ? '#c05621' : '#c53030';
  const missing = (conf.fields_not_found || []).join(', ');
  let confHtml = `<span style="font-size:12px;font-weight:600;color:${color};">Confidence: ${overall}</span>`;
  if (missing) confHtml += `<span style="font-size:12px;color:#6b5c4d;margin-left:12px;">Not found: ${esc2(missing)}</span>`;
  if (conf.concerns) confHtml += `<div style="font-size:12px;color:#c05621;margin-top:4px;">⚠ ${esc2(conf.concerns)}</div>`;
  document.getElementById('cba-result-confidence').innerHTML = confHtml;

  // Formatted notes
  _cbaFormattedNotes = data.formatted_notes || '';
  document.getElementById('cba-formatted-notes').value = _cbaFormattedNotes;

  // Store CBA pdf_key and citations in current rules, refresh source files + notes
  if (data.cba_pdf_key) {
    _currentRules.cba_pdf_key = data.cba_pdf_key;
    _currentRules.rule_citations = data.rule_citations || {};
    renderSourceFiles(_currentRules);
    // Render clickable links from the freshly extracted notes (placement notes not yet updated)
    _renderCbaNotesLinks(_currentRules.cba_pdf_key, _cbaFormattedNotes);
  }

  // Auto-populate longevity textarea from extracted bonuses
  const lonEl = document.getElementById('detail-longevity-notes');
  if (lonEl && longevity.length) {
    lonEl.value = longevity.map(b => {
      const recur = b.recurring === false ? 'one-time' : '/yr';
      const typ = b.type === 'percent' ? `${b.amount}%` : `$${Number(b.amount).toLocaleString()}`;
      return `After ${b.years_threshold} yrs: +${typ}${recur}`;
    }).join('; ');
    lonEl.dispatchEvent(new Event('input'));
  }

  // Auto-populate hard-to-fill max entry from CBA
  const htfMaxCBA = rules.hard_to_fill_max_experience;
  if (htfMaxCBA?.v != null) {
    const htfMaxEl = document.getElementById('detail-rules-htf-max-entry');
    if (htfMaxEl) { htfMaxEl.value = htfMaxCBA.v; _currentRules.hard_to_fill_max_experience = htfMaxCBA.v; }
  }

  // Auto-populate further incentives textarea from CBA
  const fiNotes = rules.further_incentives_notes;
  if (fiNotes) {
    const fiEl = document.getElementById('detail-further-incentives-notes');
    if (fiEl) { fiEl.value = fiNotes; _currentRules.further_incentives_notes = fiNotes; }
  }

  document.getElementById('cba-extraction-result').style.display = 'block';
  document.getElementById('cba-extraction-result').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function _copyCBAToNotes() {
  const notesText = document.getElementById('cba-formatted-notes')?.value || _cbaFormattedNotes;
  const notesEl = document.getElementById('rules-notes') || document.getElementById('detail-rules-notes');
  if (!notesEl) return;
  notesEl.value = notesText;
  // Fire oninput so _currentRules.notes stays in sync in detail view
  notesEl.dispatchEvent(new Event('input'));
  notesEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  notesEl.focus();
}

// ── end CBA Rules Extraction ───────────────────────────────────────────

// ── Manual PDF delete ──────────────────────────────────────────────────

async function _deleteSourcePdf() {
  if (!confirm('Remove the attached salary schedule PDF?')) return;
  if (!_currentRules) return;
  _currentRules.source_url = '';
  renderSourceFiles(_currentRules);
  if (_currentDistrict && _currentSchoolYear) {
    await fetch(`/api/admin/salary-wizard/district/${encodeURIComponent(_currentDistrict)}/source-url`, {
      method: 'PATCH',
      headers: { 'X-Admin-Key': adminKey, 'Content-Type': 'application/json' },
      body: JSON.stringify({ school_year: _currentSchoolYear, source_url: '' }),
    });
  }
}

async function _deleteCbaPdf() {
  if (!confirm('Remove the attached CBA PDF?')) return;
  if (!_currentRules) return;
  _currentRules.cba_pdf_key = '';
  renderSourceFiles(_currentRules);
  _detailDirty = true;
}

// ── Manual PDF attach (topbar 📎 buttons) ──────────────────────────────

async function _attachSourcePdf(input) {
  const file = input.files[0];
  if (!file) return;
  input.value = '';
  try {
    const fd = new FormData();
    fd.append('file', file);
    const resp = await fetch('/api/admin/salary-wizard/store-pdf', {
      method: 'POST', headers: { 'X-Admin-Key': adminKey }, body: fd,
    });
    if (!resp.ok) { const d = await resp.json(); throw new Error(d.detail); }
    const data = await resp.json();
    if (_currentRules) _currentRules.source_url = data.url;
    renderSourceFiles(_currentRules);
    // Persist to DB immediately
    if (_currentDistrict && _currentSchoolYear) {
      await fetch(`/api/admin/salary-wizard/district/${encodeURIComponent(_currentDistrict)}/source-url`, {
        method: 'PATCH',
        headers: { 'X-Admin-Key': adminKey, 'Content-Type': 'application/json' },
        body: JSON.stringify({ source_url: data.url, school_year: _currentSchoolYear }),
      });
    }
    showToast('📄 Salary schedule attached', 'success');
  } catch(e) {
    showToast('Attach failed: ' + e.message, 'error');
  }
}

async function _attachCbaPdf(input) {
  const file = input.files[0];
  if (!file) return;
  input.value = '';
  try {
    const fd = new FormData();
    fd.append('file', file);
    const resp = await fetch('/api/admin/cba/store-pdf', {
      method: 'POST', headers: { 'X-Admin-Key': adminKey }, body: fd,
    });
    if (!resp.ok) { const d = await resp.json(); throw new Error(d.detail); }
    const data = await resp.json();
    if (_currentRules) {
      _currentRules.cba_pdf_key = data.cba_pdf_key;
      renderSourceFiles(_currentRules);
      _renderCbaNotesLinks(_currentRules.cba_pdf_key, _currentRules.notes || '');
      // Persist only the rules (no schedule rebuild needed)
      if (_currentDistrict) {
        const domRules = _readDetailRulesFromDOM();
        const merged = { ..._currentRules, ...domRules };
        await fetch(`/api/admin/salary-wizard/district/${encodeURIComponent(_currentDistrict)}/rules`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
          body: JSON.stringify({ rules: merged, school_year: _currentSchoolYear }),
        });
      }
    }
    showToast('📋 CBA attached', 'success');
  } catch(e) {
    showToast('Attach failed: ' + e.message, 'error');
  }
}

// ── end manual PDF attach ──────────────────────────────────────────────

async function extractSalaryPDF() {
  const fileInput = document.getElementById('pdf-upload');
  if (!fileInput.files.length) {
    alert('Choose a PDF file first.');
    return;
  }

  // Single file — detailed review flow
  const extractBtn = document.getElementById('extract-btn');
  const loading = document.getElementById('extraction-loading');
  const result = document.getElementById('extraction-result');
  const errBox = document.getElementById('extraction-error');

  extractBtn.disabled = true;
  loading.style.display = 'block';
  result.style.display = 'none';
  errBox.style.display = 'none';
  _lastExtractionResult = null;

  const statusEl = document.getElementById('extraction-status-text');
  const pctEl    = document.getElementById('extraction-pct-text');
  const barEl    = document.getElementById('extraction-progress-bar');
  const setProgress = (pct, label) => {
    if (barEl)    barEl.style.width = pct + '%';
    if (pctEl)    pctEl.textContent  = pct + '%';
    if (statusEl) statusEl.textContent = label;
  };

  setProgress(5, 'Uploading PDF to Gemini…');
  let _simPct = 5;
  _salaryExtractSim = setInterval(() => {
    if (_simPct < 85) {
      _simPct += _simPct < 30 ? 5 : _simPct < 60 ? 3 : 1;
      const label = _simPct < 20 ? 'Uploading PDF to Gemini…'
                  : _simPct < 50 ? 'PDF uploaded — Gemini processing…'
                  : 'Gemini extracting salary grid…';
      setProgress(_simPct, label);
    }
  }, 800);

  try {
    // Submit job — returns immediately with a job_id
    const formData = new FormData();
    formData.append('file', fileInput.files[0]);
    const submitResp = await fetch('/api/admin/salary-wizard', {
      method: 'POST',
      headers: { 'X-Admin-Key': adminKey },
      body: formData,
    });
    if (submitResp.status === 403) { showKeyForm('Invalid admin key.'); return; }
    if (!submitResp.ok) {
      const err = await submitResp.json().catch(() => ({ detail: 'HTTP ' + submitResp.status }));
      throw new Error(err.detail || 'HTTP ' + submitResp.status);
    }
    const { job_id } = await submitResp.json();

    // Poll until done
    const data = await new Promise((resolve, reject) => {
      _salaryExtractPoll = setInterval(async () => {
        try {
          const r = await fetch(`/api/admin/salary-wizard/job/${job_id}`, {
            headers: { 'X-Admin-Key': adminKey },
          });
          if (!r.ok) return;
          const job = await r.json();
          if (job.status === 'done') { clearInterval(_salaryExtractPoll); _salaryExtractPoll = null; resolve(job.result); }
          else if (job.status === 'error') { clearInterval(_salaryExtractPoll); _salaryExtractPoll = null; reject(new Error(job.error || 'Extraction failed')); }
          else if (job.status === 'interrupted') { clearInterval(_salaryExtractPoll); _salaryExtractPoll = null; reject(new Error('Extraction interrupted by server restart. Please re-upload the PDF.')); }
        } catch (_) { /* keep polling */ }
      }, 2500);
    });

    clearInterval(_salaryExtractSim); _salaryExtractSim = null;
    setProgress(100, 'Done!');
    _lastExtractionResult = data;
    setTimeout(() => { loading.style.display = 'none'; renderExtractionResult(data); }, 300);
  } catch (e) {
    if (_salaryExtractSim) { clearInterval(_salaryExtractSim); _salaryExtractSim = null; }
    loading.style.display = 'none';
    errBox.style.display = 'block';
    errBox.innerHTML = e.message + ' <button onclick="this.parentElement.style.display=\'none\';extractSalaryPDF()" style="margin-left:8px;padding:3px 12px;font-size:12px;background:#3a5a78;color:#fff;border:none;border-radius:4px;cursor:pointer;">Retry</button>';
  } finally {
    extractBtn.disabled = false;
  }
}

function renderExtractionResult(data) {
  const result = document.getElementById('extraction-result');
  const audit = data.audit || {};
  const stats = audit.stats || {};

  // Audit box
  const auditBox = document.getElementById('extraction-audit-box');
  const statsLine = stats.total_rows
    ? `${stats.total_rows} rows · ${(stats.lanes||[]).length} lanes (${(stats.lanes||[]).join(', ')}) · exp 0–${stats.max_experience} · $${Math.round(stats.min_salary/1000)}k–$${Math.round(stats.max_salary/1000)}k · ${stats.completeness_pct}% complete`
    : 'No rows extracted';

  const ISSUE_HINTS = {
    'outside $35k': 'Gemini may have misread a number — check the preview table for obviously wrong values and re-upload if needed.',
    'decreases': 'A higher step is paying less than a lower step — likely a misread cell. Find the row in the preview and consider re-uploading.',
    'complete': 'Some lane/step combinations are missing. This is OK if the district doesn\'t publish all lanes. Check the preview — if a whole lane is missing, the PDF page may not have been read.',
    'No rows': 'Gemini found no salary data. Make sure the PDF actually contains a salary grid (not just a summary). Try re-uploading.',
  };

  if (audit.status === 'OK') {
    auditBox.innerHTML = `<div class="alert-box blue">
      <strong>✓ Audit passed</strong> — ${statsLine}
    </div>`;
  } else {
    const issueList = (audit.issues || []).map(issue => {
      const hint = Object.entries(ISSUE_HINTS).find(([k]) => issue.includes(k));
      return `<li style="margin-bottom:8px;">
        <strong>${esc(issue)}</strong>
        ${hint ? `<div style="color:#666;font-size:12px;margin-top:3px;">→ ${hint[1]}</div>` : ''}
      </li>`;
    }).join('');
    auditBox.innerHTML = `<div class="alert-box orange">
      <strong>⚠ Needs Review</strong> — ${statsLine}
      <ul style="margin-top:8px;padding-left:20px;font-size:13px;">${issueList}</ul>
      <div style="margin-top:10px;font-size:12px;color:#92400e;border-top:1px solid #fcd34d;padding-top:8px;">
        Import is blocked to protect existing data. Fix the issues above and re-upload, or use "Force Import" if you're sure the data is correct.
      </div>
    </div>`;
  }

  document.getElementById('extraction-district').value = data.district_name || '';
  const allYears = data.all_years || [];
  const yearLabel = allYears.length > 1
    ? `${data.school_year || ''} (multi-year CBA: ${allYears.join(', ')})`
    : (data.school_year || '');
  document.getElementById('extraction-year').textContent = yearLabel;

  // Extraction flags — source PDF link + metadata
  const flags = data.extraction_flags || {};
  const pages = flags.salary_table_pages || [];
  const pdfKey = data.pdf_key || '';
  // adminKey is from outer scope (sessionStorage); used for PDF links below
  const flagParts = [];
  if (flags.employee_classification) flagParts.push(`<span style="color:#276749;font-weight:600;">${esc(flags.employee_classification)}</span>`);
  if (flags.document_status && flags.document_status !== 'Unknown') flagParts.push(esc(flags.document_status));
  if (flags.effective_date) flagParts.push(`Effective: ${esc(flags.effective_date)}`);
  if (flags.confidence && flags.confidence !== 'high') flagParts.push(`<span style="color:#b45309;">Confidence: ${esc(flags.confidence)}</span>`);
  if (flags.concerns) flagParts.push(`<span style="color:#92400e;">⚠ ${esc(flags.concerns)}</span>`);
  let pdfLinkHtml = '';
  if (pdfKey && adminKey) {
    const basePdfUrl = `/api/admin/salary-wizard/pdf/${pdfKey}?key=${encodeURIComponent(adminKey)}`;
    if (pages.length > 0) {
      const pageLabel = pages.length === 1 ? `page ${pages[0]}` : `pages ${pages[0]}–${pages[pages.length-1]}`;
      pdfLinkHtml = `<a href="${basePdfUrl}#page=${pages[0]}" target="_blank" style="display:inline-flex;align-items:center;gap:5px;padding:4px 10px;background:#f4f6ee;border:1px solid #90cdf4;border-radius:4px;color:#3a5a78;font-size:12px;font-weight:600;text-decoration:none;margin-top:6px;">
        📄 View source PDF — salary table on ${pageLabel}
      </a>`;
    } else {
      pdfLinkHtml = `<a href="${basePdfUrl}" target="_blank" style="display:inline-flex;align-items:center;gap:5px;padding:4px 10px;background:#f4f6ee;border:1px solid #90cdf4;border-radius:4px;color:#3a5a78;font-size:12px;font-weight:600;text-decoration:none;margin-top:6px;">
        📄 View source PDF
      </a>`;
    }
  }
  const flagsEl = document.getElementById('extraction-flags');
  if (flagsEl) {
    flagsEl.innerHTML = (flagParts.length ? `<div style="font-size:12.5px;color:#555;margin-bottom:4px;">${flagParts.join(' · ')}</div>` : '') + pdfLinkHtml;
  }

  // Schedule rows — 2 rows per unique lane so every lane (incl. DOC) appears in preview
  const schedule = data.schedule || [];
  const lanePreviewMap = new Map();
  for (const r of schedule) {
    const lane = r.education_lane;
    if (!lanePreviewMap.has(lane)) lanePreviewMap.set(lane, []);
    if (lanePreviewMap.get(lane).length < 2) lanePreviewMap.get(lane).push(r);
  }
  const preview = [...lanePreviewMap.values()].flat();
  document.getElementById('extraction-rows').innerHTML = preview.map(r => `<tr>
    <td>${r.experience_years}</td>
    <td>${esc(r.education_lane)}</td>
    <td>$${Number(r.salary_amount).toLocaleString()}</td>
  </tr>`).join('') + (schedule.length > preview.length ? `<tr><td colspan="3" style="text-align:center;color:#888;font-size:13px;">… and ${schedule.length - preview.length} more rows (${schedule.length} total · ${lanePreviewMap.size} lanes)</td></tr>` : '');

  // Rules — clear fields (rules entered manually, not auto-extracted)
  _populateRulesFields({});
  // Keep edit panel open by default
  document.getElementById('rules-edit-panel').style.display = 'block';
  document.getElementById('rules-toggle-icon').textContent = '▾ close';

  // Import button: always enabled — live re-audit on server will gate bad data
  const importBtn = document.getElementById('import-btn');
  importBtn.disabled = false;
  importBtn.textContent = 'Import to Database';
  importBtn.style.background = audit.status === 'OK' ? '#276749' : '#b45309';
  importBtn.title = audit.status === 'OK'
    ? 'Data passed audit — safe to import'
    : `Audit has ${(audit.issues||[]).length} issue(s) — you will be asked to document a reason`;

  result.style.display = 'block';
}

function _populateRulesFields(rules) {
  // Summary line
  const rulesParts = [];
  if (rules.max_entry_experience != null) rulesParts.push(`Max entry credit: ${rules.max_entry_experience} yrs`);
  const stipends = rules.stipends || {};
  Object.entries(stipends).forEach(([k, v]) => {
    if (v) {
      const label = k.endsWith('_pct')
        ? `${k.replace(/_pct$/, '').toUpperCase()} stipend: ${Number(v)}% of base`
        : `${k.toUpperCase()} stipend: $${Number(v).toLocaleString()}`;
      rulesParts.push(label);
    }
  });
  if (rules.notes) rulesParts.push(rules.notes);
  document.getElementById('extraction-rules').textContent = rulesParts.join(' · ') || '—';

  // Editable fields
  const maxEl = document.getElementById('rules-max-entry');
  if (maxEl) maxEl.value = rules.max_entry_experience != null ? rules.max_entry_experience : '';
  const notesEl = document.getElementById('rules-notes');
  if (notesEl) notesEl.value = rules.notes || '';

  // Stipend rows
  const list = document.getElementById('stipends-list');
  list.innerHTML = '';
  Object.entries(stipends).forEach(([k, v]) => {
    if (v) _addStipendRow(k, v);
  });
}

function _addStipendRow(name = '', amount = '') {
  const list = document.getElementById('stipends-list');
  const idx = list.children.length;
  const div = document.createElement('div');
  div.style.cssText = 'display:flex;gap:6px;align-items:center;';
  div.innerHTML = `
    <input class="stipend-key" type="text" value="${esc(String(name))}" placeholder="e.g. NBCT, bilingual, doctorate"
      style="flex:1;padding:3px 6px;border:1px solid #cbd5e0;border-radius:4px;font-size:12px;">
    <span style="color:#6b5c4d;font-size:12px;">$</span>
    <input class="stipend-val" type="number" min="0" value="${esc(String(amount))}" placeholder="amount"
      style="width:90px;padding:3px 6px;border:1px solid #cbd5e0;border-radius:4px;font-size:12px;">
    <button onclick="this.parentElement.remove()" style="padding:2px 7px;font-size:12px;background:#fff5f5;color:#c53030;border:1px solid #fed7d7;border-radius:4px;cursor:pointer;">✕</button>
  `;
  list.appendChild(div);
}

function _toggleRulesEdit() {
  const panel = document.getElementById('rules-edit-panel');
  const icon = document.getElementById('rules-toggle-icon');
  const open = panel.style.display !== 'none';
  panel.style.display = open ? 'none' : 'block';
  icon.textContent = open ? '▸ edit' : '▾ close';
}

function _readEditedRules() {
  const maxVal = document.getElementById('rules-max-entry')?.value.trim();
  const notes = document.getElementById('rules-notes')?.value.trim() || '';
  const stipends = {};
  document.querySelectorAll('#stipends-list > div').forEach(row => {
    const k = row.querySelector('.stipend-key')?.value.trim().toLowerCase().replace(/\s+/g, '_');
    const v = parseInt(row.querySelector('.stipend-val')?.value || '', 10);
    if (k && !isNaN(v) && v > 0) stipends[k] = v;
  });
  return {
    max_entry_experience: maxVal !== '' && maxVal != null ? parseInt(maxVal, 10) : null,
    stipends,
    notes,
  };
}

async function importSalaryData() {
  if (!_lastExtractionResult) return;
  const importBtn = document.getElementById('import-btn');

  const payload = { ..._lastExtractionResult };
  const nameOverride = (document.getElementById('extraction-district')?.value || '').trim();
  const finalDistrict = nameOverride && nameOverride !== _lastExtractionResult.district_name
    ? nameOverride
    : _lastExtractionResult.district_name;
  const finalYear = payload.school_year || '';

  // Check if this district+year already exists before importing
  if (finalDistrict && finalYear) {
    try {
      const checkResp = await fetch(
        `/api/admin/salary-wizard/district/${encodeURIComponent(finalDistrict)}?school_year=${encodeURIComponent(finalYear)}`,
        { headers: { 'X-Admin-Key': adminKey } },
      );
      if (checkResp.ok) {
        const existing = await checkResp.json();
        if (existing.schedule && existing.schedule.length > 0) {
          if (!window.confirm(
            `"${finalDistrict}" already has a ${finalYear} schedule (${existing.schedule.length} rows).\n\n` +
            `Click OK to replace it, or Cancel to abort.`
          )) return;
        }
      }
    } catch (_) { /* network error — proceed anyway */ }
  }

  importBtn.disabled = true;
  importBtn.textContent = 'Importing…';

  if (nameOverride && nameOverride !== _lastExtractionResult.district_name) {
    payload.district_name_override = nameOverride;
  }
  // Merge any manually edited rules (stipends, max entry, notes) into the payload
  const editedRules = _readEditedRules();
  payload.rules = { ...(payload.rules || {}), ...editedRules };
  // Auto-link the uploaded PDF as source_url so it's always traceable
  if (payload.pdf_key && !payload.rules.source_url) {
    payload.rules.source_url = `/api/admin/salary-wizard/pdf/${payload.pdf_key}`;
  }

  try {
    const resp = await fetch('/api/admin/salary-wizard/import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify(payload),
    });
    if (resp.status === 403) { showKeyForm('Invalid admin key.'); return; }
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ detail: 'HTTP ' + resp.status }));
      throw new Error(err.detail || 'HTTP ' + resp.status);
    }
    const data = await resp.json();
    const issues = data.audit_issues || [];
    const success = !issues.length;
    importBtn.textContent = `✓ Imported ${data.imported} rows`;
    importBtn.style.background = success ? '#276749' : '#b45309';
    if (issues.length) {
      importBtn.textContent += ` (${issues.length} warning${issues.length > 1 ? 's' : ''})`;
      importBtn.title = issues.join('\n');
    }
    // Highlight the extraction result card
    const resultCard = document.getElementById('extraction-result');
    if (resultCard) {
      resultCard.style.background = success ? '#f0fff4' : '#fffbeb';
      resultCard.style.borderLeft = `4px solid ${success ? '#38a169' : '#d97706'}`;
      resultCard.style.borderRadius = '6px';
      resultCard.style.padding = '12px';
    }
    // Refresh source files section if a PDF was imported
    if (payload.pdf_key) {
      if (_currentRules) _currentRules.source_url = `/api/admin/salary-wizard/pdf/${payload.pdf_key}`;
      renderSourceFiles(_currentRules || {});
    }
    // Refresh coverage table and open the salary detail view so the user
    // can immediately verify the imported data
    tabLoaded.salary = false;
    loadSalary(true);
    const importedDistrict = data.district_name || payload.district_name_override || payload.district_name || '';
    const importedYear = data.school_year || payload.school_year || '';
    // Clear extraction state so old results don't linger
    _lastExtractionResult = null;
    document.getElementById('extraction-result').style.display = 'none';
    document.getElementById('pdf-upload').value = '';
    document.getElementById('pdf-filename').textContent = 'Choose PDF(s)…';

    if (importedDistrict) {
      switchTab('salary');
      setTimeout(() => openSalaryDetail(importedDistrict, importedYear), 400);
    }
  } catch (e) {
    importBtn.disabled = false;
    importBtn.textContent = 'Import to Database';
    alert('Import failed: ' + e.message);
  }
}

// ── Salary Data tab ───────────────────────────────────────────────────────
async function loadSalary(force) {
  if (!adminKey) return;
  if (tabLoaded.salary && !force) return;
  tabLoaded.salary = true;

  const err = document.getElementById('salary-error');
  const loading = document.getElementById('salary-loading');
  const content = document.getElementById('salary-content');
  err.style.display = 'none';
  loading.style.display = 'block';
  content.style.display = 'none';

  try {
    const resp = await fetch('/api/admin/salary-coverage', { headers: { 'X-Admin-Key': adminKey } });
    if (resp.status === 403) { showKeyForm('Invalid admin key.'); return; }
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();

    loading.style.display = 'none';
    content.style.display = 'block';
    renderSalary(data);
    window._salaryLoaded = true;
    if (!_aliasesLoaded) _loadAliases();
  } catch (e) {
    loading.style.display = 'none';
    err.style.display = 'block';
    err.textContent = e.message;
    tabLoaded.salary = false;
    window._salaryLoaded = false;
  }
}

// ── Salary table sort state ───────────────────────────────────────────────
let _lastSalaryData = null;
let _salarySortCol = 'updated_at';
let _salarySortDir = 'desc';
let _activeSalarySubtab = 'staged';
let _archiveFolders = [];       // known folder names
let _collapsedFolders = {};     // folder name → true/false

function renderSalary(data) {
  _lastSalaryData = data;
  _archiveFolders = data.archive_folders || [];

  const allDistricts = [...(data.districts || [])].sort((a, b) => {
    let av = a[_salarySortCol], bv = b[_salarySortCol];
    if (_salarySortCol === 'updated_at') {
      av = av ? new Date(av.replace(' MT', '')) : new Date(0);
      bv = bv ? new Date(bv.replace(' MT', '')) : new Date(0);
    }
    if (av == null) av = _salarySortDir === 'asc' ? Infinity : -Infinity;
    if (bv == null) bv = _salarySortDir === 'asc' ? Infinity : -Infinity;
    if (av < bv) return _salarySortDir === 'asc' ? -1 : 1;
    if (av > bv) return _salarySortDir === 'asc' ? 1 : -1;
    return 0;
  });

  const staged   = allDistricts.filter(d => d.status === 'staged');
  const active   = allDistricts.filter(d => d.status === 'active' || !d.status);
  const archived = allDistricts.filter(d => d.status === 'archived');
  const trashed  = allDistricts.filter(d => d.status === 'trashed');

  // Stats
  const totalRows = allDistricts.reduce((s, d) => s + (d.row_count || 0), 0);
  const issueCount = allDistricts.filter(d => d.audit_status !== 'OK').length;
  document.getElementById('salary-stats-grid').innerHTML = `
    <div class="stat-card">
      <div class="stat-label">Districts with Data</div>
      <div class="stat-value">${data.district_count || 0}</div>
    </div>
    <div class="stat-card" style="${staged.length ? 'border-color:#fbbf24;' : ''}">
      <div class="stat-label">Staged</div>
      <div class="stat-value">${staged.length}</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">Production</div>
      <div class="stat-value">${active.length}</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">Archived</div>
      <div class="stat-value">${archived.length}</div>
    </div>
    ${trashed.length ? `<div class="stat-card" style="border-color:#c53030;">
      <div class="stat-label">Trash</div>
      <div class="stat-value">${trashed.length}</div>
    </div>` : ''}`;

  // Update sub-tab counts
  const cs = document.getElementById('subtab-count-staged');
  const ca = document.getElementById('subtab-count-active');
  const cr = document.getElementById('subtab-count-archived');
  if (cs) cs.textContent = staged.length ? `(${staged.length})` : '';
  if (ca) ca.textContent = active.length ? `(${active.length})` : '';
  if (cr) cr.textContent = archived.length ? `(${archived.length})` : '';
  const ct = document.getElementById('subtab-count-trashed');
  if (ct) ct.textContent = trashed.length ? `(${trashed.length})` : '';

  // Render each sub-panel
  _renderSalaryTable('salary-staged-body', staged, 'staged');
  _renderSalaryTable('salary-active-body', active, 'active');
  _renderArchiveTree(archived);
  _renderTrash(trashed);
}

function _renderSalaryTable(containerId, districts, status) {
  const el = document.getElementById(containerId);
  if (!el) return;

  if (!districts.length) {
    el.innerHTML = `<p style="color:#888;font-size:13px;padding:12px;">No ${status === 'staged' ? 'staged' : status === 'active' ? 'production' : 'archived'} data.</p>`;
    return;
  }

  const rows = districts.map(d => _buildDraggableRow(d)).join('');
  el.innerHTML = `
    <div style="overflow-x:auto;-webkit-overflow-scrolling:touch;">
    <table style="min-width:640px;">
      <thead><tr>
        ${_salaryTh('district_name','District')}
        ${_salaryTh('school_year','Year')}
        ${_salaryTh('row_count','Rows')}
        ${_salaryTh('lane_count','Lanes')}
        ${_salaryTh('max_experience','Max Exp')}
        ${_salaryTh('max_entry_experience','Max Entry')}
        ${_salaryTh('min_salary','Salary Range')}
        ${_salaryTh('is_non_union','Type')}
        ${_salaryTh('audit_status','Audit')}
        ${_salaryTh('updated_at','Updated')}
        <th></th>
      </tr></thead>
      <tbody>${rows}</tbody>
    </table>
    </div>`;
}

function _buildDraggableRow(d) {
  const salRange = d.min_salary && d.max_salary
    ? `$${Math.round(d.min_salary / 1000)}k – $${Math.round(d.max_salary / 1000)}k`
    : '–';
  const maxExp = d.max_experience != null ? d.max_experience + ' yrs' : '–';
  const maxEntry = d.max_entry_experience != null ? d.max_entry_experience : '–';
  const typeBadge = d.has_rules
    ? (d.is_non_union
      ? '<span class="badge" style="background:#f5f3ff;color:#6b21a8;border:1px solid #c4b5fd;">Non-Union</span>'
      : '<span class="badge" style="background:#ebf8ff;color:#2b6cb0;border:1px solid #90cdf4;">Union</span>')
    : '<span class="badge badge-gray">–</span>';
  const cbaBadge = d.no_cba
    ? '<span class="badge" style="background:#fffbeb;color:#92400e;border:1px solid #fde68a;font-size:10px;">No CBA</span>'
    : '';
  const rulesBadge = typeBadge + (cbaBadge ? ' ' + cbaBadge : '');

  let auditBadge;
  if (d.audit_cleared_at) {
    auditBadge = '<span class="badge badge-green" title="Manually cleared">✓ Cleared</span>';
  } else if (d.audit_status === 'OK') {
    auditBadge = '<span class="badge badge-green">OK</span>';
  } else {
    const n = (d.audit_issues || []).length;
    auditBadge = `<span class="badge badge-orange">⚠ ${n} Issue${n !== 1 ? 's' : ''}</span>`;
  }

  const distNameJs = esc(d.district_name).replace(/'/g, "\\'");
  const yearJs = esc(d.school_year || '').replace(/'/g, "\\'");
  const isClean = d.audit_status === 'OK' || !!d.audit_cleared_at;
  const rowStyle = isClean
    ? 'border-left:3px solid #48bb78;background:#f0fdf4;'
    : '';

  const dragData = JSON.stringify({district_name: d.district_name, school_year: d.school_year, status: d.status || 'active'});
  return `<tr class="salary-drag-row" style="${rowStyle}"
    draggable="true"
    ondragstart="_onRowDragStart(event, this)"
    ondragend="_onRowDragEnd(event, this)"
    data-drag='${esc(dragData)}'
    onclick="openSalaryDetail('${distNameJs}', '${yearJs}')" title="Drag to move · Click to open">
    <td><strong>${esc(d.district_name)}</strong></td>
    <td><span>${esc(d.school_year)}</span> <button style="font-size:11px;padding:2px 6px;cursor:pointer;" onclick="event.stopPropagation(); _openChangeYearModal('${distNameJs}', '${yearJs}')">✎</button></td>
    <td>${d.row_count}</td>
    <td>${d.lane_count}</td>
    <td>${maxExp}</td>
    <td>${maxEntry}</td>
    <td>${salRange}</td>
    <td>${rulesBadge}</td>
    <td>${auditBadge}</td>
    <td style="font-size:11px;color:#6b5c4d;white-space:nowrap;">${esc(d.updated_at || '—')}</td>
    <td style="white-space:nowrap;">
      <select onchange="_moveRow(this,'${distNameJs}','${yearJs}')" onclick="event.stopPropagation()" style="font-size:11px;padding:2px 4px;border:1px solid #d6cbbf;border-radius:4px;background:#fff;color:#56493c;cursor:pointer;">
        <option value="">Move…</option>
        <option value="staged">Staged</option>
        <option value="active">Production</option>
        <option value="archived">Archive…</option>
        <option value="trashed">Trash</option>
      </select>
    </td>
  </tr>`;
}

function _renderArchiveTree(archived) {
  // Sort all archived items chronologically (newest first)
  const chronoSort = (a, b) => (b.school_year || '').localeCompare(a.school_year || '');

  // Unfiled items (no archive_folder)
  const unfiled = archived.filter(d => !d.archive_folder).sort(chronoSort);
  _renderSalaryTable('salary-archived-unfiled-body', unfiled, 'archived');

  // Folder sections
  const container = document.getElementById('archive-folders-container');
  if (!container) return;

  // Collect all known folders (from data + user-created)
  const dataFolders = [...new Set(archived.filter(d => d.archive_folder).map(d => d.archive_folder))];
  const allFolders = [...new Set([..._archiveFolders, ...dataFolders])].sort();

  container.innerHTML = allFolders.map(folder => {
    const folderItems = archived.filter(d => d.archive_folder === folder).sort(chronoSort);
    const collapsed = _collapsedFolders[folder] ? 'collapsed' : '';
    const folderId = 'archive-folder-' + folder.replace(/[^a-zA-Z0-9]/g, '_');
    return `
      <div class="archive-folder-section">
        <div class="archive-folder-header ${collapsed}" onclick="_toggleArchiveFolder('${esc(folder)}', this)">
          <span class="folder-icon">▾</span>
          <span style="font-weight:600;font-size:13px;">${esc(folder)}</span>
          <span style="font-size:11px;color:#888;margin-left:4px;">(${folderItems.length})</span>
          <div style="margin-left:auto;display:flex;gap:4px;">
            <button onclick="event.stopPropagation();_renameArchiveFolder('${esc(folder)}')" style="background:none;border:none;font-size:11px;color:#3a5a78;cursor:pointer;padding:2px 6px;" title="Rename folder">✏️</button>
            <button onclick="event.stopPropagation();_deleteArchiveFolder('${esc(folder)}')" style="background:none;border:none;font-size:11px;color:#c53030;cursor:pointer;padding:2px 6px;" title="Delete folder">✕</button>
          </div>
        </div>
        <div id="${folderId}" class="archive-folder-body salary-subtab-drop ${collapsed}" data-status="archived" data-folder="${esc(folder)}"
          ondragover="_onSubtabDragOver(event)" ondragleave="_onSubtabDragLeave(event)" ondrop="_onSubtabDrop(event)">
          ${folderItems.length ? '' : '<p style="color:#888;font-size:12px;padding:8px;">Empty — drag items here</p>'}
          ${folderItems.map(d => `<div style="overflow-x:auto;"><table style="min-width:640px;margin:0;"><tbody>${_buildDraggableRow(d)}</tbody></table></div>`).join('')}
        </div>
      </div>`;
  }).join('');
}

function _salaryTh(col, label) {
  const _si = (_salarySortCol !== col)
    ? '<span style="color:#cbd5e0;margin-left:3px;">⇅</span>'
    : (_salarySortDir === 'asc'
      ? '<span style="color:#4299e1;margin-left:3px;">▲</span>'
      : '<span style="color:#4299e1;margin-left:3px;">▼</span>');
  return `<th style="cursor:pointer;user-select:none;white-space:nowrap;" onclick="sortSalaryTable('${col}')">${label}${_si}</th>`;
}

function sortSalaryTable(col) {
  if (_salarySortCol === col) {
    _salarySortDir = _salarySortDir === 'asc' ? 'desc' : 'asc';
  } else {
    _salarySortCol = col;
    _salarySortDir = col === 'updated_at' ? 'desc' : 'asc';
  }
  if (_lastSalaryData) renderSalary(_lastSalaryData);
}

// ── Sub-tab switching ─────────────────────────────────────────────────────
function switchSalarySubtab(name) {
  _activeSalarySubtab = name;
  document.querySelectorAll('.salary-subtab').forEach(b => b.classList.toggle('active', b.dataset.subtab === name));
  document.querySelectorAll('.salary-subpanel').forEach(p => p.style.display = 'none');
  const panel = document.getElementById('salary-subpanel-' + name);
  if (panel) panel.style.display = '';
}

// ── Drag-and-drop ─────────────────────────────────────────────────────────
let _dragScrollInterval = null;
let _isDraggingRow = false;

async function _moveRow(select, district, year) {
  const status = select.value;
  if (!status) return;
  select.value = ''; // reset dropdown

  let folder = '';
  if (status === 'archived') {
    folder = await _pickArchiveFolderInline(district);
    if (folder === null) return; // cancelled
  }

  try {
    const resp = await fetch(
      `/api/admin/salary-wizard/district/${encodeURIComponent(district)}/status`,
      { method: 'PATCH',
        headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
        body: JSON.stringify({ status, school_year: year, archive_folder: folder }) }
    );
    if (!resp.ok) { const d = await resp.json().catch(() => ({})); throw new Error(d.detail || resp.status); }
    if (_lastSalaryData) {
      const dist = _lastSalaryData.districts.find(
        d => d.district_name === district && d.school_year === year
      );
      if (dist) { dist.status = status; dist.archive_folder = folder; }
      renderSalary(_lastSalaryData);
    }
  } catch(err) { alert('Move failed: ' + err.message); }
}

function _pickArchiveFolderInline(districtName) {
  return new Promise(resolve => {
    // Build folder list from current data
    const folders = [...new Set([
      ..._archiveFolders,
      ...(_lastSalaryData?.districts || []).filter(d => d.archive_folder).map(d => d.archive_folder),
    ])].sort();

    const overlay = document.createElement('div');
    overlay.style.cssText = 'position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,0.3);z-index:1000;display:flex;align-items:center;justify-content:center;';

    const box = document.createElement('div');
    box.style.cssText = 'background:#fff;border-radius:10px;padding:20px;min-width:320px;max-width:400px;box-shadow:0 8px 30px rgba(0,0,0,0.2);font-family:Newsreader,Georgia,serif;';

    let html = `<div style="font-size:15px;font-weight:600;color:#3a5a78;margin-bottom:12px;">Archive Folder</div>`;
    html += `<input id="_folder-input" type="text" placeholder="Type folder name…" list="_folder-list" style="width:100%;padding:8px 10px;border:1px solid #d6cbbf;border-radius:6px;font-size:14px;font-family:Newsreader,Georgia,serif;margin-bottom:8px;">`;
    html += `<datalist id="_folder-list">${folders.map(f => `<option value="${f}">`).join('')}</datalist>`;

    if (folders.length) {
      html += `<div style="display:flex;flex-wrap:wrap;gap:4px;margin-bottom:12px;">`;
      for (const f of folders) {
        html += `<button onclick="document.getElementById('_folder-input').value='${f.replace(/'/g, "\\'")}'" style="padding:3px 10px;font-size:12px;background:#f5f0eb;color:#56493c;border:1px solid #d6cbbf;border-radius:4px;cursor:pointer;">${f}</button>`;
      }
      html += `</div>`;
    }

    html += `<div style="display:flex;gap:8px;justify-content:flex-end;">
      <button id="_folder-cancel" style="padding:6px 16px;font-size:13px;background:#f5f0eb;color:#56493c;border:1px solid #d6cbbf;border-radius:6px;cursor:pointer;">Cancel</button>
      <button id="_folder-ok" style="padding:6px 16px;font-size:13px;background:#3a5a78;color:#fff;border:none;border-radius:6px;cursor:pointer;font-weight:600;">Move to Archive</button>
    </div>`;

    box.innerHTML = html;
    overlay.appendChild(box);
    document.body.appendChild(overlay);

    const input = document.getElementById('_folder-input');
    input.focus();
    // Default to district name
    input.value = districtName || '';

    document.getElementById('_folder-ok').onclick = () => {
      const val = input.value.trim();
      overlay.remove();
      resolve(val);
    };
    document.getElementById('_folder-cancel').onclick = () => {
      overlay.remove();
      resolve(null);
    };
    input.onkeydown = e => {
      if (e.key === 'Enter') document.getElementById('_folder-ok').click();
      if (e.key === 'Escape') document.getElementById('_folder-cancel').click();
    };
    overlay.onclick = e => { if (e.target === overlay) { overlay.remove(); resolve(null); } };
  });
}

function _onRowDragStart(e, row) {
  _isDraggingRow = true;
  row.classList.add('dragging');
  e.dataTransfer.effectAllowed = 'move';
  e.dataTransfer.setData('text/plain', row.dataset.drag);

  // Page-level auto-scroll while dragging
  _dragScrollInterval = setInterval(() => {
    if (!_isDraggingRow) return;
    const y = _lastDragY;
    const edge = 80;
    const speed = 18;
    if (y < edge) {
      window.scrollBy(0, -speed);
    } else if (y > window.innerHeight - edge) {
      window.scrollBy(0, speed);
    }
  }, 16);

  // Enable tab switching on hover during drag
  document.querySelectorAll('.salary-subtab').forEach(tab => {
    tab.addEventListener('dragover', _onTabDragOver);
    tab.addEventListener('dragleave', _onTabDragLeave);
    tab.addEventListener('drop', _onTabDrop);
  });
}

let _lastDragY = 0;
document.addEventListener('dragover', e => {
  _lastDragY = e.clientY;
  if (_isDraggingRow) e.preventDefault(); // required for drop to work anywhere on page
});

function _onRowDragEnd(e, row) {
  _isDraggingRow = false;
  row.classList.remove('dragging');
  if (_dragScrollInterval) { clearInterval(_dragScrollInterval); _dragScrollInterval = null; }
  document.querySelectorAll('.salary-subtab').forEach(tab => {
    tab.removeEventListener('dragover', _onTabDragOver);
    tab.removeEventListener('dragleave', _onTabDragLeave);
    tab.removeEventListener('drop', _onTabDrop);
    tab.classList.remove('drag-target');
  });
}

// Tab header becomes a drop target — switch tab on hover, drop changes status
function _onTabDragOver(e) {
  e.preventDefault();
  e.dataTransfer.dropEffect = 'move';
  e.currentTarget.classList.add('drag-target');
  // Auto-switch to this tab after a brief hover
  const tabName = e.currentTarget.dataset.subtab;
  if (tabName && _activeSalarySubtab !== tabName) {
    if (!e.currentTarget._switchTimer) {
      e.currentTarget._switchTimer = setTimeout(() => { switchSalarySubtab(tabName); }, 400);
    }
  }
}
function _onTabDragLeave(e) {
  e.currentTarget.classList.remove('drag-target');
  if (e.currentTarget._switchTimer) { clearTimeout(e.currentTarget._switchTimer); e.currentTarget._switchTimer = null; }
}
function _onTabDrop(e) {
  e.preventDefault();
  e.currentTarget.style.outline = '';
  e.currentTarget.style.background = '';
  if (e.currentTarget._switchTimer) { clearTimeout(e.currentTarget._switchTimer); e.currentTarget._switchTimer = null; }
  if (typeof userRole !== 'undefined' && userRole === 'guest') { alert('Admin access required to move districts.'); return; }
  const tabName = e.currentTarget.dataset.subtab;
  if (!tabName) return;
  // Map tab name to status
  const statusMap = { staged: 'staged', active: 'active', archived: 'archived', trashed: 'trashed' };
  const targetStatus = statusMap[tabName];
  if (!targetStatus) return;
  let payload;
  try { payload = JSON.parse(e.dataTransfer.getData('text/plain')); } catch { return; }
  if (payload.status === targetStatus) return;
  fetch(`/api/admin/salary-wizard/district/${encodeURIComponent(payload.district_name)}/status`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
    body: JSON.stringify({ status: targetStatus, school_year: payload.school_year, archive_folder: '' }),
  }).then(r => {
    if (!r.ok) return;
    // Update local data and re-render instantly (no server round-trip)
    if (_lastSalaryData) {
      const dist = _lastSalaryData.districts.find(
        d => d.district_name === payload.district_name && d.school_year === payload.school_year
      );
      if (dist) { dist.status = targetStatus; dist.archive_folder = ''; }
      renderSalary(_lastSalaryData);
    }
    switchSalarySubtab(tabName);
  });
}

function _onSubtabDragOver(e) {
  e.preventDefault();
  e.dataTransfer.dropEffect = 'move';
  e.currentTarget.classList.add('drag-over');
}
function _onSubtabDragLeave(e) {
  e.currentTarget.classList.remove('drag-over');
  if (_dragScrollInterval) clearInterval(_dragScrollInterval);
  _dragScrollInterval = null;
}
async function _onSubtabDrop(e) {
  e.preventDefault();
  e.currentTarget.classList.remove('drag-over');
  if (typeof userRole !== 'undefined' && userRole === 'guest') { alert('Admin access required to move districts.'); return; }
  let payload;
  try { payload = JSON.parse(e.dataTransfer.getData('text/plain')); } catch { return; }

  const targetStatus = e.currentTarget.dataset.status;
  const targetFolder = e.currentTarget.dataset.folder || '';

  if (!targetStatus) return;
  // No-op if same status and same folder
  if (payload.status === targetStatus && (targetStatus !== 'archived' || targetFolder === '')) return;

  try {
    const resp = await fetch(
      `/api/admin/salary-wizard/district/${encodeURIComponent(payload.district_name)}/status`,
      { method: 'PATCH',
        headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
        body: JSON.stringify({ status: targetStatus, school_year: payload.school_year, archive_folder: targetFolder }) }
    );
    if (!resp.ok) { const d = await resp.json().catch(() => ({})); throw new Error(d.detail || resp.status); }

    // Update local data and re-render
    if (_lastSalaryData) {
      const dist = _lastSalaryData.districts.find(
        d => d.district_name === payload.district_name && d.school_year === payload.school_year
      );
      if (dist) {
        dist.status = targetStatus;
        dist.archive_folder = targetFolder;
      }
      renderSalary(_lastSalaryData);
    }
    // Switch to target subtab so user sees the result
    switchSalarySubtab(targetStatus);
  } catch(err) {
    alert('Failed to move: ' + err.message);
  }
}

// Also allow dropping on the sub-tab buttons themselves
document.addEventListener('DOMContentLoaded', () => {
  document.querySelectorAll('.salary-subtab').forEach(btn => {
    btn.addEventListener('dragover', e => { e.preventDefault(); e.dataTransfer.dropEffect = 'move'; btn.classList.add('active'); });
    btn.addEventListener('dragleave', () => { btn.classList.toggle('active', btn.dataset.subtab === _activeSalarySubtab); });
    btn.addEventListener('drop', async e => {
      e.preventDefault();
      btn.classList.toggle('active', btn.dataset.subtab === _activeSalarySubtab);
      let payload;
      try { payload = JSON.parse(e.dataTransfer.getData('text/plain')); } catch { return; }
      const targetStatus = btn.dataset.subtab;
      if (!targetStatus || payload.status === targetStatus) return;

      // For archive, prompt for folder
      let folder = '';
      if (targetStatus === 'archived') {
        folder = await _pickArchiveFolder();
        if (folder === null) return; // cancelled
      }

      try {
        const resp = await fetch(
          `/api/admin/salary-wizard/district/${encodeURIComponent(payload.district_name)}/status`,
          { method: 'PATCH',
            headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
            body: JSON.stringify({ status: targetStatus, school_year: payload.school_year, archive_folder: folder }) }
        );
        if (!resp.ok) { const d = await resp.json().catch(() => ({})); throw new Error(d.detail || resp.status); }
        if (_lastSalaryData) {
          const dist = _lastSalaryData.districts.find(
            d => d.district_name === payload.district_name && d.school_year === payload.school_year
          );
          if (dist) { dist.status = targetStatus; dist.archive_folder = folder; }
          renderSalary(_lastSalaryData);
        }
        switchSalarySubtab(targetStatus);
      } catch(err) { alert('Failed to move: ' + err.message); }
    });
  });
});

// ── Archive folder management ─────────────────────────────────────────────
function _createArchiveFolder() {
  const name = prompt('Folder name (e.g., "CCSD", "DPS"):');
  if (!name || !name.trim()) return;
  const folderName = name.trim();
  if (!_archiveFolders.includes(folderName)) {
    _archiveFolders.push(folderName);
    _archiveFolders.sort();
  }
  if (_lastSalaryData) {
    if (!_lastSalaryData.archive_folders) _lastSalaryData.archive_folders = [];
    if (!_lastSalaryData.archive_folders.includes(folderName)) _lastSalaryData.archive_folders.push(folderName);
    renderSalary(_lastSalaryData);
  }
  switchSalarySubtab('archived');
}

function _renameArchiveFolder(oldName) {
  const newName = prompt(`Rename folder "${oldName}" to:`, oldName);
  if (!newName || !newName.trim() || newName.trim() === oldName) return;
  const cleanNewName = newName.trim();

  if (_lastSalaryData) {
    // Update all items with old folder name to new folder name
    const itemsToUpdate = _lastSalaryData.districts.filter(d => d.status === 'archived' && d.archive_folder === oldName);
    itemsToUpdate.forEach(d => { d.archive_folder = cleanNewName; });

    // Update folder list
    const idx = _archiveFolders.indexOf(oldName);
    if (idx >= 0) _archiveFolders[idx] = cleanNewName;
    _archiveFolders.sort();
    if (_lastSalaryData.archive_folders) {
      const idx2 = _lastSalaryData.archive_folders.indexOf(oldName);
      if (idx2 >= 0) _lastSalaryData.archive_folders[idx2] = cleanNewName;
    }

    // Persist all changes
    itemsToUpdate.forEach(d => {
      fetch(`/api/admin/salary-wizard/district/${encodeURIComponent(d.district_name)}/status`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
        body: JSON.stringify({ status: 'archived', school_year: d.school_year, archive_folder: cleanNewName })
      }).catch(() => {});
    });

    // Also update collapsed state
    if (_collapsedFolders[oldName] !== undefined) {
      _collapsedFolders[cleanNewName] = _collapsedFolders[oldName];
      delete _collapsedFolders[oldName];
    }

    renderSalary(_lastSalaryData);
  }
}

function _deleteArchiveFolder(folder) {
  if (!confirm(`Delete folder "${folder}"? Items inside will become unfiled.`)) return;
  // Move all items in this folder to unfiled
  if (_lastSalaryData) {
    _lastSalaryData.districts.forEach(d => {
      if (d.archive_folder === folder) d.archive_folder = '';
    });
    _archiveFolders = _archiveFolders.filter(f => f !== folder);
    _lastSalaryData.archive_folders = _archiveFolders;
    // Persist unfiling for each item
    const toUnfile = (_lastSalaryData.districts || []).filter(d => d.status === 'archived' && d.archive_folder === '');
    // Fire-and-forget status updates to remove folder assignment
    toUnfile.forEach(d => {
      fetch(`/api/admin/salary-wizard/district/${encodeURIComponent(d.district_name)}/status`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
        body: JSON.stringify({ status: 'archived', school_year: d.school_year, archive_folder: '' })
      }).catch(() => {});
    });
    renderSalary(_lastSalaryData);
  }
}

function _toggleArchiveFolder(folder, headerEl) {
  _collapsedFolders[folder] = !_collapsedFolders[folder];
  headerEl.classList.toggle('collapsed');
  const bodyId = 'archive-folder-' + folder.replace(/[^a-zA-Z0-9]/g, '_');
  const body = document.getElementById(bodyId);
  if (body) body.classList.toggle('collapsed');
}

async function _pickArchiveFolder() {
  // If there are existing folders, show a prompt with choices
  if (_archiveFolders.length) {
    const choices = _archiveFolders.map((f, i) => `${i + 1}. ${f}`).join('\n');
    const input = prompt(`Pick a folder (enter number) or type a new name:\n${choices}\n\nOr leave empty for Unfiled:`);
    if (input === null) return null; // cancelled
    if (input.trim() === '') return '';
    const idx = parseInt(input.trim(), 10);
    if (!isNaN(idx) && idx >= 1 && idx <= _archiveFolders.length) return _archiveFolders[idx - 1];
    // New folder name
    const newName = input.trim();
    if (!_archiveFolders.includes(newName)) {
      _archiveFolders.push(newName);
      _archiveFolders.sort();
    }
    return newName;
  }
  // No folders yet
  const input = prompt('Archive folder name (e.g., "CCSD") or leave empty for Unfiled:');
  if (input === null) return null;
  if (input.trim() === '') return '';
  const newName = input.trim();
  if (!_archiveFolders.includes(newName)) {
    _archiveFolders.push(newName);
    _archiveFolders.sort();
  }
  return newName;
}

// ── Visual Salary Auditor ─────────────────────────────────────────────────
let _currentDistrict = '';
let _currentSchoolYear = '';
let _currentRules = {};
let _currentLanes = [];
let _currentExperiences = [];

async function openSalaryDetail(districtName, schoolYear = '', { pushState = true } = {}) {
  // If navigating to a different district while dirty, confirm discard
  if (_detailDirty && (districtName !== _currentDistrict || schoolYear !== _currentSchoolYear)) {
    if (!confirm('You have unsaved changes. Discard?')) return;
  }
  _currentDistrict = districtName;
  _currentSchoolYear = schoolYear;
  _detailDirty = false;
  _undoStack = [];
  _updateUndoBtn();
  document.getElementById('salary-coverage-view').style.display = 'none';
  document.getElementById('salary-detail-view').style.display = 'block';
  document.getElementById('detail-district-name').textContent = districtName;

  // Update URL so this view can be bookmarked / shared
  if (pushState) {
    const hash = '#d=' + encodeURIComponent(districtName) + (schoolYear ? '&y=' + encodeURIComponent(schoolYear) : '');
    window.history.pushState({ district: districtName, schoolYear }, '', hash);
  }
  document.getElementById('detail-school-year').textContent = '';
  document.getElementById('detail-audit-summary').innerHTML = '';
  document.getElementById('detail-error').style.display = 'none';
  document.getElementById('salary-pivot-container').innerHTML = '<div class="loading">Loading grid…</div>';
  document.getElementById('detail-rules').innerHTML = '<div class="loading">Loading rules…</div>';
  document.getElementById('detail-history').innerHTML = '<div class="loading">Loading history…</div>';

  try {
    const hdrs = { 'X-Admin-Key': adminKey };
    const yearParam = schoolYear ? '?school_year=' + encodeURIComponent(schoolYear) : '';
    const [detailResp, histResp] = await Promise.all([
      fetch(`/api/admin/salary-wizard/district/${encodeURIComponent(districtName)}${yearParam}`, { headers: hdrs }),
      fetch(`/api/admin/salary-history/${encodeURIComponent(districtName)}${yearParam}`, { headers: hdrs }),
    ]);

    if (detailResp.status === 403 || histResp.status === 403) { showKeyForm('Session expired'); return; }
    if (!detailResp.ok) {
      const ct = detailResp.headers.get('content-type') || '';
      if (ct.includes('application/json')) {
        const d = await detailResp.json();
        throw new Error(d.detail || 'HTTP ' + detailResp.status);
      }
      throw new Error('HTTP ' + detailResp.status);
    }

    const detail = await detailResp.json();
    const histData = histResp.ok ? await histResp.json() : { snapshots: [] };

    _currentSchoolYear = detail.school_year || '';
    _currentRules = detail.rules || {};
    const isLatestYear = !detail.max_school_year || _currentSchoolYear === detail.max_school_year;
    document.getElementById('detail-school-year').textContent = _currentSchoolYear ? '(' + _currentSchoolYear + ')' : '';
    _updateClearAuditBtn(!!(detail.audit_cleared_at));

    renderAuditSummary(detail.audit_summary);
    renderPivotTable(detail);
    _renderProCompNote();
    renderDetailRules(detail.rules);
    // Set district name color based on non-union status
    const districtNameEl = document.getElementById('detail-district-name');
    if (districtNameEl && _currentRules.is_non_union) {
      districtNameEl.style.color = '#49a365';
    }
    renderSourceFiles(_currentRules);
    renderHistoryList(histData.snapshots || []);
    _renderCbaNotesLinks(_currentRules.cba_pdf_key, _currentRules.notes || '');
    // Reset dirty flag AFTER all rendering — oninput handlers fire during render
    _detailDirty = false;
  } catch(e) {
    document.getElementById('salary-pivot-container').innerHTML = '';
    document.getElementById('detail-rules').innerHTML = '';
    document.getElementById('detail-history').innerHTML = '';
    const errEl = document.getElementById('detail-error');
    errEl.textContent = 'Failed to load: ' + e.message;
    errEl.style.display = 'block';
  }
}

function _startRename() {
  const nameEl = document.getElementById('detail-district-name');
  const editor = document.getElementById('rename-editor');
  const input = document.getElementById('rename-input');
  const btn = document.getElementById('rename-district-btn');
  input.value = _currentDistrict;
  nameEl.style.display = 'none';
  document.getElementById('detail-school-year').style.display = 'none';
  btn.style.display = 'none';
  editor.style.display = 'flex';
  input.focus();
  input.select();
}

function _cancelRename() {
  document.getElementById('detail-district-name').style.display = '';
  document.getElementById('detail-school-year').style.display = '';
  document.getElementById('rename-district-btn').style.display = '';
  document.getElementById('rename-editor').style.display = 'none';
}

async function _confirmRename() {
  const newName = document.getElementById('rename-input').value.trim();
  if (!newName || newName === _currentDistrict) { _cancelRename(); return; }
  const errEl = document.getElementById('detail-error');
  errEl.style.display = 'none';
  try {
    const resp = await fetch('/api/admin/salary-wizard/rename-district', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify({ old_name: _currentDistrict, new_name: newName }),
    });
    if (resp.status === 403) { showKeyForm('Session expired'); return; }
    if (!resp.ok) { const d = await resp.json(); throw new Error(d.detail || 'HTTP ' + resp.status); }
    // Reload the detail view under the new name
    tabLoaded.salary = false;
    window._salaryLoaded = false;
    loadSalary(true);
    openSalaryDetail(newName);
  } catch(e) {
    _cancelRename();
    errEl.textContent = 'Rename failed: ' + e.message;
    errEl.style.display = 'block';
  }
}

function closeSalaryDetail() {
  if (_detailDirty && !confirm('You have unsaved changes. Discard?')) return;
  _detailDirty = false;
  _undoStack = [];
  _updateUndoBtn();
  document.getElementById('salary-detail-view').style.display = 'none';
  document.getElementById('salary-coverage-view').style.display = 'block';
  // Restore the salary tab hash (district is no longer in the URL)
  window.history.pushState(null, '', window.location.pathname + window.location.search + '#salary');
}

// Handle browser back/forward: if state has a district, reopen it
window.addEventListener('popstate', (e) => {
  if (e.state && e.state.district) {
    openSalaryDetail(e.state.district, e.state.schoolYear || '', { pushState: false });
  } else {
    document.getElementById('salary-detail-view').style.display = 'none';
    document.getElementById('salary-coverage-view').style.display = 'block';
  }
});

function renderAuditSummary(summary) {
  if (!summary) { document.getElementById('detail-audit-summary').innerHTML = ''; return; }
  const { error_count, warning_count, verified_count, status } = summary;
  let html = '';
  if (status === 'OK') {
    html = `<div style="background:#f0fdf4;border:2px solid #86efac;border-radius:8px;padding:14px 18px;display:flex;align-items:center;gap:12px;color:#15803d;font-weight:700;font-size:15px;width:100%;box-sizing:border-box;">
      <span style="font-size:22px;line-height:1;">✅</span>
      <span>Schedule is clean — all cells passed validation</span>
    </div>`;
  } else {
    if (error_count > 0) html += `<div class="audit-chip audit-chip-error">● ${error_count} Error${error_count !== 1 ? 's' : ''}</div>`;
    if (warning_count > 0) html += `<div class="audit-chip audit-chip-warn">◐ ${warning_count} Warning${warning_count !== 1 ? 's' : ''}</div>`;
  }
  if (verified_count > 0) html += `<div class="audit-chip audit-chip-verified">✓ ${verified_count} Verified</div>`;
  document.getElementById('detail-audit-summary').innerHTML = html;
}

function _renderProCompNote() {
  const existing = document.getElementById('procomp-note');
  if (existing) existing.remove();

  const isDPS = _currentDistrict && _currentDistrict.toLowerCase().includes('denver');
  const year = parseInt((_currentSchoolYear || '').split('-')[0], 10);
  if (!isDPS || !year || year > 2018) return;

  const note = document.createElement('div');
  note.id = 'procomp-note';
  note.style.cssText = 'margin-top:12px;padding:14px 18px;background:#faf8f5;border:1px solid #d6cbbf;border-radius:8px;font-size:12px;color:#56493c;line-height:1.6;';
  note.innerHTML = `<strong style="color:#3a5a78;">Note on DPS ProComp-Era Schedules (2006\u20132019):</strong> This schedule reflects initial base salary placement only. During this period, DPS operated a performance-based compensation system called ProComp in which teachers could earn additional base-building salary increases of approximately $1,600/year through professional development units (~$800), satisfactory evaluation (~$400), and student learning objectives (~$400). These incentives were cumulative and permanently added to base salary each year they were earned, meaning a teacher\u2019s actual base salary could significantly exceed their schedule placement over time. Variable incentives for hard-to-serve schools, hard-to-staff assignments, and teacher leadership roles were paid separately and are not reflected here. Beginning in 2019\u201320, DPS replaced this system with a unified Step and Grade schedule where the posted salary is the complete base salary.`;
  // Insert after the grid's parent section, not inside the scroll wrapper
  const pivotContainer = document.getElementById('salary-pivot-container');
  const gridSection = pivotContainer?.closest('.section');
  if (gridSection) gridSection.parentNode.insertBefore(note, gridSection.nextSibling);
}

function renderPivotTable(data) {
  const { schedule, lanes, experiences, district_name } = data;
  _currentLanes = lanes;
  _currentExperiences = experiences;

  // Build (exp, lane) → row lookup
  const grid = {};
  for (const row of schedule) {
    if (!grid[row.experience_years]) grid[row.experience_years] = {};
    grid[row.experience_years][row.education_lane] = row;
  }

  let html = '<table class="salary-pivot"><thead><tr>';
  html += '<th class="step-col">Step</th>';
  for (const lane of lanes) {
    const laneJs = esc(lane).replace(/'/g, "\\'");
    html += `<th data-lanes="${esc(lane)}" draggable="true" ondragstart="_colDragStart(event,this)" ondragover="_colDragOver(event,this)" ondragleave="_colDragLeave(this)" ondrop="_colDrop(event,this)" ondragend="_colDragEnd(this)" title="Double-click to manage lane tags · Drag to reorder columns" ondblclick="startLaneRename(this,'${laneJs}')" style="cursor:grab;"><span class="lane-badge-wrap" style="display:inline-flex;gap:3px;flex-wrap:wrap;justify-content:center;">${_renderLaneBadges(lane)}</span><button onclick="event.stopPropagation();startLaneRename(this.closest('th'),'${laneJs}')" style="display:block;margin:2px auto 0;background:none;border:none;cursor:pointer;font-size:10px;color:#90cdf4;padding:0;" title="Edit lane">✎</button></th>`;
  }
  html += '</tr></thead><tbody>';

  for (const exp of experiences) {
    html += `<tr><td class="step-label"><button class="row-del-btn" title="Delete row" onclick="_deleteRow(this)">✕</button>${exp}</td>`;
    for (const lane of lanes) {
      const row = grid[exp]?.[lane];
      if (!row) {
        html += `<td class="cell-missing" data-exp="${exp}" data-lane="${esc(lane)}" data-amt="0" onclick="startCellEdit(this)"><div class="cell-inner"><span class="cell-value">—</span></div></td>`;
        continue;
      }
      const v = row.validation || { status: 'ok', type: null, msg: null };
      let cellClass = 'cell-ok';
      if (v.status === 'error') cellClass = 'cell-error';
      else if (v.status === 'warning') cellClass = 'cell-warning';
      else if (v.status === 'verified') cellClass = 'cell-verified';

      const tip = v.msg ? ` data-tip="${esc(v.msg)}"` : '';
      const verifyLabel = v.status === 'verified' ? 'Unverify' : '✓';
      const verifyTitle = v.status === 'verified' ? 'Remove verification' : 'Mark as verified';
      const showVerify = v.status === 'error' || v.status === 'warning' || v.status === 'verified';
      const verifyBtn = showVerify
        ? `<button class="cell-verify-btn" title="${verifyTitle}"
             onclick="event.stopPropagation();handleCellVerify(this,'${esc(district_name)}','${esc(lane)}',${exp},'${v.status}')">${verifyLabel}</button>`
        : '';

      html += `<td class="${cellClass}"${tip}
                data-exp="${exp}" data-lane="${esc(lane)}" data-amt="${row.salary_amount}"
                onclick="startCellEdit(this)">
                <div class="cell-inner">
                  <span class="cell-value">$${row.salary_amount.toLocaleString()}</span>
                  ${verifyBtn}
                </div>
              </td>`;
    }
    html += '</tr>';
  }

  html += '</tbody></table>';
  document.getElementById('salary-pivot-container').innerHTML = html;

  // Render "Add Row" form beneath the grid
  _renderAddRowForm(lanes);
}

// ── Column drag-to-reorder ────────────────────────────────────────────────
let _dragColIdx = null;

function _colDragStart(e, th) {
  _dragColIdx = Array.from(th.parentElement.children).indexOf(th);
  e.dataTransfer.effectAllowed = 'move';
  th.style.opacity = '0.45';
}

function _colDragOver(e, th) {
  e.preventDefault();
  e.dataTransfer.dropEffect = 'move';
  th.style.background = '#f4f6ee';
  th.style.outline = '2px dashed #90cdf4';
}

function _colDragLeave(th) {
  th.style.background = '';
  th.style.outline = '';
}

function _colDrop(e, th) {
  e.preventDefault();
  th.style.background = '';
  th.style.outline = '';
  const toIdx = Array.from(th.parentElement.children).indexOf(th);
  if (_dragColIdx === null || _dragColIdx === toIdx) return;
  _moveColumn(_dragColIdx, toIdx);
  _dragColIdx = null;
}

function _colDragEnd(th) {
  th.style.opacity = '';
  document.querySelectorAll('#salary-pivot-container thead th').forEach(t => {
    t.style.background = '';
    t.style.outline = '';
  });
}

function _moveColumn(fromIdx, toIdx) {
  const table = document.querySelector('#salary-pivot-container table.salary-pivot');
  if (!table) return;
  const headerRow = table.querySelector('thead tr');
  const ths = Array.from(headerRow.children);
  const fromTh = ths[fromIdx];
  const toTh   = ths[toIdx];
  if (fromIdx < toIdx) headerRow.insertBefore(fromTh, toTh.nextSibling);
  else                 headerRow.insertBefore(fromTh, toTh);
  for (const tr of table.querySelectorAll('tbody tr')) {
    const cells  = Array.from(tr.children);
    const fromTd = cells[fromIdx];
    const toTd   = cells[toIdx];
    if (fromIdx < toIdx) tr.insertBefore(fromTd, toTd.nextSibling);
    else                 tr.insertBefore(fromTd, toTd);
  }
}

function _renderAddRowForm(lanes) {
  document.getElementById('add-row-form')?.remove();
  const div = document.createElement('div');
  div.id = 'add-row-form';
  div.style.cssText = 'margin-top:10px;';
  div.innerHTML = '<button onclick="addNewPendingRow()" style="background:#3182ce;color:#fff;border:none;border-radius:6px;padding:7px 18px;font-size:13px;cursor:pointer;font-weight:500;">＋ Add Row</button>';
  const pivotContainer = document.getElementById('salary-pivot-container');
  pivotContainer.parentNode.insertBefore(div, pivotContainer.nextSibling);
}

function addNewPendingRow() {
  const table = document.querySelector('#salary-pivot-container table.salary-pivot');
  if (!table) return;

  const headers = [...table.querySelectorAll('thead th')];
  const tbody   = table.querySelector('tbody');

  const newTr = document.createElement('tr');
  newTr.className = 'new-pending-row';
  newTr.style.background = '#f0f9ff';

  // Editable step-number cell with delete + paste buttons
  const stepTd = document.createElement('td');
  stepTd.className = 'step-label';

  const delBtn = document.createElement('button');
  delBtn.className = 'row-del-btn';
  delBtn.title = 'Delete row';
  delBtn.textContent = '✕';
  delBtn.onclick = () => { newTr.remove(); _detailDirty = true; };
  stepTd.appendChild(delBtn);

  const pasteBtn = document.createElement('button');
  pasteBtn.className = 'row-paste-btn';
  pasteBtn.title = 'Paste row from clipboard (tab-separated)';
  pasteBtn.textContent = '📋';
  pasteBtn.onclick = () => pasteRowFromClipboard(newTr);
  stepTd.appendChild(pasteBtn);

  const stepInput = document.createElement('input');
  stepInput.type        = 'number';
  stepInput.className   = 'step-input';
  stepInput.min         = '0';
  stepInput.max         = '99';
  stepInput.placeholder = '#';
  stepInput.style.cssText = 'width:44px;border:1.5px solid #90cdf4;border-radius:4px;padding:2px 4px;font-size:13px;text-align:center;background:#f4f6ee;';
  stepInput.onkeydown = e => {
    if (e.key === 'Tab') {
      e.preventDefault();
      const firstCell = newTr.querySelector('td[data-lane]');
      if (firstCell) firstCell.click();
    }
  };
  stepTd.appendChild(stepInput);
  newTr.appendChild(stepTd);

  // Empty editable salary cell for each lane
  for (let i = 1; i < headers.length; i++) {
    const colLane = headers[i].textContent.trim();
    const td = document.createElement('td');
    td.className   = 'cell-new-empty';
    td.dataset.lane = colLane;
    td.dataset.amt  = '0';
    td.onclick = function() { startCellEdit(this); };
    td.innerHTML = '<div class="cell-inner"><span class="cell-value">—</span></div>';
    newTr.appendChild(td);
  }

  tbody.appendChild(newTr);
  stepInput.focus();
}

// ── Paste row from clipboard ───────────────────────────────────────────────
async function pasteRowFromClipboard(tr) {
  let text;
  try {
    text = await navigator.clipboard.readText();
  } catch(e) {
    alert('Clipboard read failed. Make sure the page has clipboard permission.\n' + e.message);
    return;
  }
  // Tab-separated values from a spreadsheet
  const values = text.trim().replace(/\r/g, '').split('\t');
  const cells = [...tr.querySelectorAll('td[data-lane]')];
  if (!values.length || !cells.length) return;

  // Auto-detect: if first value looks like a step number and count lines up, use offset
  let offset = 0;
  const maybeStep = parseFloat(values[0]?.replace(/[^0-9.]/g, ''));
  if (!isNaN(maybeStep) && values.length === cells.length + 1) {
    offset = 1;
    const stepInput = tr.querySelector('.step-input');
    if (stepInput) stepInput.value = Math.round(maybeStep);
  }

  let filled = 0;
  for (let i = 0; i < cells.length; i++) {
    const raw = (values[i + offset] || '').replace(/[$,\s]/g, '');
    const amt = parseInt(raw, 10);
    if (!isNaN(amt) && amt > 0) {
      const td = cells[i];
      td.dataset.amt = String(amt);
      const span = td.querySelector('.cell-value');
      if (span) span.textContent = '$' + amt.toLocaleString();
      else td.textContent = '$' + amt.toLocaleString();
      td.classList.remove('cell-missing', 'cell-new-empty');
      td.classList.add('cell-modified');
      filled++;
    }
  }
  if (!filled) alert('No numeric salary values found in clipboard. Copy a row of numbers from a spreadsheet and try again.');
}

// ── Lane rename ───────────────────────────────────────────────────────────
const _STANDARD_LANES = [
  { group: 'Bachelor\'s', lanes: ['BA', 'BA+15', 'BA+30', 'BA+45', 'BA+60', 'BA+90'] },
  { group: 'Master\'s',   lanes: ['MA', 'MA+15', 'MA+30', 'MA+45', 'MA+60', 'MA+90'] },
  { group: 'Doctoral',    lanes: ['PhD', 'EdD', 'DOC', 'EdS'] },
];

// Render comma-separated lane names as styled chip badges
function _renderLaneBadges(lanesStr) {
  return (lanesStr || '').split(',').filter(Boolean).map(l =>
    `<span style="display:inline-block;background:rgba(255,255,255,0.2);color:#fff;border:1px solid rgba(255,255,255,0.35);border-radius:4px;padding:1px 6px;font-size:11px;font-weight:600;white-space:nowrap;">${esc(l)}</span>`
  ).join(' ');
}

// Add a lane chip to the th identified by data-lrp-id
function _addLaneChip(thLrpId, lane) {
  lane = (lane || '').trim();
  if (!lane) return;
  const th = document.querySelector(`[data-lrp-id="${CSS.escape(thLrpId)}"]`);
  if (!th) return;
  const lanes = (th.dataset.lanes || '').split(',').filter(Boolean);
  if (!lanes.includes(lane)) lanes.push(lane);
  th.dataset.lanes = lanes.join(',');
  const wrap = th.querySelector('.lane-badge-wrap');
  if (wrap) wrap.innerHTML = _renderLaneBadges(th.dataset.lanes);
}

// Remove a lane chip (won't remove the last chip)
function _removeLaneChip(thLrpId, lane) {
  const th = document.querySelector(`[data-lrp-id="${CSS.escape(thLrpId)}"]`);
  if (!th) return;
  let lanes = (th.dataset.lanes || '').split(',').filter(Boolean);
  if (lanes.length <= 1) return;
  lanes = lanes.filter(l => l !== lane);
  th.dataset.lanes = lanes.join(',');
  const wrap = th.querySelector('.lane-badge-wrap');
  if (wrap) wrap.innerHTML = _renderLaneBadges(th.dataset.lanes);
}

function startLaneRename(th, currentLane) {
  if (th.querySelector('.lane-rename-popup')) return;

  // Assign a stable ID to this th for chip helpers to look it up
  const thId = 'lrp-' + Math.random().toString(36).slice(2);
  th.dataset.lrpId = thId;

  const popup = document.createElement('div');
  popup.className = 'lane-rename-popup';
  popup.style.cssText = 'position:absolute;z-index:999;background:#fff;border:1px solid #cbd5e0;border-radius:8px;box-shadow:0 4px 16px rgba(0,0,0,.15);padding:12px;min-width:280px;';

  function buildHtml() {
    const active = (th.dataset.lanes || '').split(',').filter(Boolean);
    const primaryLane = active[0] || currentLane;
    const primJs = primaryLane.replace(/'/g, "\\'");
    const currentLaneJs = currentLane.replace(/'/g, "\\'");

    let h = `<div style="font-size:12px;color:#6b5c4d;margin-bottom:6px;">Lane tags for this column</div>`;

    // Current chips with remove buttons
    h += `<div style="display:flex;flex-wrap:wrap;gap:4px;margin-bottom:8px;min-height:22px;">`;
    for (const l of active) {
      const lJs = l.replace(/'/g, "\\'");
      h += `<span style="display:inline-flex;align-items:center;gap:2px;background:#f4f6ee;color:#3a5a78;border:1px solid #bee3f8;border-radius:4px;padding:2px 6px;font-size:12px;font-weight:600;">
        ${esc(l)}
        <button onclick="_removeLaneChip('${thId}','${lJs}');this.closest('.lane-rename-popup').__refresh()" style="background:none;border:none;cursor:pointer;color:#63b3ed;font-size:11px;padding:0 0 0 2px;line-height:1;" title="Remove tag">✕</button>
      </span>`;
    }
    h += `</div>`;

    // Add a tag — standard lane buttons
    h += `<div style="font-size:10px;color:#8c7a64;text-transform:uppercase;letter-spacing:.5px;margin-bottom:4px;">Add tag</div>`;
    for (const grp of _STANDARD_LANES) {
      h += `<div style="margin-bottom:5px;"><span style="font-size:10px;color:#cbd5e0;">${grp.group}</span><div style="display:flex;flex-wrap:wrap;gap:3px;margin-top:2px;">`;
      for (const l of grp.lanes) {
        const lJs = l.replace(/'/g, "\\'");
        const isActive = active.includes(l);
        const style = isActive ? 'background:#3182ce;color:#fff;opacity:.55;cursor:default;' : 'background:#edf2f7;color:#2d3748;cursor:pointer;';
        const click = isActive ? '' : `_addLaneChip('${thId}','${lJs}');this.closest('.lane-rename-popup').__refresh()`;
        h += `<button onclick="${click}" style="${style}border:none;border-radius:4px;padding:2px 7px;font-size:11px;">${l}</button>`;
      }
      h += `</div></div>`;
    }

    // Custom input
    h += `<div style="margin-top:6px;display:flex;gap:5px;align-items:center;">
      <input id="lane-rename-custom" placeholder="Custom tag…" style="flex:1;border:1px solid #cbd5e0;border-radius:4px;padding:4px 6px;font-size:12px;">
      <button onclick="_addLaneChip('${thId}',document.getElementById('lane-rename-custom').value);this.closest('.lane-rename-popup').__refresh()" style="background:#276749;color:#fff;border:none;border-radius:4px;padding:4px 10px;font-size:12px;cursor:pointer;">Add</button>
      <button onclick="this.closest('.lane-rename-popup').remove()" style="background:#d6cbbf;color:#56493c;border:none;border-radius:4px;padding:4px 8px;font-size:12px;cursor:pointer;">✕</button>
    </div>
    <div style="margin-top:8px;border-top:1px solid #d6cbbf;padding-top:8px;display:flex;gap:6px;">
      <button onclick="_detailDirty=true;this.closest('.lane-rename-popup').remove();"
        style="flex:1;background:#3a5a78;color:#fff;border:none;border-radius:4px;padding:5px 10px;font-size:12px;cursor:pointer;font-weight:600;">Done</button>
      <button onclick="deleteColumn('${primJs}');this.closest('.lane-rename-popup').remove();" style="background:#fff5f5;color:#c53030;border:1px solid #fed7d7;border-radius:4px;padding:5px 10px;font-size:12px;cursor:pointer;">🗑 Delete</button>
    </div>`;
    return h;
  }

  popup.__refresh = function() {
    popup.innerHTML = buildHtml();
    const inp = popup.querySelector('#lane-rename-custom');
    if (inp) inp.onkeydown = e => {
      if (e.key === 'Enter') { _addLaneChip(thId, inp.value); popup.__refresh(); }
      if (e.key === 'Escape') popup.remove();
    };
  };

  popup.innerHTML = buildHtml();

  // Position below the header
  th.style.position = 'relative';
  th.appendChild(popup);

  const input = popup.querySelector('#lane-rename-custom');
  if (input) {
    input.focus();
    input.onkeydown = e => {
      if (e.key === 'Enter') { _addLaneChip(thId, input.value); popup.__refresh(); }
      if (e.key === 'Escape') popup.remove();
    };
  }

  // Prevent clicks inside the popup from triggering the outside-click handler
  popup.addEventListener('click', e => e.stopPropagation());

  // Close on outside click
  setTimeout(() => {
    document.addEventListener('click', function _close(e) {
      if (!popup.contains(e.target) && e.target !== th) {
        popup.remove();
        document.removeEventListener('click', _close);
      }
    });
  }, 100);
}

let _auditCleared = false;

function _updateClearAuditBtn(cleared) {
  _auditCleared = cleared;
  const btn = document.getElementById('detail-clear-audit-btn');
  if (!btn) return;
  if (cleared) {
    btn.textContent = '✓ Audit Cleared';
    btn.style.background = '#276749';
    btn.style.color = '#fff';
    btn.style.borderColor = '#276749';
  } else {
    btn.textContent = 'Clear Audit';
    btn.style.background = '#f0fff4';
    btn.style.color = '#276749';
    btn.style.borderColor = '#9ae6b4';
  }
}

async function toggleClearAudit() {
  const district = _currentDistrict;
  const year     = _currentSchoolYear;
  if (!district || !year) return;

  const method = _auditCleared ? 'DELETE' : 'POST';
  try {
    const resp = await fetch(
      `/api/admin/salary-wizard/district/${encodeURIComponent(district)}/clear-audit?school_year=${encodeURIComponent(year)}`,
      { method, headers: { 'X-Admin-Key': adminKey } }
    );
    if (!resp.ok) { let detail; try { detail = (await resp.json()).detail; } catch {} throw new Error(detail || resp.status); }
    // Reload the detail view so cells and audit summary bar reflect the new state
    await openSalaryDetail(district, year, { pushState: false });
    // Also reload the coverage list in the background so the badge is fresh when user goes back
    loadSalary(true);
  } catch (e) {
    alert('Failed: ' + e.message);
  }
}

async function dismissStaleAlert(district, btn) {
  try {
    const resp = await fetch('/api/admin/dismiss-stale', {
      method: 'POST',
      headers: { 'X-Admin-Key': adminKey, 'Content-Type': 'application/json' },
      body: JSON.stringify({ district }),
    });
    if (!resp.ok) { let detail; try { detail = (await resp.json()).detail; } catch {} throw new Error(detail || resp.status); }
    // Remove just this district's entry from the alert box
    btn.closest('span').remove();
    // If the alert box is now empty (no more district entries), remove it too
    const box = document.querySelector('.alert-box.orange');
    if (box && !box.querySelector('span')) box.remove();
  } catch (e) {
    alert('Dismiss failed: ' + e.message);
  }
}

function _saveRename(thId, originalLane) {
  const th = document.querySelector('[data-lrp-id="' + thId + '"]');
  if (!th) return;
  const lanes = (th.dataset.lanes || '').split(',').filter(Boolean);

  // Multiple chips — just close the popup. The save button will duplicate
  // each cell's value across all lane chips when saving to DB.
  if (lanes.length > 1) {
    document.querySelector('.lane-rename-popup')?.remove();
    _detailDirty = true;
    // Update all td data-lane attributes in this column to the primary lane
    const colIdx = Array.from(th.parentElement.children).indexOf(th);
    document.querySelectorAll('#salary-pivot-container tbody tr').forEach(tr => {
      const td = tr.children[colIdx];
      if (td) td.dataset.lane = lanes[0];
    });
    return;
  }

  // Single chip — do a server-side rename
  const newLane = lanes[0] || originalLane;
  confirmLaneRename(originalLane, newLane);
}

async function confirmLaneRename(oldLane, newLane) {
  newLane = (newLane || '').trim();
  if (!newLane || newLane === oldLane) {
    document.querySelector('.lane-rename-popup')?.remove();
    return;
  }
  const district = _currentDistrict;
  const year = _currentSchoolYear;
  if (!district) return;

  try {
    const resp = await fetch(
      `/api/admin/salary-wizard/district/${encodeURIComponent(district)}/rename-lane`,
      {
        method: 'PATCH',
        headers: { 'X-Admin-Key': adminKey, 'Content-Type': 'application/json' },
        body: JSON.stringify({ school_year: year, old_lane: oldLane, new_lane: newLane }),
      }
    );
    if (!resp.ok) { let detail; try { detail = (await resp.json()).detail; } catch {} throw new Error(detail || resp.status); }
    document.querySelector('.lane-rename-popup')?.remove();
    // Refresh the detail view
    openSalaryDetail(district, year);
  } catch (e) {
    alert('Lane rename failed: ' + e.message);
  }
}

function _deleteRow(btn) {
  const tr = btn.closest('tr');
  if (!tr) return;
  const tbody = tr.parentElement;
  const index = Array.from(tbody.children).indexOf(tr);
  _pushUndo({ type: 'row-delete', html: tr.outerHTML, index });
  tr.remove();
  _detailDirty = true;
}

function deleteColumn(lane) {
  const container = document.getElementById('salary-pivot-container');
  // Remove header <th> that has this lane in data-lanes (or falls back to text content)
  for (const th of container.querySelectorAll('thead th')) {
    const thLanes = (th.dataset.lanes || '').split(',').filter(Boolean);
    if (thLanes.includes(lane) || th.textContent.trim() === lane) { th.remove(); break; }
  }
  // Remove every <td> whose primary data-lane matches
  for (const td of container.querySelectorAll(`td[data-lane="${CSS.escape(lane)}"]`)) {
    td.remove();
  }
  _detailDirty = true;
}

function startCellEdit(td) {
  if (td.querySelector('input')) return;
  const inner = td.querySelector('.cell-inner');
  const span = td.querySelector('.cell-value');
  const amt = parseInt(td.dataset.amt, 10);

  const input = document.createElement('input');
  input.type = 'number';
  input.value = amt && amt > 0 ? amt : '';
  input.className = 'cell-edit-input';
  input.placeholder = '0';
  input.style.width = Math.max(80, (input.value.length || 1) * 9 + 20) + 'px';

  input.onblur = () => finishCellEdit(td, input, amt);
  input.onkeydown = e => {
    if (e.key === 'Enter') { e.preventDefault(); input.blur(); }
    if (e.key === 'Escape') { td.dataset.amt = amt; input.remove(); span.style.display = ''; }
    if (e.key === 'Tab') {
      e.preventDefault();
      const allCells = [...document.querySelectorAll('#salary-pivot-container td[data-lane]')];
      const idx = allCells.indexOf(td);
      input.blur();
      const next = e.shiftKey ? allCells[idx - 1] : allCells[idx + 1];
      if (next) next.click();
    }
  };

  span.style.display = 'none';
  inner.insertBefore(input, inner.firstChild);
  input.select();
}

function finishCellEdit(td, input, originalAmt) {
  const newAmt = parseInt(input.value, 10);
  input.remove();
  const span = td.querySelector('.cell-value');
  span.style.display = '';

  if (!isNaN(newAmt) && newAmt >= 0 && newAmt !== originalAmt) {
    // Push undo entry before changing
    const oldClass = (td.className.match(/cell-\w+/) || ['cell-ok'])[0];
    _pushUndo({ type: 'cell', td, oldAmt: originalAmt, oldClass });
    td.dataset.amt = newAmt;
    span.textContent = newAmt === 0 ? '—' : '$' + newAmt.toLocaleString();
    // Clear error/warning/empty, mark as locally modified
    td.classList.remove('cell-error', 'cell-warning', 'cell-verified', 'cell-ok', 'cell-new-empty', 'cell-missing');
    td.classList.add(newAmt === 0 ? 'cell-missing' : 'cell-modified');
    td.removeAttribute('data-tip');
    const verifyBtn = td.querySelector('.cell-verify-btn');
    if (verifyBtn) verifyBtn.remove();
    _detailDirty = true;
  }
}

async function handleCellVerify(btn, districtName, lane, step, currentStatus) {
  if (currentStatus === 'verified') {
    // Remove override
    if (!confirm(`Remove verification for ${lane} step ${step}?`)) return;
    btn.disabled = true;
    try {
      const url = `/api/admin/salary-wizard/verify-override?district_name=${encodeURIComponent(districtName)}&lane=${encodeURIComponent(lane)}&step=${step}`;
      const resp = await fetch(url, { method: 'DELETE', headers: { 'X-Admin-Key': adminKey } });
      if (!resp.ok) { const d = await resp.json(); throw new Error(d.detail); }
      openSalaryDetail(districtName, _currentSchoolYear);
    } catch(e) {
      btn.disabled = false;
      alert('Error: ' + e.message);
    }
  } else {
    // Add override
    const note = prompt(`Verify ${lane} step ${step} as correct?\n\nOptional note (e.g. "Confirmed p.12 of CBA"):`, '');
    if (note === null) return;
    btn.disabled = true;
    btn.textContent = '…';
    try {
      const resp = await fetch('/api/admin/salary-wizard/verify-override', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
        body: JSON.stringify({ district_name: districtName, lane, step, note }),
      });
      if (!resp.ok) { const d = await resp.json(); throw new Error(d.detail); }
      openSalaryDetail(districtName, _currentSchoolYear);
    } catch(e) {
      btn.disabled = false;
      alert('Error: ' + e.message);
    }
  }
}

async function saveDistrictEdits() {
  if (_saveInProgress) return;
  _saveInProgress = true;

  const schedule = [];

  // Build column-index → lanes array from thead (supports multi-chip columns)
  const _container = document.getElementById('salary-pivot-container');
  const _thRow = _container?.querySelector('thead tr');
  const _colLanesMap = {}; // colIndex (0-based) → string[]
  if (_thRow) {
    Array.from(_thRow.querySelectorAll('th')).forEach((th, i) => {
      if (th.dataset.lanes) _colLanesMap[i] = th.dataset.lanes.split(',').filter(Boolean);
    });
  }

  // Existing cells with data-exp already set
  for (const td of document.querySelectorAll('#salary-pivot-container td[data-exp]')) {
    const exp = parseInt(td.dataset.exp, 10);
    const amt = parseInt(td.dataset.amt, 10);
    if (isNaN(exp) || isNaN(amt) || amt <= 0) continue;
    const colIdx = Array.from(td.parentElement.children).indexOf(td);
    const lanes = _colLanesMap[colIdx] || (td.dataset.lane ? [td.dataset.lane] : []);
    for (const lane of lanes) {
      schedule.push({
        district_name: _currentDistrict,
        school_year:   _currentSchoolYear,
        experience_years: exp,
        education_lane:   lane,
        salary_amount:    amt,
      });
    }
  }

  // Pending new rows (step number is in an <input class="step-input">)
  for (const tr of document.querySelectorAll('#salary-pivot-container tr.new-pending-row')) {
    const stepInput = tr.querySelector('.step-input');
    const step = parseInt(stepInput?.value, 10);
    if (isNaN(step) || step < 0) continue;
    for (const td of tr.querySelectorAll('td[data-lane]')) {
      const amt = parseInt(td.dataset.amt, 10);
      if (isNaN(amt) || amt <= 0) continue;
      const colIdx = Array.from(td.parentElement.children).indexOf(td);
      const lanes = _colLanesMap[colIdx] || (td.dataset.lane ? [td.dataset.lane] : []);
      for (const lane of lanes) {
        schedule.push({
          district_name: _currentDistrict,
          school_year:   _currentSchoolYear,
          experience_years: step,
          education_lane:   lane,
          salary_amount:    amt,
        });
      }
    }
  }

  if (!schedule.length) { alert('Nothing to save — fill in at least one cell.'); _saveInProgress = false; return; }

  // ── Pre-save validation ──────────────────────────────────────────────
  const warnings = [];

  // Check for duplicate (exp, lane) combos
  const seen = new Set();
  for (const r of schedule) {
    const key = `${r.experience_years}_${r.education_lane}`;
    if (seen.has(key)) warnings.push(`Duplicate cell: step ${r.experience_years}, lane ${r.education_lane}`);
    seen.add(key);
  }

  // Check for suspiciously low/high salaries
  for (const r of schedule) {
    if (r.salary_amount < 20000) warnings.push(`Very low salary $${r.salary_amount.toLocaleString()} at step ${r.experience_years} ${r.education_lane}`);
    if (r.salary_amount > 200000) warnings.push(`Very high salary $${r.salary_amount.toLocaleString()} at step ${r.experience_years} ${r.education_lane}`);
  }

  // Check for non-monotonic salaries within a lane (higher step should = higher pay)
  const byLane = {};
  for (const r of schedule) {
    (byLane[r.education_lane] = byLane[r.education_lane] || []).push(r);
  }
  for (const [lane, rows] of Object.entries(byLane)) {
    rows.sort((a, b) => a.experience_years - b.experience_years);
    for (let i = 1; i < rows.length; i++) {
      if (rows[i].salary_amount < rows[i-1].salary_amount) {
        warnings.push(`Non-monotonic in ${lane}: step ${rows[i].experience_years} ($${rows[i].salary_amount.toLocaleString()}) < step ${rows[i-1].experience_years} ($${rows[i-1].salary_amount.toLocaleString()})`);
        break;
      }
    }
  }

  // Check missing district/year
  if (!_currentDistrict) { warnings.push('No district name set'); }
  if (!_currentSchoolYear) { warnings.push('No school year set'); }

  if (warnings.length) {
    const proceed = confirm('Pre-save warnings:\n\n• ' + warnings.join('\n• ') + '\n\nSave anyway?');
    if (!proceed) { _saveInProgress = false; return; }
  }

  const btn = document.getElementById('detail-save-btn');
  btn.disabled = true;
  btn.textContent = 'Saving…';
  const errEl = document.getElementById('detail-error');
  errEl.style.display = 'none';

  // Merge live DOM edits on top of the loaded rules
  const domRules = _readDetailRulesFromDOM();
  const mergedRules = { ..._currentRules, ...domRules };

  try {
    const resp = await fetch('/api/admin/salary-wizard/import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify({
        district_name: _currentDistrict,
        school_year: _currentSchoolYear,
        schedule,
        rules: mergedRules,
      }),
    });
    if (resp.status === 403) { showKeyForm('Session expired'); return; }
    if (!resp.ok) { const d = await resp.json(); throw new Error(d.detail || 'HTTP ' + resp.status); }

    const result = await resp.json();
    // Update current district/year in case the server normalized the name
    if (result.district_name) _currentDistrict = result.district_name;
    if (result.school_year) _currentSchoolYear = result.school_year;

    _detailDirty = false;
    _undoStack = [];
    _updateUndoBtn();
    btn.textContent = '✓ Saved';
    btn.style.background = '#276749';
    // Reload to get fresh validation
    setTimeout(() => {
      btn.disabled = false;
      btn.textContent = 'Save';
      btn.style.background = '';
      // Reload detail view only — coverage list refreshes when user navigates back
      openSalaryDetail(_currentDistrict, _currentSchoolYear, { pushState: false });
    }, 1200);
  } catch(e) {
    btn.disabled = false;
    btn.textContent = 'Save';
    errEl.textContent = 'Save failed: ' + e.message;
    errEl.style.display = 'block';
  } finally {
    _saveInProgress = false;
  }
}

async function confirmDeleteDistrict() {
  if (!confirm(`Move ${_currentSchoolYear} schedule for "${_currentDistrict}" to Trash?\n\nYou can restore it later from the Trash tab.`)) return;

  const errEl = document.getElementById('detail-error');
  errEl.style.display = 'none';
  try {
    const url = new URL(`/api/admin/salary-wizard/district/${encodeURIComponent(_currentDistrict)}`, window.location.origin);
    url.searchParams.set('school_year', _currentSchoolYear);
    const resp = await fetch(url, {
      method: 'DELETE',
      headers: { 'X-Admin-Key': adminKey },
    });
    if (resp.status === 403) { showKeyForm('Session expired'); return; }
    if (!resp.ok) { const d = await resp.json(); throw new Error(d.detail || 'HTTP ' + resp.status); }
    tabLoaded.salary = false;
    closeSalaryDetail();
    loadSalary(true);
  } catch(e) {
    errEl.textContent = 'Delete failed: ' + e.message;
    errEl.style.display = 'block';
  }
}

function _toggleNoCba(checked) {
  _currentRules.no_cba = checked;
  _detailDirty = true;
  const rulesDiv = document.getElementById('detail-rules');
  if (rulesDiv) {
    rulesDiv.style.opacity = checked ? '0.35' : '1';
    rulesDiv.style.pointerEvents = checked ? 'none' : '';
  }
}

function renderDetailRules(rules) {
  if (!rules) { document.getElementById('detail-rules').innerHTML = '<p class="section-empty">No rules on file.</p>'; return; }

  // Set No CBA toggle state
  const noCbaCheckbox = document.getElementById('no-cba-checkbox');
  if (noCbaCheckbox) {
    noCbaCheckbox.checked = !!(rules.no_cba);
    _toggleNoCba(noCbaCheckbox.checked);
  }

  const maxEntry = rules.max_entry_experience != null ? rules.max_entry_experience + ' years' : '—';
  const notes = rules.notes || '—';
  const stipends = rules.stipends || {};
  const stipendChips = Object.entries(stipends).map(([k, v]) =>
    k.endsWith('_pct')
      ? `<span class="stipend-chip">${esc(k.replace(/_pct$/, ''))}: ${Number(v)}% of base</span>`
      : `<span class="stipend-chip">${esc(k)}: $${Number(v).toLocaleString()}</span>`
  ).join('') || '<span style="color:#aaa;font-size:13px;">None on file</span>';

  const rawSource = rules.source_file || '';
  const sourceFilename = rawSource ? rawSource.split('/').pop().split('\\').pop() : '';
  const sourceHtml = sourceFilename
    ? `<div class="rule-item" style="grid-column:1/-1">
         <label>Source Document</label>
         <div style="display:flex;align-items:center;gap:7px;margin-top:2px;">
           <span style="font-size:16px;line-height:1;">📄</span>
           <span style="font-size:13px;color:#56493c;font-family:'SF Mono','Fira Code',monospace;">${esc(sourceFilename)}</span>
         </div>
       </div>`
    : '';

  const sourceUrl = rules.source_url || '';
  const sourceUrlHtml = '';

  // ── Extraction quality flags ──────────────────────────────────────
  const flags = rules.extraction_flags || {};
  let flagsHtml = '';
  if (Object.keys(flags).length > 0) {
    const conf = flags.confidence || 'high';
    const docStatus = flags.document_status || 'Unknown';
    const tableUsed = flags.table_used || '';
    const multiTable = !!flags.multiple_tables_detected;
    const otherTables = flags.other_tables_seen || [];
    const footnotes = flags.footnote_adjustments || [];
    const concerns = flags.concerns || '';

    const confStyle = conf === 'high'
      ? 'background:#f0fff4;border:1px solid #9ae6b4;color:#276749'
      : conf === 'medium'
        ? 'background:#fffbeb;border:1px solid #fbd38d;color:#b7791f'
        : 'background:#fff5f5;border:1px solid #feb2b2;color:#c53030';

    const isRisky = docStatus === 'Proposed' || docStatus === 'Draft' || docStatus === 'Tentative';
    const statusStyle = isRisky
      ? 'background:#fff5f5;border:1px solid #feb2b2;color:#c53030'
      : docStatus === 'Unknown'
        ? 'background:#f5f0eb;border:1px solid #cbd5e0;color:#6b5c4d'
        : 'background:#f0fff4;border:1px solid #9ae6b4;color:#276749';

    const chipStyle = 'display:inline-flex;align-items:center;gap:5px;border-radius:12px;padding:3px 10px;font-size:12px;font-weight:600';
    const chips = [
      `<span style="${chipStyle};${statusStyle}">${isRisky ? '⚠ ' : ''}${esc(docStatus)}</span>`,
      `<span style="${chipStyle};${confStyle}">Confidence: ${esc(conf)}</span>`,
      multiTable ? `<span style="${chipStyle};background:#fff5f5;border:1px solid #feb2b2;color:#c53030">⚠ Multiple Tables</span>` : '',
      footnotes.length ? `<span style="${chipStyle};background:#fffbeb;border:1px solid #fbd38d;color:#b7791f">${footnotes.length} Footnote${footnotes.length > 1 ? 's' : ''}</span>` : '',
    ].filter(Boolean).join(' ');

    const details = [];
    if (tableUsed) details.push(`<div style="font-size:12px;color:#56493c;margin-top:6px;">Table extracted: <em>${esc(tableUsed)}</em></div>`);
    if (multiTable && otherTables.length) details.push(`<div style="font-size:12px;color:#c53030;margin-top:4px;">Other tables not extracted: ${otherTables.map(t => '<em>' + esc(t) + '</em>').join(', ')}</div>`);
    if (footnotes.length) details.push(`<div style="font-size:12px;color:#b7791f;margin-top:4px;">Footnote adjustments: ${footnotes.map(f => esc(f)).join('; ')}</div>`);
    if (concerns) details.push(`<div style="font-size:12px;color:#6b5c4d;margin-top:4px;font-style:italic;">${esc(concerns)}</div>`);

    flagsHtml = `
      <div style="margin-bottom:18px;padding:12px 14px;background:#f5f0eb;border-radius:8px;border:1px solid #d6cbbf;">
        <div style="font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.5px;color:#888;margin-bottom:8px;">Extraction Quality</div>
        <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">${chips}</div>
        ${details.join('')}
      </div>`;
  }

  // Force-import note warning (shown prominently if present)
  const forceNote = rules.force_import_note || '';
  const forceNoteHtml = forceNote
    ? `<div style="margin-bottom:14px;padding:10px 14px;background:#fffbeb;border:1.5px solid #f6ad55;border-radius:7px;">
         <div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.5px;color:#b7791f;margin-bottom:4px;">⚠ Force-Imported — Audit Issues Were Overridden</div>
         <div style="font-size:13px;color:#744210;">${esc(forceNote)}</div>
       </div>`
    : '';

  const maxEntryVal = rules.max_entry_experience != null ? rules.max_entry_experience : '';
  const htfMaxVal = rules.hard_to_fill_max_experience != null ? rules.hard_to_fill_max_experience : '';
  const notesVal = rules.notes || '';
  const stipendEntries = Object.entries(stipends).filter(([,v]) => v);

  // ── Experience-to-step band editor ───────────────────────────────
  const stepBands = rules.experience_to_step || [];
  const stepBandRows = stepBands.map((b, i) => `<div class="step-band-row" data-idx="${i}" style="display:flex;align-items:center;gap:6px;margin-bottom:4px;">
    <input type="number" class="step-band-min" min="0" max="99" value="${b.min}" placeholder="min"
      style="width:52px;padding:4px 6px;border:1px solid #d6cbbf;border-radius:5px;font-size:13px;text-align:center;"
      oninput="_updateStepBands()">
    <span style="color:#999;font-size:12px;">–</span>
    <input type="number" class="step-band-max" min="0" max="999" value="${b.max}" placeholder="max"
      style="width:52px;padding:4px 6px;border:1px solid #d6cbbf;border-radius:5px;font-size:13px;text-align:center;"
      oninput="_updateStepBands()">
    <span style="color:#999;font-size:12px;">yrs →</span>
    <span style="font-size:12px;color:#555;">row</span>
    <input type="number" class="step-band-step" min="0" max="99" value="${b.step}" placeholder="step"
      style="width:52px;padding:4px 6px;border:1px solid #d6cbbf;border-radius:5px;font-size:13px;text-align:center;font-weight:600;"
      oninput="_updateStepBands()">
    <button type="button" onclick="this.closest('.step-band-row').remove();_updateStepBands()"
      style="padding:2px 8px;font-size:12px;background:#fff5f5;color:#c53030;border:1px solid #fed7d7;border-radius:4px;cursor:pointer;">✕</button>
  </div>`).join('');
  const stepBandHtml = `<div style="margin-bottom:18px;padding:11px 14px;background:#eef4fb;border:1px solid #bee3f8;border-radius:8px;">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
      <span style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.5px;color:#2b6cb0;">
        Step-Band Conversion <span style="font-weight:400;font-size:10px;color:#4a90d9;">(maps experience ranges to salary table rows)</span>
      </span>
      <button type="button" id="step-band-add-btn" onclick="_addStepBandRow()"
        style="padding:3px 10px;font-size:11px;background:#f0f9ff;border:1px solid #bae6fd;border-radius:12px;color:#0369a1;font-weight:600;cursor:pointer;">+ Add Band</button>
    </div>
    <div id="step-band-list">${stepBandRows}</div>
    ${!stepBands.length ? '<div style="font-size:12px;color:#999;font-style:italic;">No step bands — standard year-based lookup active</div>' : ''}
  </div>`;

  document.getElementById('detail-rules').innerHTML = `
    ${forceNoteHtml}
    ${flagsHtml}
    ${stepBandHtml}
    <div class="rules-grid">
      <div class="rule-item">
        <label>Max Entry Credit (yrs) <span style="font-weight:400;color:#999;font-size:10px;">general</span></label>
        <input id="detail-rules-max-entry" type="number" min="0" max="30"
          value="${esc(String(maxEntryVal))}" placeholder="—"
          style="width:80px;padding:5px 8px;border:1px solid #d6cbbf;border-radius:5px;font-size:14px;font-weight:600;color:#332e2a;margin-top:4px;"
          oninput="_currentRules.max_entry_experience = this.value !== '' ? parseInt(this.value,10) : null; _syncExpCapMode(); _detailDirty = true">
      </div>
      <div class="rule-item">
        <label>Hard-to-Fill Max Entry (yrs) <span style="font-weight:400;color:#999;font-size:10px;">SpEd/shortage roles</span></label>
        <input id="detail-rules-htf-max-entry" type="number" min="0" max="30"
          value="${esc(String(htfMaxVal))}" placeholder="—"
          style="width:80px;padding:5px 8px;border:1px solid #d6cbbf;border-radius:5px;font-size:14px;font-weight:600;color:#332e2a;margin-top:4px;"
          oninput="_currentRules.hard_to_fill_max_experience = this.value !== '' ? parseInt(this.value,10) : null; _detailDirty = true">
      </div>
      <div class="rule-item" style="grid-column:1/-1">
        <label>Placement Notes</label>
        <textarea id="detail-rules-notes" rows="5"
          placeholder="e.g. Max 10 yrs credit at hire; BA+30 treated as MA"
          style="width:100%;padding:5px 8px;border:1px solid #d6cbbf;border-radius:5px;font-size:13px;color:#333;margin-top:4px;box-sizing:border-box;resize:vertical;line-height:1.5;"
          oninput="_currentRules.notes = this.value; _renderCbaNotesLinks(_currentRules.cba_pdf_key, this.value); _detailDirty = true">${esc(notesVal)}</textarea>
        <div id="cba-notes-links"
          style="display:none;margin-top:8px;padding:8px 4px;background:#f5f0eb;border:1px solid #d6cbbf;border-radius:6px;"></div>
      </div>
      ${sourceHtml}
      ${sourceUrlHtml}
    </div>
    <div style="margin-top:16px;padding:12px 14px;background:#f0f9f4;border:1px solid #9ae6b4;border-radius:8px;">
      <label style="display:flex;align-items:center;gap:8px;cursor:pointer;font-size:13px;color:#276749;font-weight:600;">
        <input id="detail-rules-is-non-union" type="checkbox" ${rules.is_non_union ? 'checked' : ''}
          style="cursor:pointer;width:16px;height:16px;"
          onchange="document.getElementById('detail-district-name').style.color = this.checked ? '#49a365' : '#44403c'; _currentRules.is_non_union = this.checked; _detailDirty = true">
        Non-Union District
      </label>
      <div style="font-size:11px;color:#49a365;margin-top:4px;">Changes district name color to indicate non-union status</div>
    </div>

    <div style="margin-top:16px;">
      <label style="font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.5px;color:#888;display:block;margin-bottom:6px;">Credential Stipends</label>
      <div style="font-size:11px;color:#6b5c4d;margin-bottom:8px;padding:6px 10px;background:#fffbeb;border-radius:6px;border:1px solid #fde68a;">
        <strong style="color:#92400e;">Hard-to-fill bonus:</strong> amount and eligible subjects vary by district and year. Typically covers SpEd, Math, and Science but changes annually — verify in the current contract.
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px;">
        ${['NBCT','PhD','Bilingual/EL','SpEd','Hard-to-fill'].map(n =>
          `<button type="button" onclick="_addDetailStipendRow('${n.toLowerCase().replace('/','_').replace('-','_')}')"
            style="padding:3px 10px;font-size:11px;background:#f0f9ff;border:1px solid #bae6fd;border-radius:12px;color:#0369a1;font-weight:600;cursor:pointer;white-space:nowrap;">
            + ${n}</button>`).join('')}
        <button type="button" onclick="_addDetailStipendRow('')"
          style="padding:3px 10px;font-size:11px;background:#f5f0eb;border:1px solid #d6cbbf;border-radius:12px;color:#56493c;cursor:pointer;">
          + Custom</button>
      </div>
      <div id="detail-stipends-list" style="display:flex;flex-direction:column;gap:6px;">
        ${stipendEntries.map(([k,v]) => _detailStipendRowHtml(k, v)).join('')}
      </div>
    </div>
    <div style="margin-top:16px;">
      <label style="font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.5px;color:#888;display:block;margin-bottom:6px;">Longevity Bonuses <span style="font-weight:400;color:#aaa;text-transform:none;">(footnote only — not added to salary total)</span></label>
      <textarea id="detail-longevity-notes" rows="3"
        placeholder="e.g. After 10 yrs: +$1,200/yr; After 15 yrs: +$1,800/yr"
        style="width:100%;padding:5px 8px;border:1px solid #d6cbbf;border-radius:5px;font-size:13px;color:#333;margin-top:4px;box-sizing:border-box;resize:vertical;line-height:1.5;"
        oninput="_currentRules.longevity_notes = this.value; _detailDirty = true">${esc(rules.longevity_notes || _longevityBonusesToText(rules.longevity_bonuses))}</textarea>
    </div>
    <div style="margin-top:16px;">
      <label style="font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.5px;color:#888;display:block;margin-bottom:6px;">Further Incentives <span style="font-weight:400;color:#aaa;text-transform:none;">(footnote — e.g. Title I school bonus, high-needs building stipend)</span></label>
      <textarea id="detail-further-incentives-notes" rows="3"
        placeholder="e.g. Title I school teachers receive +$2,500/yr additional stipend"
        style="width:100%;padding:5px 8px;border:1px solid #d6cbbf;border-radius:5px;font-size:13px;color:#333;margin-top:4px;box-sizing:border-box;resize:vertical;line-height:1.5;"
        oninput="_currentRules.further_incentives_notes = this.value; _detailDirty = true">${esc(rules.further_incentives_notes || '')}</textarea>
    </div>
    `;

  // Apply mutual exclusivity after DOM is populated
  _syncExpCapMode();
}

function _longevityBonusesToText(bonuses) {
  if (!bonuses || !bonuses.length) return '';
  return bonuses.map(b => {
    const yrs = b.years_threshold ?? b.step ?? '?';
    const typ = b.type === 'percent' ? `${b.amount}%` : `$${Number(b.amount).toLocaleString()}`;
    const recur = b.recurring === false ? 'one-time' : '/yr';
    return `After ${yrs} yrs: +${typ}${recur}`;
  }).join('; ');
}

async function _saveDetailRules() {
  if (!_currentDistrict || !_currentSchoolYear) {
    showToast('Missing district or school year', 'error');
    return;
  }

  const btn = document.getElementById('detail-save-rules-btn');
  const originalText = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Saving…';

  try {
    const resp = await fetch(`/api/admin/salary-wizard/district/${encodeURIComponent(_currentDistrict)}/rules`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify({ rules: _currentRules, school_year: _currentSchoolYear }),
    });

    if (resp.status === 403) { showKeyForm('Session expired'); return; }
    if (!resp.ok) { const d = await resp.json(); throw new Error(d.detail || 'HTTP ' + resp.status); }

    btn.textContent = '✓ Saved';
    btn.style.background = '#276749';
    showToast('✓ Rules saved', 'success');

    // Reload the district detail view to reflect changes
    setTimeout(() => {
      openSalaryDetail(_currentDistrict, _currentSchoolYear);
    }, 800);
  } catch(e) {
    showToast('Save failed: ' + e.message, 'error');
    btn.disabled = false;
    btn.textContent = originalText;
  }
}

// ── Detail view: step-band / max-entry mutual exclusivity ─────────────────

function _syncExpCapMode() {
  const maxEl = document.getElementById('detail-rules-max-entry');
  const htfEl = document.getElementById('detail-rules-htf-max-entry');
  const bandList = document.getElementById('step-band-list');
  const addBtn = document.getElementById('step-band-add-btn');
  if (!maxEl || !bandList) return;

  const hasBands = bandList.querySelectorAll('.step-band-row').length > 0;
  const hasMax = maxEl.value !== '' && maxEl.value != null;

  // Step bands active → grey out both max entry fields
  if (hasBands) {
    [maxEl, htfEl].forEach(el => {
      if (!el) return;
      el.disabled = true;
      el.value = '';
      el.style.opacity = '0.4';
      el.title = 'Disabled — step-band conversion is active';
      // Add hint to both fields
      const parent = el.closest('.rule-item');
      if (parent) {
        let hint = parent.querySelector('.exp-cap-hint');
        if (!hint) {
          hint = document.createElement('div');
          hint.className = 'exp-cap-hint';
          hint.style.cssText = 'font-size:10px;color:#4a90d9;margin-top:2px;';
          parent.appendChild(hint);
        }
        hint.textContent = 'Disabled — using step bands above';
      }
    });
    _currentRules.max_entry_experience = null;
    _currentRules.hard_to_fill_max_experience = null;
  } else {
    [maxEl, htfEl].forEach(el => {
      if (!el) return;
      el.disabled = false;
      el.style.opacity = '1';
      el.title = '';
      // Remove hint from this field
      const hint = el.closest('.rule-item')?.querySelector('.exp-cap-hint');
      if (hint) hint.remove();
    });
  }

  // Max entry has a value → disable step band inputs + add button
  if (hasMax && !hasBands) {
    bandList.querySelectorAll('input').forEach(inp => { inp.disabled = true; inp.style.opacity = '0.4'; });
    if (addBtn) { addBtn.disabled = true; addBtn.style.opacity = '0.4'; addBtn.title = 'Clear max entry credit first'; }
    // Show hint in step-band box
    let bandHint = bandList.parentElement.querySelector('.band-cap-hint');
    if (!bandHint) {
      bandHint = document.createElement('div');
      bandHint.className = 'band-cap-hint';
      bandHint.style.cssText = 'font-size:10px;color:#4a90d9;margin-top:4px;';
      bandList.parentElement.appendChild(bandHint);
    }
    bandHint.textContent = 'Disabled — max entry credit is set above';
  } else {
    bandList.querySelectorAll('input').forEach(inp => { inp.disabled = false; inp.style.opacity = '1'; });
    if (addBtn) { addBtn.disabled = false; addBtn.style.opacity = '1'; addBtn.title = ''; }
    const bandHint = bandList.parentElement?.querySelector('.band-cap-hint');
    if (bandHint) bandHint.remove();
  }
}

// ── Detail view: step-band helpers ────────────────────────────────────────

function _addStepBandRow() {
  const list = document.getElementById('step-band-list');
  if (!list) return;
  // Remove "no bands" placeholder if present
  const placeholder = list.parentElement.querySelector('div[style*="font-style:italic"]');
  if (placeholder) placeholder.remove();
  // Compute sensible defaults: start after last band's max
  const existing = list.querySelectorAll('.step-band-row');
  let nextMin = 0, nextStep = 0;
  if (existing.length) {
    const lastMax = parseInt(existing[existing.length - 1].querySelector('.step-band-max').value) || 0;
    nextMin = lastMax >= 999 ? lastMax : lastMax + 1;
    nextStep = (parseInt(existing[existing.length - 1].querySelector('.step-band-step').value) || 0) + 1;
  }
  const div = document.createElement('div');
  div.className = 'step-band-row';
  div.style.cssText = 'display:flex;align-items:center;gap:6px;margin-bottom:4px;';
  div.innerHTML = `
    <input type="number" class="step-band-min" min="0" max="99" value="${nextMin}" placeholder="min"
      style="width:52px;padding:4px 6px;border:1px solid #d6cbbf;border-radius:5px;font-size:13px;text-align:center;"
      oninput="_updateStepBands()">
    <span style="color:#999;font-size:12px;">–</span>
    <input type="number" class="step-band-max" min="0" max="999" value="" placeholder="max"
      style="width:52px;padding:4px 6px;border:1px solid #d6cbbf;border-radius:5px;font-size:13px;text-align:center;"
      oninput="_updateStepBands()">
    <span style="color:#999;font-size:12px;">yrs →</span>
    <span style="font-size:12px;color:#555;">row</span>
    <input type="number" class="step-band-step" min="0" max="99" value="${nextStep}" placeholder="step"
      style="width:52px;padding:4px 6px;border:1px solid #d6cbbf;border-radius:5px;font-size:13px;text-align:center;font-weight:600;"
      oninput="_updateStepBands()">
    <button type="button" onclick="this.closest('.step-band-row').remove();_updateStepBands()"
      style="padding:2px 8px;font-size:12px;background:#fff5f5;color:#c53030;border:1px solid #fed7d7;border-radius:4px;cursor:pointer;">✕</button>`;
  list.appendChild(div);
  div.querySelector('.step-band-max').focus();
}

function _updateStepBands() {
  const rows = document.querySelectorAll('#step-band-list .step-band-row');
  const bands = [];
  rows.forEach(row => {
    const min = parseInt(row.querySelector('.step-band-min').value);
    const max = parseInt(row.querySelector('.step-band-max').value);
    const step = parseInt(row.querySelector('.step-band-step').value);
    if (!isNaN(min) && !isNaN(max) && !isNaN(step)) {
      bands.push({ min, max, step });
    }
  });
  _currentRules.experience_to_step = bands;
  _syncExpCapMode();
  _detailDirty = true;
}

function _readStepBandsFromDOM() {
  const rows = document.querySelectorAll('#step-band-list .step-band-row');
  const bands = [];
  rows.forEach(row => {
    const min = parseInt(row.querySelector('.step-band-min')?.value);
    const max = parseInt(row.querySelector('.step-band-max')?.value);
    const step = parseInt(row.querySelector('.step-band-step')?.value);
    if (!isNaN(min) && !isNaN(max) && !isNaN(step)) {
      bands.push({ min, max, step });
    }
  });
  return bands;
}

// ── Detail view: editable stipend helpers ─────────────────────────────────

function _detailStipendRowHtml(name, amount) {
  const isPct = String(name).endsWith('_pct');
  const displayName = isPct ? name.slice(0, -4) : name;
  const chipStyle = 'padding:3px 10px;font-size:11px;background:#f0f9ff;border:1px solid #bae6fd;border-radius:12px;color:#0369a1;font-weight:600;cursor:default;white-space:nowrap;';
  const typeBtnStyle = isPct
    ? 'padding:2px 8px;font-size:12px;background:#fef9c3;color:#92400e;border:1px solid #fde68a;border-radius:4px;cursor:pointer;font-weight:600;'
    : 'padding:2px 8px;font-size:12px;background:#f0fff4;color:#276749;border:1px solid #9ae6b4;border-radius:4px;cursor:pointer;font-weight:600;';
  return `<div style="display:flex;gap:6px;align-items:center;">
    <span style="${chipStyle}">${esc(String(displayName))}</span>
    <input class="detail-stipend-key" type="hidden" value="${esc(String(name))}">
    <button type="button" onclick="toggleStipendType(this)" data-type="${isPct ? 'pct' : 'flat'}"
      style="${typeBtnStyle}" title="Toggle between flat $ and % of base salary">${isPct ? '%' : '$'}</button>
    <input class="detail-stipend-val" type="number" min="0" step="${isPct ? '0.1' : '1'}"
      value="${esc(String(amount || ''))}" placeholder="${isPct ? 'percent' : 'amount'}"
      style="width:100px;padding:4px 7px;border:1px solid #d6cbbf;border-radius:5px;font-size:13px;">
    <button type="button" onclick="this.closest('div').remove()"
      style="padding:2px 8px;font-size:12px;background:#fff5f5;color:#c53030;border:1px solid #fed7d7;border-radius:4px;cursor:pointer;">✕</button>
  </div>`;
}

function toggleStipendType(btn) {
  const row = btn.closest('div');
  const keyEl = row.querySelector('.detail-stipend-key');
  const valEl = row.querySelector('.detail-stipend-val');
  const isPct = btn.dataset.type === 'pct';
  if (isPct) {
    btn.dataset.type = 'flat';
    btn.textContent = '$';
    btn.style.cssText = 'padding:2px 8px;font-size:12px;background:#f0fff4;color:#276749;border:1px solid #9ae6b4;border-radius:4px;cursor:pointer;font-weight:600;';
    keyEl.value = keyEl.value.replace(/_pct$/, '');
    valEl.step = '1'; valEl.placeholder = 'amount';
  } else {
    btn.dataset.type = 'pct';
    btn.textContent = '%';
    btn.style.cssText = 'padding:2px 8px;font-size:12px;background:#fef9c3;color:#92400e;border:1px solid #fde68a;border-radius:4px;cursor:pointer;font-weight:600;';
    if (!keyEl.value.endsWith('_pct')) keyEl.value = keyEl.value + '_pct';
    valEl.step = '0.1'; valEl.placeholder = 'percent';
  }
}

function _addDetailStipendRow(name) {
  const list = document.getElementById('detail-stipends-list');
  if (!list) return;
  const div = document.createElement('div');
  div.style.cssText = 'display:flex;gap:6px;align-items:center;';
  if (name) {
    div.innerHTML = _detailStipendRowHtml(name, '');
  } else {
    div.innerHTML = `
      <input class="detail-stipend-key" type="text" placeholder="key (e.g. nbct)"
        style="width:110px;padding:4px 7px;border:1px solid #d6cbbf;border-radius:5px;font-size:12px;">
      <button type="button" onclick="toggleStipendType(this)" data-type="flat"
        style="padding:2px 8px;font-size:12px;background:#f0fff4;color:#276749;border:1px solid #9ae6b4;border-radius:4px;cursor:pointer;font-weight:600;" title="Toggle between flat $ and % of base salary">$</button>
      <input class="detail-stipend-val" type="number" min="0" step="1" placeholder="amount"
        style="width:100px;padding:4px 7px;border:1px solid #d6cbbf;border-radius:5px;font-size:13px;">
      <button type="button" onclick="this.closest('div').remove(); _detailDirty = true"
        style="padding:2px 8px;font-size:12px;background:#fff5f5;color:#c53030;border:1px solid #fed7d7;border-radius:4px;cursor:pointer;">✕</button>`;
  }
  list.appendChild(div);
  _detailDirty = true;
  // Focus the amount field
  const amtEl = div.querySelector('.detail-stipend-val');
  if (amtEl) setTimeout(() => amtEl.focus(), 50);
}

function _readDetailRulesFromDOM() {
  const maxEl = document.getElementById('detail-rules-max-entry');
  const htfMaxEl = document.getElementById('detail-rules-htf-max-entry');
  const notesEl = document.getElementById('detail-rules-notes');
  const nonUnionEl = document.getElementById('detail-rules-is-non-union');
  const stipendRows = document.querySelectorAll('#detail-stipends-list > div');
  const stipends = {};
  stipendRows.forEach(row => {
    const keyEl = row.querySelector('.detail-stipend-key');
    const valEl = row.querySelector('.detail-stipend-val');
    const k = (keyEl?.value || '').trim().toLowerCase().replace(/[\s/]+/g,'_');
    const isPct = k.endsWith('_pct');
    const v = isPct ? parseFloat(valEl?.value || '') : parseInt(valEl?.value || '', 10);
    if (k && !isNaN(v) && v > 0) stipends[k] = v;
  });
  const longevityEl = document.getElementById('detail-longevity-notes');
  const furtherEl = document.getElementById('detail-further-incentives-notes');
  const stepBands = _readStepBandsFromDOM();
  const result = {
    max_entry_experience: maxEl?.value !== '' && maxEl?.value != null ? parseInt(maxEl.value, 10) : null,
    hard_to_fill_max_experience: htfMaxEl?.value !== '' && htfMaxEl?.value != null ? parseInt(htfMaxEl.value, 10) : null,
    notes: notesEl?.value.trim() || '',
    stipends,
    longevity_notes: longevityEl?.value.trim() || '',
    further_incentives_notes: furtherEl?.value.trim() || '',
    is_non_union: nonUnionEl?.checked || false,
    no_cba: document.getElementById('no-cba-checkbox')?.checked || false,
  };
  // Always include experience_to_step so clearing all bands actually persists
  result.experience_to_step = stepBands;
  return result;
}

function renderSourceFiles(rules) {
  const el = document.getElementById('detail-source-files');
  if (!el) return;
  const srcUrl = (rules.source_url || '').trim();
  const cbaKey = (rules.cba_pdf_key || '').trim();
  const srcHref = srcUrl
    ? (srcUrl.startsWith('/api/') ? srcUrl + '?key=' + encodeURIComponent(adminKey) : srcUrl)
    : '';
  const cbaHref = cbaKey
    ? `/api/admin/cba/pdf/${cbaKey}?key=${encodeURIComponent(adminKey)}`
    : '';

  // Wire up the "Compare PDF" button in the grid header
  const compareBtn = document.getElementById('pdf-compare-btn');
  if (compareBtn) {
    if (srcHref) {
      compareBtn.style.display = 'inline-block';
      compareBtn._pdfHref = srcHref;
      compareBtn._pdfLabel = 'Salary Schedule PDF';
    } else {
      compareBtn.style.display = 'none';
      compareBtn._pdfHref = '';
    }
  }
  // Close panel if district changed and no PDF
  if (!srcHref) closePdfCompare();

  const row = (icon, label, href, attachHandler, deleteHandler) => `
    <div style="display:flex;align-items:center;gap:10px;padding:9px 12px;background:#f5f0eb;border:1px solid #d6cbbf;border-radius:6px;">
      <span style="font-size:13px;font-weight:600;color:#56493c;min-width:130px;">${icon} ${label}</span>
      ${href
        ? `<a href="${href}" target="_blank" style="font-size:12px;color:#3a5a78;text-decoration:underline;">View PDF</a>
           <button onclick="${deleteHandler}()" style="font-size:11px;padding:2px 8px;background:#fff5f5;color:#c53030;border:1px solid #fed7d7;border-radius:4px;cursor:pointer;">✕ Remove</button>`
        : '<span style="font-size:12px;color:#8c7a64;">Not attached</span>'}
      <label style="margin-left:auto;cursor:pointer;padding:3px 10px;font-size:12px;background:#fff;color:#56493c;border:1px solid #d6cbbf;border-radius:4px;white-space:nowrap;">
        📎 ${href ? 'Replace' : 'Attach'} PDF
        <input type="file" accept=".pdf" style="display:none;" onchange="${attachHandler}(this)">
      </label>
    </div>`;
  el.innerHTML = `<div style="display:flex;flex-direction:column;gap:6px;margin-bottom:8px;">
    ${row('📄', 'Salary Schedule', srcHref, '_attachSourcePdf', '_deleteSourcePdf')}
    ${row('📋', 'CBA', cbaHref, '_attachCbaPdf', '_deleteCbaPdf')}
  </div>`;
}

// ── PDF.js viewer state ────────────────────────────────────────────────────
let _pdfDoc = null;
let _pdfCurrentPage = 1;
let _pdfUrl = null;
let _pdfRendering = false;
let _pdfZoomLevel = 1.0;
let _pdfSearchText = '';
const _pdfHighlightMap = {}; // pageNum → raw lineBody text for highlighting

(function _initPdfJs() {
  if (typeof pdfjsLib !== 'undefined') {
    pdfjsLib.GlobalWorkerOptions.workerSrc =
      'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.worker.min.js';
  }
})();

async function _pdfLoad(url, pageNum) {
  if (!url) return;
  const wrap = document.getElementById('pdf-canvas-wrap');
  const loading = document.getElementById('pdf-loading');
  if (!wrap) return;

  // Show loading state
  wrap.style.display = 'none';
  if (loading) { loading.style.display = 'flex'; }

  try {
    if (typeof pdfjsLib === 'undefined') throw new Error('PDF.js not loaded');
    if (_pdfUrl !== url) {
      _pdfDoc = await pdfjsLib.getDocument(url).promise;
      _pdfUrl = url;
    }
    _pdfCurrentPage = Math.max(1, Math.min(pageNum || 1, _pdfDoc.numPages));
    await _pdfRenderPage(_pdfCurrentPage);
  } catch(e) {
    if (loading) loading.textContent = 'Could not load PDF: ' + e.message;
    return;
  }

  if (loading) loading.style.display = 'none';
  wrap.style.display = 'flex';
}

async function _pdfRenderPage(pageNum) {
  if (!_pdfDoc || _pdfRendering) return;
  _pdfRendering = true;
  try {
    const page = await _pdfDoc.getPage(pageNum);
    const canvas = document.getElementById('pdf-canvas');
    if (!canvas) return;
    const wrap = document.getElementById('pdf-canvas-wrap');
    const containerWidth = Math.max((wrap ? (wrap.clientWidth || wrap.offsetWidth) : 0) || 760, 300) - 32;
    const unscaled = page.getViewport({ scale: 1 });
    const scale = Math.min(2, containerWidth / unscaled.width) * _pdfZoomLevel;
    const viewport = page.getViewport({ scale });
    canvas.width = viewport.width;
    canvas.height = viewport.height;
    await page.render({ canvasContext: canvas.getContext('2d'), viewport }).promise;
    _pdfCurrentPage = pageNum;
    const info = document.getElementById('pdf-page-info');
    if (info) info.textContent = `p.\u00A0${pageNum}\u00A0/\u00A0${_pdfDoc.numPages}`;
    const zoomInfo = document.getElementById('pdf-zoom-info');
    if (zoomInfo) zoomInfo.textContent = Math.round(_pdfZoomLevel * 100) + '%';
    if (wrap) wrap.scrollTop = 0;
    await _pdfRenderTextLayer(page, viewport);
  } finally {
    _pdfRendering = false;
  }
}

async function _pdfRenderTextLayer(page, viewport) {
  const container = document.getElementById('pdf-text-layer');
  if (!container || typeof pdfjsLib === 'undefined') return;
  container.innerHTML = '';
  container.style.width = viewport.width + 'px';
  container.style.height = viewport.height + 'px';
  try {
    const textContent = await page.getTextContent();
    await pdfjsLib.renderTextLayer({ textContentSource: textContent, container, viewport }).promise;
  } catch(_) {
    return; // scanned PDF — no text layer, silently skip
  }
  if (_pdfSearchText) _pdfHighlightMatches(container, _pdfSearchText);
}

function _pdfHighlightMatches(container, searchText) {
  const spans = Array.from(container.querySelectorAll('span'));
  if (!spans.length) return;

  // Build full concatenated text and track per-span char ranges
  let fullText = '';
  const spanData = spans.map(span => {
    const start = fullText.length;
    fullText += span.textContent || '';
    return { span, start, end: fullText.length };
  });

  // Try matching longest prefix of search words that exists in the text
  const needle = searchText.toLowerCase().replace(/\s+/g, ' ').trim();
  const haystack = fullText.toLowerCase();
  const words = needle.split(' ').filter(Boolean);
  let matchStart = -1, matchEnd = -1;
  for (let len = words.length; len >= Math.min(3, words.length); len--) {
    const phrase = words.slice(0, len).join(' ');
    const idx = haystack.indexOf(phrase);
    if (idx !== -1) { matchStart = idx; matchEnd = idx + phrase.length; break; }
  }
  if (matchStart === -1) return;

  for (const { span, start, end } of spanData) {
    if (end > matchStart && start < matchEnd) span.classList.add('pdf-highlight');
  }
  const first = container.querySelector('.pdf-highlight');
  if (first) setTimeout(() => first.scrollIntoView({ behavior: 'smooth', block: 'center' }), 120);
}

async function _pdfPrevPage() {
  if (_pdfDoc && _pdfCurrentPage > 1) await _pdfRenderPage(_pdfCurrentPage - 1);
}
async function _pdfNextPage() {
  if (_pdfDoc && _pdfCurrentPage < _pdfDoc.numPages) await _pdfRenderPage(_pdfCurrentPage + 1);
}
async function _pdfZoom(delta) {
  _pdfZoomLevel = Math.max(0.5, Math.min(4, _pdfZoomLevel + delta));
  if (_pdfDoc) await _pdfRenderPage(_pdfCurrentPage);
}

function _openPdfPanel(url, labelText, pageNum) {
  const panel = document.getElementById('pdf-compare-panel');
  const labelEl = document.getElementById('pdf-compare-label');
  const btn = document.getElementById('pdf-compare-btn');
  if (!panel) return;
  if (labelEl) labelEl.textContent = labelText;
  panel.style.display = 'block';
  panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  if (btn) btn.textContent = '\u2715 Hide PDF';
  requestAnimationFrame(() => _pdfLoad(url, pageNum || 1));
}

function togglePdfCompare() {
  const panel = document.getElementById('pdf-compare-panel');
  const btn = document.getElementById('pdf-compare-btn');
  if (!panel) return;
  const isOpen = panel.style.display !== 'none';
  if (isOpen) {
    closePdfCompare();
  } else {
    const href = btn && btn._pdfHref || '';
    if (!href) return;
    _openPdfPanel(href, '\uD83D\uDCC4 ' + (btn._pdfLabel || 'Source PDF'), 1);
  }
}

function closePdfCompare() {
  const panel = document.getElementById('pdf-compare-panel');
  const btn = document.getElementById('pdf-compare-btn');
  if (panel) panel.style.display = 'none';
  if (btn) btn.textContent = '\uD83D\uDCC4 Compare PDF';
  _pdfDoc = null;
  _pdfUrl = null;
  _pdfZoomLevel = 1.0;
  _pdfSearchText = '';
}

function openCbaPdfPage(pageNum) {
  const cbaKey = (_currentRules && _currentRules.cba_pdf_key || '').trim();
  if (!cbaKey) return;
  _pdfSearchText = _pdfHighlightMap[pageNum] || '';
  const url = `/api/admin/cba/pdf/${cbaKey}?key=${encodeURIComponent(adminKey)}`;
  _openPdfPanel(url, `\uD83D\uDCCB CBA \u2014 p.\u00A0${pageNum}`, pageNum);
}

function _renderCbaNotesLinks(cbaKey, notesText) {
  const el = document.getElementById('cba-notes-links');
  if (!el) return;
  if (!cbaKey || !notesText) { el.style.display = 'none'; return; }

  // Reset highlight map for this render
  Object.keys(_pdfHighlightMap).forEach(k => delete _pdfHighlightMap[k]);

  // Parse lines for [... p. N ...] citation pattern
  const lines = notesText.split('\n');
  const items = lines.map(line => {
    if (!line.trim()) return '';
    const m = line.match(/\[([^\]]*?p\.\s*(\d+)[^\]]*)\]\s*$/);
    if (m) {
      const pageNum = parseInt(m[2], 10);
      const citationText = m[1];
      const rawBody = line.replace(/\[.*?\]\s*$/, '').replace(/^[•\-\*]\s*/, '').trim();
      _pdfHighlightMap[pageNum] = rawBody;
      const lineBody = esc(rawBody);
      return `<div onclick="openCbaPdfPage(${pageNum})"
        style="display:flex;align-items:baseline;justify-content:space-between;gap:8px;padding:5px 10px;border-radius:5px;cursor:pointer;transition:background .12s;"
        onmouseover="this.style.background='#ede7df'" onmouseout="this.style.background='transparent'">
        <span style="font-size:13px;color:#332e2a;">${lineBody}</span>
        <span style="font-size:11px;color:#3a5a78;white-space:nowrap;font-style:italic;flex-shrink:0;">${esc(citationText)} \u2192</span>
      </div>`;
    }
    // Non-cited line (e.g. "Note: ..." or blank separator)
    return `<div style="padding:3px 10px;font-size:12px;color:#6b5c4d;font-style:italic;">${esc(line)}</div>`;
  }).filter(Boolean).join('');

  if (!items) { el.style.display = 'none'; return; }

  el.innerHTML = `
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px;">
      <span style="font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.5px;color:#888;">Click rule \u2192 open CBA to page</span>
      <button onclick="document.getElementById('cba-notes-links').style.display='none'"
        style="background:none;border:none;font-size:14px;color:#aaa;cursor:pointer;line-height:1;padding:0 2px;"
        title="Close">\u00d7</button>
    </div>
    ${items}`;
  el.style.display = 'block';
}

function renderHistoryList(snapshots) {
  if (!snapshots.length) {
    document.getElementById('detail-history').innerHTML = '<p class="section-empty">No version history yet. History is saved automatically each time you import.</p>';
    return;
  }

  const rows = snapshots.map(s => {
    const date = s.imported_at ? new Date(s.imported_at).toLocaleString() : '—';
    const pdfBtn = s.pdf_key
      ? `<a href="/api/admin/salary-wizard/pdf/${s.pdf_key}?key=${encodeURIComponent(adminKey)}" target="_blank"
           style="padding:2px 8px;font-size:11px;background:#f4f6ee;color:#3a5a78;border:1px solid #bee3f8;border-radius:4px;text-decoration:none;font-weight:600;white-space:nowrap;">
           📄 PDF</a>`
      : '';
    return `<tr>
      <td><input type="checkbox" class="history-row-cb" value="${s.id}" onchange="_updateHistoryBatchBtn()"></td>
      <td>${s.id}</td>
      <td>${esc(s.school_year || '—')}</td>
      <td>${date}</td>
      <td style="display:flex;gap:6px;align-items:center;">${pdfBtn}<button class="history-restore-btn" onclick="confirmRestoreSnapshot(${s.id},'${esc(s.school_year || '')}')">Restore</button><button class="history-delete-btn" onclick="confirmDeleteSnapshot(${s.id})">Delete</button></td>
    </tr>`;
  }).join('');

  document.getElementById('detail-history').innerHTML = `
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:8px;">
      <label style="font-size:12px;color:#56493c;cursor:pointer;display:flex;align-items:center;gap:5px;">
        <input type="checkbox" id="history-select-all" onchange="_toggleSelectAllHistory(this)"> Select all
      </label>
      <button id="history-batch-delete-btn" onclick="confirmBatchDeleteSnapshots()"
        style="display:none;padding:4px 12px;font-size:12px;background:#fff5f5;color:#c53030;border:1px solid #feb2b2;border-radius:4px;cursor:pointer;font-weight:600;">
        Delete Selected
      </button>
    </div>
    <table class="history-table">
      <thead><tr><th></th><th>ID</th><th>School Year</th><th>Saved At</th><th></th></tr></thead>
      <tbody>${rows}</tbody>
    </table>`;
}

function _toggleSelectAllHistory(cb) {
  document.querySelectorAll('.history-row-cb').forEach(c => c.checked = cb.checked);
  _updateHistoryBatchBtn();
}

function _updateHistoryBatchBtn() {
  const checked = document.querySelectorAll('.history-row-cb:checked').length;
  const btn = document.getElementById('history-batch-delete-btn');
  if (btn) btn.style.display = checked > 0 ? 'inline-block' : 'none';
  // Sync select-all checkbox
  const all = document.querySelectorAll('.history-row-cb').length;
  const selAll = document.getElementById('history-select-all');
  if (selAll) selAll.checked = checked === all && all > 0;
}

async function confirmBatchDeleteSnapshots() {
  const checked = Array.from(document.querySelectorAll('.history-row-cb:checked')).map(c => parseInt(c.value));
  if (!checked.length) return;
  if (!confirm(`Delete ${checked.length} version snapshot${checked.length > 1 ? 's' : ''}? This cannot be undone.`)) return;
  try {
    await Promise.all(checked.map(id =>
      fetch(`/api/admin/salary-history/${id}`, { method: 'DELETE', headers: { 'X-Admin-Key': adminKey } })
    ));
    const yearQ = _currentSchoolYear ? '?school_year=' + encodeURIComponent(_currentSchoolYear) : '';
    const histResp = await fetch(`/api/admin/salary-history/${encodeURIComponent(_currentDistrict)}${yearQ}`, { headers: { 'X-Admin-Key': adminKey } });
    if (histResp.ok) { const hd = await histResp.json(); renderHistoryList(hd.snapshots || []); }
  } catch(e) {
    alert('Delete failed: ' + e.message);
  }
}

async function confirmDeleteSnapshot(snapshotId) {
  if (!confirm(`Delete version snapshot #${snapshotId}? This cannot be undone.`)) return;
  try {
    const resp = await fetch(`/api/admin/salary-history/${snapshotId}`, { method: 'DELETE', headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) { const d = await resp.json(); throw new Error(d.detail); }
    const yearQ = _currentSchoolYear ? '?school_year=' + encodeURIComponent(_currentSchoolYear) : '';
    const histResp = await fetch(`/api/admin/salary-history/${encodeURIComponent(_currentDistrict)}${yearQ}`, { headers: { 'X-Admin-Key': adminKey } });
    if (histResp.ok) { const hd = await histResp.json(); renderHistoryList(hd.snapshots || []); }
  } catch(e) {
    alert('Delete failed: ' + e.message);
  }
}

async function confirmRestoreSnapshot(snapshotId, schoolYear) {
  if (!confirm(`Restore from snapshot #${snapshotId}${schoolYear ? ' (' + schoolYear + ')' : ''}?\n\nThis will replace the current salary data with the snapshot version. A backup of the current data will be saved first.`)) return;
  try {
    const resp = await fetch(`/api/admin/salary-history/${snapshotId}/restore`, { method: 'POST', headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) { const d = await resp.json(); throw new Error(d.detail); }
    const data = await resp.json();
    alert(`Restored ${data.rows_restored} rows for ${data.district_name} (${data.school_year}).`);
    openSalaryDetail(data.district_name, data.school_year, { pushState: false });
  } catch(e) {
    alert('Restore failed: ' + e.message);
  }
}

function _openChangeYearModal(districtName, oldYear) {
  const newYear = prompt(`Change school year for ${districtName}:\n\nCurrent: ${oldYear}\n\nEnter new school year (e.g., 2025-2026):`, oldYear);
  if (!newYear || newYear === oldYear) return;
  _doChangeYear(districtName, oldYear, newYear.trim());
}

async function _doChangeYear(districtName, oldYear, newYear) {
  const btn = event?.target;
  if (btn) btn.disabled = true;
  try {
    const resp = await fetch(`/api/admin/salary-wizard/district/${encodeURIComponent(districtName)}/change-year`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify({ old_school_year: oldYear, new_school_year: newYear }),
    });
    if (!resp.ok) {
      const d = await resp.json();
      throw new Error(d.detail || 'HTTP ' + resp.status);
    }
    const result = await resp.json();
    alert(`✓ Moved ${result.rows_copied} rows from ${oldYear} → ${newYear}`);
    // Reload salary table
    loadSalary(true);
  } catch(e) {
    alert('❌ Failed to change year: ' + e.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ── Trash ─────────────────────────────────────────────────────────────────

function _renderTrash(trashed) {
  const el = document.getElementById('salary-trashed-body');
  if (!el) return;
  if (!trashed.length) {
    el.innerHTML = '<p style="color:#888;font-size:13px;padding:12px;">Trash is empty.</p>';
    return;
  }
  const rows = trashed.map(d => {
    const distJs = esc(d.district_name).replace(/'/g, "\\'");
    const yearJs = esc(d.school_year || '').replace(/'/g, "\\'");
    const salRange = d.min_salary && d.max_salary
      ? `$${Math.round(d.min_salary / 1000)}k – $${Math.round(d.max_salary / 1000)}k`
      : '–';
    return `<tr>
      <td><strong>${esc(d.district_name)}</strong></td>
      <td>${esc(d.school_year)}</td>
      <td>${d.row_count} rows · ${d.lane_count} lanes</td>
      <td>${salRange}</td>
      <td style="font-size:11px;color:#6b5c4d;white-space:nowrap;">${esc(d.updated_at || '—')}</td>
      <td style="white-space:nowrap;">
        <button onclick="event.stopPropagation();_restoreFromTrash('${distJs}','${yearJs}')"
          style="background:#276749;color:#fff;border:none;border-radius:4px;padding:4px 10px;font-size:12px;cursor:pointer;margin-right:4px;">Restore</button>
        <button onclick="event.stopPropagation();_permanentlyDelete('${distJs}','${yearJs}')"
          style="background:#c53030;color:#fff;border:none;border-radius:4px;padding:4px 10px;font-size:12px;cursor:pointer;">Delete</button>
      </td>
    </tr>`;
  }).join('');
  el.innerHTML = `
    <div style="overflow-x:auto;-webkit-overflow-scrolling:touch;">
    <table style="min-width:640px;">
      <thead><tr>
        <th>District</th><th>Year</th><th>Size</th><th>Salary Range</th><th>Deleted</th><th></th>
      </tr></thead>
      <tbody>${rows}</tbody>
    </table>
    </div>`;
}

async function _restoreFromTrash(district, year) {
  try {
    const resp = await fetch(`/api/admin/salary-wizard/district/${encodeURIComponent(district)}/status`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify({ status: 'staged', school_year: year }),
    });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    loadSalary(true);
  } catch(e) {
    alert('Restore failed: ' + e.message);
  }
}

async function _permanentlyDelete(district, year) {
  if (!confirm(`Permanently delete ${district} (${year})? This cannot be undone.`)) return;
  try {
    const resp = await fetch(
      `/api/admin/salary-wizard/district/${encodeURIComponent(district)}?school_year=${encodeURIComponent(year)}&permanent=true`,
      { method: 'DELETE', headers: { 'X-Admin-Key': adminKey } }
    );
    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      throw new Error(detail.detail || 'HTTP ' + resp.status);
    }
    // Remove from local data and re-render
    if (_lastSalaryData) {
      _lastSalaryData.districts = _lastSalaryData.districts.filter(
        d => !(d.district_name === district && d.school_year === year)
      );
      renderSalary(_lastSalaryData);
    }
    showToast(`Deleted ${district} (${year})`, 'success');
  } catch(e) {
    alert('Delete failed: ' + e.message);
    tabLoaded.salary = false;
    loadSalary(true);
  }
}

async function _emptyTrash() {
  if (!_lastSalaryData) return;
  const trashed = _lastSalaryData.districts.filter(d => d.status === 'trashed');
  if (!trashed.length) { alert('Trash is already empty.'); return; }
  if (!confirm(`Permanently delete ${trashed.length} item${trashed.length > 1 ? 's' : ''} from trash? This cannot be undone.`)) return;
  let deleted = 0;
  try {
    for (const d of trashed) {
      console.log('Deleting:', d.district_name, d.school_year);
      const resp = await fetch(
        `/api/admin/salary-wizard/district/${encodeURIComponent(d.district_name)}?school_year=${encodeURIComponent(d.school_year)}&permanent=true`,
        { method: 'DELETE', headers: { 'X-Admin-Key': adminKey } }
      );
      if (!resp.ok) {
        const detail = await resp.json().catch(() => ({}));
        console.error('Delete failed:', d.district_name, d.school_year, resp.status, detail);
        throw new Error(`Failed to delete ${d.district_name} (${d.school_year}): ${detail.detail || resp.status}`);
      }
      const result = await resp.json();
      console.log('Delete result:', result);
      deleted++;
    }
    showToast(`Permanently deleted ${deleted} item${deleted > 1 ? 's' : ''}`, 'success');
    tabLoaded.salary = false;
    loadSalary(true);
  } catch(e) {
    alert('Empty trash failed: ' + e.message);
    tabLoaded.salary = false;
    loadSalary(true);
  }
}

// ── District Aliases (Feature 3) ──────────────────────────────────────────
let _aliasesLoaded = false;
let _aliasCollapsed = true;

function _toggleAliasPanel() {
  _aliasCollapsed = !_aliasCollapsed;
  const panel = document.getElementById('alias-panel');
  const icon = document.getElementById('alias-collapse-icon');
  if (panel) panel.style.display = _aliasCollapsed ? 'none' : '';
  if (icon) icon.style.transform = _aliasCollapsed ? 'rotate(-90deg)' : '';
  if (!_aliasCollapsed && !_aliasesLoaded) _loadAliases();
}

async function _loadAliases() {
  try {
    const resp = await fetch('/api/admin/salary-aliases', { headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();
    const aliases = data.aliases || {};
    const count = Object.keys(aliases).length;
    const countEl = document.getElementById('alias-count');
    if (countEl) countEl.textContent = `(${count})`;
    const tbody = document.getElementById('alias-table-body');
    if (!count) {
      tbody.innerHTML = '<tr><td colspan="3" class="section-empty">No aliases configured.</td></tr>';
      return;
    }
    tbody.innerHTML = Object.entries(aliases).sort((a, b) => a[0].localeCompare(b[0])).map(([alias, canonical]) =>
      `<tr>
        <td>${esc(alias)}</td>
        <td>${esc(canonical)}</td>
        <td>
          <button onclick="_deleteAlias('${esc(alias).replace(/'/g, "\\'")}')" style="padding:2px 8px;font-size:11px;background:#fff5f5;color:#c53030;border:1px solid #fed7d7;border-radius:4px;cursor:pointer;">Del</button>
        </td>
      </tr>`
    ).join('');
    _aliasesLoaded = true;
  } catch(e) {
    const tbody = document.getElementById('alias-table-body');
    if (tbody) tbody.innerHTML = `<tr><td colspan="3" style="color:#c53030;padding:6px 8px;">Failed to load: ${esc(e.message)}</td></tr>`;
  }
}

async function _addAlias() {
  const aliasEl = document.getElementById('alias-input');
  const canonicalEl = document.getElementById('alias-canonical-input');
  const alias = (aliasEl?.value || '').trim();
  const canonical = (canonicalEl?.value || '').trim();
  if (!alias || !canonical) { alert('Both alias and canonical name are required.'); return; }
  try {
    const resp = await fetch('/api/admin/salary-aliases', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify({ alias, canonical }),
    });
    if (!resp.ok) { const d = await resp.json(); throw new Error(d.detail || 'HTTP ' + resp.status); }
    aliasEl.value = '';
    canonicalEl.value = '';
    _loadAliases();
    showToast('Alias added', 'success');
  } catch(e) {
    alert('Add alias failed: ' + e.message);
  }
}

async function _deleteAlias(alias) {
  if (!confirm(`Delete alias "${alias}"?`)) return;
  try {
    const resp = await fetch('/api/admin/salary-aliases', {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify({ alias }),
    });
    if (!resp.ok) { const d = await resp.json(); throw new Error(d.detail || 'HTTP ' + resp.status); }
    _loadAliases();
    showToast('Alias deleted', 'success');
  } catch(e) {
    alert('Delete alias failed: ' + e.message);
  }
}

