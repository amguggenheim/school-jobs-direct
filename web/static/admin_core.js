// ── admin_core.js ── Auth, routing, dashboard, health, analytics, ask data, scrape audit, modals, calibration, utility

// ── Auth ──────────────────────────────────────────────────────────────────
let adminKey = sessionStorage.getItem('adminKey') || new URLSearchParams(window.location.search).get('key');
// Seed sessionStorage from URL on first visit so refresh keeps the key,
// then strip the key from the URL so it doesn't linger in history or logs.
if (adminKey) {
  sessionStorage.setItem('adminKey', adminKey);
  if (new URLSearchParams(window.location.search).get('key')) {
    history.replaceState({}, '', window.location.pathname + window.location.hash);
  }
}

if (adminKey) {
  showDashboard();
}

/** Safe JSON parse — returns {ok, data, error} instead of throwing on HTML error pages. */
async function safeJson(resp) {
  const text = await resp.text();
  try { return { ok: true, data: JSON.parse(text) }; }
  catch { return { ok: false, data: null, error: `HTTP ${resp.status} — server returned non-JSON (${text.slice(0, 80)})` }; }
}

function submitKey() {
  const val = document.getElementById('key-input').value.trim();
  if (!val) return;
  adminKey = val;
  sessionStorage.setItem('adminKey', val);
  history.replaceState({}, '', window.location.pathname + window.location.hash);
  // Clear tab-loaded flags so every tab reloads fresh data after login
  Object.keys(tabLoaded).forEach(k => delete tabLoaded[k]);
  showDashboard();
}

document.getElementById('key-input').addEventListener('keydown', e => {
  if (e.key === 'Enter') submitKey();
});

let userRole = 'admin';  // default, updated on login

