// Comp Lab — admin frontend module.
//
// Renders into a container element, fetches /api/admin/comp-lab/analyses for
// metadata, and on Run POSTs to /api/admin/comp-lab/run-multi, injecting each
// returned memo HTML in order.
//
// Exposes:
//   window.renderCompLab(containerEl) — initialize the panel inside containerEl

(function () {
  'use strict';

  const MAX_ANALYSES = 5;
  const MAX_PEERS = 25;

  // Defensive fallback: if backend meta.analyses[].needs is missing, derive
  // needs from the analysis id. Keep in sync with web/services/comp_lab.py.
  // Mirror of ANALYSIS_CATALOG[i].needs in web/services/comp_lab.py. Used only
  // when the backend response is missing the `needs` field (cache stampede /
  // schema drift). Keep these in lockstep.
  const FALLBACK_NEEDS = {
    peer_comp_at_point: ['focal district', 'peer set', 'experience point', 'single lane'],
    salary_growth_vs_peers: ['focal district', 'peer set', 'experience point', 'single lane', 'year range'],
    stipend_gap_matrix: ['focal district', 'peer set'],
    recruiting_curve_ba0: ['focal district', 'peer set'],
    top_of_scale: ['focal district', 'peer set', 'single lane'],
    lane_premium: ['focal district', 'peer set', 'single lane'],
    cola_adjusted: ['focal district', 'peer set', 'experience point', 'single lane'],
    lifetime_ladder: ['focal district', 'peer set', 'experience point', 'single lane'],
    total_comp_snapshot: ['focal district', 'peer set', 'experience point', 'single lane', 'stipend role'],
    time_to_top: ['focal district', 'peer set', 'single lane'],
    step_value_stagnation: ['focal district', 'peer set', 'single lane'],
    cost_of_parity: ['focal district', 'peer set'],
    specialist_comparison_table: ['focal district', 'peer set', 'specialist category'],
  };

  // Display order for the category bands. Anything not listed lands at the
  // end under "Other". Mirror of comp_lab.ANALYSIS_CATALOG[i].category.
  const CATEGORY_ORDER = [
    'Position vs peers',
    'Career trajectory',
    'Specific gaps',
    'Comparative reference',
  ];

  // Categories that pull from the jobs table (not just salary_schedules) get
  // a small badge so it's clear to the operator which inputs they need.
  const CATEGORIES_USING_JOB_DATA = new Set(['Comparative reference']);

  // Friendly bullet lines for each `needs` token. Order = display order.
  const NEED_BULLETS = [
    ['focal district', '<strong>Focal district</strong> &mdash; the district you’re analyzing (search box below)'],
    ['peer set', '<strong>Peer set</strong> &mdash; districts to compare against (region accordion)'],
    ['experience point', '<strong>Experience point</strong> &mdash; a single value (default 5)'],
    ['experience range', '<strong>Experience range</strong> &mdash; set both Sample exp start and Sample exp end'],
    ['single lane', '<strong>Lane</strong> &mdash; single lane required (click one)'],
    ['multi-lane', '<strong>Lanes</strong> &mdash; click multiple lanes to compare'],
    ['year', '<strong>Year</strong> &mdash; set Year start (default = latest year)'],
    ['year range', '<strong>Year range</strong> &mdash; set Year start and Year end'],
    ['stipend role', '<strong>Stipend role</strong> &mdash; pick a category below (SpEd / Bilingual / NBCT / Hard-to-fill)'],
    ['specialist category', '<strong>Specialist category</strong> &mdash; pick a role below (SpEd / Bilingual / NBCT / ESL / Math / Science)'],
  ];

  function _needsForAnalysis(a) {
    if (a && Array.isArray(a.needs) && a.needs.length) return a.needs.slice();
    if (a && a.id && FALLBACK_NEEDS[a.id]) return FALLBACK_NEEDS[a.id].slice();
    return [];
  }

  function _isHrOnly(a) {
    return !!(a && (a.hr_only === true || a.hr_only === 'true'));
  }

  // Hardcoded fallback region map. Used only if backend meta.regions is
  // absent. Districts not in this map land in "Other".
  const FALLBACK_REGION_MAP = {
    'Denver Metro': [
      'Adams 12 Five Star Schools', 'Adams County School District 14',
      'Aurora Public Schools', 'Boulder Valley School District', 'Boulder Valley SD',
      'Brighton 27J Schools', 'Cherry Creek School District', 'Cherry Creek Schools',
      'Denver Public Schools', 'Douglas County School District', 'Douglas County SD',
      'Englewood Schools', 'Jefferson County Public Schools', 'Jeffco Public Schools',
      'Littleton Public Schools', 'Mapleton Public Schools',
      'Sheridan School District', 'Sheridan SD', 'St. Vrain Valley Schools',
      'St. Vrain Valley School District', 'Westminster Public Schools',
    ],
    'Pikes Peak': [
      'Academy School District 20', 'Cheyenne Mountain School District 12',
      'Colorado Springs School District 11', 'Falcon School District 49',
      'Fountain-Fort Carson School District 8', 'Harrison School District 2',
      'Lewis-Palmer School District 38', 'Manitou Springs School District 14',
      'Widefield School District 3',
    ],
    'Northern Colorado': [
      'Greeley-Evans School District 6', 'Poudre School District',
      'Thompson School District', 'Weld RE-4', 'Weld RE-5J',
      'Eaton RE-2', 'Windsor RE-4',
    ],
    'Western Slope': [
      'Mesa County Valley School District 51', 'Garfield Re-2',
      'Roaring Fork School District', 'Aspen School District',
      'Eagle County School District', 'Summit School District',
      'Steamboat Springs School District',
    ],
    'Southern Colorado': [
      'Pueblo School District 60', 'Pueblo County School District 70',
      'Canon City Schools', 'Florence-Penrose School District',
    ],
    'Central Mountains': [
      'Park County RE-2', 'Lake County School District',
      'Salida School District', 'Buena Vista School District',
      'Gunnison Watershed School District',
    ],
    'Southwest': [
      'Durango School District 9-R', 'Bayfield School District',
      'Ignacio School District', 'Cortez Re-1', 'Mancos School District',
    ],
    'Boston Metro': [
      'Boston Public Schools', 'Cambridge Public Schools',
      'Newton Public Schools', 'Brookline Public Schools',
      'Somerville Public Schools', 'Quincy Public Schools',
    ],
    'Chicago Suburbs': [
      'Chicago Public Schools', 'Evanston/Skokie School District 65',
      'Oak Park Elementary School District 97', 'New Trier Township High School District 203',
    ],
  };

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

  // Build a region → [districts] map. Prefer meta.regions if backend supplies
  // it. Otherwise fall back: bucket every known district by FALLBACK_REGION_MAP,
  // then any leftover districts go to "Other".
  function _buildRegionMap(meta, allDistricts) {
    if (meta && meta.regions && typeof meta.regions === 'object') {
      // Trust the backend.
      const out = {};
      for (const [region, districts] of Object.entries(meta.regions)) {
        if (Array.isArray(districts) && districts.length) {
          out[region] = districts.slice().sort();
        }
      }
      if (Object.keys(out).length) return out;
    }
    // Fallback. Build reverse lookup from FALLBACK_REGION_MAP.
    const reverse = new Map();
    for (const [region, dists] of Object.entries(FALLBACK_REGION_MAP)) {
      for (const d of dists) reverse.set(d, region);
    }
    const out = {};
    const universe = (allDistricts && allDistricts.length)
      ? allDistricts
      : (function () {
          // Last-resort: union of peer_groups districts.
          const s = new Set();
          for (const pg of (meta && meta.peer_groups) || []) {
            for (const d of pg.districts || []) s.add(d);
          }
          return Array.from(s);
        })();
    for (const d of universe) {
      const r = reverse.get(d) || 'Other';
      if (!out[r]) out[r] = [];
      out[r].push(d);
    }
    for (const r of Object.keys(out)) out[r].sort();
    return out;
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
          .cl-input { width:100%; padding:7px 10px; font-size:12px; border:1px solid #d6cbbf; border-radius:6px; background:#fff; box-sizing:border-box; }
          .cl-row { display:grid; grid-template-columns:2fr 1fr 1fr; gap:14px; margin-bottom:14px; }
          .cl-row-3 { display:grid; grid-template-columns:1fr 1fr 1fr 1fr; gap:14px; margin-bottom:14px; }
          @media (max-width:720px) { .cl-row { grid-template-columns:1fr; } .cl-row-3 { grid-template-columns:1fr 1fr; } }

          /* Accordion (analyses + peer regions). */
          .cl-acc { border:1px solid #d6cbbf; border-radius:6px; background:#fff; overflow:hidden; }
          .cl-acc-head { display:flex; align-items:center; justify-content:space-between; padding:9px 12px; cursor:pointer; user-select:none; background:#f5efe6; font-weight:600; font-size:12px; color:#3a5a78; border-bottom:1px solid transparent; transition:background 0.12s; }
          .cl-acc-head:hover { background:#ece4d4; }
          .cl-acc.open .cl-acc-head { border-bottom-color:#d6cbbf; }
          .cl-acc-caret { font-size:10px; opacity:0.6; transition:transform 0.15s; }
          .cl-acc.open .cl-acc-caret { transform:rotate(90deg); }
          .cl-acc-body { display:none; padding:8px 10px; max-height:280px; overflow-y:auto; }
          .cl-acc.open .cl-acc-body { display:block; }
          .cl-checklist { list-style:none; margin:0; padding:0; }
          .cl-checklist li { display:flex; align-items:flex-start; gap:8px; padding:5px 4px; border-radius:4px; }
          .cl-checklist li:hover { background:#faf6ee; }
          .cl-checklist label { display:flex; align-items:flex-start; gap:8px; cursor:pointer; font-size:12px; color:#44403c; line-height:1.35; flex:1; }
          .cl-checklist label.disabled { opacity:0.45; cursor:not-allowed; }
          .cl-checklist .cl-cb-text { flex:1; }
          .cl-checklist .cl-cb-desc { display:block; font-size:11px; color:#8c7a64; font-style:italic; margin-top:1px; line-height:1.35; }
          .cl-checklist .cl-cb-why { display:block; font-size:11px; color:#6b5e4f; font-style:italic; margin-top:1px; line-height:1.35; }
          .cl-checklist input[type=checkbox] { margin-top:2px; flex-shrink:0; }

          /* Category-grouped analysis accordion. Each category is its own
             collapsible band so the picker reads as 4 buckets, not 13 items. */
          .cl-cat-group { border-top:1px solid #ece4d4; }
          .cl-cat-group:first-child { border-top:none; }
          .cl-cat-head { display:flex; align-items:center; justify-content:space-between; padding:8px 10px; cursor:pointer; user-select:none; background:#fbf7ee; font-size:11px; font-weight:600; color:#3a5a78; text-transform:uppercase; letter-spacing:0.6px; transition:background 0.12s; }
          .cl-cat-head:hover { background:#f5eedd; }
          .cl-cat-caret { font-size:9px; opacity:0.6; transition:transform 0.15s; margin-right:6px; }
          .cl-cat-group.open .cl-cat-caret { transform:rotate(90deg); }
          .cl-cat-body { display:none; padding:4px 8px 8px; }
          .cl-cat-group.open .cl-cat-body { display:block; }
          .cl-cat-meta { display:flex; align-items:center; gap:8px; font-weight:400; text-transform:none; letter-spacing:0; }
          .cl-cat-count { font-size:10px; color:#8c7a64; }
          .cl-cat-badge { font-size:9px; font-weight:600; color:#c19a3a; background:#fffaeb; border:1px solid #e6cf92; border-radius:9px; padding:1px 7px; letter-spacing:0.4px; }

          /* Region accordion specifics. */
          .cl-region-list { display:flex; flex-direction:column; gap:6px; }
          .cl-region-head { display:flex; align-items:center; justify-content:space-between; padding:8px 11px; background:#f5efe6; cursor:pointer; user-select:none; border:1px solid #d6cbbf; border-radius:5px; font-size:12px; color:#3a5a78; font-weight:600; }
          .cl-region-head:hover { background:#ece4d4; }
          .cl-region.open .cl-region-head { border-bottom-left-radius:0; border-bottom-right-radius:0; }
          .cl-region-meta { display:flex; align-items:center; gap:10px; }
          .cl-region-meta .count { font-size:11px; color:#8c7a64; font-weight:400; }
          .cl-region-body { display:none; padding:6px 10px 8px; border:1px solid #d6cbbf; border-top:none; border-bottom-left-radius:5px; border-bottom-right-radius:5px; background:#fff; max-height:240px; overflow-y:auto; }
          .cl-region.open .cl-region-body { display:block; }
          .cl-region-all { font-size:11px; color:#8c7a64; cursor:pointer; user-select:none; padding:2px 6px; border-radius:3px; }
          .cl-region-all:hover { background:rgba(58,90,120,0.08); color:#3a5a78; }

          /* Guidance box: live updates as analyses are toggled. */
          .cl-guidance { border:1px solid #3a5a78; background:#f3f6fa; border-radius:6px; padding:11px 14px; margin:10px 0 16px; font-size:12px; color:#2a3e54; line-height:1.55; }
          .cl-guidance .gh { font-weight:600; color:#3a5a78; margin-bottom:4px; font-size:11px; text-transform:uppercase; letter-spacing:0.6px; }
          .cl-guidance ul { margin:4px 0 0 0; padding-left:18px; }
          .cl-guidance li { margin:2px 0; }
          .cl-guidance .note { margin-top:6px; font-style:italic; color:#5a6b7c; }
          .cl-guidance.empty { border-color:#d6cbbf; background:#faf8f5; color:#8c7a64; font-style:italic; }

          /* Gold-tinted needed-input highlight (subtle). */
          .cl-needed { box-shadow:0 0 0 1px #c19a3a inset, 0 0 0 1px #c19a3a; border-color:#c19a3a !important; }
          .cl-needed-wrap { box-shadow:0 0 0 1px #c19a3a; border-radius:6px; }

          /* Stipend role chip picker (single-select). */
          .cl-stipend { margin-bottom:14px; display:none; }
          .cl-stipend.show { display:block; }

          /* hr_only removal toast. */
          .cl-hr-note { font-size:11px; color:#a83737; background:#fdf3f3; border:1px solid #f0d6d6; border-radius:5px; padding:6px 10px; margin-top:6px; }
        </style>
        <div class="cl-form">
          <h3>Comp Lab</h3>
          <p class="sub">Pick up to 5 analyses, a focal district, peers, and ranges. Output is a memo per analysis with HR/comp or union framing — same numbers, different framing.</p>

          <div class="cl-section">
            <span class="label" id="cl-analysis-label">Analyses (0 selected)</span>
            <div id="cl-analysis-acc" class="cl-acc"></div>
            <div id="cl-guidance" class="cl-guidance empty">Select 1-5 analyses above to begin.</div>
            <div id="cl-hr-note-slot"></div>
          </div>

          <div class="cl-row">
            <div class="cl-section" style="margin-bottom:0;position:relative;">
              <span class="label">Focal district</span>
              <input type="text" id="cl-district-input" class="cl-input" placeholder="Type to search districts…" autocomplete="off">
              <div id="cl-district-suggest" style="position:absolute;background:#fff;border:1px solid #d6cbbf;border-radius:4px;max-height:240px;overflow-y:auto;font-size:12px;z-index:20;display:none;box-shadow:0 4px 12px rgba(0,0,0,0.08);"></div>
              <div id="cl-district-chip" style="margin-top:6px;display:none;"></div>
            </div>
            <div class="cl-section" style="margin-bottom:0;">
              <span class="label">Sample exp start</span>
              <input type="number" id="cl-exp-start" value="5" min="0" max="40" class="cl-input">
            </div>
            <div class="cl-section" style="margin-bottom:0;">
              <span class="label">Sample exp end</span>
              <input type="number" id="cl-exp-end" value="5" min="0" max="40" class="cl-input">
            </div>
          </div>

          <div class="cl-section">
            <span class="label">Peer set <span id="cl-peer-status" style="color:#8c7a64;font-weight:400;text-transform:none;letter-spacing:0;margin-left:6px;">— 0 districts selected</span></span>
            <div id="cl-region-acc" class="cl-region-list"></div>
          </div>

          <div class="cl-section">
            <span class="label">Lane (click to multi-select)</span>
            <div id="cl-lane-pills" class="cl-pills"></div>
          </div>

          <div id="cl-stipend" class="cl-stipend">
            <span class="label">Stipend role</span>
            <div id="cl-stipend-pills" class="cl-pills"></div>
          </div>

          <div class="cl-row" style="grid-template-columns:1fr 1fr 1fr;">
            <div class="cl-section" style="margin-bottom:0;">
              <span class="label">Year start</span>
              <input type="text" id="cl-year-start" placeholder="2024-2025" class="cl-input">
            </div>
            <div class="cl-section" style="margin-bottom:0;">
              <span class="label">Year end</span>
              <input type="text" id="cl-year-end" placeholder="(blank = single year)" class="cl-input">
            </div>
            <div class="cl-section" style="margin-bottom:0;">
              <span class="label">View</span>
              <div style="padding:7px 0;">
                <label style="font-size:12px;cursor:pointer;margin-right:10px;">
                  <input type="radio" name="cl-view" value="district" checked> HR / Comp
                </label>
                <label style="font-size:12px;cursor:pointer;">
                  <input type="radio" name="cl-view" value="union"> Union
                </label>
              </div>
            </div>
          </div>

          <div style="display:flex;gap:14px;align-items:center;flex-wrap:wrap;">
            <label style="font-size:12px;color:#44403c;cursor:pointer;">
              <input type="checkbox" id="cl-real-wage"> Real wage (CPI-adjusted)
            </label>
            <button id="cl-run" style="padding:8px 18px;background:#3a5a78;color:white;border:none;border-radius:6px;font-weight:600;font-size:13px;cursor:pointer;margin-left:auto;">Run Analysis</button>
          </div>
        </div>
        <div id="cl-status" style="font-size:12px;color:#8c7a64;margin-bottom:10px;"></div>
        <div id="cl-output"></div>
      </div>
    `;
  }

  // -------- Analyses (multi-select accordion + checkboxes, max 5) --------
  //
  // _populateAnalyses is re-callable: when the user toggles HR/Union, we
  // re-render to filter out hr_only analyses under view=union. We preserve
  // any still-eligible selection across re-renders.

  function _populateAnalyses(container, analyses, opts) {
    const acc = container.querySelector('#cl-analysis-acc');
    const labelEl = container.querySelector('#cl-analysis-label');
    const view = (opts && opts.view) || 'district';
    const preserveSelected = (opts && opts.preserveSelected) || [];

    // Filter hr_only analyses when in union view.
    const visible = analyses.filter(a => !(view === 'union' && _isHrOnly(a)));

    if (!visible.length) {
      acc.innerHTML = '<div style="padding:12px;font-size:12px;color:#a83737;">No analyses available.</div>';
      acc.dataset.value = '[]';
      _renderGuidance(container, [], analyses);
      _refreshHighlights(container, [], analyses);
      _refreshStipendPicker(container, [], analyses);
      return;
    }

    // Decide initial selection: keep any preserved ids that are still visible;
    // else default to first visible.
    const visibleIds = new Set(visible.map(a => a.id));
    let initial = preserveSelected.filter(id => visibleIds.has(id));
    if (!initial.length) initial = [visible[0].id];

    // Bucket visible analyses by category (with stable order). Backend
    // populates `category` on every entry; if missing for some reason,
    // group under "Other" to preserve the picker.
    const byCategory = new Map();
    for (const cat of CATEGORY_ORDER) byCategory.set(cat, []);
    for (const a of visible) {
      const cat = a.category || 'Other';
      if (!byCategory.has(cat)) byCategory.set(cat, []);
      byCategory.get(cat).push(a);
    }

    function _renderCategoryBand(catName, items) {
      if (!items.length) return '';
      const badge = CATEGORIES_USING_JOB_DATA.has(catName)
        ? '<span class="cl-cat-badge">uses job posting data</span>'
        : '';
      const itemsHtml = items.map((a) => {
        const why = a.why_matters
          ? `<span class="cl-cb-why">${_esc(a.why_matters)}</span>`
          : '';
        return `
          <li>
            <label data-id="${_esc(a.id)}">
              <input type="checkbox" value="${_esc(a.id)}"${initial.includes(a.id) ? ' checked' : ''}>
              <span class="cl-cb-text">
                <strong>${_esc(a.label)}</strong>
                ${why}
                ${a.description ? `<span class="cl-cb-desc">${_esc(a.description)}</span>` : ''}
              </span>
            </label>
          </li>`;
      }).join('');
      // Categories start open so users see the full picker on first open;
      // power users can collapse a band they don't care about.
      return `
        <div class="cl-cat-group open" data-cat="${_esc(catName)}">
          <div class="cl-cat-head">
            <span><span class="cl-cat-caret">▶</span>${_esc(catName)}</span>
            <span class="cl-cat-meta">
              ${badge}
              <span class="cl-cat-count">${items.length}</span>
            </span>
          </div>
          <div class="cl-cat-body">
            <ul class="cl-checklist">${itemsHtml}</ul>
          </div>
        </div>`;
    }

    const bandsHtml = Array.from(byCategory.entries())
      .map(([cat, items]) => _renderCategoryBand(cat, items))
      .join('');

    acc.innerHTML = `
      <div class="cl-acc-head">
        <span id="cl-analysis-head-label">Analyses (${initial.length} selected)</span>
        <span class="cl-acc-caret">▶</span>
      </div>
      <div class="cl-acc-body">
        ${bandsHtml}
      </div>
    `;

    // Per-category collapse toggles (independent of the outer accordion).
    acc.querySelectorAll('.cl-cat-head').forEach(h => {
      h.addEventListener('click', (e) => {
        e.stopPropagation();
        h.parentElement.classList.toggle('open');
      });
    });

    acc.dataset.value = JSON.stringify(initial);

    // Header click toggles open/closed.
    const head = acc.querySelector('.cl-acc-head');
    head.addEventListener('click', () => acc.classList.toggle('open'));

    function _refreshState() {
      const checked = Array.from(acc.querySelectorAll('input[type=checkbox]:checked'));
      const ids = checked.map(c => c.value);

      // Enforce min 1: if zero selected, recheck the first.
      if (ids.length === 0) {
        const firstCb = acc.querySelector('input[type=checkbox]');
        if (firstCb) {
          firstCb.checked = true;
          ids.push(firstCb.value);
        }
      }

      // Enforce max 5: disable unchecked when at cap.
      const atCap = ids.length >= MAX_ANALYSES;
      acc.querySelectorAll('input[type=checkbox]').forEach(cb => {
        const lbl = cb.closest('label');
        if (!cb.checked && atCap) {
          cb.disabled = true;
          if (lbl) {
            lbl.classList.add('disabled');
            lbl.title = 'max 5 analyses per memo';
          }
        } else {
          cb.disabled = false;
          if (lbl) {
            lbl.classList.remove('disabled');
            lbl.removeAttribute('title');
          }
        }
      });

      acc.dataset.value = JSON.stringify(ids);
      const txt = `Analyses (${ids.length} selected)`;
      labelEl.textContent = txt;
      const headLbl = acc.querySelector('#cl-analysis-head-label');
      if (headLbl) headLbl.textContent = txt;

      // Live: guidance, gold-needed highlights, stipend picker visibility.
      _renderGuidance(container, ids, analyses);
      _refreshHighlights(container, ids, analyses);
      _refreshStipendPicker(container, ids, analyses);
    }

    acc.querySelectorAll('input[type=checkbox]').forEach(cb => {
      cb.addEventListener('change', _refreshState);
    });

    _refreshState();
  }

  // -------- Live guidance box --------

  function _unionNeeds(selectedIds, analyses) {
    const byId = new Map(analyses.map(a => [a.id, a]));
    const set = new Set();
    for (const id of selectedIds) {
      const a = byId.get(id);
      if (!a) continue;
      for (const n of _needsForAnalysis(a)) set.add(n);
    }
    return set;
  }

  function _renderGuidance(container, selectedIds, analyses) {
    const box = container.querySelector('#cl-guidance');
    if (!box) return;

    if (!selectedIds || !selectedIds.length) {
      box.classList.add('empty');
      box.innerHTML = 'Select 1-5 analyses above to begin.';
      return;
    }
    box.classList.remove('empty');

    const needs = _unionNeeds(selectedIds, analyses);
    const bullets = NEED_BULLETS
      .filter(([key]) => needs.has(key))
      .map(([, html]) => `<li>${html}</li>`)
      .join('');

    let extras = '';
    if (needs.has('year range')) {
      extras += '<div class="note">Year range note: defaults to last 3 years if you only set Year end.</div>';
    }

    box.innerHTML = `
      <div class="gh">Based on your selection, you’ll now need to set</div>
      <ul>${bullets || '<li>(no extra inputs required)</li>'}</ul>
      ${extras}
    `;
  }

  // -------- Gold-tinted highlight on inputs the analyses actually need --------

  function _refreshHighlights(container, selectedIds, analyses) {
    const needs = _unionNeeds(selectedIds || [], analyses || []);

    const districtInput = container.querySelector('#cl-district-input');
    const districtChip = container.querySelector('#cl-district-chip');
    const peerWrap = container.querySelector('#cl-region-acc');
    const expStart = container.querySelector('#cl-exp-start');
    const expEnd = container.querySelector('#cl-exp-end');
    const lanePills = container.querySelector('#cl-lane-pills');
    const yearStart = container.querySelector('#cl-year-start');
    const yearEnd = container.querySelector('#cl-year-end');

    function _set(el, on, useWrap) {
      if (!el) return;
      const cls = useWrap ? 'cl-needed-wrap' : 'cl-needed';
      el.classList.toggle(cls, !!on);
    }

    _set(districtInput, needs.has('focal district'));
    _set(districtChip, needs.has('focal district'), true);
    _set(peerWrap, needs.has('peer set'), true);

    const wantExp = needs.has('experience point') || needs.has('experience range');
    _set(expStart, wantExp);
    _set(expEnd, wantExp);

    const wantLane = needs.has('single lane') || needs.has('multi-lane');
    _set(lanePills, wantLane, true);

    _set(yearStart, needs.has('year') || needs.has('year range'));
    _set(yearEnd, needs.has('year range'));
  }

  // -------- Stipend role chip picker (single-select) --------

  function _populateStipendPicker(container) {
    const wrap = container.querySelector('#cl-stipend-pills');
    if (!wrap) return;
    const roles = ['SpEd', 'Bilingual', 'NBCT', 'Hard-to-fill'];
    const initial = 'SpEd';
    wrap.innerHTML = roles.map(r =>
      `<span class="cl-pill${r === initial ? ' active gold' : ''}" data-id="${_esc(r)}">${_esc(r)}</span>`
    ).join('');
    wrap.dataset.value = initial;
    wrap.querySelectorAll('.cl-pill').forEach(el => {
      el.addEventListener('click', () => {
        wrap.querySelectorAll('.cl-pill').forEach(p => p.classList.remove('active', 'gold'));
        el.classList.add('active', 'gold');
        wrap.dataset.value = el.dataset.id;
      });
    });
  }

  function _refreshStipendPicker(container, selectedIds, analyses) {
    const section = container.querySelector('#cl-stipend');
    if (!section) return;
    const needs = _unionNeeds(selectedIds || [], analyses || []);
    // Same picker serves both "stipend role" (total_comp_snapshot) and
    // "specialist category" (specialist_comparison_table). The chip values
    // overlap (SpEd/Bilingual/NBCT) and the backend normalizes either into
    // a canonical key, so one picker is enough.
    const showPicker = needs.has('stipend role') || needs.has('specialist category');
    section.classList.toggle('show', showPicker);
    // Update the label so the user sees the right framing.
    const labelEl = section.querySelector('.label');
    if (labelEl) {
      labelEl.textContent = needs.has('specialist category')
        ? 'Specialist category'
        : 'Stipend role';
    }
  }

  // -------- HR-only auto-deselect note --------

  function _showHrOnlyNote(container, removedLabels) {
    const slot = container.querySelector('#cl-hr-note-slot');
    if (!slot || !removedLabels.length) return;
    const label = removedLabels.length === 1
      ? `${removedLabels[0]} is admin-only`
      : `${removedLabels.join(', ')} are admin-only`;
    slot.innerHTML = `<div class="cl-hr-note">${_esc(label)} — removed from selection.</div>`;
    setTimeout(() => { slot.innerHTML = ''; }, 4000);
  }

  // -------- Peer set: region-grouped accordion w/ checkboxes --------

  function _populatePeerRegions(container, regionMap) {
    const wrap = container.querySelector('#cl-region-acc');
    const status = container.querySelector('#cl-peer-status');

    const regionNames = Object.keys(regionMap).sort((a, b) => {
      // Stable natural order; "Other" always last.
      if (a === 'Other') return 1;
      if (b === 'Other') return -1;
      return a.localeCompare(b);
    });

    if (!regionNames.length) {
      wrap.innerHTML = '<div style="padding:12px;font-size:12px;color:#a83737;border:1px solid #d6cbbf;border-radius:5px;background:#fff;">No districts available to pick.</div>';
      wrap.dataset.value = '[]';
      return;
    }

    wrap.innerHTML = regionNames.map((region) => {
      const dists = regionMap[region] || [];
      return `
        <div class="cl-region" data-region="${_esc(region)}">
          <div class="cl-region-head">
            <span>${_esc(region)} <span class="count">(${dists.length})</span></span>
            <span class="cl-region-meta">
              <span class="cl-region-all" data-action="select-all">select all</span>
              <span class="cl-acc-caret">▶</span>
            </span>
          </div>
          <div class="cl-region-body">
            <ul class="cl-checklist">
              ${dists.map(d => `
                <li>
                  <label>
                    <input type="checkbox" value="${_esc(d)}">
                    <span class="cl-cb-text">${_esc(d)}</span>
                  </label>
                </li>
              `).join('')}
            </ul>
          </div>
        </div>
      `;
    }).join('');

    wrap.dataset.value = '[]';

    function _refreshStatus() {
      const all = Array.from(wrap.querySelectorAll('input[type=checkbox]:checked')).map(c => c.value);
      // Dedupe (defensive, no real dupes expected).
      const uniq = Array.from(new Set(all));
      wrap.dataset.value = JSON.stringify(uniq);
      const n = uniq.length;
      status.textContent = `— ${n} district${n === 1 ? '' : 's'} selected${n > MAX_PEERS ? ` (max ${MAX_PEERS})` : ''}`;
      status.style.color = n > MAX_PEERS ? '#a83737' : '#8c7a64';

      // Update each region's "select all" toggle text.
      wrap.querySelectorAll('.cl-region').forEach(reg => {
        const cbs = reg.querySelectorAll('input[type=checkbox]');
        const checkedCbs = reg.querySelectorAll('input[type=checkbox]:checked');
        const toggle = reg.querySelector('[data-action="select-all"]');
        if (!toggle) return;
        if (cbs.length && checkedCbs.length === cbs.length) {
          toggle.textContent = 'clear all';
        } else {
          toggle.textContent = 'select all';
        }
      });
    }

    // Wire up region accordion + select-all + checkbox events.
    wrap.querySelectorAll('.cl-region').forEach(reg => {
      const head = reg.querySelector('.cl-region-head');
      const toggle = reg.querySelector('[data-action="select-all"]');

      head.addEventListener('click', (ev) => {
        // Don't toggle accordion when clicking the "select all" link.
        if (ev.target.closest('[data-action="select-all"]')) return;
        reg.classList.toggle('open');
      });

      if (toggle) {
        toggle.addEventListener('click', (ev) => {
          ev.stopPropagation();
          const cbs = reg.querySelectorAll('input[type=checkbox]');
          const allChecked = Array.from(cbs).every(cb => cb.checked);
          cbs.forEach(cb => { cb.checked = !allChecked; });
          _refreshStatus();
        });
      }

      reg.querySelectorAll('input[type=checkbox]').forEach(cb => {
        cb.addEventListener('change', _refreshStatus);
      });
    });

    _refreshStatus();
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
      chipWrap.innerHTML = `<span class="cl-pill active gold" style="cursor:pointer;">${_esc(name)} <span style="margin-left:6px;">×</span></span>`;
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

  // -------- Run --------

  function _renderResults(out, results, analyses) {
    out.innerHTML = '';
    const labelById = new Map((analyses || []).map(a => [a.id, a.label]));
    results.forEach((r, i) => {
      const wrap = document.createElement('div');
      wrap.style.marginBottom = '24px';

      const aid = r.analysis_id || (r && r.data && r.data.analysis_id) || '';
      const label = labelById.get(aid) || aid || `Analysis ${i + 1}`;

      // Header bar
      const header = document.createElement('div');
      header.style.cssText = 'padding:8px 12px;background:#f5efe6;border:1px solid #d6cbbf;border-bottom:none;border-radius:6px 6px 0 0;font-size:12px;font-weight:600;color:#3a5a78;';
      header.textContent = `${i + 1}. ${label}`;
      wrap.appendChild(header);

      const body = document.createElement('div');
      body.style.cssText = 'border:1px solid #d6cbbf;border-top:none;border-radius:0 0 6px 6px;padding:14px 16px;background:#fff;';

      if (r.error) {
        body.innerHTML = `<div style="color:#a83737;font-size:13px;"><strong>Failed:</strong> ${_esc(r.error)}</div>`;
      } else if (r.html) {
        body.innerHTML = r.html;
      } else {
        body.innerHTML = '<div style="color:#8c7a64;font-style:italic;font-size:12px;">(no memo HTML returned)</div>';
      }

      wrap.appendChild(body);
      out.appendChild(wrap);
    });
  }

  async function _runAnalysis(container, analysesMeta) {
    const status = container.querySelector('#cl-status');
    const out = container.querySelector('#cl-output');
    const btn = container.querySelector('#cl-run');

    // Multi-analysis selection.
    const accAnalysis = container.querySelector('#cl-analysis-acc');
    let analysisIds = [];
    try { analysisIds = JSON.parse(accAnalysis.dataset.value || '[]'); } catch (_e) {}

    const district = container.querySelector('#cl-district-chip').dataset.value || '';

    // Multi-peer selection from regions.
    const regionAcc = container.querySelector('#cl-region-acc');
    let customPeers = [];
    try { customPeers = JSON.parse(regionAcc.dataset.value || '[]'); } catch (_e) {}

    const expStartRaw = container.querySelector('#cl-exp-start').value.trim();
    const expEndRaw = container.querySelector('#cl-exp-end').value.trim();
    const expStart = expStartRaw === '' ? null : parseInt(expStartRaw, 10);
    const expEnd = expEndRaw === '' ? null : parseInt(expEndRaw, 10);

    const lanesArr = JSON.parse(container.querySelector('#cl-lane-pills').dataset.values || '["MA"]');
    const lane = lanesArr.length === 1 ? lanesArr[0] : lanesArr;

    const yearStart = container.querySelector('#cl-year-start').value.trim();
    const yearEnd = container.querySelector('#cl-year-end').value.trim();
    const view = (container.querySelector('input[name="cl-view"]:checked') || { value: 'district' }).value;
    const realWage = container.querySelector('#cl-real-wage').checked;

    if (!analysisIds.length) {
      status.textContent = 'Pick at least one analysis.';
      return;
    }
    if (analysisIds.length > MAX_ANALYSES) {
      status.textContent = `Max ${MAX_ANALYSES} analyses per run.`;
      return;
    }
    if (!district) {
      status.textContent = 'Pick a focal district.';
      return;
    }
    if (!customPeers.length) {
      status.textContent = 'Pick at least one peer district from the regions.';
      return;
    }
    if (customPeers.length > MAX_PEERS) {
      status.textContent = `Too many peers (${customPeers.length}); max ${MAX_PEERS}.`;
      return;
    }

    btn.disabled = true;
    btn.textContent = 'Running…';
    status.textContent = `Running ${analysisIds.length} analysis(es)…`;
    out.innerHTML = '';
    // Slot a progress bar between status and output. Slow-fills 0→70% over
    // 30s, pulses, then snaps to 100% on success or red on error.
    let pb = null;
    let pbHost = container.querySelector('#cl-pbar-host');
    if (!pbHost) {
      pbHost = document.createElement('div');
      pbHost.id = 'cl-pbar-host';
      pbHost.style.cssText = 'max-width:520px;margin:6px 0 12px;';
      status.parentNode.insertBefore(pbHost, status.nextSibling);
    }
    pbHost.innerHTML = '';
    if (typeof ProgressBar !== 'undefined') {
      pb = ProgressBar.attach(pbHost);
    }

    const body = {
      analysis_ids: analysisIds,
      district: district,
      peer_set: 'custom',
      peer_districts: customPeers,
      sample_lane: lane,
      view: view,
    };
    if (expStart !== null && !Number.isNaN(expStart)) body.sample_exp_start = expStart;
    if (expEnd !== null && !Number.isNaN(expEnd)) body.sample_exp_end = expEnd;
    if (yearStart) body.year_start = yearStart;
    if (yearEnd) body.year_end = yearEnd;
    if (realWage) body.real_wage = true;

    // If any selected analysis needs a stipend role or specialist category,
    // include the picker value. The picker is shared between the two needs;
    // backend normalizes either field into a canonical key.
    const needsUnion = _unionNeeds(analysisIds, analysesMeta || []);
    if (needsUnion.has('stipend role') || needsUnion.has('specialist category')) {
      const stipendWrap = container.querySelector('#cl-stipend-pills');
      const stipendVal = (stipendWrap && stipendWrap.dataset.value) || 'SpEd';
      if (needsUnion.has('stipend role')) body.stipend_category = stipendVal;
      if (needsUnion.has('specialist category')) body.specialist_category = stipendVal;
    }

    try {
      const resp = await _fetchJSON('/api/admin/comp-lab/run-multi', {
        method: 'POST', body: JSON.stringify(body),
      });
      const results = (resp && Array.isArray(resp.results)) ? resp.results : [];
      if (!results.length) {
        status.textContent = 'No results returned.';
        if (pb) pb.complete();
      } else {
        _renderResults(out, results, analysesMeta);
        const okCount = results.filter(r => !r.error).length;
        const errCount = results.length - okCount;
        status.textContent = errCount
          ? `${okCount} succeeded, ${errCount} failed (see inline messages).`
          : '';
        if (pb) {
          if (errCount && !okCount) pb.error();
          else pb.complete();
        }
      }
    } catch (err) {
      let detail = err.message || 'Unknown error';
      if (err.responseBody) detail += ' — ' + err.responseBody;
      status.innerHTML = `<span style="color:#a83737;font-weight:600;">Error:</span> ${_esc(detail)}<br><small style="color:#8c7a64;">Try refreshing the page or check the analysis params (district + peers + lane). If this keeps happening, screenshot + log the analysis_ids you picked.</small>`;
      if (pb) pb.error();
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

    let meta = { analyses: [], peer_groups: [] };
    try {
      meta = await _fetchJSON('/api/admin/comp-lab/analyses');
    } catch (err) {
      container.querySelector('#cl-status').textContent = 'Failed to load analyses: ' + err.message;
      return;
    }

    const analyses = meta.analyses || [];
    _populateAnalyses(container, analyses, { view: 'district' });
    _populateLanes(container);
    _populateStipendPicker(container);

    const districts = await _loadDistricts();
    _populateDistricts(container, districts);

    // Build region map (prefer meta.regions, else fallback grouping).
    const regionMap = _buildRegionMap(meta, districts);
    _populatePeerRegions(container, regionMap);

    // View radio: re-render analyses so hr_only items hide under view=union.
    container.querySelectorAll('input[name="cl-view"]').forEach(r => {
      r.addEventListener('change', () => {
        const view = (container.querySelector('input[name="cl-view"]:checked') || { value: 'district' }).value;
        const acc = container.querySelector('#cl-analysis-acc');
        let prevSelected = [];
        try { prevSelected = JSON.parse(acc.dataset.value || '[]'); } catch (_e) {}
        const removedLabels = [];
        if (view === 'union') {
          const byId = new Map(analyses.map(a => [a.id, a]));
          for (const id of prevSelected) {
            const a = byId.get(id);
            if (a && _isHrOnly(a)) removedLabels.push(a.label || id);
          }
        }
        _populateAnalyses(container, analyses, { view, preserveSelected: prevSelected });
        if (removedLabels.length) _showHrOnlyNote(container, removedLabels);
      });
    });

    container.querySelector('#cl-run').addEventListener('click', () => _runAnalysis(container, analyses));
  }

  window.renderCompLab = renderCompLab;
})();
