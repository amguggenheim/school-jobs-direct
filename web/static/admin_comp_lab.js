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
      <div style="max-width:900px;">
        <div style="background:#faf8f5;border:1px solid #d6cbbf;border-radius:10px;padding:18px 20px;margin-bottom:20px;">
          <h3 style="margin:0 0 4px;font-size:15px;color:#44403c;">Comp Lab</h3>
          <p style="margin:0 0 14px;font-size:12px;color:#8c7a64;">
            Pick an analysis, district, and peer set. Output is a 1-page memo with
            HR/comp framing or union framing — same numbers, different framing.
          </p>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:10px;">
            <div>
              <label style="display:block;font-size:11px;font-weight:600;color:#44403c;margin-bottom:4px;">Analysis</label>
              <select id="cl-analysis" style="width:100%;padding:6px;font-size:12px;border:1px solid #d6cbbf;border-radius:4px;background:#fff;"></select>
              <p id="cl-analysis-desc" style="margin:4px 0 0;font-size:11px;color:#a89880;line-height:1.4;"></p>
            </div>
            <div>
              <label style="display:block;font-size:11px;font-weight:600;color:#44403c;margin-bottom:4px;">District</label>
              <select id="cl-district" style="width:100%;padding:6px;font-size:12px;border:1px solid #d6cbbf;border-radius:4px;background:#fff;"></select>
            </div>
          </div>
          <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;margin-bottom:10px;">
            <div>
              <label style="display:block;font-size:11px;font-weight:600;color:#44403c;margin-bottom:4px;">Peer set</label>
              <select id="cl-peer-set" style="width:100%;padding:6px;font-size:12px;border:1px solid #d6cbbf;border-radius:4px;background:#fff;"></select>
              <div id="cl-custom-wrap" style="display:none;margin-top:8px;padding:8px;background:#fff;border:1px solid #d6cbbf;border-radius:4px;">
                <div id="cl-chips" style="display:flex;flex-wrap:wrap;gap:4px;margin-bottom:6px;min-height:0;"></div>
                <input type="text" id="cl-chip-input" placeholder="Type a district name…" autocomplete="off" style="width:100%;padding:5px;font-size:12px;border:1px solid #d6cbbf;border-radius:3px;">
                <div id="cl-chip-suggest" style="position:absolute;background:#fff;border:1px solid #d6cbbf;border-radius:3px;max-height:200px;overflow-y:auto;font-size:12px;z-index:10;display:none;box-shadow:0 2px 8px rgba(0,0,0,0.08);"></div>
              </div>
            </div>
            <div>
              <label style="display:block;font-size:11px;font-weight:600;color:#44403c;margin-bottom:4px;">Sample experience (years)</label>
              <input type="number" id="cl-exp" value="5" min="0" max="40" style="width:100%;padding:6px;font-size:12px;border:1px solid #d6cbbf;border-radius:4px;">
            </div>
            <div>
              <label style="display:block;font-size:11px;font-weight:600;color:#44403c;margin-bottom:4px;">Sample lane</label>
              <select id="cl-lane" style="width:100%;padding:6px;font-size:12px;border:1px solid #d6cbbf;border-radius:4px;background:#fff;">
                <option value="BA">BA</option>
                <option value="BA+15">BA+15</option>
                <option value="BA+30">BA+30</option>
                <option value="BA+45">BA+45</option>
                <option value="BA+60">BA+60</option>
                <option value="MA" selected>MA</option>
                <option value="MA+15">MA+15</option>
                <option value="MA+30">MA+30</option>
                <option value="MA+45">MA+45</option>
                <option value="MA+60">MA+60</option>
                <option value="MA+90">MA+90</option>
                <option value="PhD">PhD</option>
              </select>
            </div>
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

  function _populateAnalyses(container, analyses) {
    const sel = container.querySelector('#cl-analysis');
    const desc = container.querySelector('#cl-analysis-desc');
    sel.innerHTML = analyses.map(a =>
      `<option value="${_esc(a.id)}">${_esc(a.label)}</option>`
    ).join('');
    const updateDesc = () => {
      const cur = analyses.find(a => a.id === sel.value);
      desc.textContent = cur ? cur.description : '';
    };
    sel.addEventListener('change', updateDesc);
    updateDesc();
  }

  function _populatePeerSets(container, peerGroups) {
    const sel = container.querySelector('#cl-peer-set');
    const opts = peerGroups.map(p =>
      `<option value="${_esc(p.id)}">${_esc(p.label)} (${p.districts.length})</option>`
    );
    opts.push(`<option value="custom">Custom — pick specific districts</option>`);
    sel.innerHTML = opts.join('');

    // Chip picker visibility toggles with peer-set selection
    const wrap = container.querySelector('#cl-custom-wrap');
    sel.addEventListener('change', () => {
      wrap.style.display = sel.value === 'custom' ? 'block' : 'none';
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
    const sel = container.querySelector('#cl-district');
    if (!names.length) {
      sel.innerHTML = '<option value="">(no districts loaded)</option>';
      return;
    }
    sel.innerHTML = names.map(n =>
      `<option value="${_esc(n)}">${_esc(n)}</option>`
    ).join('');
    // Default to Cherry Creek if available — common comp benchmark
    const preferred = ['Cherry Creek Schools', 'Cherry Creek School District',
                       'Denver Public Schools', 'Boulder Valley SD'];
    for (const p of preferred) {
      if (names.includes(p)) { sel.value = p; break; }
    }
  }

  async function _runAnalysis(container) {
    const status = container.querySelector('#cl-status');
    const out = container.querySelector('#cl-output');
    const btn = container.querySelector('#cl-run');
    const analysisId = container.querySelector('#cl-analysis').value;
    const district = container.querySelector('#cl-district').value;
    const peerSet = container.querySelector('#cl-peer-set').value;
    const exp = parseInt(container.querySelector('#cl-exp').value, 10) || 0;
    const lane = container.querySelector('#cl-lane').value;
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

    const districts = await _loadDistricts();
    _populateDistricts(container, districts);

    _wireChipPicker(container);
    container.querySelector('#cl-run').addEventListener('click', () => _runAnalysis(container));
  }

  window.renderCompLab = renderCompLab;
})();