async function showDashboard() {
  // Check role before showing dashboard
  try {
    const resp = await fetch('/api/admin/role', { headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) { showKeyForm('Invalid key.'); return; }
    const data = await resp.json();
    userRole = data.role || 'guest';
  } catch(e) {
    showKeyForm('Connection error.');
    return;
  }

  document.getElementById('key-overlay').classList.add('hidden');
  initDashboard();

  // Blur restricted tabs for guests
  if (userRole === 'guest') {
    document.body.insertAdjacentHTML('beforeend',
      '<style id="guest-lock">' +
      '#nav-analytics,#nav-backups,#nav-trends,#nav-scrape,#nav-chicago{opacity:0.3!important;pointer-events:none!important;}' +
      '.salary-subtab[data-subtab="active"],.salary-subtab[data-subtab="archived"]{opacity:0.3!important;pointer-events:none!important;}' +
      '#salary-subpanel-active,#salary-subpanel-archived{opacity:0.3!important;pointer-events:none!important;filter:blur(2px)!important;}' +
      '</style>'
    );
    console.log('Guest lock applied, role:', userRole);
  }
}

function showKeyForm(message) {
  sessionStorage.removeItem('adminKey');
  adminKey = null;
  document.getElementById('key-error').textContent = message || '';
  document.getElementById('key-input').value = '';
  document.getElementById('key-overlay').classList.remove('hidden');
}

// ── Tab routing ───────────────────────────────────────────────────────────
const TAB_TITLES = { analytics: 'Analytics', trends: 'Trends', scrape: 'Job Pipeline', salary: 'Salary Data', artemis: 'Artemis', guide: 'Data Guide' };
let activeTab = null;
const tabLoaded = {};

function toggleSidebar() {
  document.getElementById('sidebar').classList.toggle('open');
  document.getElementById('sidebar-overlay').classList.toggle('open');
}

function switchTab(name) {
  if (activeTab === name) return;
  activeTab = name;

  document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.nav-link').forEach(l => l.classList.remove('active'));
  document.getElementById('tab-' + name).classList.add('active');
  document.getElementById('nav-' + name).classList.add('active');
  document.getElementById('topbar-title').textContent = TAB_TITLES[name];
  history.replaceState({}, '', window.location.pathname + '#' + name);

  // Close sidebar on mobile after selecting a tab
  if (window.innerWidth <= 768) {
    document.getElementById('sidebar').classList.remove('open');
    document.getElementById('sidebar-overlay').classList.remove('open');
  }

  if (!tabLoaded[name]) {
    if (name === 'analytics') loadAnalytics();
    if (name === 'trends') initTrendsPanel();
    if (name === 'scrape') loadScrape();
    if (name === 'salary') loadSalary();
    if (name === 'errorlog') loadErrorLog();
  }
}

function _parseDistrictHash(hash) {
  // Parse "#d=District%20Name&y=2025-2026" into {district, year}
  const params = new URLSearchParams(hash);
  return {
    district: params.get('d') || '',
    year: params.get('y') || '',
  };
}

window.addEventListener('hashchange', () => {
  const hash = window.location.hash.slice(1);
  if (hash.startsWith('d=')) {
    // Deep link to a salary district: switch to salary tab first, then open district
    const { district, year } = _parseDistrictHash(hash);
    switchTab('salary');
    // Wait for loadSalary to complete (it sets tabLoaded.salary = true when done)
    const tryOpen = (attempts) => {
      if (window._salaryLoaded) { openSalaryDetail(district, year, { pushState: false }); return; }
      if (attempts > 0) setTimeout(() => tryOpen(attempts - 1), 200);
    };
    tryOpen(15);
  } else {
    const validTabs = ['analytics', 'query', 'scrape', 'salary'];
    if (validTabs.includes(hash)) switchTab(hash);
  }
});

function initDashboard() {
  const hash = window.location.hash.slice(1);
  const validTabs = ['analytics', 'query', 'scrape', 'salary'];
  let startTab = 'analytics';
  let startDistrict = null;
  let startYear = '';
  if (hash.startsWith('d=')) {
    startTab = 'salary';
    const parsed = _parseDistrictHash(hash);
    startDistrict = parsed.district;
    startYear = parsed.year;
  } else if (validTabs.includes(hash)) {
    startTab = hash;
  }
  switchTab(startTab);
  if (startDistrict) {
    const tryOpen = (attempts) => {
      if (window._salaryLoaded) { openSalaryDetail(startDistrict, startYear, { pushState: false }); return; }
      if (attempts > 0) setTimeout(() => tryOpen(attempts - 1), 200);
    };
    tryOpen(15);
  }
  pollHealth();
  if (window._pollHealthInterval) clearInterval(window._pollHealthInterval);
  window._pollHealthInterval = setInterval(pollHealth, 60000);
  pollScrapeStatus();
}

// ── Scrape status polling ─────────────────────────────────────────────────
let _scrapeStatusInterval = null;
let _wasRunning = false;

async function pollScrapeStatus() {
  if (!adminKey) return;
  try {
    const resp = await fetch('/api/admin/scrape-status', { headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) return;
    const data = await resp.json();
    const badge = document.getElementById('scrape-running-badge');

    if (data.running) {
      badge.style.display = 'block';
      _wasRunning = true;
      // Poll frequently while running
      if (!_scrapeStatusInterval) {
        _scrapeStatusInterval = setInterval(pollScrapeStatus, 5000);
      }
    } else {
      badge.style.display = 'none';
      if (_wasRunning) {
        // Scrape just finished — refresh audit data and health badge
        _wasRunning = false;
        tabLoaded.scrape = false;
        if (activeTab === 'scrape') loadScrape();
        pollHealth();
      }
      // Back to slow polling
      if (_scrapeStatusInterval) {
        clearInterval(_scrapeStatusInterval);
        _scrapeStatusInterval = null;
      }
      setTimeout(pollScrapeStatus, 15000);
    }
  } catch {
    setTimeout(pollScrapeStatus, 15000);
  }
}

// ── Health badge ──────────────────────────────────────────────────────────
async function pollHealth() {
  if (!adminKey) return;
  try {
    const resp = await fetch('/api/admin/scrape-health', { headers: { 'X-Admin-Key': adminKey } });
    if (resp.status === 403) { showKeyForm('Invalid admin key.'); return; }
    const data = await resp.json();
    renderHealthBadge(data);
  } catch {
    // silently ignore network errors for polling
  }
}

function renderHealthBadge(data) {
  const badge = document.getElementById('health-badge');
  badge.className = 'status-' + data.status;
  const labels = {
    no_data:  'No Data',
    healthy:  'Healthy',
    issues:   'Warning',
    critical: 'Issues',
  };
  badge.textContent = labels[data.status] || 'Unknown';
}

// ── Analytics tab ─────────────────────────────────────────────────────────
async function loadAnalytics(force) {
  if (!adminKey) return;
  if (tabLoaded.analytics && !force) return;
  tabLoaded.analytics = true;

  const err = document.getElementById('analytics-error');
  const loading = document.getElementById('analytics-loading');
  const content = document.getElementById('analytics-content');
  err.style.display = 'none';
  loading.style.display = 'block';
  content.style.display = 'none';

  function fmtTime(secs) {
    if (!secs) return '–';
    const m = Math.floor(secs / 60), s = secs % 60;
    return m > 0 ? `${m}m ${s}s` : `${s}s`;
  }

  try {
    const days = document.getElementById('analytics-period')?.value || '30';
    const periodLabel = days === '0' ? 'All Time' : `Last ${days} Days`;
    document.querySelectorAll('.analytics-period-label').forEach(el => {
      el.textContent = el.textContent.replace(/\(.*\)/, `(${periodLabel})`);
    });
    const excludeSelf = document.getElementById('exclude-self-toggle')?.checked ? '&exclude_self=true' : '';
    const resp = await fetch(`/api/admin/analytics?days=${days}${excludeSelf}`, { headers: { 'X-Admin-Key': adminKey } });
    if (resp.status === 403) { showKeyForm('Invalid admin key.'); return; }
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();

    document.getElementById('total-views').textContent = (data.total_pageviews ?? 0).toLocaleString();
    document.getElementById('unique-visitors').textContent = (data.unique_visitors ?? 0).toLocaleString();
    document.getElementById('avg-time-on-page').textContent = fmtTime(data.avg_time_on_page_seconds);
    document.getElementById('total-subscribers').textContent = (data.total_subscribers ?? 0).toLocaleString();
    document.getElementById('active-jobs').textContent = (data.active_jobs ?? 0).toLocaleString();
    document.getElementById('return-visitors').textContent = (data.return_visitors ?? 0).toLocaleString();

    // Visit frequency breakdown
    const freqSection = document.getElementById('visit-frequency-section');
    const freqBody = document.getElementById('visit-frequency-body');
    if (freqBody && data.visit_frequency && data.visit_frequency.length > 0) {
      freqBody.innerHTML = data.visit_frequency.map(f => `
        <tr>
          <td>${f.days === 1 ? '1 day' : f.days + ' days'}</td>
          <td>${(f.visitors ?? 0).toLocaleString()}</td>
        </tr>`).join('');
      freqSection.style.display = '';
    }

    const tbody = document.getElementById('daily-stats');
    if (data.daily_stats && data.daily_stats.length > 0) {
      tbody.innerHTML = data.daily_stats.map(day => `
        <tr>
          <td>${esc(day.date)}</td>
          <td>${(day.views ?? 0).toLocaleString()}</td>
          <td>${(day.unique_visitors ?? 0).toLocaleString()}</td>
          <td>${fmtTime(day.avg_time_on_page_seconds)}</td>
        </tr>`).join('');
    } else {
      tbody.innerHTML = '<tr><td colspan="4" style="text-align:center;color:#666;">No data available</td></tr>';
    }

    const pageStatsEl = document.getElementById('page-stats-body');
    if (pageStatsEl && data.page_stats && data.page_stats.length > 0) {
      pageStatsEl.innerHTML = data.page_stats.map(p => `
        <tr>
          <td>${esc(p.path)}</td>
          <td>${(p.views ?? 0).toLocaleString()}</td>
          <td>${(p.unique_visitors ?? 0).toLocaleString()}</td>
          <td>${fmtTime(p.avg_time_on_page_seconds)}</td>
        </tr>`).join('');
    }

    loading.style.display = 'none';
    content.style.display = 'block';

    // Load subscriber list
    loadSubscriberList();
  } catch (e) {
    loading.style.display = 'none';
    err.style.display = 'block';
    err.textContent = e.message;
    tabLoaded.analytics = false;
  }
}

async function loadSubscriberList() {
  try {
    const resp = await fetch('/api/admin/subscribers', { headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const subs = await resp.json();
    const tbody = document.getElementById('subscribers-rows');
    if (!subs.length) {
      tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:#666;">No subscribers yet</td></tr>';
    } else {
      tbody.innerHTML = subs.map(s => {
        const districts = (s.districts || []).join(', ') || '–';
        const freq = s.frequency || '–';
        const date = s.created_at ? new Date(s.created_at).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' }) : '–';
        return `<tr>
          <td style="font-weight:600;">${esc(s.email)}</td>
          <td style="font-size:12px;max-width:200px;word-break:break-word;">${esc(districts)}</td>
          <td>${esc(freq)}</td>
          <td style="white-space:nowrap;">${esc(date)}</td>
          <td><button class="btn btn-sm" onclick="adminUnsubscribe('${esc(s.email)}')" style="font-size:11px;padding:3px 8px;background:#c0826c;color:#fff;border:none;border-radius:4px;cursor:pointer;">Unsub</button></td>
        </tr>`;
      }).join('');
    }
    document.getElementById('subscribers-loading').style.display = 'none';
    document.getElementById('subscribers-body').style.display = 'block';
  } catch (e) {
    document.getElementById('subscribers-loading').textContent = 'Failed to load subscribers.';
  }
}

async function adminUnsubscribe(email) {
  if (!confirm(`Unsubscribe ${email}?`)) return;
  try {
    const resp = await fetch(`/api/admin/subscribers/${encodeURIComponent(email)}`, {
      method: 'DELETE',
      headers: { 'X-Admin-Key': adminKey }
    });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    loadSubscriberList();
  } catch (e) {
    alert('Failed to unsubscribe: ' + e.message);
  }
}

// ── Analytics Query Panel ─────────────────────────────────────────────────

// ── Trends tab ────────────────────────────────────────────────────────────
const TRENDS_LANES = ['BA', 'BA+30', 'MA', 'MA+30', 'MA+60', 'PhD'];
const TRENDS_COLORS = ['#3a6b4e', '#3a5a78', '#a89880', '#c4b8a8', '#7c5c3c', '#d97706'];
let _trendsProgChart = null;


function updateTrendsLane(val) {
  document.getElementById('trends-lane-display').textContent = TRENDS_LANES[parseInt(val)];
}

function updateTrendsCola(val) {
  document.getElementById('trends-cola-display').textContent = parseFloat(val) + '% annual COLA';
}

let _trendsDistrictList = [];  // all available districts
let _trendsSelectedDistricts = [];  // currently selected (max 4)

async function initTrendsPanel() {
  if (!adminKey) return;
  tabLoaded.trends = true;

  // Load district list for searchable picker
  try {
    const resp = await fetch('/api/salary-districts');
    if (!resp.ok) return;
    const data = await resp.json();
    const groups = data.groups || data;
    _trendsDistrictList = [];
    groups.forEach(g => {
      g.districts.forEach(name => _trendsDistrictList.push(name));
    });
    _trendsDistrictList.sort();
    _initTrendsDistrictPicker();
  } catch (e) { /* non-fatal */ }
}

function _initTrendsDistrictPicker() {
  const input = document.getElementById('trends-district-search');
  const dropdown = document.getElementById('trends-district-dropdown');
  if (!input || !dropdown) return;

  input.addEventListener('focus', () => _renderTrendsDropdown());
  input.addEventListener('input', () => _renderTrendsDropdown());
  document.addEventListener('click', (e) => {
    if (!input.contains(e.target) && !dropdown.contains(e.target)) {
      dropdown.style.display = 'none';
    }
  });
}

function _renderTrendsDropdown() {
  const input = document.getElementById('trends-district-search');
  const dropdown = document.getElementById('trends-district-dropdown');
  const q = (input.value || '').toLowerCase().trim();
  const filtered = _trendsDistrictList.filter(d =>
    !_trendsSelectedDistricts.includes(d) && (!q || d.toLowerCase().includes(q))
  );
  if (filtered.length === 0) {
    dropdown.innerHTML = '<div style="padding:8px 10px;font-size:12px;color:#a89880;">No matches</div>';
  } else {
    dropdown.innerHTML = filtered.map(d =>
      `<div onclick="_addTrendsDistrict('${esc(d)}')" style="padding:6px 10px;font-size:12px;color:#44403c;cursor:pointer;border-bottom:1px solid #f5f0eb;" onmouseover="this.style.background='#f5f0eb'" onmouseout="this.style.background='#fff'">${esc(d)}</div>`
    ).join('');
  }
  dropdown.style.display = 'block';
}

function _addTrendsDistrict(name) {
  if (_trendsSelectedDistricts.length >= 4) { return; }
  if (_trendsSelectedDistricts.includes(name)) return;
  _trendsSelectedDistricts.push(name);
  _renderTrendsChips();
  document.getElementById('trends-district-search').value = '';
  document.getElementById('trends-district-dropdown').style.display = 'none';
}

function _removeTrendsDistrict(name) {
  _trendsSelectedDistricts = _trendsSelectedDistricts.filter(d => d !== name);
  _renderTrendsChips();
}

function _renderTrendsChips() {
  const container = document.getElementById('trends-selected-chips');
  container.innerHTML = _trendsSelectedDistricts.map(d =>
    `<span style="display:inline-flex;align-items:center;gap:4px;padding:3px 8px;font-size:11px;background:#3a5a78;color:#fff;border-radius:12px;"><span style="max-width:140px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(d)}</span><span onclick="_removeTrendsDistrict('${esc(d)}')" style="cursor:pointer;font-size:14px;line-height:1;opacity:0.8;">&times;</span></span>`
  ).join('');

  // Update count
  const el = document.getElementById('trends-district-count');
  const n = _trendsSelectedDistricts.length;
  if (n === 0) { el.textContent = 'Select 1-4 districts'; el.style.color = '#8c7a64'; }
  else if (n <= 4) { el.textContent = n + ' district' + (n > 1 ? 's' : '') + ' selected'; el.style.color = '#3a5a78'; }

  // Sync hidden checkboxes for loadSalaryTrends() compat
  const hidden = document.getElementById('trends-district-list');
  hidden.innerHTML = _trendsSelectedDistricts.map(d =>
    `<label><input type="checkbox" name="trends-district" value="${d.replace(/"/g, '&quot;')}" checked></label>`
  ).join('');
}

function updateTrendsDistrictCount() {
  // No-op — handled by _renderTrendsChips now
}

async function loadSalaryTrends() {
  const selected = _trendsSelectedDistricts;
  if (selected.length === 0 || selected.length > 4) { alert('Select 1-4 districts.'); return; }

  const lane = TRENDS_LANES[parseInt(document.getElementById('trends-lane-slider').value)];
  const cola = parseFloat(document.getElementById('trends-cola-slider').value) / 100;

  document.getElementById('salary-trends-loading').style.display = 'block';
  document.getElementById('salary-trends-charts').style.display = 'none';

  try {
    // Fetch progression data for all selected districts
    const results = await Promise.all(selected.map(d =>
      fetch(`/api/admin/trends/progression?district=${encodeURIComponent(d)}&lane=${encodeURIComponent(lane)}`, {
        headers: { 'X-Admin-Key': adminKey }
      }).then(r => r.ok ? r.json() : null)
    ));

    // Fetch anomalies
    const anomalyResp = await fetch('/api/admin/trends/anomalies', { headers: { 'X-Admin-Key': adminKey } });
    const anomalyData = anomalyResp.ok ? await anomalyResp.json() : { alerts: [] };

    // Apply COLA to progression data
    function applyCola(steps) {
      return steps.map(s => ({
        year: s.year,
        salary: Math.round(s.salary * Math.pow(1 + cola, s.year)),
        baseSalary: s.salary
      }));
    }

    // ── Chart 1: Salary Progression (selected lane, all districts) ──
    if (_trendsProgChart) { _trendsProgChart.destroy(); _trendsProgChart = null; }
    const progCanvas = document.getElementById('trends-progression-chart');
    const progDatasets = [];

    // Find the max year across all districts
    const maxYear = Math.max(...results.filter(r => r && r.steps.length).map(r => Math.max(...r.steps.map(s => s.year))));

    results.forEach((resp, i) => {
      if (!resp || !resp.steps.length) return;
      const withCola = applyCola(resp.steps);
      // Extend shorter schedules to maxYear by holding top salary flat
      const lastPoint = withCola[withCola.length - 1];
      if (lastPoint.year < maxYear) {
        for (let y = lastPoint.year + 1; y <= maxYear; y++) {
          withCola.push({ year: y, salary: Math.round(lastPoint.baseSalary * Math.pow(1 + cola, y)) });
        }
      }
      const shortName = selected[i].replace(' School District', '').replace(' Public Schools', '').replace(' Schools', '');
      progDatasets.push({
        label: shortName,
        data: withCola.map(s => ({ x: s.year, y: s.salary })),
        borderColor: TRENDS_COLORS[i],
        backgroundColor: TRENDS_COLORS[i] + '15',
        borderWidth: 2.5,
        pointRadius: 0,
        pointHoverRadius: 4,
        tension: 0.3,
        fill: false,
      });
    });

    document.getElementById('trends-prog-sub').textContent =
      lane + ' lane — ' + selected.length + ' district' + (selected.length > 1 ? 's' : '') +
      (cola > 0 ? ' — ' + (cola * 100) + '% COLA adjusted' : ' — no COLA');

    // Compute Y-axis bounds with 10% padding
    const allProgSalaries = progDatasets.flatMap(ds => ds.data.map(d => d.y));
    const progMin = Math.min(...allProgSalaries);
    const progMax = Math.max(...allProgSalaries);
    const progPad = (progMax - progMin) * 0.1 || 5000;

    const colaNote = document.getElementById('trends-cola-note');
    if (colaNote) colaNote.textContent =
      cola > 0
        ? 'Projected with ' + (cola * 100) + '% annual COLA assumption applied to current schedule rates.'
        : 'Showing current schedule rates without COLA adjustment.';

    _trendsProgChart = new Chart(progCanvas, {
      type: 'line',
      data: { datasets: progDatasets },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: { position: 'top', labels: { font: { size: 11 }, usePointStyle: true } },
          tooltip: {
            callbacks: {
              title: ctx => 'Year ' + ctx[0].parsed.x,
              label: ctx => ctx.dataset.label + ': $' + ctx.parsed.y.toLocaleString()
            }
          },
        },
        scales: {
          x: {
            type: 'linear',
            title: { display: true, text: 'Years of Experience', font: { size: 11 }, color: '#a89880' },
            ticks: { font: { size: 10 }, color: '#a89880' },
            grid: { display: false },
          },
          y: {
            min: Math.floor((progMin - progPad) / 1000) * 1000,
            max: Math.ceil((progMax + progPad) / 1000) * 1000,
            ticks: { callback: v => '$' + (v / 1000).toFixed(0) + 'k', font: { size: 10 }, color: '#a89880' },
            grid: { color: '#ede8e2' },
          },
        },
      },
    });

    // ── YoY Comparison Table ──
    try {
      const yoyResp = await fetch(`/api/analytics/salary-comparison?lane=${encodeURIComponent(lane)}&experience=0`, {
        headers: { 'X-Admin-Key': adminKey }
      });
      if (yoyResp.ok) {
        const yoyData = await yoyResp.json();
        // salary-comparison returns [{district, salary, school_year}] — group by district
        const byDistrict = {};
        yoyData.forEach(r => {
          if (!byDistrict[r.district]) byDistrict[r.district] = {};
          byDistrict[r.district][r.school_year] = r.salary;
        });
        const yoyRows = Object.entries(byDistrict)
          .map(([d, years]) => {
            const s24 = years['2024-2025'];
            const s25 = years['2025-2026'];
            const pct = s24 && s25 ? ((s25 - s24) / s24 * 100).toFixed(1) : null;
            return { district: d, s24, s25, pct };
          })
          .filter(r => r.s25)
          .sort((a, b) => (b.s25 || 0) - (a.s25 || 0));

        if (yoyRows.length > 0) {
          const yoyEl = document.getElementById('trends-yoy-table');
          if (yoyEl) {
            yoyEl.innerHTML = `<table style="width:100%;border-collapse:collapse;font-size:13px;">
              <thead><tr>
                <th style="text-align:left;padding:6px 8px;border-bottom:2px solid #d6cbbf;color:#8c7a64;font-size:11px;text-transform:uppercase;">District</th>
                <th style="text-align:right;padding:6px 8px;border-bottom:2px solid #d6cbbf;color:#8c7a64;font-size:11px;text-transform:uppercase;">2024-25</th>
                <th style="text-align:right;padding:6px 8px;border-bottom:2px solid #d6cbbf;color:#8c7a64;font-size:11px;text-transform:uppercase;">2025-26</th>
                <th style="text-align:right;padding:6px 8px;border-bottom:2px solid #d6cbbf;color:#8c7a64;font-size:11px;text-transform:uppercase;">Change</th>
              </tr></thead>
              <tbody>${yoyRows.map(r => `<tr>
                <td style="padding:6px 8px;border-bottom:1px solid #ede8e2;color:#44403c;font-weight:500;">${esc(_shortDist(r.district))}</td>
                <td style="padding:6px 8px;border-bottom:1px solid #ede8e2;text-align:right;font-family:system-ui,sans-serif;color:#44403c;">${r.s24 ? '$' + r.s24.toLocaleString() : '—'}</td>
                <td style="padding:6px 8px;border-bottom:1px solid #ede8e2;text-align:right;font-family:system-ui,sans-serif;color:#44403c;">$${r.s25.toLocaleString()}</td>
                <td style="padding:6px 8px;border-bottom:1px solid #ede8e2;text-align:right;font-weight:600;color:${r.pct > 0 ? '#3a6b4e' : r.pct == 0 ? '#a89880' : '#c0826c'};">${r.pct !== null ? (r.pct > 0 ? '+' : '') + r.pct + '%' : '—'}</td>
              </tr>`).join('')}</tbody>
            </table>`;
          }
        }
      }
    } catch (e) { /* non-fatal */ }

    // ── Anomaly alerts ──
    const alertsEl = document.getElementById('trends-anomalies');
    const alerts = anomalyData.alerts || [];
    if (alerts.length === 0) {
      alertsEl.innerHTML = '<p style="color:#a89880;font-size:13px;">No anomalies detected.</p>';
    } else {
      const dotColors = { red: '#c0826c', yellow: '#d97706', green: '#3a6b4e', info: '#44403c' };
      alertsEl.innerHTML = alerts.map(a => `
        <div style="display:flex;gap:10px;padding:8px 0;border-bottom:1px solid #ede8e2;">
          <span style="width:8px;height:8px;border-radius:50%;background:${dotColors[a.severity] || '#a89880'};margin-top:5px;flex-shrink:0;"></span>
          <div>
            <div style="font-size:13px;color:#44403c;"><strong>${esc(a.district)}</strong> — ${esc(a.message)}</div>
            <div style="font-size:11px;color:#a89880;margin-top:2px;">${esc(a.detail)}</div>
          </div>
        </div>
      `).join('');
    }

    document.getElementById('salary-trends-loading').style.display = 'none';
    document.getElementById('salary-trends-charts').style.display = 'block';

  } catch (e) {
    document.getElementById('salary-trends-loading').innerHTML = '<p style="color:#c0826c;">Error loading trends: ' + esc(e.message) + '</p>';
  }
}

// ── Job Market section ────────────────────────────────────────────────────
const _jmCharts = {};
function _jmDestroy(key) { if (_jmCharts[key]) { _jmCharts[key].destroy(); _jmCharts[key] = null; } }
function _shortDist(d) { return d.replace(' School District','').replace(' Public Schools','').replace(' Schools',''); }

async function loadJobMarketTrends() {
  document.getElementById('job-market-loading').style.display = 'block';
  document.getElementById('job-market-charts').style.display = 'none';

  try {
    const hdrs = { 'X-Admin-Key': adminKey };
    const [postResp, distResp, durResp, hotResp, seasonResp] = await Promise.all([
      fetch('/api/analytics/posting-trends?days=90', { headers: hdrs }),
      fetch('/api/analytics/jobs-by-district?days=90', { headers: hdrs }),
      fetch('/api/admin/trends/posting-duration', { headers: hdrs }),
      fetch('/api/admin/trends/hot-roles?days=30', { headers: hdrs }),
      fetch('/api/admin/trends/seasonality', { headers: hdrs }),
    ]);

    // Parse district data once, reuse for dropdown + chart
    let distParsed = [];
    if (distResp.ok) {
      distParsed = (await distResp.json()).sort((a, b) => b.job_count - a.job_count);
      const distOpts = '<option value="">All Districts</option>' +
        distParsed.map(d => '<option value="' + esc(d.district) + '">' + esc(d.district) + '</option>').join('');
      document.getElementById('trends-postings-district').innerHTML = distOpts;
      document.getElementById('trends-duration-district').innerHTML = distOpts;
      document.getElementById('trends-hotroles-district').innerHTML = distOpts;
      document.getElementById('trends-seasonality-district').innerHTML = distOpts;
    }

    // 1) New Postings line chart
    if (postResp.ok) {
      const postData = await postResp.json();
      _jmDestroy('postings');
      _jmCharts.postings = new Chart(document.getElementById('trends-postings-chart'), {
        type: 'line',
        data: {
          labels: postData.map(d => d.date),
          datasets: [{
            label: 'New postings',
            data: postData.map(d => d.new_jobs),
            borderColor: '#3a5a78',
            backgroundColor: 'rgba(58,90,120,0.08)',
            borderWidth: 1.5, pointRadius: 0, pointHoverRadius: 3, tension: 0.3, fill: true,
          }],
        },
        options: {
          responsive: true, maintainAspectRatio: false,
          plugins: { legend: { display: false } },
          scales: {
            x: { ticks: { maxTicksLimit: 8, font: { size: 10 }, color: '#a89880' }, grid: { display: false } },
            y: { ticks: { font: { size: 10 }, color: '#a89880' }, grid: { color: '#ede8e2' }, beginAtZero: true },
          },
        },
      });
    }

    // 2) Jobs by district bar chart
    if (distParsed.length > 0) {
      const distData = distParsed.slice(0, 15);
      _jmDestroy('districts');
      _jmCharts.districts = new Chart(document.getElementById('trends-districts-chart'), {
        type: 'bar',
        data: {
          labels: distData.map(d => _shortDist(d.district)),
          datasets: [{ data: distData.map(d => d.job_count), backgroundColor: 'rgba(58,90,120,0.65)', borderRadius: 3 }],
        },
        options: {
          responsive: true, maintainAspectRatio: false, indexAxis: 'y',
          plugins: { legend: { display: false } },
          scales: {
            x: { ticks: { font: { size: 10 }, color: '#a89880' }, grid: { color: '#ede8e2' }, beginAtZero: true },
            y: { ticks: { font: { size: 10 }, color: '#44403c' }, grid: { display: false } },
          },
        },
      });
    }

    // 3) Posting duration by category
    if (durResp.ok) {
      const durData = await durResp.json();
      const cats = durData.by_category || [];
      _jmDestroy('duration');
      if (cats.length > 0) {
        _jmCharts.duration = new Chart(document.getElementById('trends-duration-chart'), {
          type: 'bar',
          data: {
            labels: cats.map(c => c.category),
            datasets: [
              { label: 'Avg days', data: cats.map(c => c.avg_days), backgroundColor: 'rgba(58,90,120,0.6)', borderRadius: 3 },
              { label: 'Median days', data: cats.map(c => c.median_days), backgroundColor: 'rgba(168,152,128,0.5)', borderRadius: 3 },
            ],
          },
          options: {
            responsive: true, maintainAspectRatio: false, indexAxis: 'y',
            plugins: { legend: { position: 'top', labels: { font: { size: 10 } } } },
            scales: {
              x: { title: { display: true, text: 'Days', font: { size: 10 }, color: '#a89880' }, ticks: { font: { size: 10 }, color: '#a89880' }, grid: { color: '#ede8e2' }, beginAtZero: true },
              y: { ticks: { font: { size: 10 }, color: '#44403c' }, grid: { display: false } },
            },
          },
        });
      }

      // Duration by district chart
      const dists = (durData.by_district || []).slice(0, 15);
      _jmDestroy('durationDist');
      if (dists.length > 0) {
        _jmCharts.durationDist = new Chart(document.getElementById('trends-duration-district-chart'), {
          type: 'bar',
          data: {
            labels: dists.map(d => _shortDist(d.district)),
            datasets: [
              { label: 'Avg days', data: dists.map(d => d.avg_days), backgroundColor: 'rgba(58,90,120,0.6)', borderRadius: 3 },
              { label: 'Median days', data: dists.map(d => d.median_days), backgroundColor: 'rgba(168,152,128,0.5)', borderRadius: 3 },
            ],
          },
          options: {
            responsive: true, maintainAspectRatio: false, indexAxis: 'y',
            plugins: { legend: { position: 'top', labels: { font: { size: 10 } } } },
            scales: {
              x: { title: { display: true, text: 'Days', font: { size: 10 }, color: '#a89880' }, ticks: { font: { size: 10 }, color: '#a89880' }, grid: { color: '#ede8e2' }, beginAtZero: true },
              y: { ticks: { font: { size: 10 }, color: '#44403c' }, grid: { display: false } },
            },
          },
        });
      }
    }

    // 4) Hot roles table
    if (hotResp.ok) {
      const hotData = await hotResp.json();
      const roles = hotData.roles || [];
      const el = document.getElementById('trends-hot-roles');
      if (roles.length === 0) {
        el.innerHTML = '<p style="color:#a89880;font-size:13px;">No roles posted across 3+ districts in the last 30 days.</p>';
      } else {
        el.innerHTML = `<table style="width:100%;border-collapse:collapse;font-size:13px;">
          <thead><tr>
            <th style="text-align:left;padding:6px 8px;border-bottom:2px solid #d6cbbf;color:#8c7a64;font-size:11px;text-transform:uppercase;letter-spacing:0.04em;">Role</th>
            <th style="text-align:right;padding:6px 8px;border-bottom:2px solid #d6cbbf;color:#8c7a64;font-size:11px;text-transform:uppercase;">Districts</th>
            <th style="text-align:right;padding:6px 8px;border-bottom:2px solid #d6cbbf;color:#8c7a64;font-size:11px;text-transform:uppercase;">Postings</th>
          </tr></thead>
          <tbody>${roles.map(r => `<tr>
            <td style="padding:6px 8px;border-bottom:1px solid #ede8e2;color:#44403c;font-weight:500;">${esc(r.category)}</td>
            <td style="padding:6px 8px;border-bottom:1px solid #ede8e2;text-align:right;color:#3a5a78;font-weight:600;">${r.district_count}</td>
            <td style="padding:6px 8px;border-bottom:1px solid #ede8e2;text-align:right;color:#44403c;">${r.total_postings}</td>
          </tr>`).join('')}</tbody>
        </table>`;
      }
    }

    // 5) Seasonality chart
    if (seasonResp.ok) {
      const seasonData = await seasonResp.json();
      const weeks = seasonData.weeks || [];
      _jmDestroy('seasonality');
      if (weeks.length > 0) {
        _jmCharts.seasonality = new Chart(document.getElementById('trends-seasonality-chart'), {
          type: 'bar',
          data: {
            labels: weeks.map(w => w.week),
            datasets: [{ data: weeks.map(w => w.count), backgroundColor: 'rgba(58,90,120,0.55)', borderRadius: 3 }],
          },
          options: {
            responsive: true, maintainAspectRatio: false,
            plugins: { legend: { display: false } },
            scales: {
              x: { ticks: { font: { size: 10 }, color: '#a89880', maxRotation: 45 }, grid: { display: false } },
              y: { ticks: { font: { size: 10 }, color: '#a89880' }, grid: { color: '#ede8e2' }, beginAtZero: true },
            },
          },
        });
      }
    }

    document.getElementById('job-market-loading').style.display = 'none';
    document.getElementById('job-market-charts').style.display = 'block';

  } catch (e) {
    document.getElementById('job-market-loading').innerHTML = '<p style="color:#c0826c;">Error: ' + esc(e.message) + '</p>';
  }
}

async function refreshPostingsChart() {
  const district = document.getElementById('trends-postings-district').value;
  const url = '/api/analytics/posting-trends?days=90' + (district ? '&district=' + encodeURIComponent(district) : '');
  try {
    const resp = await fetch(url, { headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) return;
    const postData = await resp.json();
    _jmDestroy('postings');
    _jmCharts.postings = new Chart(document.getElementById('trends-postings-chart'), {
      type: 'line',
      data: {
        labels: postData.map(d => d.date),
        datasets: [{
          label: 'New postings',
          data: postData.map(d => d.new_jobs),
          borderColor: '#3a5a78',
          backgroundColor: 'rgba(58,90,120,0.08)',
          borderWidth: 1.5, pointRadius: 0, pointHoverRadius: 3, tension: 0.3, fill: true,
        }],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        plugins: { legend: { display: false } },
        scales: {
          x: { ticks: { maxTicksLimit: 8, font: { size: 10 }, color: '#a89880' }, grid: { display: false } },
          y: { ticks: { font: { size: 10 }, color: '#a89880' }, grid: { color: '#ede8e2' }, beginAtZero: true },
        },
      },
    });
  } catch (e) { /* non-fatal */ }
}

async function refreshSeasonalityChart() {
  const district = document.getElementById('trends-seasonality-district').value;
  const url = '/api/admin/trends/seasonality' + (district ? '?district=' + encodeURIComponent(district) : '');
  try {
    const resp = await fetch(url, { headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) return;
    const seasonData = await resp.json();
    const weeks = seasonData.weeks || [];
    _jmDestroy('seasonality');
    if (weeks.length > 0) {
      _jmCharts.seasonality = new Chart(document.getElementById('trends-seasonality-chart'), {
        type: 'bar',
        data: {
          labels: weeks.map(w => w.week),
          datasets: [{ data: weeks.map(w => w.count), backgroundColor: 'rgba(58,90,120,0.55)', borderRadius: 3 }],
        },
        options: {
          responsive: true, maintainAspectRatio: false,
          plugins: { legend: { display: false } },
          scales: {
            x: { ticks: { font: { size: 10 }, color: '#a89880', maxRotation: 45 }, grid: { display: false } },
            y: { ticks: { font: { size: 10 }, color: '#a89880' }, grid: { color: '#ede8e2' }, beginAtZero: true },
          },
        },
      });
    }
  } catch (e) { /* non-fatal */ }
}

async function refreshDurationChart() {
  const district = document.getElementById('trends-duration-district').value;
  const url = '/api/admin/trends/posting-duration' + (district ? '?district=' + encodeURIComponent(district) : '');
  try {
    const resp = await fetch(url, { headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) return;
    const durData = await resp.json();
    const cats = durData.by_category || [];
    _jmDestroy('duration');
    if (cats.length > 0) {
      _jmCharts.duration = new Chart(document.getElementById('trends-duration-chart'), {
        type: 'bar',
        data: {
          labels: cats.map(c => c.category),
          datasets: [
            { label: 'Avg days', data: cats.map(c => c.avg_days), backgroundColor: 'rgba(58,90,120,0.6)', borderRadius: 3 },
            { label: 'Median days', data: cats.map(c => c.median_days), backgroundColor: 'rgba(168,152,128,0.5)', borderRadius: 3 },
          ],
        },
        options: {
          responsive: true, maintainAspectRatio: false, indexAxis: 'y',
          plugins: { legend: { position: 'top', labels: { font: { size: 10 } } } },
          scales: {
            x: { title: { display: true, text: 'Days', font: { size: 10 }, color: '#a89880' }, ticks: { font: { size: 10 }, color: '#a89880' }, grid: { color: '#ede8e2' }, beginAtZero: true },
            y: { ticks: { font: { size: 10 }, color: '#44403c' }, grid: { display: false } },
          },
        },
      });
    }
  } catch (e) { /* non-fatal */ }
}

async function refreshHotRoles() {
  const district = document.getElementById('trends-hotroles-district').value;
  const url = '/api/admin/trends/hot-roles?days=30' + (district ? '&district=' + encodeURIComponent(district) : '');
  const sub = document.getElementById('trends-hotroles-sub');
  if (sub) sub.textContent = district ? 'Active roles for selected district' : 'Roles actively posted across 3+ districts';
  try {
    const resp = await fetch(url, { headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) return;
    const hotData = await resp.json();
    const roles = hotData.roles || [];
    const el = document.getElementById('trends-hot-roles');
    if (roles.length === 0) {
      el.innerHTML = '<p style="color:#a89880;font-size:13px;">No matching roles found.</p>';
    } else {
      el.innerHTML = `<table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr>
          <th style="text-align:left;padding:6px 8px;border-bottom:2px solid #d6cbbf;color:#8c7a64;font-size:11px;text-transform:uppercase;letter-spacing:0.04em;">Role</th>
          ${district ? '' : '<th style="text-align:right;padding:6px 8px;border-bottom:2px solid #d6cbbf;color:#8c7a64;font-size:11px;text-transform:uppercase;">Districts</th>'}
          <th style="text-align:right;padding:6px 8px;border-bottom:2px solid #d6cbbf;color:#8c7a64;font-size:11px;text-transform:uppercase;">Postings</th>
        </tr></thead>
        <tbody>${roles.map(r => `<tr>
          <td style="padding:6px 8px;border-bottom:1px solid #ede8e2;color:#44403c;font-weight:500;">${esc(r.category)}</td>
          ${district ? '' : '<td style="padding:6px 8px;border-bottom:1px solid #ede8e2;text-align:right;color:#3a5a78;font-weight:600;">' + r.district_count + '</td>'}
          <td style="padding:6px 8px;border-bottom:1px solid #ede8e2;text-align:right;color:#44403c;">${r.total_postings}</td>
        </tr>`).join('')}</tbody>
      </table>`;
    }
  } catch (e) { /* non-fatal */ }
}

// ── Scrape Audit tab ──────────────────────────────────────────────────────
async function loadScrape(force) {
  if (!adminKey) return;
  if (tabLoaded.scrape && !force) return;
  tabLoaded.scrape = true;

  const err = document.getElementById('scrape-error');
  const loading = document.getElementById('scrape-loading');
  const content = document.getElementById('scrape-content');
  err.style.display = 'none';
  loading.style.display = 'block';
  content.style.display = 'none';

  try {
    const resp = await fetch('/api/admin/scrape-audit', { headers: { 'X-Admin-Key': adminKey } });
    if (resp.status === 403) { showKeyForm('Invalid admin key.'); return; }
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();

    loading.style.display = 'none';
    content.style.display = 'block';
    renderScrape(data);
  } catch (e) {
    loading.style.display = 'none';
    err.style.display = 'block';
    err.textContent = e.message;
    tabLoaded.scrape = false;
  }
}

function renderScrape(data) {
  const noData = document.getElementById('scrape-no-data');
  const auditData = document.getElementById('scrape-audit-data');

  if (data.status === 'no_data') {
    noData.style.display = 'block';
    auditData.style.display = 'none';
    document.getElementById('scrape-timestamp').textContent = 'No scrape run yet';
    return;
  }

  noData.style.display = 'none';
  auditData.style.display = 'block';

  const ts = data.timestamp ? new Date(data.timestamp).toLocaleString() : 'Unknown';
  document.getElementById('scrape-timestamp').textContent = 'Last run: ' + ts;

  const s = data.summary || {};
  const cards = [
    { label: 'New Jobs',           value: s.new_jobs ?? 0,                cls: '' },
    { label: 'Excluded',           value: s.excluded_count ?? 0,          cls: s.excluded_count > 0 ? 'warn' : '' },
    { label: 'Missing Locations',  value: s.missing_location_count ?? 0,  cls: s.missing_location_count > 0 ? 'warn' : '' },
    { label: 'Zero-Job Districts', value: s.zero_district_count ?? 0,     cls: s.zero_district_count > 0 ? 'warn' : '' },
    { label: 'Silent Exclusions',  value: s.silent_exclusion_count ?? 0,  cls: s.silent_exclusion_count > 0 ? 'alert' : '' },
    { label: 'Stale Districts',    value: s.stale_district_count ?? 0,    cls: s.stale_district_count > 0 ? 'alert' : '' },
    { label: 'Auto-Disabled',      value: s.auto_disabled_count ?? 0,     cls: s.auto_disabled_count > 0 ? 'alert' : '' },
  ];
  document.getElementById('summary-cards').innerHTML = cards.map(c => `
    <div class="stat-card ${c.cls}">
      <div class="stat-label">${c.label}</div>
      <div class="stat-value">${c.value}</div>
    </div>`).join('');

  // Scraper health summary table
  const health = data.district_health || [];
  const scraperMap = {};
  health.forEach(d => {
    const s = _scraperLabels[d.scraper] || d.scraper || 'unknown';
    if (!scraperMap[s]) scraperMap[s] = { districts: 0, healthy: 0, errors: 0, totalUptime: 0, uptimeCount: 0, totalJobs: 0, districtList: [] };
    const m = scraperMap[s];
    m.districts++;
    m.totalJobs += d.jobs || 0;
    if (d.error) m.errors++;
    else m.healthy++;
    if (d.uptime_days != null) { m.totalUptime += d.uptime_days; m.uptimeCount++; }
    m.districtList.push({ name: d.name, jobs: d.jobs, error: d.error, uptime_days: d.uptime_days });
  });
  let scraperIdx = 0;
  const scraperRows = Object.entries(scraperMap)
    .sort((a, b) => b[1].districts - a[1].districts)
    .map(([name, m]) => {
      const pct = m.districts > 0 ? Math.round(m.healthy / m.districts * 100) : 0;
      const avgUptime = m.uptimeCount > 0 ? Math.round(m.totalUptime / m.uptimeCount) : 0;
      const pctCls = pct === 100 ? 'change-positive' : pct >= 80 ? '' : 'change-negative';
      const uptimeCls = avgUptime >= 30 ? 'change-positive' : avgUptime >= 7 ? '' : 'change-negative';
      const rowId = 'scraper-detail-' + (scraperIdx++);
      const distRows = m.districtList.sort((a, b) => (b.jobs || 0) - (a.jobs || 0)).map(dd => {
        const uCls = dd.uptime_days == null ? '' : dd.uptime_days >= 30 ? 'change-positive' : dd.uptime_days >= 7 ? '' : 'change-negative';
        const status = dd.error ? '<span style="color:#c0826c;">Error</span>' : '<span style="color:#3a6b4e;">OK</span>';
        return `<tr><td style="padding-left:28px;">${esc(dd.name)}</td><td>${dd.jobs}</td><td class="${uCls}">${dd.uptime_days != null ? dd.uptime_days + 'd' : '–'}</td><td>${status}</td></tr>`;
      }).join('');
      return `<tr style="cursor:pointer;" onclick="var el=document.getElementById('${rowId}');el.style.display=el.style.display==='none'?'':'none';">
        <td><strong>${esc(name)}</strong> <span style="font-size:10px;color:#a89880;">▼</span></td>
        <td>${m.districts}</td>
        <td>${m.totalJobs}</td>
        <td class="${pctCls}">${pct}%</td>
        <td class="${uptimeCls}">${avgUptime}d</td>
        <td>${m.errors > 0 ? '<span style="color:#c0826c;font-weight:600;">' + m.errors + ' failing</span>' : '<span style="color:#3a6b4e;">All clear</span>'}</td>
      </tr>
      <tr id="${rowId}" style="display:none;"><td colspan="6" style="padding:0;">
        <table style="width:100%;background:#faf8f5;"><thead><tr><th style="padding-left:28px;">District</th><th>Jobs</th><th>Uptime</th><th>Status</th></tr></thead><tbody>${distRows}</tbody></table>
      </td></tr>`;
    }).join('');
  document.getElementById('scraper-health-table').innerHTML = scraperRows
    ? `<div style="overflow-x:auto;-webkit-overflow-scrolling:touch;">
       <table style="min-width:480px;">
         <thead><tr><th>Scraper</th><th>Districts</th><th>Active Jobs</th><th>Health</th><th>Avg Uptime</th><th>Status</th></tr></thead>
         <tbody>${scraperRows}</tbody>
       </table></div>`
    : '';

  // Alerts
  let alertsHtml = '';
  if ((data.auto_disabled_districts || []).length > 0) {
    alertsHtml += `<div class="alert-box red">
      <strong>Auto-Disabled Districts (5 consecutive zero-job runs):</strong>
      ${data.auto_disabled_districts.map(d => `
        <span style="margin-left:8px;">${esc(d)}</span>
        <button onclick="reEnableDistrict(${JSON.stringify(d)})" style="margin-left:6px;padding:2px 8px;font-size:11px;background:#fff;border:1px solid #c53030;color:#c53030;border-radius:4px;cursor:pointer;">Re-enable</button>
      `).join('')}
    </div>`;
  }
  if ((data.stale_districts || []).length > 0) {
    const list = data.stale_districts.map(sd => {
      const drop = sd.previous > 0 ? Math.round((1 - sd.current / sd.previous) * 100) : 100;
      return `<span style="white-space:nowrap;"><strong>${esc(sd.name)}</strong>: ${sd.previous} &rarr; ${sd.current} (&#8722;${drop}%) <button onclick="dismissStaleAlert('${esc(sd.name)}',this)" style="font-size:11px;padding:1px 6px;border:1px solid #c05621;border-radius:4px;background:#fff;color:#c05621;cursor:pointer;margin-left:4px;">× dismiss</button></span>`;
    }).join(' &nbsp; ');
    alertsHtml += `<div class="alert-box orange">
      <strong>Stale Districts (&gt;50% job count drop):</strong><br style="margin-bottom:4px;"> ${list}
    </div>`;
  }
  if ((data.zero_job_districts || []).length > 0) {
    const list = data.zero_job_districts.map(n => `<strong>${esc(n)}</strong>`).join(' &nbsp; ');
    alertsHtml += `<div class="alert-box orange">
      <strong>Zero-Job Districts (scraped but returned 0 jobs):</strong><br style="margin-bottom:4px;"> ${list}
    </div>`;
  }
  if ((data.silent_exclusion_districts || []).length > 0) {
    const list = data.silent_exclusion_districts.map(sd => {
      const pct = sd.total > 0 ? Math.round(sd.uncategorized / sd.total * 100) : 0;
      return `<span style="white-space:nowrap;"><strong>${esc(sd.name)}</strong>: ${sd.uncategorized}/${sd.total} uncategorized (${pct}%)</span>`;
    }).join(' &nbsp; ');
    alertsHtml += `<div class="alert-box red">
      <strong>Silent Exclusions (likely title format change — patterns need update):</strong><br style="margin-bottom:4px;"> ${list}
    </div>`;
  }
  if ((data.missing_location_alert_districts || []).length > 0) {
    const list = data.missing_location_alert_districts.map(md => {
      const pct = md.total > 0 ? Math.round(md.missing / md.total * 100) : 0;
      const name = esc(md.name);
      return `<span style="white-space:nowrap;"><strong>${name}</strong>: ${md.missing}/${md.total} missing (${pct}%) <button onclick="dismissMissingLocationAlert('${name.replace(/'/g,"\\'")}',this)" style="font-size:11px;padding:1px 6px;border:1px solid #c53030;border-radius:4px;background:#fff;color:#c53030;cursor:pointer;margin-left:4px;">× dismiss</button></span>`;
    }).join(' &nbsp; ');
    alertsHtml += `<div class="alert-box red">
      <strong>Missing Location Anomaly (scraper location extraction may be broken):</strong><br style="margin-bottom:4px;"> ${list}
    </div>`;
  }
  document.getElementById('alerts-section').innerHTML = alertsHtml;

  // District health table
  if (!health.length) {
    document.getElementById('district-health-body').innerHTML = '<p class="section-empty">No district data.</p>';
  } else {
    const rows = health.map(d => buildDistrictRow(d)).join('');
    document.getElementById('district-health-body').innerHTML = `
      <div style="overflow-x:auto;-webkit-overflow-scrolling:touch;">
      <table style="min-width:520px;">
        <thead><tr><th>District</th><th>Region</th><th>Jobs</th><th title="When a never-before-seen listing was last found. Districts post in cycles — 10-30d gaps are normal.">Last New Job</th><th>24h Δ</th><th>Uptime</th><th>Status</th><th>Actions</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      </div>`;
  }

  // Excluded jobs (with reason filter — defaults to "no category match")
  window._excludedJobsData = data.excluded_jobs || [];
  renderExcludedJobs();

  // Missing locations
  const missing = data.missing_location_jobs || [];
  if (!missing.length) {
    document.getElementById('missing-locations-body').innerHTML = '<p class="section-empty">No missing locations this run.</p>';
  } else {
    // Group by district so the user can see which scraper to fix
    const byDistrict = {};
    missing.forEach(j => { byDistrict[j.district] = (byDistrict[j.district] || 0) + 1; });
    const sortedDistricts = Object.keys(byDistrict).sort((a, b) => byDistrict[b] - byDistrict[a]);
    const summary = sortedDistricts.map(d =>
      `<span style="display:inline-block;margin:2px 6px 2px 0;padding:2px 8px;background:#f5f0eb;border:1px solid #d4c8b8;border-radius:12px;font-size:12px;"><strong>${esc(d)}</strong>: ${byDistrict[d]}</span>`
    ).join('');

    const rows = missing.map(j => `<tr id="mloc-${esc(j.district)}-${esc(j.title).replace(/[^a-zA-Z0-9]/g,'_')}">
      <td>${esc(j.title)}</td>
      <td>${esc(j.district)}</td>
      <td><button class="rescrape-btn" style="font-size:11px;padding:2px 8px;" onclick="dismissMissingLocation('${escAttrJs(j.district)}','${escAttrJs(j.title)}', this)" title="Dismiss — stop counting this entry">×</button></td>
    </tr>`).join('');
    document.getElementById('missing-locations-body').innerHTML = `
      <div style="margin-bottom:12px;padding:10px;background:#fafafa;border:1px solid #ede5db;border-radius:6px;">
        <div style="font-size:12px;color:#6b5c4d;margin-bottom:6px;">By district (fix the scraper for the top offenders):</div>
        ${summary}
      </div>
      <div style="overflow-x:auto;-webkit-overflow-scrolling:touch;">
      <table style="min-width:320px;">
        <thead><tr><th>Title</th><th>District</th><th></th></tr></thead>
        <tbody>${rows}</tbody>
      </table></div>`;
  }

  // Footer
  const db = data.db || {};
  document.getElementById('scrape-footer').innerHTML = `
    <span>Subscribers: <strong>${(db.total_subscribers ?? '–').toLocaleString()}</strong></span>
    <span>Active Jobs: <strong>${(db.total_active_jobs ?? '–').toLocaleString()}</strong></span>
    <span>DB Last Scrape: <strong>${db.last_scrape_time ? new Date(db.last_scrape_time).toLocaleString() : '–'}</strong></span>`;
}

// State-level region filter — applies to both Excluded Jobs and Newly Added.
// Value is a state group label ('all', 'Colorado', 'Chicago', 'Boston', or
// any region name passed through as its own state for unmapped regions).
var _regionFilter = 'all';

// Region → state group name. Anything not listed falls through to itself
// (so a new "NYC Metro" region just appears as an "NYC Metro" chip without
// a code change).
var _COLORADO_REGIONS = new Set([
  'Denver Metro', 'Northern Colorado', 'Pikes Peak',
  'Western Slope', 'Southern Colorado', 'Central Mountains', 'Southwest',
]);
var _CHICAGO_REGIONS = new Set(['Chicago Suburbs']);
var _BOSTON_REGIONS = new Set(['Boston Metro']);

function _stateForRegion(region) {
  const r = region || '';
  if (_COLORADO_REGIONS.has(r)) return 'Colorado';
  if (_CHICAGO_REGIONS.has(r)) return 'Chicago';
  if (_BOSTON_REGIONS.has(r)) return 'Boston';
  return r;  // unmapped → its own state group
}

function _matchesRegionFilter(region) {
  if (_regionFilter === 'all') return true;
  return _stateForRegion(region) === _regionFilter;
}

function _activeStatesFromData() {
  const states = new Set();
  const collectFromExcluded = (window._excludedJobsData || []);
  collectFromExcluded.forEach(j => {
    const s = _stateForRegion(j.region);
    if (s) states.add(s);
  });
  const wins = window._recentWinsData;
  if (wins && Array.isArray(wins.categories)) {
    wins.categories.forEach(cat => {
      (cat.titles || []).forEach(t => {
        const s = _stateForRegion(t.region);
        if (s) states.add(s);
      });
    });
  }
  // Stable sort: known states first in order, then alphabetical for the rest.
  const known = ['Colorado', 'Chicago', 'Boston'];
  const result = known.filter(s => states.has(s));
  const extras = [...states].filter(s => !known.includes(s)).sort();
  return result.concat(extras);
}

function _renderRegionChips() {
  const chip = (key, label) => `
    <button onclick="setRegionFilter('${key.replace(/'/g, "\\'")}')"
      style="padding:4px 12px;font-size:12px;font-weight:600;border-radius:14px;cursor:pointer;
             border:1px solid ${_regionFilter === key ? '#3a5a78' : '#d4c8b8'};
             background:${_regionFilter === key ? '#3a5a78' : '#fff'};
             color:${_regionFilter === key ? '#fff' : '#56493c'};">
      ${label}
    </button>`;
  const states = _activeStatesFromData();
  const stateChips = states.map(s => chip(s, s)).join('');
  return `
    <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-bottom:10px;">
      <span style="font-size:11px;color:#78716c;font-weight:600;letter-spacing:0.4px;text-transform:uppercase;margin-right:4px;">State</span>
      ${chip('all', 'All')}
      ${stateChips}
    </div>`;
}

function setRegionFilter(val) {
  _regionFilter = val;
  if (window._excludedJobsData) renderExcludedJobs();
  if (typeof loadRecentWins === 'function' && document.getElementById('recent-wins-section')?.open) {
    loadRecentWins();
  }
}
window.setRegionFilter = setRegionFilter;

function renderExcludedJobs() {
  const body = document.getElementById('excluded-jobs-body');
  if (!body) return;
  const rawAll = window._excludedJobsData || [];

  if (!rawAll.length) {
    body.innerHTML = '<p class="section-empty">No excluded jobs this run.</p>';
    return;
  }

  // Apply region filter (state chips at the top of the section)
  const all = rawAll.filter(j => _matchesRegionFilter(j.region));
  if (!all.length) {
    body.innerHTML = `${_renderRegionChips()}<p class="section-empty">No excluded jobs in this state.</p>`;
    return;
  }

  // Group by the raw exclusion reason (the actual pattern that fired),
  // with a small set of cross-pattern rollups so closely-related rules
  // collapse into one human-readable bucket. E.g. !para, !paraeducator,
  // !paraprofessional, !parapro, !teaching assistant, !instructional
  // assistant all roll up under "Paraeducator / Aide" instead of fanning
  // out into 5+ near-duplicate sections.
  //
  // Each rollup keeps the original raw pattern in `_reason` so the
  // expanded table can show it as a sub-column (same shape as the
  // "Other patterns" tail bucket).
  // Order matters — first-match wins, so put narrowly-scoped buckets
  // (Music & Theater, Lifeguards) before broader ones (Coordinators, HR).
  const ROLLUPS = window.EXCLUSION_ROLLUPS || [];
  // 'technician' / 'technicians' is too ambiguous to route by reason alone:
  // a "Behavior Technician" is health, an "HVAC Technician" is facilities,
  // an "IT Support Technician" is IT. Look at the title to split.
  function _technicianBucket(title) {
    const t = (title || '').toLowerCase();
    // Behavior / clinical / health technician → Health
    if (/\b(behavior|behavioral|aba|registered behavior|rbt|deaf-?blind|intervener|therapy|therapist|health technician)\b/.test(t)) {
      return 'Health';
    }
    // IT / computer / network / media / library technician → IT & Technology
    if (/\b(computer|it support|it tech|network|broadcast|media|library|technology technician|av\b|audio.?visual)\b/.test(t)) {
      return 'IT & Technology';
    }
    // HR / accounting technician → HR, Finance & Legal
    if (/\b(human resources|hr |payroll|accounting|accounts payable)\b/.test(t)) {
      return 'HR, Finance & Legal';
    }
    // Default: HVAC, refrigeration, plumbing, electrical, vehicle, custodial,
    // pool, irrigation, drain, steam, sheet metal, appliance, low volt,
    // facilities, performing-arts, building, etc. → Facilities
    return 'Facilities, Trades, Security & Transportation';
  }

  // 'llm excluded' / 'manual excluded' are coarse meta-reasons (the rule was
  // "Gemini said no" or "an admin clicked ×"); the actual title tells us
  // where it really belongs. Route by title keyword.
  function _llmManualBucket(title) {
    const t = (title || '').toLowerCase();
    // Athletics / swim
    if (/\b(swimming|swim instructor|coach|athletic)\b/.test(t)) return 'Athletics & Coaching';
    // JROTC / naval / military science
    if (/\b(jrotc|naval science|military science)\b/.test(t)) return 'JROTC';
    // Food
    if (/\b(food service|nutrition|cafeteria|kitchen|chef|cook)\b/.test(t)) return 'Food Service & Nutrition';
    // Facilities, grounds, custodial, transport (incl. bus drivers)
    if (/\b(groundskeeper|grounds|facilities|maintenance|custodial|hvac|plumber|electrician|driver|bus driver|sub bus|route bus)\b/.test(t)) {
      return 'Facilities, Trades, Security & Transportation';
    }
    // IT / tech
    if (/\b(information technology|database administrator|network|systems administrator|multimedia|data analyst|peoplesoft|technology operations)\b/.test(t)) {
      return 'IT & Technology';
    }
    // Health / clinical
    if (/\b(bcba|speech and language|speech language|slp|occupational therapist|physical therapist|nurse|nursing|behavioral|behavior analyst)\b/.test(t)) {
      return 'Health';
    }
    // HR / Finance / Legal / Recruiting
    if (/\b(accounting|budget|payroll|human resources|hr |recruiting|recruiter|benefits|labor relations|alumni relations|communications|wellness|alternative licensure|staff belonging|council member|database administrator)\b/.test(t)) {
      return 'HR, Finance & Legal';
    }
    // Substitute / pool → Substitutes
    if (/\b(substitute|sub teacher|teacher pool)\b/.test(t)) {
      return 'Substitutes';
    }
    // Student teacher / intern → Temps, Student Workers & Interns
    if (/\b(student teacher|intern)\b/.test(t)) {
      return 'Temps, Student Workers & Interns';
    }
    // Para-ish: intensive learning, math assistants, staff assistants
    if (/\b(intensive learning|staff assistant|math assistant|student services coor)\b/.test(t)) {
      return 'Paraeducator / Aide';
    }
    // Default catch-all for ambiguous LLM/Manual titles
    return 'HR, Finance & Legal';
  }

  function _rollupFor(reason, title) {
    let r = (reason || '').toLowerCase().trim();
    // Cache-backed reasons keep the leading "!" exclusion marker; rollup
    // entries are stored without it. Strip before comparing.
    if (r.startsWith('!')) r = r.slice(1).trim();
    if (r === 'technician' || r === 'technicians') {
      return _technicianBucket(title);
    }
    if (r === 'llm excluded' || r === 'manual excluded') {
      return _llmManualBucket(title);
    }
    for (const ru of ROLLUPS) {
      if (ru.exact && ru.exact.includes(r)) return ru.label;
      if (ru.contains && ru.contains.some(s => r.includes(s))) return ru.label;
    }
    return null;
  }

  const byReason = {};
  all.forEach(j => {
    const raw = j.reason || '(no reason)';
    const rollup = _rollupFor(raw, j.title);
    const k = rollup || raw;
    if (!byReason[k]) byReason[k] = [];
    // Tag the row with its underlying raw pattern so the expanded view can
    // show it (only meaningful for rollups + "Other patterns" tail).
    byReason[k].push(rollup ? { ...j, _reason: raw } : j);
  });

  // Special-case: 'no category match' is always interesting because it's
  // the actionable bucket (titles that need a new pattern). Pin it to top
  // regardless of count.
  const sortedReasons = Object.keys(byReason).sort((a, b) => {
    if (a === 'no category match') return -1;
    if (b === 'no category match') return 1;
    return byReason[b].length - byReason[a].length;
  });

  // Cap to top N sections; lump the long tail into a single "Other patterns"
  // bucket so the page stays scannable. With ~25 rollups defined we keep
  // the cap generous so meaningful buckets (Health, Nursing, etc.) don't
  // get dumped into the catch-all just because they're smaller this run.
  const MAX_SECTIONS = 30;
  let reasons = sortedReasons;
  if (sortedReasons.length > MAX_SECTIONS) {
    const top = sortedReasons.slice(0, MAX_SECTIONS - 1);
    const tail = sortedReasons.slice(MAX_SECTIONS - 1);
    const otherKey = `Other patterns (${tail.length})`;
    byReason[otherKey] = tail.flatMap(r => byReason[r].map(j => (
      // Preserve the original raw `_reason` if this row already came from
      // a rollup; otherwise the parent key IS the raw pattern.
      { ...j, _reason: j._reason || r }
    )));
    reasons = [...top, otherKey];
  }

  const totalCount = all.length;
  const sections = reasons.map(reason => {
    const jobs = byReason[reason];
    const isUncategorized = reason === 'no category match';
    const headerColor = isUncategorized ? '#c05621' : '#78716c';
    // Show the raw "Reason" column for rollup buckets and the long-tail
    // "Other patterns" bucket — both contain rows from multiple raw rules.
    const isRollup = ROLLUPS.some(ru => ru.label === reason);
    const showReasonCol = isRollup || reason.startsWith('Other patterns');

    // Pretty-print the section header. Raw exclusion reasons come in
    // lowercase (`tutor`, `crossing guard`, `llm excluded`); rollup
    // labels are already title-cased.
    const displayReason = isRollup || reason === 'no category match'
      ? reason
      : reason.replace(/\b\w/g, c => c.toUpperCase());
    const rows = jobs.map(j => `
      <tr>
        <td>${esc(j.title)}</td>
        <td style="color:#888;">${esc(j.district)}</td>
        ${showReasonCol ? `<td style="color:#888;">${esc(j._reason || '')}</td>` : ''}
      </tr>`).join('');
    // For the "Other patterns" tail bucket: add a "what to bucket next"
    // panel that surfaces the most-frequent raw reasons in the tail. These
    // are the rules that already fire often but don't yet have a rollup
    // home — prime candidates for the next ROLLUPS expansion.
    let suggestionPanel = '';
    if (reason.startsWith('Other patterns')) {
      const counts = {};
      jobs.forEach(j => {
        const k = (j._reason || '').trim();
        if (!k) return;
        counts[k] = (counts[k] || 0) + 1;
      });
      const top = Object.entries(counts)
        .sort((a, b) => b[1] - a[1])
        .slice(0, 10);
      if (top.length) {
        const items = top.map(([r, n]) => `
          <li style="padding:2px 0;display:flex;align-items:center;gap:8px;">
            <span style="font-weight:600;color:#241f1c;">${esc(r.replace(/\b\w/g, c => c.toUpperCase()))}</span>
            <span style="color:#78716c;font-size:11px;">×${n}</span>
            <code style="margin-left:auto;background:#fff;padding:1px 6px;border-radius:3px;border:1px solid #ede5db;font-size:11px;color:#3a5a78;">!${r}</code>
          </li>`).join('');
        suggestionPanel = `
          <div style="margin:8px 12px 12px 12px;padding:10px 12px;background:#faf6f0;border:1px solid #ede5db;border-left:3px solid #b8893a;border-radius:6px;font-size:12px;">
            <strong style="color:#241f1c;">Top untriaged exclusion reasons</strong>
            <span style="color:#78716c;">— add these to a rollup in <code style="background:#fff;padding:1px 5px;border-radius:3px;border:1px solid #ede5db;">admin_core.js</code> ROLLUPS, or to <code style="background:#fff;padding:1px 5px;border-radius:3px;border:1px solid #ede5db;">config/job_titles.txt</code> if missing entirely.</span>
            <ul style="margin:8px 0 0 0;padding-left:0;list-style:none;">${items}</ul>
          </div>`;
      }
    }
    return `
      <details style="margin-bottom:6px;background:#fff;border:1px solid #e5dfd5;border-radius:6px;">
        <summary style="cursor:pointer;padding:8px 12px;list-style:none;display:flex;align-items:center;gap:8px;">
          <span style="font-size:13px;color:${headerColor};font-weight:600;">${esc(displayReason)}</span>
          <span style="font-size:11px;color:#888;">(${jobs.length} job${jobs.length === 1 ? '' : 's'})</span>
          ${isUncategorized ? '<span style="font-size:10px;color:#c05621;background:#fef3e8;padding:1px 6px;border-radius:3px;">action: add patterns or recategorize</span>' : ''}
          <span style="margin-left:auto;font-size:11px;color:#a8a29e;">click to expand</span>
        </summary>
        ${suggestionPanel}
        <div style="overflow-x:auto;padding:0 12px 10px 12px;">
          <table style="min-width:380px;font-size:13px;">
            <thead><tr><th style="text-align:left;">Title</th><th style="text-align:left;">District</th>${showReasonCol ? '<th style="text-align:left;">Reason</th>' : ''}</tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </details>`;
  }).join('');

  // Coverage telemetry: how many excluded rows landed in named rollups
  // vs raw uncategorized buckets / Other patterns. Drops below ~85% means
  // the long tail is growing and you have new pattern clusters to bucket.
  const inRollup = all.filter(j => _rollupFor(j.reason || '', j.title)).length;
  const coveragePct = totalCount ? Math.round((inRollup / totalCount) * 100) : 100;
  const covColor = coveragePct >= 85 ? '#3f7d3f' : coveragePct >= 70 ? '#b8893a' : '#c05621';
  const covBg    = coveragePct >= 85 ? '#eaf3ea' : coveragePct >= 70 ? '#fdf3e0' : '#fef0e8';

  body.innerHTML = `
    ${_renderRegionChips()}
    <div style="margin-bottom:10px;display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
      <span style="font-size:12px;color:#78716c;">${totalCount} excluded · ${reasons.length} distinct exclusion${reasons.length === 1 ? '' : 's'} fired</span>
      <span title="What share of excluded titles fell into a named rollup bucket. Drops below 85% → long tail is growing; consider adding a new rollup."
        style="font-size:12px;font-weight:600;color:${covColor};background:${covBg};border:1px solid ${covColor};padding:2px 8px;border-radius:10px;">
        ${coveragePct}% in named rollups (${inRollup}/${totalCount})
      </span>
      <button onclick="clearAllExcluded(this)"
        style="margin-left:auto;font-size:12px;padding:4px 10px;background:#fff;border:1px solid #c05621;color:#c05621;border-radius:4px;cursor:pointer;"
        title="Dismiss all currently-listed excluded jobs from this run. Does not edit job_titles.txt.">
        Clear all (${totalCount})
      </button>
    </div>
    ${sections}`;
}

async function clearAllExcluded(btn) {
  if (!adminKey) return;
  const all = window._excludedJobsData || [];
  if (!all.length) return;
  if (!confirm(`Dismiss all ${all.length} excluded jobs from this run? This does not modify exclusion rules.`)) return;
  btn.disabled = true; btn.style.opacity = '0.6';
  try {
    const resp = await fetch('/api/admin/excluded-jobs/dismiss', {
      method: 'POST',
      headers: { 'X-Admin-Key': adminKey, 'Content-Type': 'application/json' },
      body: JSON.stringify({ scope: 'all' }),
    });
    const data = await resp.json();
    if (data.error) { alert(`Error: ${data.error}`); btn.disabled = false; btn.style.opacity = '1'; return; }
    window._excludedJobsData = [];
    renderExcludedJobs();
  } catch (e) {
    alert(`Error: ${e.message}`);
    btn.disabled = false; btn.style.opacity = '1';
  }
}

function _parseGeminiSuggestions(text) {
  const sections = [];
  let current = null;
  for (const raw of text.split('\n')) {
    const line = raw.trim();
    if (!line) continue;
    const header = line.match(/^#+\s*(.+?)\s*$/);
    if (header) {
      current = { category: header[1], patterns: [] };
      sections.push(current);
      continue;
    }
    const bullet = line.match(/^[-*]\s*(.+?)\s*$/);
    if (bullet && current) {
      const p = bullet[1].replace(/^`|`$/g, '').trim();
      if (p) current.patterns.push(p);
    }
  }
  return sections.filter(s => s.patterns.length);
}

// Synced with the public site's category palette in web/static/style.css
// (the --cat-*-text values). Earth-toned, saturated enough for white-on-color
// badges. Update both files together when adding categories.
const _CATEGORY_COLORS = {
  elementary:          '#8b6618',  // warm amber (was #c49020 border, deepened)
  secondary:           '#1e3e5e',  // navy
  early_childhood:     '#1c4a2c',  // forest green
  'sped/interventionist': '#6a2e48',  // mauve
  sped:                '#6a2e48',
  interventionist:     '#6a2e48',
  student_support:     '#282e68',  // navy purple
  instructional_coach: '#3a5228',  // sage
  school_admin:        '#3e2858',  // deep purple
  senior_admin:        '#1e4848',  // teal
  executive:           '#6a2a1e',  // terracotta
  summer_school:       '#5e2400',  // burnt orange
  exclude:             '#3e4a3e',  // muted olive-gray
};

function _categoryColor(name) {
  const key = name.toLowerCase().replace(/\s+/g, '_');
  return _CATEGORY_COLORS[key] || _CATEGORY_COLORS[name.toLowerCase()] || '#44403c';
}

function _copyToClipboard(text, el) {
  const done = () => {
    if (!el) return;
    const prev = el.innerHTML;
    el.innerHTML = '✓ copied';
    el.style.background = '#d1f0d4';
    setTimeout(() => { el.innerHTML = prev; el.style.background = ''; }, 900);
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done).catch(() => {});
  } else {
    const ta = document.createElement('textarea');
    ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); done(); } catch (e) {}
    document.body.removeChild(ta);
  }
}

function _renderSuggestions(data) {
  const sections = _parseGeminiSuggestions(data.suggestions || '');
  if (!sections.length) {
    return `<p style="margin:0;color:#78716c;">No suggestions returned.</p>`;
  }
  const cards = sections.map((sec, i) => {
    const color = _categoryColor(sec.category);
    const chips = sec.patterns.map(p => `
      <span class="suggestion-chip" data-pattern="${esc(p)}"
            style="display:inline-flex;align-items:center;gap:4px;padding:3px 10px;margin:2px;background:#fff;border:1px solid #d4c8b8;border-radius:14px;font-size:12px;font-family:ui-monospace,Menlo,monospace;color:#44403c;cursor:pointer;transition:background 0.15s;"
            onclick="_copyToClipboard(this.dataset.pattern, this)"
            onmouseover="this.style.background='#faf7f2'" onmouseout="if(this.innerHTML.indexOf('copied')===-1) this.style.background='#fff'">
        ${esc(p)}
      </span>`).join('');
    const allPatterns = sec.patterns.join('\n');
    return `
      <div style="margin-bottom:10px;">
        <div style="display:flex;align-items:center;gap:8px;margin-bottom:4px;">
          <span style="display:inline-block;padding:2px 8px;background:${color};color:#fff;border-radius:3px;font-size:11px;font-weight:600;text-transform:lowercase;letter-spacing:0.3px;">${esc(sec.category)}</span>
          <span style="font-size:11px;color:#888;">${sec.patterns.length} pattern${sec.patterns.length === 1 ? '' : 's'}</span>
          <button data-all="${esc(allPatterns)}" onclick="_copyToClipboard(this.dataset.all, this)"
                  style="margin-left:auto;font-size:11px;padding:2px 8px;background:#fff;border:1px solid #d4c8b8;border-radius:3px;color:#57534e;cursor:pointer;">copy all</button>
        </div>
        <div>${chips}</div>
      </div>`;
  }).join('');
  const claudePrompt = _buildClaudePrompt(sections, data);
  return `
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong style="color:#44403c;font-size:13px;">Gemini suggestions · ${data.sample_size} of ${data.uncategorized_count} titles</strong>
      <div style="display:flex;gap:6px;">
        <button data-prompt="${esc(claudePrompt)}" onclick="_copyToClipboard(this.dataset.prompt, this)"
                style="font-size:11px;padding:3px 10px;background:#44403c;border:1px solid #44403c;border-radius:3px;color:#fff;cursor:pointer;font-weight:600;">Copy as Claude prompt</button>
        <button onclick="document.getElementById('pattern-suggestions').style.display='none'"
                style="font-size:11px;padding:3px 10px;background:#fff;border:1px solid #d4c8b8;border-radius:3px;color:#57534e;cursor:pointer;">Close</button>
      </div>
    </div>
    ${cards}
    <p style="font-size:11px;color:#a8a29e;margin:6px 0 0;">Click a pattern to copy, or grab everything as a Claude prompt and paste into a Claude Code session to apply + commit.</p>`;
}

function _buildClaudePrompt(sections, data) {
  const blocks = sections.map(sec => {
    const bullets = sec.patterns.map(p => `- ${p}`).join('\n');
    return `## ${sec.category}\n${bullets}`;
  }).join('\n\n');
  return (
    `Please apply these categorization suggestions to \`config/job_titles.txt\` in the OneBoard K12 repo.\n\n` +
    `Source: Gemini triage of ${data.sample_size} of ${data.uncategorized_count} uncategorized titles from the latest scrape.\n\n` +
    `${blocks}\n\n` +
    `For each category above, add the patterns under the matching section header in \`config/job_titles.txt\` (e.g. \`# Secondary\`, \`# Student Support\`). ` +
    `For the \`EXCLUDE\` group, add each as \`!pattern\` under the \`# Exclusions\` block and also add it to the startup-migration deactivation list in \`storage/postgres_db.py\`.\n\n` +
    `Before committing: eyeball each pattern for overly-broad substrings that could miscategorize existing jobs, run the test suite, and flag anything you'd want me to confirm. Then push to main.`
  );
}

// ── Recent Wins (collapsed by default, lazy-loaded on first open) ─────────
let _recentWinsWindow = 7;
async function loadRecentWins() {
  const arrow = document.getElementById('recent-wins-arrow');
  if (arrow) arrow.style.transform = 'rotate(90deg)';

  if (!adminKey) return;
  const body = document.getElementById('recent-wins-body');
  if (!body) return;
  body.innerHTML = '<em style="color:#a8a29e;">Loading…</em>';
  try {
    const resp = await fetch(`/api/admin/recent-categorizations?days=${_recentWinsWindow}&limit=500`, {
      headers: { 'X-Admin-Key': adminKey },
    });
    const data = await resp.json();
    if (data.error) {
      body.innerHTML = `<strong style="color:#c53030;">Error:</strong> ${esc(data.error)}`;
      return;
    }
    // Apply state filter (chips at top of section). Filter titles inside
    // each category card; drop empty cards entirely.
    const filteredCategories = (data.categories || [])
      .map(cat => ({
        ...cat,
        titles: (cat.titles || []).filter(t => _matchesRegionFilter(t.region)),
      }))
      .filter(cat => cat.titles.length > 0);
    const filteredTotal = filteredCategories.reduce((n, c) => n + c.titles.length, 0);

    const countEl = document.getElementById('recent-wins-count');
    if (countEl) countEl.textContent = `(${filteredTotal} titles in last ${data.days}d)`;

    const controls = `
      ${_renderRegionChips()}
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px;flex-wrap:wrap;">
        <label style="font-size:12px;color:#56493c;">Window:</label>
        <select onchange="setRecentWinsWindow(this.value)"
                style="padding:3px 8px;border:1px solid #d4c8b8;border-radius:4px;font-size:12px;background:#fff;color:#56493c;">
          <option value="7"${_recentWinsWindow == 7 ? ' selected' : ''}>last 7 days</option>
          <option value="14"${_recentWinsWindow == 14 ? ' selected' : ''}>last 14 days</option>
          <option value="30"${_recentWinsWindow == 30 ? ' selected' : ''}>last 30 days</option>
          <option value="90"${_recentWinsWindow == 90 ? ' selected' : ''}>last 90 days</option>
        </select>
        <span style="font-size:11px;color:#888;">Click × on a row to kick it off the board (sets to manual __EXCLUDED__).</span>
      </div>`;

    // Stash for setRegionFilter() re-renders
    window._recentWinsData = data;

    if (!filteredTotal) {
      body.innerHTML = controls + '<em style="color:#a8a29e;">No recent categorizations in this state for the selected window.</em>';
      return;
    }

    const cards = filteredCategories.map(cat => {
      const color = _categoryColor(cat.category);
      const titles = cat.titles.map(t => {
        const escTitle = escAttrJs(t.title);
        const tid = 'wt-' + Math.random().toString(36).slice(2, 9);
        return `
        <li data-title="${esc(t.title)}" style="font-size:13px;padding:3px 0;display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
          <button onclick="markRecentWrong(this, '${escTitle}')"
                  title="This shouldn't be on the board — kick it off (sets to manual __EXCLUDED__)"
                  style="background:none;border:none;color:#c53030;cursor:pointer;font-size:18px;padding:0 4px;line-height:1;font-weight:400;">×</button>
          <button onclick="toggleRecategorize('${tid}')"
                  title="Wrong category? Pick the correct one to move it."
                  style="background:none;border:none;color:#0369a1;cursor:pointer;font-size:13px;padding:0 4px;line-height:1;">↻</button>
          <span style="display:inline-block;padding:1px 6px;background:${color};color:#fff;border-radius:2px;font-size:10px;font-weight:600;text-transform:lowercase;letter-spacing:0.2px;">${esc(cat.category)}</span>
          <span style="color:#44403c;">${esc(t.title)}</span>
          ${t.matched_pattern
            ? `<span style="color:#a8a29e;">· via <code style="background:#fff;padding:1px 4px;border-radius:2px;">${esc(t.matched_pattern)}</code></span>`
            : ''}
          ${t.source && t.source !== 'regex'
            ? `<span style="color:#a8a29e;">· ${esc(t.source)}</span>`
            : ''}
          <span id="${tid}" style="display:none;margin-left:8px;">
            <select onchange="recategorizeTitle(this, '${escTitle}', '${tid}')"
              style="font-size:11px;padding:2px 4px;border:1px solid #d4c8b8;border-radius:3px;background:#fff;">
              <option value="">→ move to…</option>
              <option value="executive">executive</option>
              <option value="senior_admin">senior_admin</option>
              <option value="school_admin">school_admin</option>
              <option value="instructional_coach">instructional_coach</option>
              <option value="summer_school">summer_school</option>
              <option value="student_support">student_support</option>
              <option value="early_childhood">early_childhood</option>
              <option value="sped/interventionist">sped/interventionist</option>
              <option value="elementary">elementary</option>
              <option value="secondary">secondary</option>
            </select>
          </span>
        </li>`;
      }).join('');
      const more = '';
      return `
        <div style="margin-bottom:12px;padding:10px;background:#fff;border:1px solid #e5dfd5;border-radius:6px;">
          <div style="display:flex;align-items:center;gap:8px;margin-bottom:6px;">
            <span style="display:inline-block;padding:2px 8px;background:${color};color:#fff;border-radius:3px;font-size:11px;font-weight:600;">${esc(cat.category)}</span>
            <span style="font-size:11px;color:#888;">${cat.count} title${cat.count === 1 ? '' : 's'}</span>
          </div>
          <ul style="margin:0;padding:0;list-style:none;">${titles}${more}</ul>
        </div>`;
    }).join('');
    body.innerHTML = controls + cards;
  } catch (e) {
    body.innerHTML = `<strong style="color:#c53030;">Error:</strong> ${esc(e.message)}`;
  }
}

function setRecentWinsWindow(days) {
  _recentWinsWindow = parseInt(days, 10) || 7;
  loadRecentWins();
}

function toggleRecategorize(tid) {
  const el = document.getElementById(tid);
  if (!el) return;
  el.style.display = el.style.display === 'none' ? 'inline' : 'none';
}

async function recategorizeTitle(select, title, tid) {
  if (!adminKey) return;
  const newCat = select.value;
  if (!newCat) return;
  if (!confirm(`Move "${title}" to category "${newCat}"?\n\nThis updates the cache (manual override) and reassigns active job rows.`)) {
    select.value = '';
    return;
  }
  try {
    const resp = await fetch('/api/admin/recent-categorizations/recategorize', {
      method: 'POST',
      headers: { 'X-Admin-Key': adminKey, 'Content-Type': 'application/json' },
      body: JSON.stringify({ title_lower: title.toLowerCase(), new_category: newCat }),
    });
    const data = await resp.json();
    if (data.error) {
      alert(`Error: ${data.error}`);
      select.value = '';
      return;
    }
    // Visual confirmation: replace the row's category badge text + dim the row.
    const li = select.closest('li');
    if (li) {
      const badge = li.querySelector('span[style*="border-radius:2px"]');
      if (badge) {
        badge.textContent = newCat;
        badge.style.background = '#0369a1';
      }
      li.style.opacity = '0.6';
      const picker = document.getElementById(tid);
      if (picker) picker.style.display = 'none';
    }
  } catch (e) {
    alert(`Error: ${e.message}`);
    select.value = '';
  }
}

async function markRecentWrong(btn, title) {
  if (!adminKey) return;
  if (!confirm(`Kick "${title}" off the board?\n\nThis sets it to manual __EXCLUDED__ and deactivates any active job rows. Use this for false-includes you spot during the audit.`)) return;
  btn.disabled = true; btn.style.opacity = '0.4';
  try {
    const resp = await fetch('/api/admin/recent-categorizations/mark-wrong', {
      method: 'POST',
      headers: { 'X-Admin-Key': adminKey, 'Content-Type': 'application/json' },
      body: JSON.stringify({ title_lower: title.toLowerCase() }),
    });
    const data = await resp.json();
    if (data.error) {
      alert(`Error: ${data.error}`);
      btn.disabled = false; btn.style.opacity = '1';
      return;
    }
    // Remove the row entirely — cleaner than striking through, makes the
    // remaining audit list shrink so progress is visible at a glance.
    const li = btn.closest('li');
    if (li) {
      li.style.transition = 'opacity 0.15s';
      li.style.opacity = '0';
      setTimeout(() => li.remove(), 150);
    }
  } catch (e) {
    alert(`Error: ${e.message}`);
    btn.disabled = false; btn.style.opacity = '1';
  }
}

// ── Quality-check progress indicator (shared across Gemini buttons) ───────
//
// Gemini operations on the admin panel take 30-90 seconds and previously
// showed a static "Running…" message that left the admin wondering if the
// browser had hung. This helper renders the shared ProgressBar (slow-fill
// 0%→70% over 30s, then a pulse at 70%) plus a label and elapsed-seconds
// counter. On stop, the bar fast-forwards to 100% (or turns red on error)
// before fading out.
let _qcInterval = null;
let _qcProgressBar = null;
let _qcBarHost = null;
function startQualityCheckProgress(label) {
  const status = document.getElementById('quality-check-status');
  if (!status) return;
  const start = Date.now();
  status.innerHTML =
    '<div style="display:flex;align-items:center;gap:10px;margin-bottom:6px;">' +
      '<span style="color:#44403c;">' + esc(label) + '</span>' +
      '<span id="qc-elapsed" style="color:#a8a29e;font-variant-numeric:tabular-nums;font-size:12px;">0s</span>' +
    '</div>' +
    '<div id="qc-progress-host" style="max-width:420px;"></div>';
  _qcBarHost = document.getElementById('qc-progress-host');
  _qcProgressBar = (typeof ProgressBar !== 'undefined' && _qcBarHost)
    ? ProgressBar.attach(_qcBarHost)
    : null;
  if (_qcInterval) clearInterval(_qcInterval);
  _qcInterval = setInterval(() => {
    const elapsed = Math.floor((Date.now() - start) / 1000);
    const el = document.getElementById('qc-elapsed');
    if (el) el.textContent = elapsed + 's';
  }, 500);
}
function stopQualityCheckProgress(finalText, opts) {
  if (_qcInterval) { clearInterval(_qcInterval); _qcInterval = null; }
  const isError = opts && opts.error;
  if (_qcProgressBar) {
    if (isError) _qcProgressBar.error();
    else _qcProgressBar.complete();
    _qcProgressBar = null;
  }
  // Replace the label after the bar has had a moment to play its closing
  // animation; for the simple "no bar" fallback path, swap immediately.
  const status = document.getElementById('quality-check-status');
  if (!status) return;
  if (_qcBarHost) {
    // Leave the bar visible while it fades, then drop the label too.
    setTimeout(() => { status.textContent = finalText; _qcBarHost = null; }, isError ? 800 : 600);
  } else {
    status.textContent = finalText;
  }
}

// ── On-demand quality checks ──────────────────────────────────────────────
async function runLlmMonitor(btn) {
  if (!adminKey) return;
  const result = document.getElementById('quality-check-result');
  btn.disabled = true; btn.style.opacity = '0.6';
  startQualityCheckProgress('Running LLM monitor (Gemini sampling, ~30s)…');
  result.style.display = 'none';
  try {
    const resp = await fetch('/api/admin/run-llm-monitor', {
      method: 'POST', headers: { 'X-Admin-Key': adminKey },
    });
    const data = await resp.json();
    if (data.error) {
      stopQualityCheckProgress(`Error: ${data.error}`, { error: true });
      btn.disabled = false; btn.style.opacity = '1';
      return;
    }
    stopQualityCheckProgress(`Sampled ${data.sampled || 0}, ${data.mismatches || 0} mismatch${data.mismatches === 1 ? '' : 'es'}.`);
    if (data.mismatches > 0 && data.examples) {
      const rows = data.examples.map(m => `
        <li style="padding:4px 0;font-family:ui-monospace,Menlo,monospace;font-size:11px;">
          <span style="color:#44403c;">${esc(m.title_lower)}</span>
          <br><span style="color:#a8a29e;">cached: <strong>${esc(m.cached_category)}</strong> via ${esc(m.cached_pattern || m.cached_source)}; gemini says: <strong>${esc(m.gemini_category)}</strong> @ ${(m.gemini_confidence || 0).toFixed(2)}</span>
        </li>`).join('');
      result.innerHTML = `<strong>Mismatches flagged in /admin/review-queue:</strong><ul style="margin:8px 0 0;padding-left:18px;">${rows}</ul>`;
      result.style.display = 'block';
    } else {
      result.innerHTML = '<em style="color:#a8a29e;">No mismatches above 0.7 confidence threshold. Categorization looking healthy.</em>';
      result.style.display = 'block';
    }
  } catch (e) {
    status.textContent = `Error: ${e.message}`;
  } finally {
    btn.disabled = false; btn.style.opacity = '1';
  }
}

// ── Audit Active Board (every active job grouped by category) ────────────
async function loadActiveBoard() {
  const arrow = document.getElementById('active-board-arrow');
  if (arrow) arrow.style.transform = 'rotate(90deg)';

  if (!adminKey) return;
  const body = document.getElementById('active-board-body');
  if (!body) return;
  body.innerHTML = '<em style="color:#a8a29e;">Loading every active job (this can be a few seconds)…</em>';
  try {
    const resp = await fetch('/api/admin/active-jobs-by-category?limit=2000', {
      headers: { 'X-Admin-Key': adminKey },
    });
    const data = await resp.json();
    if (data.error) {
      body.innerHTML = `<strong style="color:#c53030;">Error:</strong> ${esc(data.error)}`;
      return;
    }
    const countEl = document.getElementById('active-board-count');
    if (countEl) countEl.textContent = `(${data.total} active jobs)`;

    if (!data.total) {
      body.innerHTML = '<em style="color:#a8a29e;">No active jobs.</em>';
      return;
    }

    // Each category becomes a collapsed sub-details so the panel doesn't
    // dump 2000 rows at once. Click a category to expand its job list.
    const sections = data.categories.map(cat => {
      const color = _categoryColor(cat.category);
      const rows = cat.jobs.map(j => {
        const escTitle = escAttrJs(j.title);
        const tid = 'ab-' + Math.random().toString(36).slice(2, 9);
        return `
          <li style="font-size:13px;padding:3px 0;display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <button onclick="markRecentWrong(this, '${escTitle}')"
                    title="Kick off the board (manual __EXCLUDED__)"
                    style="background:none;border:none;color:#c53030;cursor:pointer;font-size:18px;padding:0 4px;line-height:1;font-weight:400;">×</button>
            <button onclick="toggleRecategorize('${tid}')"
                    title="Wrong category? Pick the correct one."
                    style="background:none;border:none;color:#0369a1;cursor:pointer;font-size:13px;padding:0 4px;line-height:1;">↻</button>
            <span style="color:#44403c;">${esc(j.title)}</span>
            <span style="color:#a8a29e;font-size:11px;">· ${esc(j.district)}</span>
            <span id="${tid}" style="display:none;margin-left:8px;">
              <select onchange="recategorizeTitle(this, '${escTitle}', '${tid}')"
                style="font-size:11px;padding:2px 4px;border:1px solid #d4c8b8;border-radius:3px;background:#fff;">
                <option value="">→ move to…</option>
                <option value="executive">executive</option>
                <option value="senior_admin">senior_admin</option>
                <option value="school_admin">school_admin</option>
                <option value="instructional_coach">instructional_coach</option>
                <option value="summer_school">summer_school</option>
                <option value="student_support">student_support</option>
                <option value="early_childhood">early_childhood</option>
                <option value="sped/interventionist">sped/interventionist</option>
                <option value="elementary">elementary</option>
                <option value="secondary">secondary</option>
              </select>
            </span>
          </li>`;
      }).join('');
      return `
        <details style="margin-bottom:8px;background:#fff;border:1px solid #e5dfd5;border-radius:6px;">
          <summary style="cursor:pointer;padding:8px 12px;list-style:none;display:flex;align-items:center;gap:8px;">
            <span style="display:inline-block;padding:2px 8px;background:${color};color:#fff;border-radius:3px;font-size:11px;font-weight:600;text-transform:lowercase;">${esc(cat.category)}</span>
            <span style="font-size:11px;color:#888;">${cat.count} job${cat.count === 1 ? '' : 's'}</span>
            <span style="margin-left:auto;font-size:11px;color:#a8a29e;">click to expand</span>
          </summary>
          <ul style="margin:0;padding:8px 14px 12px 14px;list-style:none;">${rows}</ul>
        </details>`;
    }).join('');
    body.innerHTML = sections;
  } catch (e) {
    body.innerHTML = `<strong style="color:#c53030;">Error:</strong> ${esc(e.message)}`;
  }
}

// ── Review queue (flagged categorizations awaiting triage) ────────────────
async function loadReviewQueue() {
  const arrow = document.getElementById('review-queue-arrow');
  if (arrow) arrow.style.transform = 'rotate(90deg)';

  if (!adminKey) return;
  const body = document.getElementById('review-queue-body');
  if (!body) return;
  body.innerHTML = '<em style="color:#a8a29e;">Loading…</em>';
  try {
    const resp = await fetch('/api/admin/review-queue?max_confidence=0.95&limit=200', {
      headers: { 'X-Admin-Key': adminKey },
    });
    const data = await resp.json();
    if (data.error) {
      body.innerHTML = `<strong style="color:#c53030;">Error:</strong> ${esc(data.error)}`;
      return;
    }
    const items = data.items || [];
    const countEl = document.getElementById('review-queue-count');
    if (countEl) countEl.textContent = `(${items.length} flagged)`;

    if (!items.length) {
      body.innerHTML = '<em style="color:#a8a29e;">Nothing flagged for review. Run the LLM monitor to surface drift.</em>';
      return;
    }

    // Group by cached category so the audit feels structured, not a flat
    // dump of 130 mixed-category rows.
    const grouped = {};
    items.forEach(t => {
      const k = t.category || '__UNKNOWN__';
      if (!grouped[k]) grouped[k] = [];
      grouped[k].push(t);
    });
    const orderedCats = Object.keys(grouped).sort((a, b) => grouped[b].length - grouped[a].length);

    const sections = orderedCats.map(cat => {
      const color = (cat === '__EXCLUDED__' || cat === '__UNKNOWN__') ? '#c53030'
                  : (_categoryColor ? _categoryColor(cat) : '#666');
      const rows = grouped[cat].map(t => {
        const escTitle = escAttrJs(t.title_lower);
        const tid = 'rq-' + Math.random().toString(36).slice(2, 9);
        return `
          <li style="font-family:ui-monospace,Menlo,monospace;font-size:12px;padding:5px 0;border-bottom:1px solid #f0ebe2;display:flex;flex-wrap:wrap;align-items:center;gap:6px;">
            <span style="color:#44403c;">${esc(t.title_lower)}</span>
            <span style="color:#a8a29e;font-size:11px;">· ${esc(t.source)}${typeof t.confidence === 'number' ? ` @ ${t.confidence.toFixed(2)}` : ''}${t.matched_pattern ? ` · ${esc(t.matched_pattern)}` : ''}${t.seen_count ? ` · seen ${t.seen_count}×` : ''}</span>
            <span style="margin-left:auto;display:flex;gap:4px;">
              <button onclick="reviewQueueResolve('${escTitle}', null, this)"
                      style="font-size:11px;padding:2px 8px;background:#fff;border:1px solid #d4c8b8;border-radius:3px;color:#57534e;cursor:pointer;"
                      title="Mark as reviewed without changing the category.">
                Looks right
              </button>
              <button onclick="toggleRecategorize('${tid}')"
                      style="font-size:11px;padding:2px 8px;background:#fff;border:1px solid #0369a1;border-radius:3px;color:#0369a1;cursor:pointer;">
                Move to…
              </button>
              <button onclick="reviewQueueExclude('${escTitle}', this)"
                      style="font-size:11px;padding:2px 8px;background:#fff;border:1px solid #c53030;border-radius:3px;color:#c53030;cursor:pointer;">
                Exclude
              </button>
            </span>
            <span id="${tid}" style="display:none;flex-basis:100%;margin-top:4px;">
              <select onchange="reviewQueueResolve('${escTitle}', this.value, this)"
                      style="font-size:11px;padding:3px 6px;border:1px solid #d4c8b8;border-radius:3px;background:#fff;">
                <option value="">→ pick category…</option>
                <option value="executive">executive</option>
                <option value="senior_admin">senior_admin</option>
                <option value="school_admin">school_admin</option>
                <option value="instructional_coach">instructional_coach</option>
                <option value="summer_school">summer_school</option>
                <option value="student_support">student_support</option>
                <option value="early_childhood">early_childhood</option>
                <option value="sped/interventionist">sped/interventionist</option>
                <option value="elementary">elementary</option>
                <option value="secondary">secondary</option>
              </select>
            </span>
          </li>`;
      }).join('');
      return `
        <details data-rq-cat="${esc(cat)}" data-rq-count="${grouped[cat].length}" style="margin-bottom:8px;background:#fff;border:1px solid #e5dfd5;border-radius:6px;">
          <summary style="cursor:pointer;padding:8px 12px;list-style:none;display:flex;align-items:center;gap:8px;">
            <span style="display:inline-block;padding:2px 8px;background:${color};color:#fff;border-radius:3px;font-size:11px;font-weight:600;text-transform:lowercase;">${esc(cat)}</span>
            <span class="rq-count-label" style="font-size:11px;color:#888;">${grouped[cat].length} flagged</span>
            <span style="margin-left:auto;font-size:11px;color:#a8a29e;">click to expand</span>
          </summary>
          <ul style="margin:0;padding:8px 14px 12px 14px;list-style:none;">${rows}</ul>
        </details>`;
    }).join('');
    body.innerHTML = sections;
  } catch (e) {
    body.innerHTML = `<strong style="color:#c53030;">Error:</strong> ${esc(e.message)}`;
  }
}

function _rqRemoveAndDecrement(el) {
  const li = el && el.closest ? el.closest('li') : null;
  if (!li) return;
  // Find the enclosing per-category <details> and decrement its visible count.
  const details = li.closest('details[data-rq-cat]');
  if (details) {
    const cur = parseInt(details.dataset.rqCount || '0', 10);
    const next = Math.max(0, cur - 1);
    details.dataset.rqCount = String(next);
    const label = details.querySelector('.rq-count-label');
    if (label) label.textContent = `${next} flagged`;
  }
  li.style.transition = 'opacity 0.15s';
  li.style.opacity = '0';
  setTimeout(() => {
    li.remove();
    // If this was the last row in the category, remove the whole category card.
    if (details && details.dataset.rqCount === '0') {
      details.style.transition = 'opacity 0.2s';
      details.style.opacity = '0';
      setTimeout(() => details.remove(), 200);
    }
    // Update the top-level count in the section header.
    const countEl = document.getElementById('review-queue-count');
    if (countEl) {
      const remainingDetails = document.querySelectorAll('details[data-rq-cat]');
      let total = 0;
      remainingDetails.forEach(d => { total += parseInt(d.dataset.rqCount || '0', 10); });
      countEl.textContent = `(${total} flagged)`;
    }
  }, 150);
}

async function reviewQueueResolve(title, newCategory, el) {
  if (!adminKey) return;
  try {
    if (newCategory) {
      // Recategorize via existing endpoint
      const resp = await fetch('/api/admin/recent-categorizations/recategorize', {
        method: 'POST',
        headers: { 'X-Admin-Key': adminKey, 'Content-Type': 'application/json' },
        body: JSON.stringify({ title_lower: title.toLowerCase(), new_category: newCategory }),
      });
      const data = await resp.json();
      if (data.error) { alert(`Error: ${data.error}`); return; }
    } else {
      // "Looks right" — mark reviewed=TRUE without changing category.
      // Uses the POST-body endpoint to avoid URL-encoding fragility on
      // titles with parens/special chars (the path-param version was
      // returning HTML 404s for some titles).
      const resp = await fetch('/api/admin/review-queue/mark-reviewed', {
        method: 'POST',
        headers: { 'X-Admin-Key': adminKey, 'Content-Type': 'application/json' },
        body: JSON.stringify({ title_lower: title.toLowerCase() }),
      });
      // Response might be HTML (deploy lag, 404, etc.) — guard the parse.
      let data;
      try { data = await resp.json(); }
      catch (parseErr) {
        alert(`Server returned a non-JSON response (status ${resp.status}). Try refreshing — the deploy may still be in progress.`);
        return;
      }
      if (data.error) { alert(`Error: ${data.error}`); return; }
    }
    _rqRemoveAndDecrement(el);
  } catch (e) { alert(`Error: ${e.message}`); }
}

async function reviewQueueExclude(title, btn) {
  if (!adminKey) return;
  if (!confirm(`Mark "${title}" as __EXCLUDED__ (manual)?\n\nKicks it off the board and deactivates active job rows.`)) return;
  try {
    const resp = await fetch('/api/admin/recent-categorizations/mark-wrong', {
      method: 'POST',
      headers: { 'X-Admin-Key': adminKey, 'Content-Type': 'application/json' },
      body: JSON.stringify({ title_lower: title.toLowerCase() }),
    });
    const data = await resp.json();
    if (data.error) { alert(`Error: ${data.error}`); return; }
    _rqRemoveAndDecrement(btn);
  } catch (e) { alert(`Error: ${e.message}`); }
}

async function loadManualExclusions(btn) {
  if (!adminKey) return;
  const status = document.getElementById('quality-check-status');
  const result = document.getElementById('quality-check-result');
  btn.disabled = true; btn.style.opacity = '0.6';
  status.textContent = 'Loading…';
  result.style.display = 'none';
  try {
    const resp = await fetch('/api/admin/manual-exclusions?days=90', {
      headers: { 'X-Admin-Key': adminKey },
    });
    const data = await resp.json();
    if (data.error) {
      status.textContent = `Error: ${data.error}`;
      btn.disabled = false; btn.style.opacity = '1';
      return;
    }
    status.textContent = `${data.total} title${data.total === 1 ? '' : 's'} manually flagged in last ${data.days}d.`;
    if (!data.total) {
      result.innerHTML = '<em style="color:#a8a29e;">Nothing manually flagged yet.</em>';
    } else {
      const rows = (data.items || []).map(t => `
        <li style="font-size:12px;padding:2px 0;color:#44403c;">${esc(t.title)}</li>`).join('');
      const titlesText = (data.items || []).map(t => t.title).join('\n');
      result.innerHTML = `
        <div style="display:flex;gap:10px;align-items:center;margin-bottom:8px;flex-wrap:wrap;">
          <strong style="color:#241f1c;">Titles I've manually removed</strong>
          <span style="color:#78716c;font-size:11px;">— paste into a Claude prompt to draft <code style="background:#fff;padding:1px 5px;border-radius:3px;border:1px solid #ede5db;">!pattern</code> additions</span>
          <button data-text="${esc(titlesText)}" onclick="_copyToClipboard(this.dataset.text, this)"
            style="margin-left:auto;font-size:11px;padding:5px 12px;background:#3a5a78;border:1px solid #3a5a78;border-radius:4px;color:#fff;cursor:pointer;font-weight:600;letter-spacing:0.2px;">Copy all titles</button>
        </div>
        <ul style="margin:0;padding-left:18px;list-style:disc;max-height:400px;overflow:auto;">${rows}</ul>`;
    }
    result.style.display = 'block';
  } catch (e) {
    status.textContent = `Error: ${e.message}`;
  } finally {
    btn.disabled = false; btn.style.opacity = '1';
  }
}

async function runBoardSweeper(btn) {
  if (!adminKey) return;
  const result = document.getElementById('quality-check-result');
  btn.disabled = true; btn.style.opacity = '0.6';
  startQualityCheckProgress('Sweeping active board (Gemini pass, usually 30–90s)…');
  result.style.display = 'none';
  try {
    const resp = await fetch('/api/admin/run-board-sweeper', {
      method: 'POST', headers: { 'X-Admin-Key': adminKey },
    });
    const data = await resp.json();
    if (data.error) {
      stopQualityCheckProgress(`Error: ${data.error}`, { error: true });
      btn.disabled = false; btn.style.opacity = '1';
      return;
    }
    stopQualityCheckProgress(`Examined ${data.unique_titles || 0} unique titles (${data.active_jobs_examined || 0} active jobs); ${data.mismatches || 0} flagged.`);
    if (data.mismatches > 0 && data.examples) {
      const rows = data.examples.map(m => `
        <li style="padding:4px 0;font-family:ui-monospace,Menlo,monospace;font-size:11px;">
          <span style="color:#44403c;">${esc(m.title_lower)}</span>
          <span style="color:#a8a29e;font-size:11px;"> · ${m.active_count}× across districts</span>
          <br><span style="color:#a8a29e;">on board as <strong>${esc(m.active_category)}</strong>; gemini says: <strong>${esc(m.gemini_category)}</strong> @ ${(m.gemini_confidence || 0).toFixed(2)}</span>
        </li>`).join('');
      result.innerHTML = `<strong>Mismatches flagged in Review Queue:</strong><ul style="margin:8px 0 0;padding-left:18px;">${rows}</ul>`;
      result.style.display = 'block';
    } else {
      result.innerHTML = '<em style="color:#a8a29e;">No mismatches above 0.7 confidence threshold. Active board looks clean.</em>';
      result.style.display = 'block';
    }
  } catch (e) {
    stopQualityCheckProgress(`Error: ${e.message}`, { error: true });
  } finally {
    btn.disabled = false; btn.style.opacity = '1';
  }
}

async function runClusterFlagger(btn) {
  if (!adminKey) return;
  const result = document.getElementById('quality-check-result');
  btn.disabled = true; btn.style.opacity = '0.6';
  startQualityCheckProgress('Aggregating uncertainty signatures (no Gemini call, just SQL)…');
  result.style.display = 'none';
  try {
    const resp = await fetch('/api/admin/run-cluster-flagger', {
      method: 'POST', headers: { 'X-Admin-Key': adminKey },
    });
    const data = await resp.json();
    if (data.error) {
      stopQualityCheckProgress(`Error: ${data.error}`, { error: true });
      btn.disabled = false; btn.style.opacity = '1';
      return;
    }
    stopQualityCheckProgress(`${data.clusters_flagged || 0} cluster${data.clusters_flagged === 1 ? '' : 's'} flagged from ${data.signatures_examined || 0} signatures (${data.rows_examined || 0} cache rows, ${data.lookback_days || 30}d lookback).`);
    const clusters = data.clusters || [];
    if (!clusters.length) {
      result.innerHTML = '<em style="color:#a8a29e;">No clusters above threshold. No systematic confusion patterns detected.</em>';
    } else {
      const rows = clusters.map(c => {
        const examples = (c.uncertain_examples || []).slice(0, 3).map(ex => `
          <li style="font-family:ui-monospace,Menlo,monospace;font-size:11px;color:#57534e;">${esc(ex.title)} <span style="color:#a8a29e;">(${esc(ex.category)}${ex.source === 'gemini' ? ` @ ${(ex.confidence || 0).toFixed(2)}` : ''})</span></li>`).join('');
        return `
          <div style="margin-bottom:14px;padding:10px;background:#faf7f2;border:1px solid #e5dfd5;border-radius:4px;">
            <div style="font-weight:600;color:#44403c;">${esc(c.signature)}</div>
            <div style="color:#78716c;margin:4px 0;">${c.uncertain}/${c.count} uncertain (${(c.uncertainty_rate * 100).toFixed(0)}%)</div>
            <div style="color:#57534e;font-size:12px;margin-bottom:6px;"><em>${esc(c.suggested_action)}</em></div>
            <ul style="margin:0;padding-left:18px;">${examples}</ul>
          </div>`;
      }).join('');
      result.innerHTML = `<strong>Flagged clusters:</strong><div style="margin-top:10px;">${rows}</div>`;
    }
    result.style.display = 'block';
  } catch (e) {
    stopQualityCheckProgress(`Error: ${e.message}`, { error: true });
  } finally {
    btn.disabled = false; btn.style.opacity = '1';
  }
}

async function suggestPatterns() {
  if (!adminKey) return;
  const box = document.getElementById('pattern-suggestions');
  box.style.display = 'block';
  box.innerHTML = '<em style="color:#78716c;">Asking Gemini to propose patterns for uncategorized jobs…</em>';
  try {
    const resp = await fetch('/api/admin/suggest-patterns', {
      method: 'POST',
      headers: { 'X-Admin-Key': adminKey },
    });
    const data = await resp.json();
    if (data.error) {
      box.innerHTML = `<strong style="color:#c53030;">Error:</strong> ${esc(data.error)}`;
      return;
    }
    if (data.message && !data.suggestions) {
      box.innerHTML = `<p style="margin:0;color:#57534e;">${esc(data.message)}</p>`;
      return;
    }
    box.innerHTML = _renderSuggestions(data);
  } catch (e) {
    box.innerHTML = `<strong style="color:#c53030;">Error:</strong> ${esc(e.message)}`;
  }
}

async function triggerScrape() {
  if (!adminKey) return;
  try {
    const resp = await fetch('/api/admin/trigger-scrape', { method: 'POST', headers: { 'X-Admin-Key': adminKey } });
    const data = await resp.json();
    alert(data.message || 'Scrape triggered.');
    // Start fast polling immediately so indicator appears right away
    if (!_scrapeStatusInterval) {
      _wasRunning = true;
      document.getElementById('scrape-running-badge').style.display = 'block';
      _scrapeStatusInterval = setInterval(pollScrapeStatus, 5000);
    }
  } catch (e) {
    alert('Failed to trigger scrape: ' + e.message);
  }
}

async function reEnableDistrict(districtName) {
  if (!adminKey) return;
  if (!confirm(`Re-enable "${districtName}"? It will be scraped on the next run.`)) return;
  try {
    const resp = await fetch(
      `/api/admin/enable-district?district=${encodeURIComponent(districtName)}`,
      { method: 'POST', headers: { 'X-Admin-Key': adminKey } }
    );
    const data = await resp.json();
    if (resp.ok) {
      alert(data.message || `${districtName} re-enabled.`);
      loadScrape(true);
    } else {
      alert('Error: ' + (data.detail || 'Unknown error'));
    }
  } catch (e) {
    alert('Failed to re-enable: ' + e.message);
  }
}

// ── District row helpers ──────────────────────────────────────────────────
const _scraperLabels = { 'browser': 'peoplesoft' };
function buildDistrictRow(d) {
  // Alert badges (only show problems — errors, silent failures, diagnosis)
  let alerts = '';
  if (d.error) {
    alerts += `<span class="badge badge-red badge-clickable" onclick="showErrorModal('${esc(d.name)}', this.closest('tr').dataset.error)" title="Click to view error">Error</span> `;
  }
  if (d.stale) {
    alerts += '<span class="badge badge-orange">Stale</span> ';
  }
  if (d.zero && !d.skipped) {
    alerts += '<span class="badge badge-red">Zero</span> ';
  }
  if (d.silent_failure) {
    alerts += '<span class="badge badge-orange" title="Returned 0 jobs on last 3 consecutive successful runs">⚠ Silent</span> ';
  }
  if (d.diagnosis) {
    alerts += `<span class="badge badge-blue badge-clickable" onclick="showDiagnosisModal('${esc(d.name)}', '${esc(d.diagnosis).replace(/\n/g,'\\n')}', '${d.diagnosed_at || ''}')" title="AI diagnosis available">🔍 Dx</span> `;
  }
  if (d.first_scrape) {
    alerts += '<span class="badge badge-blue" title="Peak baseline not yet established — verify this count is plausible before it bakes in as normal">🆕 First scrape — verify count</span> ';
  }

  // Last new job (relative time)
  const lastNewDays = d.last_new_job ? Math.floor((Date.now() - new Date(d.last_new_job)) / 86400000) : null;
  const lastNew = d.last_new_job ? relativeDate(d.last_new_job) : '–';
  const lastNewCls = lastNewAge(d.last_new_job);
  const lastNewTip = lastNewDays == null ? 'No new listings recorded yet'
    : lastNewDays <= 3 ? 'New listing posted recently'
    : lastNewDays <= 14 ? 'Normal — districts post in cycles'
    : lastNewDays <= 30 ? 'No new postings in ' + lastNewDays + 'd — may be between hiring cycles'
    : 'No new postings in ' + lastNewDays + 'd — district may not be actively hiring';

  // 24h delta
  const delta = delta24h(d.new_24h, d.new_prev_24h);

  const safeName = esc(d.name);
  // Uptime
  const uptime = d.uptime_days != null ? (d.uptime_days + 'd') : '–';
  const uptimeCls = d.uptime_days == null ? '' : d.uptime_days >= 30 ? 'change-positive' : d.uptime_days >= 7 ? '' : 'change-negative';

  // Toggle switch: Offline ↔ Online
  const isOffline = d.skipped || d.disabled;
  const toggleId = `toggle-${safeName.replace(/[^a-zA-Z0-9]/g, '_')}`;
  const toggleBtn = _buildToggleHtml(safeName, isOffline, toggleId);

  const regionShort = (d.region || '').replace(' Colorado', '').replace('Northern ', 'N. ');

  // PDF auto-recovery audit: warm-amber row + badge + Clear button
  const recoveries = Array.isArray(d.pdf_recoveries) ? d.pdf_recoveries : [];
  const rowStyle = recoveries.length ? ' style="background:#fef3e8;"' : '';
  let recoveryBadge = '';
  if (recoveries.length) {
    const tip = recoveries.map(r => {
      const yr = r.school_year || '';
      const kd = r.pdf_kind || '';
      return [yr, kd].filter(Boolean).join(' ') || (r.pdf_key || '');
    }).join(', ');
    recoveryBadge = `<span class="badge badge-orange" title="Auto-recovered after vault drift: ${esc(tip)}">⚠ ${recoveries.length} auto-recovered PDF(s)</span> `
      + `<button class="rescrape-btn" onclick="clearPdfRecoveries('${safeName}', this)" title="Mark as reviewed — clears yellow flag">Clear audit</button> `;
  }

  return `<tr data-district="${safeName}" data-error="${esc(d.error || '')}"${rowStyle}>
    <td>${safeName}</td>
    <td style="font-size:11px;color:#6b5c4d;">${esc(regionShort)}</td>
    <td>${d.jobs}</td>
    <td class="${lastNewCls}" title="${lastNewTip}">${lastNew}</td>
    <td>${delta}</td>
    <td class="${uptimeCls}">${uptime}</td>
    <td>${toggleBtn}</td>
    <td>${recoveryBadge}${alerts}<button class="rescrape-btn" onclick="rescrapeDistrict('${safeName}')" title="Re-scrape this district">Re-scrape</button></td>
  </tr>`;
}

async function clearPdfRecoveries(district, btn) {
  if (btn) { btn.disabled = true; btn.textContent = 'Clearing…'; }
  try {
    const resp = await fetch(`/api/admin/districts/${encodeURIComponent(district)}/clear-pdf-recoveries`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
    });
    if (!resp.ok) {
      const { data } = await safeJson(resp);
      showErrorModal(district, data?.detail || 'HTTP ' + resp.status);
      if (btn) { btn.disabled = false; btn.textContent = 'Clear audit'; }
      return;
    }
    // Re-render row in green (no recoveries) by clearing the field on the cached row
    const tr = document.querySelector(`tr[data-district="${district.replace(/"/g, '\\"')}"]`);
    if (tr) {
      tr.style.background = '';
      // Remove the badge + clear button by re-rendering with empty recoveries
      const cells = tr.children;
      // Last cell is the actions cell — strip the recovery badge prefix
      if (cells.length) {
        const actions = cells[cells.length - 1];
        // Drop everything before the original alerts/Re-scrape — easiest: rebuild from row data
        // Fallback: just hide the badge + clear button by removing them from the actions cell
        actions.querySelectorAll('.badge.badge-orange, button').forEach(el => {
          if (el.textContent && (el.textContent.includes('auto-recovered') || el.textContent.trim() === 'Clear audit')) {
            el.remove();
          }
        });
      }
    }
  } catch (err) {
    showErrorModal(district, 'Request failed: ' + err);
    if (btn) { btn.disabled = false; btn.textContent = 'Clear audit'; }
  }
}

function _buildToggleHtml(safeName, offline, toggleId) {
  const tip = offline ? 'Slide to bring online + re-scrape' : 'Slide to take offline';
  const trackBg = offline ? '#cbd5e0' : '#48bb78';
  const knobLeft = offline ? '2px' : '22px';
  const label = offline ? 'OFF' : 'ON';
  const labelClr = offline ? '#a0aec0' : '#2f855a';
    return `<div id="${toggleId}" title="${tip}" style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;user-select:none;" onclick="toggleDistrict('${safeName}', ${offline})">
    <div style="position:relative;width:44px;height:24px;border-radius:12px;background:${trackBg};transition:background .25s;box-shadow:inset 0 1px 3px rgba(0,0,0,.15);">
      <div style="position:absolute;top:2px;left:${knobLeft};width:20px;height:20px;border-radius:50%;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.3);transition:left .25s;"></div>
    </div>
    <span style="font-size:11px;font-weight:700;color:${labelClr};min-width:24px;">${label}</span>
  </div>`;
}

async function toggleDistrict(district, isCurrentlyOffline) {
  if (isCurrentlyOffline) {
    // Bring online: clear circuit breaker + re-scrape
    try {
      const resp = await fetch('/api/admin/clear-repair', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
        body: JSON.stringify({ district })
      });
      if (!resp.ok) { const { data } = await safeJson(resp); showErrorModal(district, data?.detail || 'HTTP ' + resp.status); return; }

      // Update toggle + clear badges (Dx, Skipped) since repair was cleared
      _updateToggleBtn(district, false);
      _clearBadges(district);

      // Auto-trigger re-scrape
      rescrapeDistrict(district);
    } catch (err) {
      showErrorModal(district, 'Request failed: ' + err);
    }
  } else {
    // Take offline: set circuit breaker
    if (!confirm(`Take ${district} offline? It will be skipped until brought back online.`)) return;
    try {
      const resp = await fetch('/api/admin/clear-repair', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
        body: JSON.stringify({ district, set_repair: true })
      });
      if (!resp.ok) { const { data } = await safeJson(resp); showErrorModal(district, data?.detail || 'HTTP ' + resp.status); return; }
      _updateToggleBtn(district, true);
    } catch (err) {
      showErrorModal(district, 'Request failed: ' + err);
    }
  }
}

function _clearBadges(district) {
  const row = document.querySelector(`tr[data-district="${district}"]`);
  if (!row) return;
  // Remove Dx, Skipped, Silent, Error badges — keep rescrape button
  const actionCell = row.querySelector('td:last-child');
  if (actionCell) {
    actionCell.querySelectorAll('.badge').forEach(b => b.remove());
  }
}

function _updateToggleBtn(district, offline) {
  const row = document.querySelector(`tr[data-district="${district}"]`);
  if (!row) return;
  const safeName = district;
  const toggleId = `toggle-${safeName.replace(/[^a-zA-Z0-9]/g, '_')}`;
  const btn = row.querySelector(`#${CSS.escape(toggleId)}`);
  if (!btn) return;
  // Swap the button in-place
  btn.outerHTML = _buildToggleHtml(safeName, offline, toggleId);
}

function relativeDate(iso) {
  if (!iso) return '–';
  const days = Math.floor((Date.now() - new Date(iso)) / 86400000);
  if (days === 0) return 'Today';
  if (days === 1) return '1d ago';
  if (days < 30) return days + 'd ago';
  return Math.floor(days / 30) + 'mo ago';
}

function lastNewAge(iso) {
  if (!iso) return 'change-zero';
  const days = Math.floor((Date.now() - new Date(iso)) / 86400000);
  if (days <= 3) return 'change-positive';
  if (days <= 30) return '';
  return 'change-negative';
}

function delta24h(new24h, prev24h) {
  if (new24h === 0 && prev24h === 0) return '<span class="change-zero">–</span>';
  const diff = new24h - prev24h;
  const arrow = diff > 0 ? '↑' : diff < 0 ? '↓' : '→';
  const cls = diff > 0 ? 'change-positive' : diff < 0 ? 'change-negative' : 'change-zero';
  return `<span class="${cls}" title="${prev24h} in prior 24h">${new24h} ${arrow}</span>`;
}

function updateDistrictRow(name, data) {
  const rows = document.querySelectorAll('#district-health-body tbody tr');
  const row = [...rows].find(r => r.getAttribute('data-district') === name);
  if (!row) return;
  // Ensure name is set (rescrape result uses "district" not "name")
  if (!data.name) data.name = data.district || name;
  const newHtml = buildDistrictRow(data);
  const tmp = document.createElement('tbody');
  tmp.innerHTML = newHtml;
  row.replaceWith(tmp.firstElementChild);
}

// ── Single-district rescrape ──────────────────────────────────────────────
async function dismissMissingLocation(district, title, btn) {
  if (!adminKey) return;
  btn.disabled = true;
  btn.textContent = '…';
  try {
    const resp = await fetch('/api/admin/dismiss-missing-location', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify({ district, title }),
    });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    // Remove the row
    const row = btn.closest('tr');
    if (row) row.remove();
    // Update the badge count
    const badge = document.querySelector('.stat-card .warn');
    if (badge) {
      const remaining = document.querySelectorAll('#missing-locations-body tbody tr').length;
      badge.closest('.stat-card').querySelector('.stat-value').textContent = remaining;
      if (remaining === 0) badge.classList.remove('warn');
    }
  } catch (e) {
    btn.textContent = '×';
    btn.disabled = false;
    alert('Dismiss failed: ' + e.message);
  }
}

