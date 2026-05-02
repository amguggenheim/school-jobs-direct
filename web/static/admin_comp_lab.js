// Comp Lab — admin frontend module.
//
// Renders into a container element, fetches /api/admin/comp-lab/analyses for
// the dropdown, and on Run POSTs to /api/admin/comp-lab/run, injecting the
// returned memo HTML.
//
// Exposes:
//   window.renderCompLab(containerEl) — initialize the panel inside containerEl

(function () {
  'use strict';

  function _getKey() {
    // admin_core.js stores the admin key in sessionStorage under 'adminKey'
    // and strips it from the URL after first load — check session first.
    try {
      const k = sessionStorage.getItem('adminKey');
      if (k) return k;
    } catch (_e) {}
    if (typeof getApiKey === 'function') return getApiKey();
    if (typeof window.getApiKey === 'function') return window.getApiKey();
    if (typeof window.adminKey === 'string' && window.adminKey) return window.adminKey;
    const m = window.location.search.match(/[?&]key=([^&]+)/);
    return m ? decodeURIComponent(m[1]) : '';
  }

  function _esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  async function _fetchJSON(url, opts) {
    const key = _getKey();
    const headers = Object.assign(
      { 'X-Admin-Key': key, 'Content-Type': 'application/json' },
      (opts && opts.headers) || {}
    );
    const resp = await fetch(url, Object.assign({}, opts, { headers }));
    if (!resp.ok) {
      let detail = resp.statusText;
      let raw = '';
      try {
        raw = await resp.text();
        try { detail = JSON.parse(raw).detail || detail; } catch (_e) {}
      } catch (_e) {}
      const e = new Error(`${resp.status}: ${detail}`);
      e.responseBody = raw && raw !== detail ? raw.slice(0, 400) : '';
      throw e;
    }
    return resp.json();
  }

  // Cache district list across runs in this session
  let _districtCache = null;

  async function _loadDistricts() {
    if (_districtCache) return _districtCache;
    try {
      const data = await _fetchJSON('/api/districts');
      const names = Array.isArray(data) ? data.map(d => d.name || d).filter(Boolean) :
                    (data.districts || []).map(d => d.name || d).filter(Boolean);
      names.sort();
      _districtCache = names;
      return names;
    } catch (_e) {
      _districtCache = [];
      return [];
    }
  }

  function _buildSkeleton(container) {
    container.innerHTML = `
      <div style="max-width:1000px;">
        <style>
          .cl-form { background:#faf8f5; border:1px solid #d6cbbf; border-radius:10px; padding:20px 22px; margin-bottom:20px; }
          .cl-form h3 { margin:0 0 4px; font-size:15px; color:#44403c; }
          .cl-form .sub { margin:0 0 16px; font-size:12px; color:#8c7a64; line-height:1.5; }
          .cl-section { margin-bottom:14px; }
          .cl-section .label { display:block; font-size:11px; font-weight:600; color:#44403c; margin-bottom:6px; text-transform:uppercase; letter-spacing:0.6px; }
          .cl-pills { display:flex; flex-wrap:wrap; gap:6px; }
          .cl-pill { display:inline-flex; align-items:center; padding:6px 12px; font-size:12px; background:#fff; border:1px solid #d6cbbf; border-radius:14px; cursor:pointer; user-select:none; transition:all 0.12s; color:#44403c; }
          .cl-pill:hover { border-color:#3a5a78; background:#f0e9df; }
          .cl-pill.active { background:#3a5a78; border-color:#3a5a78; color:#fff; }
          .cl-pill.active.gold { background:#c19a3a; border-color:#c19a3a; color:#2a241e; }
          .cl-pill .count { opacity:0.7; margin-left:6px; font-size:10px; }
          .cl-input { width:100%; padding:7px 10px; font-size:12px; border:1px solid #d6cbbf; border-radius:6px; background:#fff; }
          .cl-row { display:grid; grid-template-columns:2fr 1fr; gap:14px; margin-bottom:14px; }
          @media (max-width:720px) { .cl-row { grid-template-columns:1fr; } }
        </style>
        <div class="cl-form">
          <h3>Comp Lab</h3>
          <p class="sub">Click pills to choose. Output is a 1-page memo with HR/comp or union framing — same numbers, different framing.</p>

          <div class="cl-section">
            <span class="label">Analysis</span>
            <div id="cl-analysis-pills" class="cl-pills"></div>
            <p id="cl-analysis-desc" style="margin:6px 0 0;font-size:11px;color:#a89880;line-height:1.4;font-style:italic;"></p>
          </div>

          <div class="cl-row">
            <div class="cl-section" style="margin-bottom:0;">
              <span class="label">District</span>
              <input type="text" id="cl-district-input" class="cl-input" placeholder="Type to search districts…" autocomplete="off">
              <div id="cl-district-suggest" style="position:absolute;background:#fff;border:1px solid #d6cbbf;border-radius:4px;max-height:240px;overflow-y:auto;font-size:12px;z-index:20;display:none;box-shadow:0 4px 12px rgba(0,0,0,0.08);"></div>
              <div id="cl-district-chip" style="margin-top:6px;display:none;"></div>
            </div>
            <div class="cl-section" style="margin-bottom:0;">
              <span class="label">Sample experience (years)</span>
              <input type="number" id="cl-exp" value="5" min="0" max="40" class="cl-input">
            </div>
          </div>

          <div class="cl-section">
            <span class="label">Peer set</span>
            <div id="cl-peer-pills" class="cl-pills"></div>
            <div id="cl-custom-wrap" style="display:none;margin-top:10px;padding:10px;background:#fff;border:1px solid #d6cbbf;border-radius:6px;position:relative;">
              <div id="cl-chips" style="display:flex;flex-wrap:wrap;gap:4px;margin-bottom:8px;min-height:24px;"></div>
              <input type="text" id="cl-chip-input" placeholder="Type a district name to add…" autocomplete="off" class="cl-input">
              <div id="cl-chip-suggest" style="position:absolute;background:#fff;border:1px solid #d6cbbf;border-radius:4px;max-height:200px;overflow-y:auto;font-size:12px;z-index:15;display:none;box-shadow:0 4px 12px rgba(0,0,0,0.08);"></div>
            </div>
          </div>

          <div class="cl-section">
            <span class="label">Lane (click to multi-select)</span>
            <div id="cl-lane-pills" class="cl-pills"></div>
          </div>
          <div style="display:flex;gap:14px;align-items:center;flex-wrap:wrap;">
            <div>
              <span style="font-size:11px;font-weight:600;color:#44403c;margin-right:8px;">View:</span>
              <label style="font-size:12px;cursor:pointer;margin-right:10px;">
                <input type="radio" name="cl-view" value="district" checked> HR / Comp
              </label>
              <label style="font-size:12px;cursor:pointer;">
                <input type="radio" name="cl-view" value="union"> Union / Member
              </label>
            </div>
            <div>
              <label style="font-size:11px;font-weight:600;color:#44403c;margin-right:6px;">School year (optional):</label>
              <input type="text" id="cl-year" placeholder="2024-2025" style="padding:6px;font-size:12px;border:1px solid #d6cbbf;border-radius:4px;width:120px;">
            </div>
            <button id="cl-run" style="padding:8px 18px;background:#3a5a78;color:white;border:none;border-radius:6px;font-weight:600;font-size:13px;cursor:pointer;">Run Analysis</button>
          </div>
        </div>
        <div id="cl-status" style="font-size:12px;color:#8c7a64;margin-bottom:10px;"></div>
        <div id="cl-output"></div>
      </div>
    `;
  }

  // Pill state: track current selection on dataset attributes
  // for analysis/peer-set (single-select) and lane (multi-select).
  function _populateAnalyses(container, analyses) {
    const wrap = container.querySelector('#cl-analysis-pills');
    const desc = container.querySelector('#cl-analysis-desc');
    wrap.innerHTML = analyses.map((a, i) =>
      `<span class="cl-pill${i === 0 ? ' active' : ''}" data-id="${_esc(a.id)}">${_esc(a.label)}</span>`
    ).join('');
    wrap.dataset.value = analyses[0] ? analyses[0].id : '';
    function _updateDesc() {
      const cur = analyses.find(a => a.id === wrap.dataset.value);
      desc.textContent = cur ? cur.description : '';
    }
    wrap.querySelectorAll('.cl-pill').forEach(el => {
      el.addEventListener('click', () => {
        wrap.querySelectorAll('.cl-pill').forEach(p => p.classList.remove('active'));
        el.classList.add('active');
        wrap.dataset.value = el.dataset.id;
        _updateDesc();
      });
    });
    _updateDesc();
  }

  function _populatePeerSets(container, peerGroups) {
    const wrap = container.querySelector('#cl-peer-pills');
    const cwrap = container.querySelector('#cl-custom-wrap');
    const items = peerGroups.map(p =>
      `<span class="cl-pill" data-id="${_esc(p.id)}">${_esc(p.label)}<span class="count">${p.districts.length}</span></span>`
    );
    items.push(`<span class="cl-pill gold" data-id="custom">Custom — pick districts</span>`);
    // Default-active first named group.
    wrap.innerHTML = items.join('');
    const first = wrap.querySelector('.cl-pill');
    if (first) {
      first.classList.add('active');
      wrap.dataset.value = first.dataset.id;
    }
    wrap.querySelectorAll('.cl-pill').forEach(el => {
      el.addEventListener('click', () => {
        wrap.querySelectorAll('.cl-pill').forEach(p => p.classList.remove('active'));
        el.classList.add('active');
        wrap.dataset.value = el.dataset.id;
        cwrap.style.display = el.dataset.id === 'custom' ? 'block' : 'none';
      });
    });
  }

  function _populateLanes(container) {
    const wrap = container.querySelector('#cl-lane-pills');
    const lanes = ['BA', 'BA+15', 'BA+30', 'BA+45', 'BA+60', 'MA', 'MA+15', 'MA+30', 'MA+45', 'MA+60', 'MA+90', 'PhD'];
    wrap.innerHTML = lanes.map(l =>
      `<span class="cl-pill${l === 'MA' ? ' active' : ''}" data-id="${_esc(l)}">${_esc(l)}</span>`
    ).join('');
    wrap.dataset.values = JSON.stringify(['MA']);
    wrap.querySelectorAll('.cl-pill').forEach(el => {
      el.addEventListener('click', () => {
        const cur = JSON.parse(wrap.dataset.values || '[]');
        const id = el.dataset.id;
        const idx = cur.indexOf(id);
        if (idx >= 0) {
          // Don't allow removing the last lane.
          if (cur.length > 1) { cur.splice(idx, 1); el.classList.remove('active'); }
        } else {
          cur.push(id);
          el.classList.add('active');
        }
        wrap.dataset.values = JSON.stringify(cur);
      });
    });
  }

  // Custom-peer chip picker. Stores selected districts on the wrap element's
  // dataset.chips as JSON array. Backend accepts up to 25 districts.
  function _wireChipPicker(container) {
    const wrap = container.querySelector('#cl-custom-wrap');
    const chipsEl = container.querySelector('#cl-chips');
    const input = container.querySelector('#cl-chip-input');
    const suggest = container.querySelector('#cl-chip-suggest');
    if (!wrap) return;

    let chips = [];

    function _renderChips() {
      chipsEl.innerHTML = chips.map((d, i) =>
        `<span class="cl-chip" data-i="${i}" style="display:inline-flex;align-items:center;gap:4px;padding:3px 8px;background:#3a5a78;color:#fff;border-radius:12px;font-size:11px;">
           ${_esc(d)}
           <span data-x="${i}" style="cursor:pointer;font-weight:bold;">×</span>
         </span>`
      ).join('');
      chipsEl.querySelectorAll('[data-x]').forEach(el => {
        el.addEventListener('click', () => {
          chips.splice(parseInt(el.dataset.x, 10), 1);
          _renderChips();
        });
      });
      wrap.dataset.chips = JSON.stringify(chips);
    }

    function _showSuggestions(q) {
      const lower = q.toLowerCase().trim();
      if (!lower) { suggest.style.display = 'none'; return; }
      const matches = (_districtCache || [])
        .filter(d => d.toLowerCase().includes(lower) && !chips.includes(d))
        .slice(0, 8);
      if (!matches.length) { suggest.style.display = 'none'; return; }
      suggest.innerHTML = matches.map(m =>
        `<div data-d="${_esc(m)}" style="padding:6px 10px;cursor:pointer;border-bottom:1px solid #f0eae2;">${_esc(m)}</div>`
      ).join('');
      // Position suggestions under the input
      const r = input.getBoundingClientRect();
      const wr = wrap.getBoundingClientRect();
      suggest.style.left = (r.left - wr.left) + 'px';
      suggest.style.top = (r.bottom - wr.top + 2) + 'px';
      suggest.style.width = r.width + 'px';
      suggest.style.display = 'block';
      suggest.querySelectorAll('[data-d]').forEach(el => {
        el.addEventListener('mousedown', (ev) => {
          ev.preventDefault();
          if (chips.length >= 25) return;
          chips.push(el.dataset.d);
          input.value = '';
          suggest.style.display = 'none';
          _renderChips();
        });
      });
    }

    input.addEventListener('input', () => _showSuggestions(input.value));
    input.addEventListener('blur', () => setTimeout(() => { suggest.style.display = 'none'; }, 150));
    input.addEventListener('focus', () => _showSuggestions(input.value));
  }

  function _populateDistricts(container, names) {
    const input = container.querySelector('#cl-district-input');
    const suggest = container.querySelector('#cl-district-suggest');
    const chipWrap = container.querySelector('#cl-district-chip');
    if (!names.length) {
      input.placeholder = '(no districts loaded)';
      input.disabled = true;
      return;
    }
    // Default to a sensible benchmark.
    const preferred = ['Cherry Creek School District', 'Cherry Creek Schools',
                       'Denver Public Schools', 'Boulder Valley SD'];
    let defaultPick = '';
    for (const p of preferred) { if (names.includes(p)) { defaultPick = p; break; } }
    if (!defaultPick) defaultPick = names[0];

    function _selectDistrict(name) {
      chipWrap.innerHTML = `<span class="cl-pill active" style="cursor:pointer;">${_esc(name)} <span style="margin-left:6px;">×</span></span>`;
      chipWrap.style.display = 'block';
      chipWrap.dataset.value = name;
      input.value = '';
      input.style.display = 'none';
      suggest.style.display = 'none';
      chipWrap.querySelector('.cl-pill').addEventListener('click', () => {
        chipWrap.style.display = 'none';
        chipWrap.dataset.value = '';
        input.style.display = '';
        input.value = '';
        input.focus();
      });
    }

    function _showSuggestions(q) {
      const lower = q.toLowerCase().trim();
      const matches = (lower
        ? names.filter(n => n.toLowerCase().includes(lower))
        : names).slice(0, 12);
      if (!matches.length) { suggest.style.display = 'none'; return; }
      suggest.innerHTML = matches.map(m =>
        `<div data-d="${_esc(m)}" style="padding:7px 12px;cursor:pointer;border-bottom:1px solid #f0eae2;">${_esc(m)}</div>`
      ).join('');
      const r = input.getBoundingClientRect();
      const cwrap = input.closest('.cl-section').getBoundingClientRect();
      suggest.style.left = (r.left - cwrap.left) + 'px';
      suggest.style.top = (r.bottom - cwrap.top + 2) + 'px';
      suggest.style.width = r.width + 'px';
      suggest.style.display = 'block';
      suggest.querySelectorAll('[data-d]').forEach(el => {
        el.addEventListener('mousedown', (ev) => {
          ev.preventDefault();
          _selectDistrict(el.dataset.d);
        });
      });
    }

    input.addEventListener('input', () => _showSuggestions(input.value));
    input.addEventListener('focus', () => _showSuggestions(input.value));
    input.addEventListener('blur', () => setTimeout(() => { suggest.style.display = 'none'; }, 150));

    _selectDistrict(defaultPick);
  }

  async function _runAnalysis(container) {
    const status = container.querySelector('#cl-status');
    const out = container.querySelector('#cl-output');
    const btn = container.querySelector('#cl-run');
    const analysisId = container.querySelector('#cl-analysis-pills').dataset.value || '';
    const district = container.querySelector('#cl-district-chip').dataset.value || '';
    const peerSet = container.querySelector('#cl-peer-pills').dataset.value || '';
    const exp = parseInt(container.querySelector('#cl-exp').value, 10) || 0;
    const lanesArr = JSON.parse(container.querySelector('#cl-lane-pills').dataset.values || '["MA"]');
    const lane = lanesArr.length === 1 ? lanesArr[0] : lanesArr;
    const year = container.querySelector('#cl-year').value.trim();
    const view = (container.querySelector('input[name="cl-view"]:checked') || { value: 'district' }).value;

    if (!analysisId || !district) {
      status.textContent = 'Choose an analysis and district first.';
      return;
    }

    btn.disabled = true;
    btn.textContent = 'Running…';
    status.textContent = 'Running analysis…';
    out.innerHTML = '';

    try {
      const body = {
        analysis_id: analysisId,
        district: district,
        peer_set: peerSet,
        view: view,
        sample_exp: exp,
        sample_lane: lane,
      };
      if (year) body.year = year;
      // If custom peer mode, attach the chip-picked districts.
      if (peerSet === 'custom') {
        const wrap = container.querySelector('#cl-custom-wrap');
        let chips = [];
        try { chips = JSON.parse(wrap.dataset.chips || '[]'); } catch (_e) {}
        if (!chips.length) {
          status.textContent = 'Custom peer set requires at least one district. Type and click below to add chips.';
          btn.disabled = false; btn.textContent = 'Run Analysis';
          return;
        }
        body.peer_districts = chips;
      }

      const resp = await _fetchJSON('/api/admin/comp-lab/run', {
        method: 'POST', body: JSON.stringify(body),
      });
      out.innerHTML = resp.html || '';
      status.textContent = '';
      if (resp.data && resp.data.data_sufficient === false) {
        status.textContent = 'Analysis returned with insufficient-data note (see memo below).';
      }
    } catch (err) {
      // Surface the actual backend error detail rather than a generic message.
      // err.message is shaped like "500: Comp Lab analysis failed" — augment
      // with the raw response text if we can.
      let detail = err.message || 'Unknown error';
      if (err.responseBody) detail += ' — ' + err.responseBody;
      status.innerHTML = `<span style="color:#a83737;font-weight:600;">Error:</span> ${_esc(detail)}<br><small style="color:#8c7a64;">Try refreshing the page or check the analysis params (district + peer set + lane). If this keeps happening, screenshot + log the analysis_id you picked.</small>`;
    } finally {
      btn.disabled = false;
      btn.textContent = 'Run Analysis';
    }
  }

  async function renderCompLab(container) {
    if (!container) return;
    if (container.dataset.compLabReady === '1') return;
    container.dataset.compLabReady = '1';

    _buildSkeleton(container);

    try {
      const meta = await _fetchJSON('/api/admin/comp-lab/analyses');
      _populateAnalyses(container, meta.analyses || []);
      _populatePeerSets(container, meta.peer_groups || []);
    } catch (err) {
      container.querySelector('#cl-status').textContent = 'Failed to load analyses: ' + err.message;
      return;
    }

    _populateLanes(container);

    const districts = await _loadDistricts();
    _populateDistricts(container, districts);

    _wireChipPicker(container);
    container.querySelector('#cl-run').addEventListener('click', () => _runAnalysis(container));
  }

  window.renderCompLab = renderCompLab;
})();
