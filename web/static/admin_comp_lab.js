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
      try {
        const j = await resp.json();
        detail = j.detail || detail;
      } catch (_e) {}
      throw new Error(`${resp.status}: ${detail}`);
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
    opts.push(`<option value="custom">Custom (none — use this district only)</option>`);
    sel.innerHTML = opts.join('');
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

      const resp = await _fetchJSON('/api/admin/comp-lab/run', {
        method: 'POST', body: JSON.stringify(body),
      });
      out.innerHTML = resp.html || '';
      status.textContent = '';
      if (resp.data && resp.data.data_sufficient === false) {
        status.textContent = 'Analysis returned with insufficient-data note (see memo below).';
      }
    } catch (err) {
      status.textContent = 'Error: ' + err.message;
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

    container.querySelector('#cl-run').addEventListener('click', () => _runAnalysis(container));
  }

  window.renderCompLab = renderCompLab;
})();