async function rescrapeDistrict(name) {
  if (!adminKey) return;
  const rows = document.querySelectorAll('#district-health-body tbody tr');
  const row = [...rows].find(r => r.getAttribute('data-district') === name);
  const btn = row ? row.querySelector('.rescrape-btn') : null;

  if (btn) { btn.disabled = true; btn.classList.add('spinning'); }

  // Insert progress text span next to button
  let progressSpan = null;
  if (btn) {
    progressSpan = document.createElement('span');
    progressSpan.className = 'rescrape-progress';
    progressSpan.textContent = 'Starting\u2026';
    btn.parentNode.insertBefore(progressSpan, btn.nextSibling);
  }

  try {
    // Launch async job
    const resp = await fetch(
      `/api/admin/rescrape?district=${encodeURIComponent(name)}&key=${encodeURIComponent(adminKey)}`,
      { method: 'POST' }
    );
    if (resp.status === 403) { showKeyForm('Invalid admin key.'); if (progressSpan) progressSpan.remove(); return; }
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const { job_id } = await resp.json();

    // Poll for progress (silently retry up to 20 transient 502s from deploys — covers ~30s restart)
    let _502retries = 0;
    const poll = setInterval(async () => {
      try {
        const pr = await fetch(`/api/admin/rescrape/${job_id}?key=${encodeURIComponent(adminKey)}`);
        if (pr.status === 502 || pr.status === 503) {
          _502retries++;
          if (_502retries <= 20) {
            if (progressSpan) progressSpan.textContent = 'Server restarting\u2026';
            return; // silently retry next interval
          }
        }
        if (!pr.ok) { clearInterval(poll); throw new Error('HTTP ' + pr.status); }
        _502retries = 0;
        const job = await pr.json();

        if (progressSpan) progressSpan.textContent = job.progress || '';

        if (job.status === 'done') {
          clearInterval(poll);
          if (progressSpan) progressSpan.remove();
          updateDistrictRow(name, job.result);
          pollHealth();
        } else if (job.status === 'error') {
          clearInterval(poll);
          if (progressSpan) progressSpan.remove();
          showErrorModal(name, 'Rescrape failed: ' + (job.error || 'Unknown error'));
          if (btn) { btn.disabled = false; btn.classList.remove('spinning'); }
        }
      } catch (pollErr) {
        if (pollErr.message && pollErr.message.includes('Failed to fetch')) {
          _502retries++;
          if (_502retries <= 20) {
            if (progressSpan) progressSpan.textContent = 'Reconnecting\u2026';
            return;
          }
        }
        clearInterval(poll);
        if (progressSpan) progressSpan.remove();
        showErrorModal(name, 'Rescrape polling failed: ' + pollErr.message);
        if (btn) { btn.disabled = false; btn.classList.remove('spinning'); }
      }
    }, 1500);
  } catch (e) {
    if (progressSpan) progressSpan.remove();
    showErrorModal(name, 'Rescrape failed: ' + e.message);
    if (btn) { btn.disabled = false; btn.classList.remove('spinning'); }
  }
}

function showDiagnosisModal(district, diagnosis, diagnosedAt) {
  const when = diagnosedAt ? ' (as of ' + new Date(diagnosedAt).toLocaleDateString() + ')' : '';
  document.getElementById('error-modal-title').textContent = district + ' — AI Diagnosis' + when;
  document.getElementById('error-modal-body').textContent = diagnosis || '(no diagnosis available)';
  document.getElementById('error-modal').classList.add('open');
}

function showErrorModal(district, errorMsg) {
  document.getElementById('error-modal-title').textContent = district + ' — Error Details';
  document.getElementById('error-modal-body').textContent = errorMsg || '(no error message captured)';
  document.getElementById('error-modal').classList.add('open');
}

function closeErrorModal() {
  document.getElementById('error-modal').classList.remove('open');
}

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') { closeErrorModal(); closeAuditModal(); }
});

// ── Audit issues modal ────────────────────────────────────────────────────
let _auditModalDistrict = '';

function showAuditModal(districtName, issuesJson) {
  _auditModalDistrict = districtName;
  let issues;
  try { issues = JSON.parse(issuesJson); } catch(e) { issues = []; }

  document.getElementById('audit-modal-title').textContent = districtName + ' — Audit Issues';

  const rows = issues.map((issue, idx) => {
    const canVerify = issue.key && issue.lane != null && issue.step != null;
    const verifyBtn = canVerify
      ? `<button onclick="verifyOverride('${esc(districtName)}','${esc(issue.lane)}',${issue.step},${idx})" id="verify-btn-${idx}" style="padding:4px 10px;font-size:11px;background:#276749;color:#fff;border:none;border-radius:4px;cursor:pointer;white-space:nowrap;">Verify</button>`
      : '<span style="font-size:11px;color:#aaa;">schedule-level</span>';
    return `<div style="display:flex;align-items:flex-start;gap:12px;padding:10px 0;border-bottom:1px solid #eee;">
      <div style="flex:1;font-size:13px;color:#333;line-height:1.4;">${esc(issue.message)}</div>
      <div style="flex-shrink:0;">${verifyBtn}</div>
    </div>`;
  }).join('');

  document.getElementById('audit-modal-body').innerHTML = rows || '<p style="color:#888;font-size:13px;">No issues.</p>';
  document.getElementById('audit-modal').style.display = 'flex';
}

function closeAuditModal() {
  document.getElementById('audit-modal').style.display = 'none';
}

async function verifyOverride(districtName, lane, step, btnIdx) {
  const btn = document.getElementById('verify-btn-' + btnIdx);
  const note = prompt(`Verify ${lane} step ${step} for ${districtName}?\n\nOptional note (e.g. "Confirmed pg.12 of CBA"): `, '') ;
  if (note === null) return; // user cancelled

  btn.disabled = true;
  btn.textContent = 'Saving…';
  try {
    const resp = await fetch('/api/admin/salary-wizard/verify-override', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify({ district_name: districtName, lane, step, note }),
    });
    if (!resp.ok) { const { data } = await safeJson(resp); throw new Error(data?.detail || resp.statusText); }
    btn.textContent = '✓ Verified';
    btn.style.background = '#888';
    // Refresh salary coverage so the issue disappears
    tabLoaded.salary = false;
    loadSalary(true);
  } catch(e) {
    btn.disabled = false;
    btn.textContent = 'Verify';
    alert('Error: ' + e.message);
  }
}

// ── Error Log ─────────────────────────────────────────────────────────────
let _errorlogTimer = null;

const _SCRAPER_COLORS = {
  boarddocs:  { bg: '#dbeafe', text: '#1d4ed8' },
  wayback:    { bg: '#d1fae5', text: '#065f46' },
  ddg:        { bg: '#fce7f3', text: '#9d174d' },
  direct:     { bg: '#fef9c3', text: '#854d0e' },
  diligent:   { bg: '#ede9fe', text: '#5b21b6' },
  boardbook:  { bg: '#fee2e2', text: '#991b1b' },
  google:     { bg: '#f0fdf4', text: '#166534' },
};

function _scraperBadge(src) {
  const c = _SCRAPER_COLORS[src.toLowerCase()] || { bg: '#f1f5f9', text: '#475569' };
  return `<span style="background:${c.bg};color:${c.text};border-radius:4px;padding:1px 7px;font-size:11px;font-weight:600;">${esc(src)}</span>`;
}

async function loadErrorLog(force) {
  if (!force && tabLoaded['errorlog']) return;
  tabLoaded['errorlog'] = true;

  document.getElementById('errorlog-loading').style.display = 'block';
  document.getElementById('errorlog-content').style.display  = 'none';
  document.getElementById('errorlog-error').style.display    = 'none';

  try {
    const resp = await fetch('/api/admin/artemis-log', {
      headers: { 'X-Admin-Key': adminKey },
    });
    if (!resp.ok) throw new Error(resp.statusText);
    const data = await resp.json();

    // Meta line
    const fi = data.file;
    let metaText = fi.exists
      ? `${fi.total_lines} lines · ${(fi.size / 1024).toFixed(1)} KB · last modified ${new Date(fi.last_modified).toLocaleString()}`
      : 'error.log not found — run artemis CLI to generate it';
    document.getElementById('errorlog-meta').textContent = metaText;

    // Summary badges
    const sumEl = document.getElementById('errorlog-summary');
    sumEl.innerHTML = '';
    const total = Object.values(data.summary).reduce((a, b) => a + b, 0);
    if (total > 0) {
      sumEl.innerHTML = `<span style="font-size:13px;color:#64748b;margin-right:4px;">Errors by scraper:</span>`;
      for (const [src, cnt] of Object.entries(data.summary)) {
        const c = _SCRAPER_COLORS[src] || { bg: '#f1f5f9', text: '#475569' };
        sumEl.innerHTML += `<span style="background:${c.bg};color:${c.text};border-radius:20px;padding:3px 10px;font-size:12px;font-weight:600;">${esc(src)} ${cnt}</span>`;
      }
    } else {
      sumEl.innerHTML = `<span style="font-size:13px;color:#22c55e;font-weight:600;">✓ No errors recorded in log file</span>`;
    }

    // Dig job logs
    const digsEl = document.getElementById('errorlog-digs');
    digsEl.innerHTML = '';
    const digs = (data.recent_digs || []).filter(d => d.log_tail && d.log_tail.length > 0);
    if (digs.length > 0) {
      digsEl.innerHTML = `<h2 style="font-size:15px;font-weight:600;color:#1e293b;margin-bottom:10px;">Recent Big Dig Sessions</h2>`;
      for (const dig of digs.reverse()) {
        const statusColor = dig.status === 'done' ? '#22c55e' : dig.status === 'error' ? '#ef4444' : '#f59e0b';
        const logHtml = dig.log_tail.map(line => {
          let rowColor = '#1e293b';
          if (line.includes('[DISCARDED_NOISE]')) rowColor = '#94a3b8';
          else if (line.includes('ERROR') || line.includes('error')) rowColor = '#ef4444';
          else if (line.includes('_FOUND]') || line.includes('downloaded')) rowColor = '#16a34a';
          else if (line.includes('INSTANT WIN')) rowColor = '#7c3aed';
          return `<div style="font-size:11px;font-family:monospace;line-height:1.5;color:${rowColor};">${esc(line)}</div>`;
        }).join('');
        digsEl.innerHTML += `
          <details style="border:1px solid #d6cbbf;border-radius:8px;margin-bottom:10px;overflow:hidden;" open>
            <summary style="padding:10px 14px;background:#f5f0eb;cursor:pointer;font-size:13px;font-weight:600;color:#1e293b;list-style:none;display:flex;align-items:center;gap:8px;">
              <span style="width:8px;height:8px;border-radius:50%;background:${statusColor};display:inline-block;flex-shrink:0;"></span>
              Job ${esc(dig.job_id.slice(0,8))}…
              <span style="font-weight:400;color:#64748b;font-size:12px;">${dig.districts_done}/${dig.total_districts} districts · ${esc(dig.status)}</span>
            </summary>
            <div style="padding:12px 14px;background:#0f172a;max-height:280px;overflow-y:auto;">${logHtml}</div>
          </details>`;
      }
    }

    // File table
    document.getElementById('errorlog-loading').style.display = 'none';
    document.getElementById('errorlog-content').style.display = 'block';

    const entries = data.entries || [];
    const tbody = document.getElementById('errorlog-tbody');
    if (entries.length === 0) {
      document.getElementById('errorlog-empty').style.display = 'block';
      document.getElementById('errorlog-table').style.display = 'none';
    } else {
      document.getElementById('errorlog-empty').style.display = 'none';
      document.getElementById('errorlog-table').style.display = 'table';
      tbody.innerHTML = entries.slice().reverse().map(e => {
        const rowBg = e.kind === 'error' ? '' : 'background:#fffbeb;';
        return `<tr style="${rowBg}border-bottom:1px solid #f1f5f9;">
          <td style="padding:7px 12px;white-space:nowrap;color:#64748b;font-family:monospace;font-size:11px;">${esc(e.timestamp)}</td>
          <td style="padding:7px 12px;font-size:12px;white-space:nowrap;max-width:160px;overflow:hidden;text-overflow:ellipsis;" title="${esc(e.district)}">${esc(e.district || '—')}</td>
          <td style="padding:7px 12px;">${e.source ? _scraperBadge(e.source) : '—'}</td>
          <td style="padding:7px 12px;color:#ef4444;font-size:12px;max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(e.error)}">${esc(e.error || '—')}</td>
          <td style="padding:7px 12px;font-size:11px;color:#94a3b8;font-family:monospace;max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(e.url)}">
            ${e.url ? `<a href="${esc(e.url)}" target="_blank" rel="noopener" style="color:#3b82f6;text-decoration:none;">${esc(e.url.replace(/^https?:\/\//, '').slice(0,60))}…</a>` : '—'}
          </td>
        </tr>`;
      }).join('');
    }

    const fileInfoEl = document.getElementById('errorlog-fileinfo');
    fileInfoEl.textContent = fi.exists ? `showing last 200 of ${fi.total_lines} lines` : '';

  } catch (err) {
    document.getElementById('errorlog-loading').style.display = 'none';
    document.getElementById('errorlog-error').textContent = 'Failed to load error log: ' + err.message;
    document.getElementById('errorlog-error').style.display = 'block';
  }
}

function toggleErrorLogRefresh(on) {
  if (_errorlogTimer) { clearInterval(_errorlogTimer); _errorlogTimer = null; }
  if (on) _errorlogTimer = setInterval(() => loadErrorLog(true), 10000);
}

// ── Calibration ───────────────────────────────────────────────────────────
async function runCalibration() {
  const btn = document.getElementById('calib-btn');
  btn.disabled = true;
  btn.textContent = '⏳ Analysing…';

  const modal = document.getElementById('calib-modal');
  const body  = document.getElementById('calib-body');
  modal.style.display = 'flex';
  body.innerHTML = '<div style="text-align:center;padding:40px;color:#64748b;">Running calibration over all log data…</div>';

  try {
    const resp = await fetch('/api/admin/artemis-calibrate', {
      method: 'POST',
      headers: { 'X-Admin-Key': adminKey },
    });
    if (!resp.ok) { const { data } = await safeJson(resp); throw new Error(data?.detail || resp.statusText); }
    const r = await resp.json();
    body.innerHTML = _renderCalibReport(r);
  } catch (err) {
    body.innerHTML = `<div style="color:#ef4444;padding:16px;background:#fef2f2;border-radius:8px;">Error: ${esc(err.message)}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = '🎛️ Run Calibration';
  }
}

function closeCalib() {
  document.getElementById('calib-modal').style.display = 'none';
}

function _renderCalibReport(r) {
  const s = r.summary || {};
  const note = r._note ? `<div style="background:#fef9c3;border:1px solid #fde68a;border-radius:8px;padding:12px 16px;margin-bottom:20px;font-size:13px;color:#92400e;">${esc(r._note)}</div>` : '';
  const src  = r._sources ? `<p style="color:#94a3b8;font-size:12px;margin-top:8px;">Sources: ${r._sources.disk_lines} disk lines + ${r._sources.memory_lines} in-memory lines</p>` : '';

  // ── Summary badges
  const badges = `
    <div style="display:flex;gap:12px;flex-wrap:wrap;margin-bottom:24px;">
      <div style="background:#f1f5f9;border-radius:10px;padding:14px 20px;min-width:120px;text-align:center;">
        <div style="font-size:26px;font-weight:700;color:#1e293b;">${s.total_discarded_noise ?? 0}</div>
        <div style="font-size:12px;color:#64748b;margin-top:2px;">DISCARDED_NOISE entries</div>
      </div>
      <div style="background:#dbeafe;border-radius:10px;padding:14px 20px;min-width:120px;text-align:center;">
        <div style="font-size:26px;font-weight:700;color:#1d4ed8;">${s.near_misses_300_399 ?? 0}</div>
        <div style="font-size:12px;color:#1d4ed8;margin-top:2px;">Near-misses (300–399)</div>
      </div>
      <div style="background:#fee2e2;border-radius:10px;padding:14px 20px;min-width:120px;text-align:center;">
        <div style="font-size:26px;font-weight:700;color:#991b1b;">${s.kill_switch_false_negatives ?? 0}</div>
        <div style="font-size:12px;color:#991b1b;margin-top:2px;">Kill-switch false negatives</div>
      </div>
    </div>${src}`;

  // ── Calibration JSON block
  const cj = r.calibration_json || {};
  const jsonStr = JSON.stringify(cj, null, 2);
  const jsonBlock = `
    <div style="margin-bottom:24px;">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
        <h3 style="font-size:14px;font-weight:700;color:#1e293b;">📋 Calibration JSON <span style="font-size:12px;font-weight:400;color:#64748b;">— paste into scorer.py</span></h3>
        <button onclick="navigator.clipboard.writeText(${JSON.stringify(jsonStr).replace(/'/g,"&#39;")})" style="font-size:12px;padding:4px 12px;background:#332e2a;color:#fff;border:none;border-radius:5px;cursor:pointer;">Copy</button>
      </div>
      <pre style="background:#0f172a;color:#d6cbbf;border-radius:10px;padding:18px;font-size:12px;overflow-x:auto;line-height:1.6;">${esc(jsonStr)}</pre>
    </div>`;

  // ── Candidate words table
  const words = r.all_candidate_words || [];
  const wordsRows = words.slice(0, 15).map(w =>
    `<tr style="border-bottom:1px solid #f1f5f9;">
      <td style="padding:6px 10px;font-weight:600;color:#1e293b;">${esc(w.word)}</td>
      <td style="padding:6px 10px;text-align:center;">${w.frequency}</td>
      <td style="padding:6px 10px;text-align:center;">
        <span style="background:#dbeafe;color:#1d4ed8;border-radius:4px;padding:2px 8px;font-size:12px;font-weight:600;">+${w.suggested_weight}</span>
      </td>
    </tr>`
  ).join('');
  const wordsSection = words.length ? `
    <div style="margin-bottom:24px;">
      <h3 style="font-size:14px;font-weight:700;color:#1e293b;margin-bottom:10px;">🔍 Candidate Keywords from Near-Misses</h3>
      <p style="font-size:13px;color:#64748b;margin-bottom:10px;">Words that appear frequently in 300–399 near-misses but aren't in the scorer yet.</p>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f5f0eb;"><th style="padding:8px 10px;text-align:left;color:#64748b;font-weight:600;">Word</th><th style="padding:8px 10px;color:#64748b;font-weight:600;">Near-miss freq.</th><th style="padding:8px 10px;color:#64748b;font-weight:600;">Suggested weight</th></tr></thead>
        <tbody>${wordsRows || '<tr><td colspan="3" style="padding:12px;color:#94a3b8;text-align:center;">No candidate words found — need more near-miss data.</td></tr>'}</tbody>
      </table>
    </div>` : '';

  // ── Near-miss details
  const nm = r.near_miss_details || [];
  const nmRows = nm.map(e =>
    `<tr style="border-bottom:1px solid #f1f5f9;">
      <td style="padding:6px 10px;text-align:center;"><span style="background:#dbeafe;color:#1d4ed8;border-radius:4px;padding:2px 7px;font-size:12px;font-weight:600;">${e.score}</span></td>
      <td style="padding:6px 10px;font-size:12px;font-family:monospace;color:#475569;max-width:420px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(e.text)}">${esc(e.text)}</td>
    </tr>`
  ).join('');
  const nmSection = nm.length ? `
    <details style="margin-bottom:24px;">
      <summary style="cursor:pointer;font-size:14px;font-weight:700;color:#1e293b;padding:10px 0;">📄 Near-Miss Details (${nm.length})</summary>
      <table style="width:100%;border-collapse:collapse;font-size:13px;margin-top:10px;">
        <thead><tr style="background:#f5f0eb;"><th style="padding:8px 10px;text-align:left;color:#64748b;font-weight:600;width:80px;">Score</th><th style="padding:8px 10px;text-align:left;color:#64748b;font-weight:600;">Title / URL</th></tr></thead>
        <tbody>${nmRows}</tbody>
      </table>
    </details>` : '';

  // ── Kill-switch review
  const ks = r.kill_switch_review || [];
  const ksSection = ks.length ? `
    <details style="margin-bottom:24px;">
      <summary style="cursor:pointer;font-size:14px;font-weight:700;color:#991b1b;padding:10px 0;">⚠️ Kill-Switch Review (${ks.length} over-triggered word${ks.length !== 1 ? 's' : ''})</summary>
      <p style="font-size:13px;color:#64748b;margin:10px 0;">These kill-switch words blocked documents that would otherwise have scored ≥400. Consider scoping them to specific path patterns.</p>
      ${ks.map(k => `
        <div style="border:1px solid #fee2e2;border-radius:8px;padding:12px 16px;margin-bottom:8px;background:#fff5f5;">
          <div style="display:flex;align-items:center;gap:10px;margin-bottom:4px;">
            <span style="background:#fee2e2;color:#991b1b;border-radius:4px;padding:2px 10px;font-weight:700;font-size:13px;">${esc(k.word)}</span>
            <span style="font-size:13px;color:#64748b;">${k.occurrences} occurrence${k.occurrences !== 1 ? 's' : ''}</span>
          </div>
          <div style="font-size:12px;color:#475569;">${esc(k.suggestion)}</div>
        </div>`).join('')}
    </details>` : '';

  // ── False negative details
  const fn = r.false_negative_details || [];
  const fnSection = fn.length ? `
    <details style="margin-bottom:24px;">
      <summary style="cursor:pointer;font-size:14px;font-weight:700;color:#92400e;padding:10px 0;">🚩 False Negative Details (${fn.length})</summary>
      <table style="width:100%;border-collapse:collapse;font-size:13px;margin-top:10px;">
        <thead><tr style="background:#fffbeb;"><th style="padding:8px 10px;text-align:left;color:#64748b;font-weight:600;">Actual score</th><th style="padding:8px 10px;text-align:left;color:#64748b;font-weight:600;">Base score</th><th style="padding:8px 10px;text-align:left;color:#64748b;font-weight:600;">Killed by</th><th style="padding:8px 10px;text-align:left;color:#64748b;font-weight:600;">Text</th></tr></thead>
        <tbody>${fn.map(e => `<tr style="border-bottom:1px solid #f1f5f9;">
          <td style="padding:6px 10px;text-align:center;"><span style="background:#fee2e2;color:#991b1b;border-radius:4px;padding:2px 7px;font-size:12px;font-weight:600;">${e.score}</span></td>
          <td style="padding:6px 10px;text-align:center;"><span style="background:#d1fae5;color:#065f46;border-radius:4px;padding:2px 7px;font-size:12px;font-weight:600;">${e.base_score}</span></td>
          <td style="padding:6px 10px;"><span style="background:#fef3c7;color:#92400e;border-radius:4px;padding:2px 8px;font-size:12px;">${esc(e.killed_by || '—')}</span></td>
          <td style="padding:6px 10px;font-size:12px;font-family:monospace;color:#475569;max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(e.text)}">${esc(e.text)}</td>
        </tr>`).join('')}</tbody>
      </table>
    </details>` : '';

  return note + badges + jsonBlock + wordsSection + nmSection + ksSection + fnSection;
}

// ── State of Metro report generators (Trends tab) ────────────────────────

// ── Trends sub-tab switching ──────────────────────────────────────────────
function _switchTrendsTab(name) {
  const tabs = ['salary-trends', 'coverage', 'salary-reports', 'job-market', 'job-reports', 'comp-lab'];
  tabs.forEach(t => {
    const panel = document.getElementById('trends-sub-' + t);
    const btn = document.getElementById('subtab-' + t);
    if (panel) panel.style.display = t === name ? '' : 'none';
    if (btn) {
      btn.style.color = t === name ? '#3a5a78' : '#8c7a64';
      btn.style.borderBottomColor = t === name ? '#3a5a78' : 'transparent';
    }
  });
  // Lazy-init Comp Lab on first visit
  if (name === 'comp-lab' && typeof window.renderCompLab === 'function') {
    const el = document.getElementById('comp-lab-container');
    if (el) window.renderCompLab(el);
  }
  // Lazy-load Coverage on first visit
  if (name === 'coverage' && !window._coverageLoaded) {
    window._coverageLoaded = true;
    loadCoverageMetric();
  }
}
window._switchTrendsTab = _switchTrendsTab;

// ── Coverage metric (L0–L5 infrastructure dashboard) ──────────────────────
// Tier palette: walks from sand → clay → navy. The lowest tiers get warm
// earth (registry-only districts read as "outline"), the moat tiers get
// deep navy (the moat is the most valuable thing the system holds).
// `text` overrides the default white pill text where the bg is too light.
const _COVERAGE_TIERS = [
  { key: 'L0_registry',    label: 'L0 Registry',     color: '#b8a898', text: '#332e2a' },  // sand-300 → dark text
  { key: 'L1_salary',      label: 'L1 Salary',       color: '#a8836b', text: '#fff' },     // light clay
  { key: 'L2_cba',         label: 'L2 CBA',          color: '#9b6b3e', text: '#fff' },     // clay
  { key: 'L3_calc_works',  label: 'L3 Calc works',   color: '#3a5a78', text: '#fff' },     // accent
  { key: 'L4_historical',  label: 'L4 Historical',   color: '#2d4760', text: '#fff' },     // accent-hover
  { key: 'L5_multi_unit',  label: 'L5 Multi-unit',   color: '#1f3650', text: '#fff' },     // deep navy
];

function _coverageTierMeta(tierKey) {
  return _COVERAGE_TIERS.find(t => t.key === tierKey) || { label: tierKey || '—', color: '#8c7a64' };
}

async function loadCoverageMetric() {
  const stateEl   = document.getElementById('coverage-state');
  const loadingEl = document.getElementById('coverage-loading');
  const errorEl   = document.getElementById('coverage-error');
  const contentEl = document.getElementById('coverage-content');
  if (!loadingEl || !contentEl) return;

  loadingEl.style.display = 'block';
  errorEl.style.display = 'none';
  contentEl.style.display = 'none';

  const state = stateEl?.value || '';
  try {
    const resp = await fetch('/api/admin/coverage-metric?state=' + encodeURIComponent(state),
                             { headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();
    if (data.error) throw new Error(data.error);
    _renderCoverageMetric(data);
    loadingEl.style.display = 'none';
    contentEl.style.display = 'block';
  } catch (e) {
    loadingEl.style.display = 'none';
    errorEl.textContent = 'Failed to load coverage: ' + e.message;
    errorEl.style.display = 'block';
  }
}
window.loadCoverageMetric = loadCoverageMetric;

function _renderCoverageMetric(data) {
  const summary = data.summary || {};
  const total = summary.total || 0;
  const pctL3 = summary.pct_calc_works || 0;
  const pctL4 = summary.pct_historical || 0;
  const medianMeta = _coverageTierMeta(summary.median_tier);

  // Headline strip — uses .stat-card from shared system, with .alert/.warn
  // modifiers picking up the right border-top color from tokens.
  const headlineEl = document.getElementById('coverage-headline');
  const cards = [
    { label: 'Districts',   value: total,                 sub: data.state || 'all states', tip: `${total} active districts in scope.` },
    { label: 'Calc works',  value: pctL3.toFixed(1) + '%', sub: 'L3+ — headline',           tip: `${summary.at_or_above_L3_calc_works || 0} of ${total} districts return a number from the calculator. This is the headline coverage metric.` },
    { label: 'Historical',  value: pctL4.toFixed(1) + '%', sub: 'L4+ — moat',               tip: `${summary.at_or_above_L4_historical || 0} of ${total} districts have 3+ distinct school years on file. Year-over-year trend works for them.` },
    { label: 'Median tier', value: medianMeta.label.replace(/^L[0-9] /, ''), sub: medianMeta.label, tip: `Median tier across ${total} districts is ${medianMeta.label}.` },
  ];
  headlineEl.innerHTML = cards.map(c => `
    <div class="stat-card">
      <div class="stat-label">${esc(c.label)}</div>
      <div class="stat-value"><span class="audit-num" title="${esc(c.tip)}">${esc(String(c.value))}</span></div>
      <div style="font-size:11px;color:var(--warm-450);margin-top:4px;">${esc(c.sub)}</div>
    </div>
  `).join('');

  // Tier distribution stacked bar
  const barEl = document.getElementById('coverage-tier-bar');
  const legendEl = document.getElementById('coverage-tier-legend');
  const counts = _COVERAGE_TIERS.map(t => ({ ...t, count: summary['count_' + t.key] || 0 }));
  const denom = total || 1;
  barEl.innerHTML = counts.map(c => {
    const pct = (c.count / denom) * 100;
    if (pct === 0) return '';
    return `<div title="${esc(c.label)}: ${c.count} (${pct.toFixed(1)}%)" style="background:${c.color};width:${pct}%;display:flex;align-items:center;justify-content:center;color:#fff;font-size:10px;font-weight:700;letter-spacing:0.03em;">${c.count > 0 && pct > 6 ? c.count : ''}</div>`;
  }).join('');
  legendEl.innerHTML = counts.map(c => `
    <span style="display:inline-flex;align-items:center;gap:4px;">
      <span style="display:inline-block;width:10px;height:10px;background:${c.color};border-radius:2px;"></span>
      ${esc(c.label)} <span style="color:var(--warm-450);">(${c.count})</span>
    </span>
  `).join('');

  // District table — sort by tier ascending (lowest tier first → most actionable)
  const tierOrder = _COVERAGE_TIERS.reduce((acc, t, i) => { acc[t.key] = i; return acc; }, {});
  const districts = (data.districts || []).slice().sort((a, b) => {
    const ta = tierOrder[a.tier] ?? -1;
    const tb = tierOrder[b.tier] ?? -1;
    if (ta !== tb) return ta - tb;
    return a.name.localeCompare(b.name);
  });

  const bodyEl = document.getElementById('coverage-district-body');
  bodyEl.innerHTML = districts.map(d => {
    const tierMeta = _coverageTierMeta(d.tier);
    const blockers = (d.blockers || []);
    const nextBlocker = blockers[0] || '—';
    const tooltip = blockers.length ? blockers.join(' • ') : 'No blockers — at top tier.';
    return `
      <tr>
        <td style="font-weight:600;">${esc(d.name)}</td>
        <td>${esc(d.region || '—')}</td>
        <td><span class="cov-tier-pill" style="background:${tierMeta.color};color:${tierMeta.text || '#fff'};">${esc(tierMeta.label)}</span></td>
        <td class="num">${d.historical_years || 0}</td>
        <td><span class="audit-num" title="${esc(tooltip)}">${esc(nextBlocker)}</span></td>
      </tr>
    `;
  }).join('');
}

// ── Scrape Audit sub-tab switching (Scraper vs Job Categorization) ───────
function _switchScrapeTab(name) {
  const tabs = ['scraper', 'categorization'];
  tabs.forEach(t => {
    const panel = document.getElementById('scrape-sub-' + t);
    const btn = document.getElementById('subtab-' + t);
    if (panel) panel.style.display = t === name ? '' : 'none';
    if (btn) {
      btn.style.color = t === name ? '#3a5a78' : '#8c7a64';
      btn.style.borderBottomColor = t === name ? '#3a5a78' : 'transparent';
    }
  });
}
window._switchScrapeTab = _switchScrapeTab;

async function _loadTrendRegions() {
  try {
    const resp = await fetch('/api/admin/reports/regions', { headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) return;
    const data = await resp.json();
    const regions = data.regions || [];
    const opts = '<option value="">All Regions</option>' +
      regions.map(r => `<option value="${r}">${r}</option>`).join('');
    for (const selId of ['trends-salary-region', 'trends-jobs-region', 'custom-jobs-region']) {
      const sel = document.getElementById(selId);
      if (sel) sel.innerHTML = opts;
    }
  } catch(e) { console.warn('Failed to load report regions:', e); }
}

async function _genTrendReport(type) {
  const regionEl = document.getElementById(type === 'jobs' ? 'trends-jobs-region' : 'trends-salary-region');
  const region = regionEl?.value || '';
  const outputEl = document.getElementById(type === 'jobs' ? 'trends-jobs-report-output' : 'trends-salary-report-output');
  if (!outputEl) return;

  outputEl.style.display = 'block';
  outputEl.innerHTML = '<p style="padding:20px;color:#8c7a64;">Generating report...</p>';

  try {
    const endpoint = type === 'longitudinal'
      ? '/api/admin/reports/salary-longitudinal'
      : `/api/admin/reports/metro-${type}?region=${encodeURIComponent(region)}`;
    const resp = await fetch(endpoint, { headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const html = await resp.text();
    const iframe = document.createElement('iframe');
    iframe.style.cssText = 'width:100%;min-height:500px;border:none;';
    outputEl.innerHTML = '';
    outputEl.appendChild(iframe);
    iframe.contentDocument.open();
    iframe.contentDocument.write(html);
    iframe.contentDocument.close();
    // Auto-resize
    setTimeout(() => { iframe.style.height = iframe.contentDocument.body.scrollHeight + 20 + 'px'; }, 500);
    // Enable PDF button
    const pdfBtn = document.getElementById(`trends-${type}-pdf`);
    if (pdfBtn) pdfBtn.disabled = false;
  } catch(e) {
    outputEl.innerHTML = `<p style="padding:20px;color:#c53030;">Report failed: ${esc(e.message)}</p>`;
  }
}

async function _dlTrendReportPdf(type) {
  const regionEl = document.getElementById(type === 'jobs' ? 'trends-jobs-region' : 'trends-salary-region');
  const region = regionEl?.value || '';
  const endpoint = type === 'longitudinal'
    ? '/api/admin/reports/salary-longitudinal/pdf'
    : `/api/admin/reports/metro-${type}/pdf?region=${encodeURIComponent(region)}`;
  try {
    const resp = await fetch(endpoint, { headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const blob = await resp.blob();
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `oneboard-${type}-report.pdf`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    window.URL.revokeObjectURL(url);
  } catch(e) { alert('PDF download failed: ' + e.message); }
}

// Load regions when trends tab is opened
if (typeof _trendsRegionsLoaded === 'undefined') {
  window._trendsRegionsLoaded = false;
  const _origInitTrends = window.initTrendsPanel;
  window.initTrendsPanel = function() {
    if (_origInitTrends) _origInitTrends();
    if (!_trendsRegionsLoaded) { _loadTrendRegions(); _trendsRegionsLoaded = true; }
  };
}

// ── Custom Salary Comparison ──────────────────────────────────────────────

let _customSalaryDistrictList = [];  // [{name, region}]
let _customSelectedDistricts = [];
let _customLastBody = null;  // store last request for PDF download

(function _initCustomSalaryPicker() {
  // Load years and district list when trends panel initializes
  const _origInit2 = window.initTrendsPanel;
  window.initTrendsPanel = function() {
    if (_origInit2) _origInit2();
    _loadCustomSalaryYears();
    _loadCustomSalaryDistricts();
  };
})();

async function _loadCustomSalaryYears() {
  try {
    const resp = await fetch('/api/admin/reports/salary-years', { headers: { 'X-Admin-Key': adminKey } });
    if (!resp.ok) return;
    const data = await resp.json();
    const years = data.years || [];
    const startSel = document.getElementById('custom-start-year');
    const endSel = document.getElementById('custom-end-year');
    if (!startSel || !endSel) return;
    startSel.innerHTML = years.map(y => `<option value="${y}">${y}</option>`).join('');
    endSel.innerHTML = years.map(y => `<option value="${y}">${y}</option>`).join('');
    // Default: start = first, end = last
    if (years.length > 0) {
      startSel.value = years[0];
      endSel.value = years[years.length - 1];
    }
  } catch(e) { console.warn('Failed to load salary years:', e); }
}

async function _loadCustomSalaryDistricts() {
  try {
    const resp = await fetch('/api/salary-districts');
    if (!resp.ok) return;
    const data = await resp.json();
    const groups = data.groups || [];
    _customSalaryDistrictList = [];
    groups.forEach(g => {
      g.districts.forEach(name => {
        _customSalaryDistrictList.push({ name, region: g.region });
      });
    });
  } catch(e) { console.warn('Failed to load districts for custom salary:', e); }
}

function _customDistrictSearch(e) {
  const q = e.target.value.toLowerCase().trim();
  const dropdown = document.getElementById('custom-district-dropdown');
  if (!q || q.length < 2) { dropdown.style.display = 'none'; return; }

  const matches = _customSalaryDistrictList
    .filter(d => d.name.toLowerCase().includes(q) && !_customSelectedDistricts.includes(d.name))
    .slice(0, 15);

  if (matches.length === 0) { dropdown.style.display = 'none'; return; }

  dropdown.innerHTML = matches.map(d =>
    `<div style="padding:6px 10px;font-size:12px;cursor:pointer;border-bottom:1px solid #f5f0eb;color:#44403c;" onmousedown="_addCustomDistrict('${esc(d.name)}')">${esc(d.name)} <span style="color:#a89880;font-size:11px;">${esc(d.region)}</span></div>`
  ).join('');
  dropdown.style.display = 'block';
}

function _addCustomDistrict(name) {
  if (_customSelectedDistricts.includes(name) || _customSelectedDistricts.length >= 10) return;
  _customSelectedDistricts.push(name);
  _renderCustomDistrictChips();
  const input = document.getElementById('custom-district-search');
  if (input) { input.value = ''; }
  document.getElementById('custom-district-dropdown').style.display = 'none';
}

function _removeCustomDistrict(name) {
  _customSelectedDistricts = _customSelectedDistricts.filter(d => d !== name);
  _renderCustomDistrictChips();
}

function _renderCustomDistrictChips() {
  const container = document.getElementById('custom-selected-districts');
  if (!container) return;
  container.innerHTML = _customSelectedDistricts.map(d =>
    `<span style="display:inline-flex;align-items:center;gap:4px;background:#e8e0d8;color:#44403c;padding:2px 8px;border-radius:12px;font-size:11px;">${esc(d)} <span onclick="_removeCustomDistrict('${esc(d)}')" style="cursor:pointer;font-weight:700;color:#8c7a64;">&times;</span></span>`
  ).join('');
}

// Attach search handler
document.addEventListener('DOMContentLoaded', () => {
  const input = document.getElementById('custom-district-search');
  if (input) {
    input.addEventListener('input', _customDistrictSearch);
    input.addEventListener('blur', () => {
      setTimeout(() => { document.getElementById('custom-district-dropdown').style.display = 'none'; }, 200);
    });
  }
});

async function _generateCustomSalary() {
  const districts = _customSelectedDistricts;
  if (districts.length < 2 || districts.length > 10) {
    alert('Select 2-10 districts.'); return;
  }

  const lanes = Array.from(document.querySelectorAll('input[name="custom-lane"]:checked')).map(cb => cb.value);
  if (lanes.length === 0) { alert('Select at least one lane.'); return; }

  const benchmarks = Array.from(document.querySelectorAll('input[name="custom-benchmark"]:checked')).map(cb => parseInt(cb.value));
  const stipends = Array.from(document.querySelectorAll('input[name="custom-stipend"]:checked')).map(cb => cb.value);
  const includeUnion = document.getElementById('custom-union-status')?.checked || false;

  const body = {
    districts,
    start_year: document.getElementById('custom-start-year')?.value || '',
    end_year: document.getElementById('custom-end-year')?.value || '',
    lanes,
    benchmarks,
    include_stipends: stipends,
    include_union_status: includeUnion,
  };
  _customLastBody = body;

  const resultsEl = document.getElementById('custom-salary-results');
  resultsEl.style.display = 'block';
  resultsEl.innerHTML = '<p style="color:#8c7a64;font-size:13px;">Generating custom salary comparison...</p>';

  try {
    const resp = await fetch('/api/admin/reports/custom-salary', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify(body),
    });
    if (!resp.ok) {
      const err = await resp.text();
      throw new Error('HTTP ' + resp.status + ': ' + err);
    }
    const data = await resp.json();
    _renderCustomSalaryResults(data, body);
    document.getElementById('custom-salary-pdf-btn').disabled = false;
  } catch(e) {
    resultsEl.innerHTML = `<p style="color:#c53030;font-size:13px;">Report failed: ${esc(e.message)}</p>`;
  }
}

function _renderCustomSalaryResults(data, body) {
  const el = document.getElementById('custom-salary-results');
  const years = data.years || [];
  const latest = data.latest_year || '';
  let html = '';

  // Insights
  const insights = data.insights || [];
  if (insights.length) {
    html += '<div style="margin-bottom:16px;"><h4 style="font-size:13px;color:#3a5a78;margin-bottom:6px;">Key Insights</h4><ul style="margin:0;padding-left:18px;">';
    insights.forEach(i => { html += `<li style="font-size:12px;color:#44403c;margin-bottom:4px;">${esc(i)}</li>`; });
    html += '</ul></div>';
  }

  // Entry comparison table
  const entry = data.entry_comparison || [];
  if (entry.length) {
    html += '<div style="margin-bottom:16px;"><h4 style="font-size:13px;color:#3a5a78;margin-bottom:6px;">Entry Salary Comparison</h4>';
    html += '<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;font-size:12px;">';
    html += '<thead><tr style="background:#f5f0eb;"><th style="padding:6px 8px;text-align:left;border:1px solid #d6cbbf;">District</th><th style="padding:6px 8px;text-align:left;border:1px solid #d6cbbf;">Lane</th>';
    years.forEach(y => { html += `<th style="padding:6px 8px;text-align:right;border:1px solid #d6cbbf;">${esc(y)}</th>`; });
    html += '<th style="padding:6px 8px;text-align:right;border:1px solid #d6cbbf;">CAGR</th></tr></thead><tbody>';
    entry.forEach((r, i) => {
      const bg = i % 2 === 0 ? '' : 'background:#faf8f5;';
      html += `<tr style="${bg}"><td style="padding:6px 8px;border:1px solid #ede5db;">${esc(r.district)}</td><td style="padding:6px 8px;border:1px solid #ede5db;">${esc(r.lane)}</td>`;
      years.forEach(y => {
        const v = r.years ? r.years[y] : null;
        html += `<td style="padding:6px 8px;text-align:right;border:1px solid #ede5db;">${v ? '$' + v.toLocaleString() : '-'}</td>`;
      });
      html += `<td style="padding:6px 8px;text-align:right;border:1px solid #ede5db;">${r.cagr != null ? r.cagr.toFixed(1) + '%' : '-'}</td></tr>`;
    });
    html += '</tbody></table></div></div>';
  }

  // Benchmark table
  const bm = data.benchmarks || [];
  if (bm.length) {
    const bmCols = body.benchmarks || [0, 5, 10];
    html += `<div style="margin-bottom:16px;"><h4 style="font-size:13px;color:#3a5a78;margin-bottom:6px;">Experience Benchmarks (${esc(latest)})</h4>`;
    html += '<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;font-size:12px;">';
    html += '<thead><tr style="background:#f5f0eb;"><th style="padding:6px 8px;text-align:left;border:1px solid #d6cbbf;">District</th><th style="padding:6px 8px;text-align:left;border:1px solid #d6cbbf;">Lane</th>';
    bmCols.forEach(b => { html += `<th style="padding:6px 8px;text-align:right;border:1px solid #d6cbbf;">${b} yrs</th>`; });
    html += '<th style="padding:6px 8px;text-align:right;border:1px solid #d6cbbf;">Max</th></tr></thead><tbody>';
    bm.forEach((r, i) => {
      const bg = i % 2 === 0 ? '' : 'background:#faf8f5;';
      html += `<tr style="${bg}"><td style="padding:6px 8px;border:1px solid #ede5db;">${esc(r.district)}</td><td style="padding:6px 8px;border:1px solid #ede5db;">${esc(r.lane)}</td>`;
      bmCols.forEach(b => {
        const v = r['exp_' + b];
        html += `<td style="padding:6px 8px;text-align:right;border:1px solid #ede5db;">${v ? '$' + v.toLocaleString() : '-'}</td>`;
      });
      html += `<td style="padding:6px 8px;text-align:right;border:1px solid #ede5db;">${r.max ? '$' + r.max.toLocaleString() : '-'}</td></tr>`;
    });
    html += '</tbody></table></div></div>';

    // Chart.js benchmark chart
    html += '<div style="margin-bottom:16px;"><h4 style="font-size:13px;color:#3a5a78;margin-bottom:6px;">Benchmark Comparison Chart</h4>';
    html += '<div style="position:relative;height:280px;"><canvas id="custom-benchmark-chart"></canvas></div></div>';
  }

  // Stipend table
  const stips = data.stipends || [];
  if (stips.length) {
    const stTypes = body.include_stipends || [];
    html += '<div style="margin-bottom:16px;"><h4 style="font-size:13px;color:#3a5a78;margin-bottom:6px;">Stipends</h4>';
    html += '<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;font-size:12px;">';
    html += '<thead><tr style="background:#f5f0eb;"><th style="padding:6px 8px;text-align:left;border:1px solid #d6cbbf;">District</th>';
    stTypes.forEach(s => { html += `<th style="padding:6px 8px;text-align:right;border:1px solid #d6cbbf;">${esc(s.toUpperCase().replace(/_/g, ' '))}</th>`; });
    if (body.include_union_status) html += '<th style="padding:6px 8px;text-align:center;border:1px solid #d6cbbf;">Non-Union</th>';
    html += '</tr></thead><tbody>';
    stips.forEach((r, i) => {
      const bg = i % 2 === 0 ? '' : 'background:#faf8f5;';
      html += `<tr style="${bg}"><td style="padding:6px 8px;border:1px solid #ede5db;">${esc(r.district)}</td>`;
      stTypes.forEach(s => {
        const v = r[s];
        if (v == null) html += '<td style="padding:6px 8px;text-align:right;border:1px solid #ede5db;">-</td>';
        else if (typeof v === 'string') html += `<td style="padding:6px 8px;text-align:right;border:1px solid #ede5db;">${esc(v)}</td>`;
        else html += `<td style="padding:6px 8px;text-align:right;border:1px solid #ede5db;">$${v.toLocaleString()}</td>`;
      });
      if (body.include_union_status) {
        const nu = r.is_non_union;
        html += `<td style="padding:6px 8px;text-align:center;border:1px solid #ede5db;">${nu === true ? 'Yes' : nu === false ? 'No' : '-'}</td>`;
      }
      html += '</tr>';
    });
    html += '</tbody></table></div></div>';
  }

  el.innerHTML = html;

  // Render benchmark chart if data exists
  if (bm.length) {
    _renderCustomBenchmarkChart(bm, body.benchmarks || [0, 5, 10]);
  }
}

let _customBenchmarkChart = null;

function _renderCustomBenchmarkChart(bmData, bmCols) {
  const canvas = document.getElementById('custom-benchmark-chart');
  if (!canvas) return;
  if (_customBenchmarkChart) { _customBenchmarkChart.destroy(); _customBenchmarkChart = null; }

  const colors = ['#3a5a78', '#7c9ab5', '#c0826c', '#8fae7e', '#b8a07e', '#6b8e8e', '#a37bc0', '#d4956a', '#5c8a5c', '#8b6f6f'];
  const labels = bmCols.map(b => b === 0 ? 'Entry' : b + ' yrs');
  labels.push('Max');

  const datasets = bmData.map((r, idx) => ({
    label: r.district + (r.lane ? ' (' + r.lane + ')' : ''),
    data: [...bmCols.map(b => r['exp_' + b] || 0), r.max || 0],
    backgroundColor: colors[idx % colors.length],
    borderColor: colors[idx % colors.length],
    borderWidth: 1,
  }));

  _customBenchmarkChart = new Chart(canvas, {
    type: 'bar',
    data: { labels, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { position: 'bottom', labels: { font: { size: 11 } } },
        tooltip: { callbacks: { label: ctx => ctx.dataset.label + ': $' + (ctx.raw || 0).toLocaleString() } },
      },
      scales: {
        y: {
          beginAtZero: false,
          ticks: { callback: v => '$' + (v / 1000).toFixed(0) + 'k', font: { size: 11 } },
        },
        x: { ticks: { font: { size: 11 } } },
      },
    },
  });
}

async function _downloadCustomSalaryPdf() {
  if (!_customLastBody) { alert('Generate a report first.'); return; }
  try {
    const resp = await fetch('/api/admin/reports/custom-salary/pdf', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify(_customLastBody),
    });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const blob = await resp.blob();
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = 'custom-salary-comparison.pdf';
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    window.URL.revokeObjectURL(url);
  } catch(e) { alert('PDF download failed: ' + e.message); }
}

// ── Custom Jobs Hiring Analysis ──────────────────────────────────────────

let _customJobsLastBody = null;

// custom-jobs-region is now populated by _loadTrendRegions()

// ── Data export ──────────────────────────────────────────────────────────
async function _exportSalaryData(fmt) {
  try {
    const resp = await fetch(`/api/admin/salary-export?fmt=${fmt}`, {
      headers: { 'X-Admin-Key': adminKey }
    });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const blob = await resp.blob();
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = fmt === 'json' ? 'oneboard-salary-export.json' : 'oneboard-salary-export.zip';
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    window.URL.revokeObjectURL(url);
  } catch(e) { alert('Export failed: ' + e.message); }
}

async function _exportPdfs(table, page) {
  const btn = event?.target;
  const origText = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '...'; }

  try {
    const resp = await fetch(`/api/admin/salary-export-pdfs?table=${table}&page=${page}`, {
      headers: { 'X-Admin-Key': adminKey }
    });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const blob = await resp.blob();
    _downloadBlob(blob, `oneboard-${table}-pdfs-part${page}.zip`);
    if (btn) { btn.style.background = '#2d8a4e'; btn.textContent = 'Done'; }
  } catch(e) { alert('PDF export failed: ' + e.message); }
  finally {
    setTimeout(() => {
      if (btn) { btn.disabled = false; btn.textContent = origText; btn.style.background = '#3a5a78'; }
    }, 3000);
  }
}

function _downloadBlob(blob, filename) {
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.URL.revokeObjectURL(url);
}

async function _generateCustomJobs() {
  const cats = Array.from(document.querySelectorAll('input[name="custom-jobs-cat"]:checked')).map(cb => cb.value);
  const region = document.getElementById('custom-jobs-region')?.value || '';
  const days = parseInt(document.getElementById('custom-jobs-days')?.value || '90');

  if (cats.length === 0) { alert('Select at least one role category'); return; }

  const body = { categories: cats, region, days };
  _customJobsLastBody = body;

  const output = document.getElementById('custom-jobs-results');
  output.style.display = 'block';
  output.innerHTML = '<p style="color:#8c7a64;">Generating report...</p>';

  try {
    const resp = await fetch('/api/admin/reports/custom-jobs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify(body),
    });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();
    _renderCustomJobsResults(data, body);
    document.getElementById('custom-jobs-pdf-btn').disabled = false;
  } catch(e) {
    output.innerHTML = `<p style="color:#c53030;">Report failed: ${esc(e.message)}</p>`;
  }
}

const _CAT_LABELS = {
  'elementary': 'Elementary', 'secondary': 'Secondary',
  'sped/interventionist': 'SPED / Interventionist', 'school_admin': 'School Admin',
  'senior_admin': 'Senior Admin', 'executive': 'Executive',
  'instructional_coach': 'Coach', 'early_childhood': 'Early Childhood',
  'student_support': 'Student Support', 'summer_school': 'Summer School',
};

function _renderCustomJobsResults(data, body) {
  const output = document.getElementById('custom-jobs-results');
  const districts = data.districts || [];
  const catTotals = data.category_totals || [];
  const insights = data.insights || [];
  const days = data.days || 90;

  let html = '';

  // Insights
  if (insights.length) {
    html += '<div style="margin-bottom:16px;padding:14px;background:#fff;border:1px solid #d6cbbf;border-radius:8px;">';
    html += '<h4 style="font-size:13px;color:#3a5a78;margin-bottom:8px;">Key Findings</h4><ul style="margin:0;padding-left:18px;">';
    insights.forEach(i => { html += `<li style="font-size:12px;color:#44403c;margin-bottom:4px;">${esc(i)}</li>`; });
    html += '</ul></div>';
  }

  // Category totals
  if (catTotals.length) {
    html += '<div style="margin-bottom:16px;">';
    html += '<h4 style="font-size:13px;color:#44403c;margin-bottom:8px;">Category Overview</h4>';
    html += '<table style="width:100%;border-collapse:collapse;font-size:12px;"><thead><tr style="background:#f5f0eb;">';
    html += '<th style="padding:8px;text-align:left;border:1px solid #d6cbbf;">Category</th>';
    html += '<th style="padding:8px;text-align:right;border:1px solid #d6cbbf;">Active</th>';
    html += '<th style="padding:8px;text-align:right;border:1px solid #d6cbbf;">New Posted</th>';
    html += '<th style="padding:8px;text-align:right;border:1px solid #d6cbbf;">Removed</th>';
    html += '<th style="padding:8px;text-align:right;border:1px solid #d6cbbf;">Net</th>';
    html += '</tr></thead><tbody>';
    catTotals.forEach(ct => {
      const label = _CAT_LABELS[ct.category] || ct.category;
      const net = ct.new_posted - ct.removed;
      const netStr = net > 0 ? `<span style="color:#2d8a4e;">+${net}</span>` : net < 0 ? `<span style="color:#c53030;">${net}</span>` : '0';
      html += `<tr><td style="padding:6px 8px;border:1px solid #ede5db;">${esc(label)}</td>`;
      html += `<td style="padding:6px 8px;border:1px solid #ede5db;text-align:right;">${ct.active}</td>`;
      html += `<td style="padding:6px 8px;border:1px solid #ede5db;text-align:right;">${ct.new_posted}</td>`;
      html += `<td style="padding:6px 8px;border:1px solid #ede5db;text-align:right;">${ct.removed}</td>`;
      html += `<td style="padding:6px 8px;border:1px solid #ede5db;text-align:right;">${netStr}</td></tr>`;
    });
    html += '</tbody></table></div>';
  }

  // District breakdown
  if (districts.length) {
    // Sort by removed desc to surface churn
    const sorted = [...districts].sort((a, b) => b.removed - a.removed);
    html += '<div style="margin-bottom:16px;">';
    html += `<h4 style="font-size:13px;color:#44403c;margin-bottom:8px;">District Breakdown (${days} Days)</h4>`;
    html += '<table style="width:100%;border-collapse:collapse;font-size:12px;"><thead><tr style="background:#f5f0eb;">';
    html += '<th style="padding:8px;text-align:left;border:1px solid #d6cbbf;">District</th>';
    html += '<th style="padding:8px;text-align:right;border:1px solid #d6cbbf;">Active</th>';
    html += '<th style="padding:8px;text-align:right;border:1px solid #d6cbbf;">New</th>';
    html += '<th style="padding:8px;text-align:right;border:1px solid #d6cbbf;">Removed</th>';
    html += '<th style="padding:8px;text-align:right;border:1px solid #d6cbbf;">Removal Rate</th>';
    html += '</tr></thead><tbody>';
    sorted.forEach(r => {
      const total = r.active + r.removed;
      const removalRate = total > 0 ? (r.removed / total * 100).toFixed(0) + '%' : '-';
      const removalRateStyle = r.removed > r.active ? 'color:#c53030;font-weight:600;' : '';
      html += `<tr><td style="padding:6px 8px;border:1px solid #ede5db;">${esc(r.district)}</td>`;
      html += `<td style="padding:6px 8px;border:1px solid #ede5db;text-align:right;">${r.active}</td>`;
      html += `<td style="padding:6px 8px;border:1px solid #ede5db;text-align:right;">${r.new_posted}</td>`;
      html += `<td style="padding:6px 8px;border:1px solid #ede5db;text-align:right;">${r.removed}</td>`;
      html += `<td style="padding:6px 8px;border:1px solid #ede5db;text-align:right;${removalRateStyle}">${removalRate}</td></tr>`;
    });
    html += '</tbody></table></div>';

    // Per-category detail (expandable)
    body.categories.forEach(c => {
      const cl = c.toLowerCase();
      const label = _CAT_LABELS[cl] || cl;
      const catRows = districts.filter(r => {
        const cd = r.by_category[cl];
        return cd && (cd.active + cd.removed + cd.new_posted > 0);
      }).sort((a, b) => (b.by_category[cl]?.removed || 0) - (a.by_category[cl]?.removed || 0));

      if (catRows.length) {
        html += `<details style="margin-bottom:12px;"><summary style="cursor:pointer;font-size:13px;font-weight:600;color:#3a5a78;margin-bottom:8px;">${esc(label)} — By District</summary>`;
        html += '<table style="width:100%;border-collapse:collapse;font-size:12px;margin-top:8px;"><thead><tr style="background:#f5f0eb;">';
        html += '<th style="padding:6px 8px;text-align:left;border:1px solid #d6cbbf;">District</th>';
        html += '<th style="padding:6px 8px;text-align:right;border:1px solid #d6cbbf;">Active</th>';
        html += '<th style="padding:6px 8px;text-align:right;border:1px solid #d6cbbf;">New</th>';
        html += '<th style="padding:6px 8px;text-align:right;border:1px solid #d6cbbf;">Removed</th>';
        html += '<th style="padding:6px 8px;text-align:right;border:1px solid #d6cbbf;">Avg Days</th>';
        html += '<th style="padding:6px 8px;text-align:right;border:1px solid #d6cbbf;">Median Days</th>';
        html += '</tr></thead><tbody>';
        catRows.forEach(r => {
          const cd = r.by_category[cl];
          html += `<tr><td style="padding:5px 8px;border:1px solid #ede5db;">${esc(r.district)}</td>`;
          html += `<td style="padding:5px 8px;border:1px solid #ede5db;text-align:right;">${cd.active}</td>`;
          html += `<td style="padding:5px 8px;border:1px solid #ede5db;text-align:right;">${cd.new_posted}</td>`;
          html += `<td style="padding:5px 8px;border:1px solid #ede5db;text-align:right;">${cd.removed}</td>`;
          html += `<td style="padding:5px 8px;border:1px solid #ede5db;text-align:right;">${cd.avg_days.toFixed(0)}</td>`;
          html += `<td style="padding:5px 8px;border:1px solid #ede5db;text-align:right;">${cd.median_days.toFixed(0)}</td></tr>`;
        });
        html += '</tbody></table></details>';
      }
    });
  }

  output.innerHTML = html || '<p style="color:#a89880;">No data found for the selected filters.</p>';
}

async function _downloadCustomJobsPdf() {
  if (!_customJobsLastBody) { alert('Generate a report first'); return; }
  try {
    const resp = await fetch('/api/admin/reports/custom-jobs/pdf', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': adminKey },
      body: JSON.stringify(_customJobsLastBody),
    });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const blob = await resp.blob();
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = 'custom-jobs-report.pdf';
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    window.URL.revokeObjectURL(url);
  } catch(e) { alert('PDF download failed: ' + e.message); }
}

// ── Chicago Jobs ─────────────────────────────────────────────────────────

let _chicagoLoaded = false;
const _CHICAGO_DISTRICTS = [
  'Community HSD 128', 'Evanston Township HSD 202', 'Glenbrook HSD 225',
  'Maine Township HSD 207', 'New Trier HSD 203', 'Niles Township HSD 219',
  'Stevenson HSD 125', 'Township HSD 113', 'Township HSD 214',
];

async function _loadChicagoJobs() {
  const container = document.getElementById('chicago-jobs-list');
  const loading = document.getElementById('chicago-jobs-loading');
  if (!container) return;
  loading.style.display = 'block';
  container.innerHTML = '';

  try {
    const resp = await fetch('/api/admin/jobs-by-region?region=Chicago+Suburbs&categories=school_admin,instructional_coach&title_keywords=english,ela,language+arts', {
      headers: { 'X-Admin-Key': adminKey }
    });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const rawJobs = await resp.json();
    // Drop Suburban Cook County and non-target roles
    const allJobs = rawJobs.filter(j => {
      if ((j.district || '') === 'Suburban Cook County') return false;
      return true;
    });

    loading.style.display = 'none';

    if (allJobs.length === 0) {
      container.innerHTML = '<p style="color:#a89880;padding:20px;">No Chicago jobs found. Jobs may not have been scraped yet.</p>';
      return;
    }

    // Sort by newest first
    allJobs.sort((a, b) => new Date(b.first_seen || 0) - new Date(a.first_seen || 0));

    // Group by district
    const byDistrict = {};
    allJobs.forEach(j => {
      const d = j.district || 'Unknown';
      if (!byDistrict[d]) byDistrict[d] = [];
      byDistrict[d].push(j);
    });

    let html = `<p style="font-size:13px;color:#3a5a78;font-weight:600;margin-bottom:16px;">${allJobs.length} active postings across ${Object.keys(byDistrict).length} districts</p>`;

    for (const [district, jobs] of Object.entries(byDistrict).sort((a, b) => b[1].length - a[1].length)) {
      html += `<details style="margin-bottom:12px;background:#faf8f5;border:1px solid #d6cbbf;border-radius:8px;overflow:hidden;" open>`;
      html += `<summary style="padding:12px 16px;cursor:pointer;font-weight:600;font-size:13px;color:#44403c;background:#f5f0eb;">${esc(district)} <span style="font-weight:400;color:#a89880;">(${jobs.length})</span></summary>`;
      html += '<div style="padding:8px 16px;">';
      jobs.forEach(j => {
        const isNew = j.first_seen && (Date.now() - new Date(j.first_seen).getTime()) < 7 * 86400000;
        const posted = j.posted_date || (j.first_seen ? j.first_seen.split('T')[0] : '');
        const loc = j.location || '';
        html += `<div style="padding:8px 0;border-bottom:1px solid #ede5db;">`;
        html += `<a href="${esc(j.url)}" target="_blank" rel="noopener" style="font-size:13px;color:#3a5a78;text-decoration:none;font-weight:500;">${esc(j.title)}</a>`;
        if (isNew) html += ' <span style="font-size:10px;background:#3a5a78;color:#fff;padding:1px 5px;border-radius:3px;vertical-align:middle;">NEW</span>';
        const meta = [loc, posted, j.category].filter(Boolean).join(' · ');
        if (meta) html += `<div style="font-size:11px;color:#a89880;margin-top:3px;">${esc(meta)}</div>`;
        html += '</div>';
      });
      html += '</div></details>';
    }

    container.innerHTML = html;
    _chicagoLoaded = true;
  } catch(e) {
    loading.style.display = 'none';
    container.innerHTML = `<p style="color:#c53030;padding:20px;">Failed to load: ${esc(e.message)}</p>`;
  }
}

// Auto-load Chicago jobs when tab is opened
const _origSwitchTab = window.switchTab;
window.switchTab = function(name) {
  _origSwitchTab(name);
  if (name === 'chicago' && !_chicagoLoaded) _loadChicagoJobs();
};

// ── Utility ───────────────────────────────────────────────────────────────
function esc(str) {
  if (!str) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// JS-string-inside-HTML-attribute escape. Use this when a value is embedded
// into a single-quoted JS string inside an `onclick="..."` (or similar) so
// the browser HTML-decodes the attribute, *then* the JS engine parses the
// string. esc() alone fails here: it converts ' to &#39;, the browser
// decodes back to ', and the JS string terminates early — handlers receive
// an empty value (e.g. `markRecentWrong(this, '')` for "Peter's School"
// titles, which surfaced as the prod alert "title_lower required").
function escAttrJs(str) {
  if (!str) return '';
  return String(str)
    .replace(/\\/g, '\\\\')   // 1. backslash first — subsequent escapes mustn't be double-handled
    .replace(/'/g, "\\'")      // 2. escape ' for the single-quoted JS string
    .replace(/&/g, '&amp;')    // 3. HTML-attribute-safe entities (no ' here — that's already handled)
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}
