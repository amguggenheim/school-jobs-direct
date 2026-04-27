// ===== State =====
let allJobs = [];
let allDistricts = [];
let selectedAlertDistricts = ['all'];
let selectedPositions = new Set();
let alertExclusions = [];
let positionsConfig = {};
let expandedGroups = new Set();
let openAlertRegions = new Set();
let openAlertStates = new Set();
var PAGE_SIZE = 25;
var displayedCount = 0;
var currentSortedJobs = [];

// ===== Category Pills State =====
var selectedCategories = new Set();
var CATEGORY_OPTIONS = [
  { value: '', label: 'All' },
  { value: 'secondary', label: 'Secondary Teacher' },
  { value: 'elementary', label: 'Elementary Teacher' },
  { value: 'executive', label: 'Executive' },
  { value: 'senior_admin', label: 'Senior Admin' },
  { value: 'school_admin', label: 'School Admin' },
  { value: 'instructional_coach', label: 'Instructional Coach' },
  { value: 'early_childhood', label: 'Early Childhood' },
  { value: 'sped/interventionist', label: 'SPED' },
  { value: 'student_support', label: 'Student Support' },
  { value: 'summer_school', label: 'Summer School' }
];

// ===== Lucide SVG Icons =====
var ICON_BUILDING = '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-label="District" role="img"><path d="M6 22V4a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v18Z"/><path d="M6 12H4a2 2 0 0 0-2 2v6a2 2 0 0 0 2 2h2"/><path d="M18 9h2a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-2"/><path d="M10 6h4"/><path d="M10 10h4"/><path d="M10 14h4"/><path d="M10 18h4"/></svg>';
var ICON_MAP_PIN = '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-label="Location" role="img"><path d="M20 10c0 6-8 12-8 12s-8-6-8-12a8 8 0 0 1 16 0Z"/><circle cx="12" cy="10" r="3"/></svg>';
var ICON_CALENDAR = '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-label="Date posted" role="img"><rect width="18" height="18" x="3" y="4" rx="2" ry="2"/><line x1="16" x2="16" y1="2" y2="6"/><line x1="8" x2="8" y1="2" y2="6"/><line x1="3" x2="21" y1="10" y2="10"/></svg>';

// ===== Navigation =====

var _validViews = ['jobs', 'alerts', 'add-district', 'faq', 'contact', 'support', 'privacy', 'data'];
var _suppressHashChange = false;

var _currentView = 'jobs';
function showView(viewName) {
  // When navigating INTO jobs from another view, reset filters so the search
  // bar doesn't persist stale queries (e.g. user searches "english", clicks
  // Admin, clicks Browse Jobs — should start fresh).
  if (viewName === 'jobs' && _currentView !== 'jobs') {
    try { resetFilters(); } catch (e) { /* resetFilters may be defined later */ }
  }
  _currentView = viewName;

  var views = document.querySelectorAll('.view');
  for (var i = 0; i < views.length; i++) {
    views[i].style.display = 'none';
  }

  var target = document.getElementById('view-' + viewName);
  if (target) {
    target.style.display = '';
    // Re-trigger fade animation
    target.style.animation = 'none';
    target.offsetHeight; // force reflow
    target.style.animation = '';
  }

  var links = document.querySelectorAll('.nav-link');
  for (var i = 0; i < links.length; i++) {
    links[i].classList.remove('active');
    if (links[i].getAttribute('data-view') === viewName) {
      links[i].classList.add('active');
    }
  }

  // Close mobile menu if open
  var navLinks = document.querySelector('.nav-links');
  if (navLinks) {
    navLinks.classList.remove('open');
  }
  var menuBtn = document.querySelector('.mobile-menu-btn');
  if (menuBtn) menuBtn.setAttribute('aria-expanded', 'false');

  // Update URL hash without triggering hashchange handler
  _suppressHashChange = true;
  window.location.hash = viewName === 'jobs' ? '' : viewName;
  _suppressHashChange = false;

  // Initialize data view when shown
  if (viewName === 'data') {
    initDataView();
  }
}

function getViewFromHash() {
  var hash = window.location.hash.replace('#', '');
  if (hash && _validViews.indexOf(hash) !== -1) return hash;
  return 'jobs';
}

window.addEventListener('hashchange', function() {
  if (_suppressHashChange) return;
  showView(getViewFromHash());
});

function toggleMobileMenu() {
  var navLinks = document.querySelector('.nav-links');
  var btn = document.querySelector('.mobile-menu-btn');
  if (navLinks) {
    var opened = navLinks.classList.toggle('open');
    if (btn) btn.setAttribute('aria-expanded', opened ? 'true' : 'false');
  }
}

// Intercept nav-link clicks so plain clicks stay SPA-fast, but middle-click,
// cmd/ctrl-click, and right-click fall through to native browser behavior.
function navClick(e, view) {
  if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) {
    return true;
  }
  e.preventDefault();
  showView(view);
  return false;
}

// ===== Utility =====

var _debounceTimer = null;
function debounce(fn, delay) {
  return function() {
    clearTimeout(_debounceTimer);
    _debounceTimer = setTimeout(fn, delay);
  };
}
var debouncedApplyFilters = debounce(function() { applyFilters(); }, 250);

function formatDate(dateStr) {
  if (!dateStr) return '';
  var d = new Date(dateStr);
  if (isNaN(d.getTime())) return dateStr;
  return (d.getMonth() + 1) + '/' + d.getDate() + '/' + String(d.getFullYear()).slice(2);
}

function relativeDate(dateStr) {
  if (!dateStr) return '';
  var d = new Date(dateStr);
  if (isNaN(d.getTime())) return dateStr;
  var now = new Date();
  var diffMs = now - d;
  var diffDays = Math.floor(diffMs / (1000 * 60 * 60 * 24));
  if (diffDays === 0) return 'Today';
  if (diffDays === 1) return 'Yesterday';
  if (diffDays < 7) return diffDays + 'd ago';
  if (diffDays < 30) return Math.floor(diffDays / 7) + 'w ago';
  return formatDate(dateStr);
}

function getLastVisit() {
  try {
    var stored = localStorage.getItem('oneboard_last_visit');
    if (stored) {
      var ts = parseInt(stored, 10);
      if (!isNaN(ts)) return ts;
    }
  } catch (_) { /* localStorage unavailable */ }
  // First visit: default to 7 days ago so they see some NEW badges
  return Date.now() - (7 * 24 * 60 * 60 * 1000);
}

var _lastVisitTs = getLastVisit();

function saveLastVisit() {
  try { localStorage.setItem('oneboard_last_visit', String(Date.now())); } catch (_) {}
}

function isNewJob(job) {
  var dateStr = job.posted_date || job.first_seen;
  if (!dateStr) return false;
  var d = new Date(dateStr);
  if (isNaN(d.getTime())) return false;
  return d.getTime() > _lastVisitTs;
}

function showToast(message, type) {
  type = type || 'success';
  var container = document.getElementById('toast-container');
  if (!container) return;

  var toast = document.createElement('div');
  toast.className = 'toast toast-' + type;
  toast.innerHTML = '<span>' + escapeHTML(message) + '</span><button class="toast-close" aria-label="Close notification" onclick="dismissToast(this)">&times;</button>';
  container.appendChild(toast);

  // Auto-dismiss after 4 seconds
  setTimeout(function() {
    dismissToast(toast.querySelector('.toast-close'));
  }, 4000);
}

function dismissToast(closeBtn) {
  var toast = closeBtn.parentElement;
  if (!toast || toast.classList.contains('toast-out')) return;
  toast.classList.add('toast-out');
  setTimeout(function() { toast.remove(); }, 250);
}

function escapeHTML(str) {
  var div = document.createElement('div');
  div.textContent = str;
  return div.innerHTML;
}

// ===== Jobs View =====

async function loadStats() {
  try {
    var resp = await fetch('/api/stats');
    if (!resp.ok) {
      // Silently fail for stats - not critical
      if (resp.status === 429) {
        console.warn('Rate limited on stats endpoint');
      }
      throw new Error('Failed to load stats');
    }
    var data = await resp.json();
    document.getElementById('stat-districts').textContent = data.total_districts || 0;
    document.getElementById('stat-listings').textContent = data.total_jobs || 0;
    document.getElementById('stat-new').textContent = data.new_this_week || 0;

    // Update last-updated timestamp (top of job board)
    var boardEl = document.getElementById('jobs-updated');
    if (data.last_updated) {
      var d = new Date(data.last_updated);
      var now = new Date();
      var diffH = Math.round((now - d) / 3600000);
      var timeStr;
      if (diffH < 1) timeStr = 'less than an hour ago';
      else if (diffH < 24) timeStr = diffH + ' hour' + (diffH !== 1 ? 's' : '') + ' ago';
      else {
        var diffD = Math.round(diffH / 24);
        timeStr = diffD + ' day' + (diffD !== 1 ? 's' : '') + ' ago';
      }
      if (boardEl) { boardEl.textContent = 'Last updated ' + timeStr; boardEl.title = d.toLocaleString(); }
    }
  } catch (err) {
    console.error('Error loading stats:', err);
    document.getElementById('stat-districts').textContent = '--';
    document.getElementById('stat-listings').textContent = '--';
    document.getElementById('stat-new').textContent = '--';
  }
}

function getJobDate(job) {
  // Prefer posted_date, but fall back to first_seen if posted_date is present
  // but fails to parse (some scrapers return non-standard date strings).
  var sources = [job.posted_date, job.first_seen];
  for (var i = 0; i < sources.length; i++) {
    if (!sources[i]) continue;
    var d = new Date(sources[i]);
    if (!isNaN(d.getTime())) return d.getTime();
  }
  return 0;
}

function sortJobs(jobs, sort) {
  // 'featured' preserves the server's round-robin order — no client-side resort.
  if (!sort || sort === 'featured') return jobs.slice();
  var sorted = jobs.slice();
  if (sort === 'oldest') {
    sorted.sort(function(a, b) { return getJobDate(a) - getJobDate(b); });
  } else if (sort === 'title') {
    sorted.sort(function(a, b) { return (a.title || '').toLowerCase().localeCompare((b.title || '').toLowerCase()); });
  } else if (sort === 'district') {
    sorted.sort(function(a, b) { return (a.district || '').toLowerCase().localeCompare((b.district || '').toLowerCase()); });
  } else {
    // newest first
    sorted.sort(function(a, b) { return getJobDate(b) - getJobDate(a); });
  }
  return sorted;
}

async function loadJobs() {
  var jobsList = document.getElementById('jobs-list');
  var jobsCount = document.getElementById('jobs-count');
  jobsList.innerHTML = '<div class="skeleton-card"><div class="skeleton-line wide"></div><div class="skeleton-line medium"></div><div class="skeleton-line narrow"></div></div>'.repeat(3);
  jobsCount.textContent = 'Loading jobs...';

  var params = new URLSearchParams();
  var search = document.getElementById('search-input').value.trim();
  var district = document.getElementById('filter-district').value;
  var region = document.getElementById('filter-region').value;
  var selectedCats = Array.from(selectedCategories);

  if (search) params.set('q', search);
  if (district) params.set('district', district);
  if (region) params.set('region', region);
  if (selectedCats.length) params.set('category', selectedCats.join(','));

  // The sort hint tells the API whether to apply the round-robin ranking
  // (the default 'featured' view) or to return the full unranked list so the
  // frontend can chronologically sort it without rank_jobs's 100-row cap.
  var sortEl = document.getElementById('filter-sort');
  var sortVal = sortEl ? sortEl.value : 'featured';
  if (sortVal && sortVal !== 'featured') params.set('sort', sortVal);

  try {
    var url = '/api/jobs' + (params.toString() ? '?' + params.toString() : '');
    var resp = await fetch(url);

    if (!resp.ok) {
      var errorMsg = 'Unable to load jobs. Please try again later.';

      if (resp.status === 429) {
        // Rate limit exceeded
        errorMsg = 'Too many requests. Please wait a minute and try again.';
      } else if (resp.status === 500) {
        // Server error
        errorMsg = 'Server error. Our team has been notified. Please try again in a few minutes.';
      } else if (resp.status === 503) {
        // Service unavailable
        errorMsg = 'Service temporarily unavailable. Please try again in a few minutes.';
      }

      throw new Error(errorMsg);
    }

    var data = await resp.json();
    allJobs = data.jobs || data || [];

    // Update district counts based on current filtered results
    updateDistrictCounts(allJobs);

    var sort = document.getElementById('filter-sort').value;
    renderJobs(sortJobs(allJobs, sort));
  } catch (err) {
    console.error('Error loading jobs:', err);
    jobsList.innerHTML = '<div class="loading-indicator">' + escapeHTML(err.message) + '</div>';
    jobsCount.textContent = '';
  }
}

function renderJobs(jobs) {
  var jobsList = document.getElementById('jobs-list');
  var jobsCount = document.getElementById('jobs-count');

  if (!jobs || jobs.length === 0) {
    currentSortedJobs = [];
    displayedCount = 0;
    jobsList.innerHTML =
      '<div class="empty-state">' +
        '<div class="empty-state-icon">&#128270;</div>' +
        '<h3>No jobs found</h3>' +
        '<p>Try broadening your search or adjusting filters.</p>' +
        '<div class="empty-state-actions">' +
          '<button class="btn btn-outline" onclick="resetFilters()">Reset Filters</button>' +
          '<button class="btn btn-primary" onclick="showView(\'alerts\')">Set Up an Alert</button>' +
        '</div>' +
      '</div>';
    jobsCount.textContent = '';
    return;
  }

  currentSortedJobs = jobs;
  displayedCount = 0;
  jobsCount.textContent = '';
  jobsList.innerHTML = '';
  loadMoreJobs();
}

function loadMoreJobs() {
  var jobsList = document.getElementById('jobs-list');
  // Remove existing load-more button
  var existing = document.getElementById('load-more-btn');
  if (existing) existing.remove();

  var end = Math.min(displayedCount + PAGE_SIZE, currentSortedJobs.length);
  var html = '';
  for (var i = displayedCount; i < end; i++) {
    html += jobCardHTML(currentSortedJobs[i]);
  }
  jobsList.insertAdjacentHTML('beforeend', html);
  displayedCount = end;

  if (displayedCount < currentSortedJobs.length) {
    var remaining = currentSortedJobs.length - displayedCount;
    var btn = document.createElement('button');
    btn.id = 'load-more-btn';
    btn.className = 'btn btn-outline load-more-btn';
    btn.textContent = 'Show ' + remaining + ' more';
    btn.onclick = loadMoreJobs;
    jobsList.appendChild(btn);
  }
}

function jobCardHTML(job) {
  var cat = (job.category || 'other').toLowerCase();
  var categoryClass = 'category-' + cat;

  var tagClass = 'tag-other';
  if (cat === 'executive') {
    tagClass = 'tag-executive';
    categoryClass = 'category-executive';
  } else if (cat === 'senior_admin') {
    tagClass = 'tag-senior-admin';
    categoryClass = 'category-senior-admin';
  } else if (cat === 'school_admin') {
    tagClass = 'tag-school-admin';
    categoryClass = 'category-school-admin';
  } else if (cat === 'instructional_coach') {
    tagClass = 'tag-coach';
    categoryClass = 'category-coach';
  } else if (cat === 'early_childhood') {
    tagClass = 'tag-early-childhood';
    categoryClass = 'category-early-childhood';
  } else if (cat === 'sped/interventionist') {
    tagClass = 'tag-sped';
    categoryClass = 'category-sped';
  } else if (cat === 'elementary') {
    tagClass = 'tag-elementary';
    categoryClass = 'category-elementary';
  } else if (cat === 'secondary') {
    tagClass = 'tag-secondary';
    categoryClass = 'category-secondary';
  } else if (cat === 'student_support') {
    tagClass = 'tag-student-support';
    categoryClass = 'category-student-support';
  } else if (cat === 'summer_school') {
    tagClass = 'tag-summer-school';
    categoryClass = 'category-summer-school';
  } else {
    tagClass = 'tag-other';
    categoryClass = 'category-other';
  }

  var catLabels = {
    'executive': 'Executive',
    'senior_admin': 'Senior Admin',
    'school_admin': 'School Admin',
    'instructional_coach': 'Instructional Coach',
    'early_childhood': 'Early Childhood',
    'sped/interventionist': 'SPED/Interventionist',
    'elementary': 'Elementary Teacher',
    'secondary': 'Secondary Teacher',
    'student_support': 'Student Support',
    'summer_school': 'Summer School',
    'other': 'Other'
  };
  var catLabel = catLabels[job.category] || job.category || 'Other';
  var newTag = '';
  if (isNewJob(job)) {
    newTag = ' <span class="tag tag-new">NEW</span>';
  }

  var viewBtn = '';
  if (job.url) {
    viewBtn = '<a href="' + escapeHTML(job.url) + '" target="_blank" rel="noopener" class="btn btn-sm">View \u2192</a>';
  }

  // Line 2: school site — extract building name, show city separately after a divider
  var locationLine = '';
  if (job.location || job.city_state) {
    var loc = job.location || '';
    var cs = job.city_state || '';
    // Strip trailing city/state from location to get just the school name
    // e.g. "Discovery Canyon Campus Middle School, Colorado Springs, CO" → school + city
    var school = loc;
    var city = cs;
    if (loc && cs) {
      // Try stripping city_state or its city portion from end of location
      var csCity = cs.split(',')[0].trim().toLowerCase();
      var idx = loc.toLowerCase().lastIndexOf(csCity);
      if (idx > 0) {
        // Strip from the separator before the city match
        var before = loc.substring(0, idx).replace(/[\s,\-–—]+$/, '').trim();
        if (before) school = before;
        city = cs;
      } else if (loc.toLowerCase() === cs.toLowerCase()) {
        school = '';
        city = cs;
      }
    }
    // Also handle " - City, State" pattern in location itself when no city_state
    if (school && !city && school.indexOf(' - ') > 0) {
      var dashParts = school.split(' - ');
      if (dashParts.length === 2 && dashParts[1].indexOf(',') > -1) {
        school = dashParts[0].trim();
        city = dashParts[1].trim();
      }
    }
    var locText = escapeHTML(school || city);
    if (school && city) locText += ' <span class="job-card-city">&middot; ' + escapeHTML(city) + '</span>';
    locationLine = '<div class="job-card-location">' + ICON_MAP_PIN + ' ' + locText + '</div>';
  }

  return (
    '<article class="job-card ' + categoryClass + '">' +
      '<div class="job-card-body">' +
        '<div class="job-card-title">' +
          escapeHTML(job.title || 'Untitled Position') +
          newTag +
        '</div>' +
        '<div class="job-card-category"><span class="tag ' + tagClass + '">' + escapeHTML(catLabel) + '</span></div>' +
        locationLine +
        '<div class="job-card-meta">' +
          '<span>' + ICON_BUILDING + ' ' + escapeHTML(job.district || '') + '</span>' +
          '<span>' + ICON_CALENDAR + ' ' + formatDate(job.posted_date || job.first_seen) + '</span>' +
        '</div>' +
      '</div>' +
      '<div class="job-card-actions">' + viewBtn + '</div>' +
    '</article>'
  );
}

function resetFilters() {
  document.getElementById('search-input').value = '';
  document.getElementById('filter-district').value = '';
  document.getElementById('filter-region').value = '';
  document.getElementById('filter-sort').value = 'featured';
  selectedCategories.clear();
  renderCategoryPills();
  loadJobs();
}

function applyFilters() {
  // Sort and filter changes both re-fetch — the server returns a different
  // payload based on the sort hint (rank_jobs-truncated vs full unranked).
  // The previous "sortOnly" client-only path produced wrong results when
  // toggling between Featured (100 ranked rows) and Newest (full chronological).
  loadJobs();
}

// ===== Category Pills =====
var PILL_CAT_CLASS = {
  'executive': 'pill-cat-exec', 'senior_admin': 'pill-cat-senior', 'school_admin': 'pill-cat-school',
  'instructional_coach': 'pill-cat-coach',
  'early_childhood': 'pill-cat-early',
  'sped/interventionist': 'pill-cat-sped',
  'elementary': 'pill-cat-elementary',
  'secondary': 'pill-cat-secondary',
  'student_support': 'pill-cat-support',
  'summer_school': 'pill-cat-summer'
};

function renderCategoryPills() {
  var container = document.getElementById('category-pills');
  if (!container) return;
  var html = '';
  for (var i = 0; i < CATEGORY_OPTIONS.length; i++) {
    var opt = CATEGORY_OPTIONS[i];
    var isActive = opt.value === '' ? selectedCategories.size === 0 : selectedCategories.has(opt.value);
    var catAttr = opt.value ? ' data-cat="' + escapeHTML(opt.value) + '"' : ' data-cat="all"';
    var catClass = opt.value ? (PILL_CAT_CLASS[opt.value] || '') : '';
    html += '<button type="button" class="pill ' + catClass + (isActive ? ' active' : '') + '"' + catAttr + ' onclick="toggleCategoryPill(\'' + escapeHTML(opt.value) + '\')">' + escapeHTML(opt.label) + '</button>';
  }
  container.innerHTML = html;
}

function toggleCategoryPill(value) {
  if (value === '') {
    // "All" clicked — clear selection
    selectedCategories.clear();
  } else {
    if (selectedCategories.has(value)) {
      selectedCategories.delete(value);
    } else {
      selectedCategories.add(value);
    }
  }
  renderCategoryPills();
  updateCategoryEmailNudge();
  applyFilters();
}

function updateCategoryEmailNudge() {
  var nudge = document.getElementById('category-email-nudge');
  var link = document.getElementById('category-email-link');
  if (!nudge || !link) return;
  if (selectedCategories.size === 0) {
    nudge.style.display = 'none';
    return;
  }
  var labels = [];
  for (var i = 0; i < CATEGORY_OPTIONS.length; i++) {
    if (selectedCategories.has(CATEGORY_OPTIONS[i].value)) {
      labels.push(CATEGORY_OPTIONS[i].label);
    }
  }
  var label = labels.length === 1 ? labels[0].toLowerCase() : 'matching';
  link.textContent = 'Get email alerts for ' + label + ' jobs';
  nudge.style.display = 'block';
}

// ===== Stagger Reveal Animation =====
function staggerReveal() {
  var els = document.querySelectorAll('.reveal');
  for (var i = 0; i < els.length; i++) {
    (function(el, delay) {
      el.style.transitionDelay = delay + 'ms';
      requestAnimationFrame(function() {
        requestAnimationFrame(function() {
          el.classList.add('visible');
        });
      });
    })(els[i], i * 80);
  }
}

function updateDistrictCounts(jobs) {
  try {
    // Count jobs from the currently filtered results
    var counts = {};
    for (var i = 0; i < jobs.length; i++) {
      var d = jobs[i].district || '';
      if (d) counts[d] = (counts[d] || 0) + 1;
    }

    var select = document.getElementById('filter-district');
    var opts = select.options;
    for (var i = 1; i < opts.length; i++) { // skip "All Districts"
      var name = opts[i].value;
      opts[i].textContent = name;
    }
  } catch (err) {
    console.error('Error updating district counts:', err);
  }
}

// ===== Populate Dropdowns =====

async function loadDistricts() {
  try {
    var resp = await fetch('/api/districts');
    if (!resp.ok) throw new Error('Failed to load districts');
    var data = await resp.json();
    allDistricts = data.districts || data || [];

    // Populate filter dropdown
    var districtSelect = document.getElementById('filter-district');
    var regionSelect = document.getElementById('filter-region');
    var regions = {};

    for (var i = 0; i < allDistricts.length; i++) {
      var d = allDistricts[i];
      var opt = document.createElement('option');
      opt.value = d.name || d.id || '';
      opt.textContent = d.name || '';
      districtSelect.appendChild(opt);

      if (d.region && !regions[d.region]) {
        regions[d.region] = true;
        var regionOpt = document.createElement('option');
        regionOpt.value = d.region;
        regionOpt.textContent = d.region;
        regionSelect.appendChild(regionOpt);
      }
    }

    // Populate alert district chips
    renderDistrictChips();
  } catch (err) {
    console.error('Error loading districts:', err);
  }
}

var REGION_STATE = {
  'Denver Metro': 'Colorado',
  'Northern Colorado': 'Colorado',
  'Pikes Peak': 'Colorado',
  'Western Slope': 'Colorado',
  'Southern Colorado': 'Colorado',
  'Central Mountains': 'Colorado',
  'Southwest': 'Colorado',
  'Chicago Suburbs': 'Illinois',
  'Boston Metro': 'Massachusetts',
};

function renderDistrictChips() {
  var container = document.getElementById('district-chips');
  if (!container) return;
  var html = '<span class="chip ' + (selectedAlertDistricts.indexOf('all') !== -1 ? 'chip-selected' : '') + '" data-district="all" onclick="toggleDistrictChip(\'all\')" style="margin-bottom:10px;">All Districts</span>';

  // Group districts by state → region
  var stateMap = {};
  for (var i = 0; i < allDistricts.length; i++) {
    var d = allDistricts[i];
    var region = d.region || 'Other';
    var state = REGION_STATE[region] || 'Other';
    if (!stateMap[state]) stateMap[state] = {};
    if (!stateMap[state][region]) stateMap[state][region] = [];
    stateMap[state][region].push(d);
  }

  var stateNames = Object.keys(stateMap).sort();
  for (var s = 0; s < stateNames.length; s++) {
    var state = stateNames[s];
    var regionsByState = stateMap[state];
    var isStateOpen = openAlertStates.has(state);
    var regionNames = Object.keys(regionsByState).sort();

    // Count total and selected districts for this state
    var stateTotalDistricts = 0;
    var stateSelectedCount = 0;
    for (var r = 0; r < regionNames.length; r++) {
      var dists = regionsByState[regionNames[r]];
      stateTotalDistricts += dists.length;
      for (var j = 0; j < dists.length; j++) {
        if (selectedAlertDistricts.indexOf(dists[j].name || '') !== -1) stateSelectedCount++;
      }
    }
    var stateCountBadge = stateSelectedCount > 0 ? ' <span class="position-count">' + stateSelectedCount + '</span>' : '';

    html += '<div class="alert-state-group">';
    html += '<div class="alert-state-header" onclick="toggleAlertState(\'' + escapeHTML(state).replace(/'/g, "\\'") + '\')">';
    html += '<span class="position-group-arrow">' + (isStateOpen ? '<svg width="14" height="14" viewBox="0 0 14 14" fill="none"><path d="M2 4.5l5 5 5-5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>' : '<svg width="14" height="14" viewBox="0 0 14 14" fill="none"><path d="M4.5 2l5 5-5 5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>') + '</span>';
    html += '<span class="alert-state-label">' + escapeHTML(state) + '</span>';
    html += '<span class="alert-state-meta">' + stateTotalDistricts + ' districts' + stateCountBadge + '</span>';
    html += '</div>';
    html += '<div class="alert-state-body" style="' + (isStateOpen ? '' : 'display:none') + '">';

    // Regions inside this state
    for (var r = 0; r < regionNames.length; r++) {
      var region = regionNames[r];
      var districts = regionsByState[region];
      var isOpen = openAlertRegions.has(region);

      var selectedCount = 0;
      for (var j = 0; j < districts.length; j++) {
        if (selectedAlertDistricts.indexOf(districts[j].name || '') !== -1) selectedCount++;
      }
      var countBadge = selectedCount > 0 ? ' <span class="position-count">' + selectedCount + '</span>' : '';

      html += '<div class="alert-region-group">';
      html += '<div class="alert-region-header" onclick="toggleAlertRegion(\'' + escapeHTML(region).replace(/'/g, "\\'") + '\')">';
      html += '<span class="position-group-arrow">' + (isOpen ? '<svg width="14" height="14" viewBox="0 0 14 14" fill="none"><path d="M2 4.5l5 5 5-5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>' : '<svg width="14" height="14" viewBox="0 0 14 14" fill="none"><path d="M4.5 2l5 5-5 5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>') + '</span>';
      html += '<span class="position-group-label">' + escapeHTML(region) + ' (' + districts.length + ')' + countBadge + '</span>';
      html += '</div>';
      html += '<div class="alert-region-body" style="' + (isOpen ? '' : 'display:none') + '">';
      html += '<div class="chips-container">';

      for (var j = 0; j < districts.length; j++) {
        var name = districts[j].name || '';
        var isSelected = selectedAlertDistricts.indexOf(name) !== -1;
        html += '<span class="chip ' + (isSelected ? 'chip-selected' : '') + '" data-district="' + escapeHTML(name) + '" onclick="toggleDistrictChip(\'' + escapeHTML(name).replace(/'/g, "\\'") + '\')">' + escapeHTML(name) + '</span>';
      }

      html += '</div></div></div>';
    }

    html += '</div></div>'; // close state-body and state-group
  }

  container.innerHTML = html;
}

function toggleAlertState(state) {
  if (openAlertStates.has(state)) {
    openAlertStates.delete(state);
  } else {
    openAlertStates.add(state);
  }
  renderDistrictChips();
}

function toggleAlertRegion(region) {
  if (openAlertRegions.has(region)) {
    openAlertRegions.delete(region);
  } else {
    openAlertRegions.add(region);
  }
  renderDistrictChips();
}

// ===== Email Alerts View =====

function toggleDistrictChip(name) {
  if (name === 'all') {
    // Toggle "All Districts"
    if (selectedAlertDistricts.indexOf('all') !== -1) {
      selectedAlertDistricts = [];
    } else {
      selectedAlertDistricts = ['all'];
    }
  } else {
    // Remove "all" if selecting individual districts
    var allIdx = selectedAlertDistricts.indexOf('all');
    if (allIdx !== -1) {
      selectedAlertDistricts.splice(allIdx, 1);
    }

    var idx = selectedAlertDistricts.indexOf(name);
    if (idx !== -1) {
      selectedAlertDistricts.splice(idx, 1);
    } else {
      selectedAlertDistricts.push(name);
    }

    // If none selected, default back to all
    if (selectedAlertDistricts.length === 0) {
      selectedAlertDistricts = ['all'];
    }
  }
  renderDistrictChips();
}

// ===== Position Picker =====

async function loadPositions() {
  try {
    var resp = await fetch('/api/positions');
    if (!resp.ok) throw new Error('Failed to load positions');
    positionsConfig = await resp.json();
    // Auto-expand the first category so users immediately see what's available
    var firstKey = Object.keys(positionsConfig)[0];
    if (firstKey) expandedGroups.add(firstKey);
    renderPositionPicker();
  } catch (err) {
    console.error('Error loading positions:', err);
    var picker = document.getElementById('position-picker');
    if (picker) picker.innerHTML = '<div class="loading-indicator">Unable to load positions.</div>';
  }
}

function renderPositionPicker() {
  var picker = document.getElementById('position-picker');
  if (!picker) return;

  var html = '';
  var catKeys = Object.keys(positionsConfig);
  for (var i = 0; i < catKeys.length; i++) {
    var catKey = catKeys[i];
    var cat = positionsConfig[catKey];
    var posKeys = Object.keys(cat.positions);
    var selectedCount = 0;

    for (var j = 0; j < posKeys.length; j++) {
      if (selectedPositions.has(catKey + ':' + posKeys[j])) {
        selectedCount++;
      }
    }

    var isExpanded = expandedGroups.has(catKey);
    var countBadge = selectedCount > 0 ? ' <span class="position-count">' + selectedCount + '</span>' : '';

    html += '<div class="position-group' + (isExpanded ? ' expanded' : '') + '">';
    html += '<div class="position-group-header" onclick="togglePositionGroup(\'' + catKey + '\')">';
    html += '<span class="position-group-arrow">' + (isExpanded ? '<svg width="14" height="14" viewBox="0 0 14 14" fill="none"><path d="M2 4.5l5 5 5-5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>' : '<svg width="14" height="14" viewBox="0 0 14 14" fill="none"><path d="M4.5 2l5 5-5 5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>') + '</span>';
    html += '<span class="position-group-label">' + escapeHTML(cat.label) + countBadge + '</span>';
    html += '<span class="position-group-actions">';
    html += '<span class="position-select-all" onclick="event.stopPropagation(); selectAllInCategory(\'' + catKey + '\')">All</span>';
    html += '<span class="position-deselect-all" onclick="event.stopPropagation(); deselectAllInCategory(\'' + catKey + '\')">None</span>';
    html += '</span>';
    html += '</div>';
    html += '<div class="position-group-body" style="' + (isExpanded ? '' : 'display:none') + '">';
    html += '<div class="chips-container">';

    for (var j = 0; j < posKeys.length; j++) {
      var posKey = posKeys[j];
      var pos = cat.positions[posKey];
      var fullKey = catKey + ':' + posKey;
      var isSelected = selectedPositions.has(fullKey);
      html += '<span class="chip' + (isSelected ? ' chip-selected' : '') + '" onclick="togglePosition(\'' + catKey + '\', \'' + posKey + '\')">' + escapeHTML(pos.label) + '</span>';
    }

    html += '</div></div></div>';
  }
  picker.innerHTML = html;
}

function togglePositionGroup(catKey) {
  if (expandedGroups.has(catKey)) {
    expandedGroups.delete(catKey);
  } else {
    expandedGroups.add(catKey);
  }
  renderPositionPicker();
}

function togglePosition(catKey, posKey) {
  var fullKey = catKey + ':' + posKey;
  if (selectedPositions.has(fullKey)) {
    selectedPositions.delete(fullKey);
  } else {
    selectedPositions.add(fullKey);
  }
  renderPositionPicker();
}

function selectAllInCategory(catKey) {
  var cat = positionsConfig[catKey];
  if (!cat) return;
  var posKeys = Object.keys(cat.positions);
  for (var i = 0; i < posKeys.length; i++) {
    selectedPositions.add(catKey + ':' + posKeys[i]);
  }
  if (!expandedGroups.has(catKey)) expandedGroups.add(catKey);
  renderPositionPicker();
}

function deselectAllInCategory(catKey) {
  var cat = positionsConfig[catKey];
  if (!cat) return;
  var posKeys = Object.keys(cat.positions);
  for (var i = 0; i < posKeys.length; i++) {
    selectedPositions.delete(catKey + ':' + posKeys[i]);
  }
  renderPositionPicker();
}

function addExclusion(text) {
  text = text.trim();
  if (!text || alertExclusions.indexOf(text) !== -1) return;
  alertExclusions.push(text);
  renderExclusionChips();
}

function removeExclusion(index) {
  alertExclusions.splice(index, 1);
  renderExclusionChips();
}

function renderExclusionChips() {
  var container = document.getElementById('exclusion-chips');
  if (!container) return;
  var html = '';
  for (var i = 0; i < alertExclusions.length; i++) {
    html += '<span class="chip chip-selected">' +
      escapeHTML(alertExclusions[i]) +
      ' <span class="chip-remove" onclick="removeExclusion(' + i + ')">&times;</span>' +
    '</span>';
  }
  container.innerHTML = html;
}

function handleExclusionKeydown(e) {
  if (e.key === 'Enter') {
    e.preventDefault();
    var input = document.getElementById('exclusion-input');
    addExclusion(input.value);
    input.value = '';
  }
}

async function subscribe(e) {
  if (e) e.preventDefault();

  var payload = getAlertPayload();
  if (!payload.email) {
    showToast('Enter your email!', 'error');
    return;
  }

  try {
    var resp = await fetch('/api/subscribers', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    if (!resp.ok) {
      var errData = await resp.json().catch(function() { return {}; });
      var errorMsg = errData.message || errData.detail || 'Subscription failed';

      // Provide clearer messaging for rate limiting
      if (resp.status === 429) {
        errorMsg = 'Too many requests. Please wait a minute and try again.';
      }

      throw new Error(errorMsg);
    }
    showToast('Subscribed! You\'ll receive job alerts at ' + payload.email + '.');
    localStorage.setItem('oneboard-subscribed', '1');

    // Show gratitude modal (peak gratitude moment)
    showGratitudeModal();

    // Reset form
    document.getElementById('alert-email').value = '';
    alertExclusions = [];
    selectedAlertDistricts = ['all'];
    selectedPositions = new Set();
    expandedGroups = new Set();
    openAlertRegions = new Set();
    renderExclusionChips();
    renderDistrictChips();
    renderPositionPicker();
  } catch (err) {
    console.error('Subscribe error:', err);
    showToast('Error: ' + err.message, 'error');
  }
}

// ===== Alert Preview & Test =====

function getAlertPayload() {
  var email = document.getElementById('alert-email').value.trim();
  var frequency = document.getElementById('alert-frequency').value;
  var districts = selectedAlertDistricts.indexOf('all') !== -1 ? [] : selectedAlertDistricts;
  var hp = document.getElementById('alert-website');
  return {
    email: email,
    districts: districts,
    positions: Array.from(selectedPositions),
    exclusions: alertExclusions,
    frequency: frequency,
    website: hp ? hp.value : ''
  };
}

async function previewAlert() {
  var statusEl = document.getElementById('subscribe-status');
  var resultsEl = document.getElementById('preview-results');
  var listEl = document.getElementById('preview-results-list');
  var countEl = document.getElementById('preview-count');

  statusEl.style.display = 'none';
  resultsEl.style.display = 'none';
  listEl.innerHTML = '<div class="loading-indicator">Loading preview...</div>';

  var payload = getAlertPayload();
  if (!payload.email) {
    statusEl.textContent = 'Enter your email address above, then preview your matches.';
    statusEl.className = 'form-status error';
    statusEl.style.display = 'block';
    return;
  }

  try {
    var resp = await fetch('/api/preview-alert', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    if (!resp.ok) {
      var errData = await resp.json().catch(function() { return {}; });
      var errorMsg = errData.detail || 'Preview failed';

      // Better rate limit messaging
      if (resp.status === 429) {
        errorMsg = 'Too many preview requests. Please wait a minute and try again.';
      }

      throw new Error(errorMsg);
    }
    var data = await resp.json();
    var jobs = data.jobs || [];
    countEl.textContent = jobs.length;
    resultsEl.style.display = 'block';

    if (jobs.length === 0) {
      listEl.innerHTML = '<div class="loading-indicator">No matching jobs found for your criteria.</div>';
      return;
    }

    var html = '';
    for (var i = 0; i < jobs.length; i++) {
      var job = jobs[i];
      var catLabel = job.category || 'other';
      html += '<div class="preview-job">' +
        '<div class="preview-job-title">' +
          (job.url ? '<a href="' + escapeHTML(job.url) + '" target="_blank" rel="noopener">' + escapeHTML(job.title) + '</a>' : escapeHTML(job.title)) +
        '</div>' +
        '<div class="preview-job-meta">' +
          '<span>' + escapeHTML(job.district) + '</span>' +
          '<span>' + escapeHTML(catLabel) + '</span>' +
          '<span>' + formatDate(job.posted_date) + '</span>' +
        '</div>' +
      '</div>';
    }
    listEl.innerHTML = html;
  } catch (err) {
    console.error('Preview error:', err);
    var msg = (err && typeof err.message === 'string') ? err.message : 'Preview failed. Please try again.';
    statusEl.textContent = msg;
    statusEl.className = 'form-status error';
    statusEl.style.display = 'block';
    resultsEl.style.display = 'none';
  }
}

async function sendTestAlert() {
  var statusEl = document.getElementById('subscribe-status');
  statusEl.className = 'form-status';
  statusEl.style.display = 'none';

  var payload = getAlertPayload();
  if (!payload.email) {
    statusEl.textContent = 'Please enter your email address to send a test.';
    statusEl.className = 'form-status error';
    statusEl.style.display = 'block';
    return;
  }

  statusEl.textContent = 'Sending test email...';
  statusEl.className = 'form-status';
  statusEl.style.display = 'block';

  try {
    var resp = await fetch('/api/test-alert', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    var data = await resp.json();
    if (!resp.ok) {
      throw new Error(data.detail || 'Failed to send test email');
    }
    statusEl.textContent = data.message;
    statusEl.className = 'form-status success';
    statusEl.style.display = 'block';
  } catch (err) {
    console.error('Test alert error:', err);
    statusEl.textContent = 'Error: ' + err.message;
    statusEl.className = 'form-status error';
    statusEl.style.display = 'block';
  }
}

// ===== Add District View =====

async function detectPlatform() {
  var urlInput = document.getElementById('detect-url');
  var resultEl = document.getElementById('detect-result');
  var formEl = document.getElementById('add-district-form');
  var url = urlInput.value.trim();

  if (!url) {
    resultEl.textContent = 'Please enter a URL.';
    resultEl.className = 'detect-result error';
    resultEl.style.display = 'block';
    formEl.style.display = 'none';
    return;
  }

  resultEl.textContent = 'Detecting platform...';
  resultEl.className = 'detect-result';
  resultEl.style.display = 'block';
  formEl.style.display = 'none';

  try {
    var resp = await fetch('/api/districts/detect', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: url })
    });
    if (!resp.ok) throw new Error('Detection request failed');
    var data = await resp.json();

    if (data.supported) {
      resultEl.innerHTML = '<strong>Platform detected:</strong> ' + escapeHTML(data.platform || 'Unknown') +
        ' &mdash; <span style="color:#276749">Supported</span>';
      resultEl.className = 'detect-result detected';
      formEl.style.display = 'block';
    } else if (data.platform) {
      resultEl.innerHTML = '<strong>Platform detected:</strong> ' + escapeHTML(data.platform) +
        ' &mdash; <span style="color:#856404">Not yet supported</span>';
      resultEl.className = 'detect-result unsupported';
      formEl.style.display = 'none';
    } else {
      resultEl.textContent = 'Could not detect a known job board platform at this URL.';
      resultEl.className = 'detect-result unsupported';
      formEl.style.display = 'none';
    }
  } catch (err) {
    console.error('Detect error:', err);
    resultEl.textContent = 'Error: Could not detect platform. Please check the URL and try again.';
    resultEl.className = 'detect-result error';
    resultEl.style.display = 'block';
    formEl.style.display = 'none';
  }
}

async function submitDistrict(e) {
  if (e) e.preventDefault();

  var url = document.getElementById('detect-url').value.trim();
  var name = document.getElementById('district-name').value.trim();
  var region = document.getElementById('district-region').value.trim();

  if (!name || !region) {
    showToast('Please fill in all fields.', 'error');
    return;
  }

  // Detect platform from the URL
  var detected_platform = '';
  var urlLower = url.toLowerCase();
  if (urlLower.indexOf('applitrack.com') !== -1 || urlLower.indexOf('generalasp.com') !== -1) {
    detected_platform = 'applitrack';
  } else if (urlLower.indexOf('redroverk12.com') !== -1) {
    detected_platform = 'redrover';
  } else if (urlLower.indexOf('schoolspring.com') !== -1) {
    detected_platform = 'schoolspring';
  } else if (urlLower.indexOf('workday') !== -1) {
    detected_platform = 'workday';
  } else if (urlLower.indexOf('oraclecloud.com') !== -1) {
    detected_platform = 'oracle_hcm';
  } else if (urlLower.indexOf('edjoin.org') !== -1) {
    detected_platform = 'edjoin';
  }

  var hp = document.getElementById('district-website');
  var payload = {
    url: url,
    name: name,
    detected_platform: detected_platform,
    region: region,
    website: hp ? hp.value : ''
  };

  try {
    var resp = await fetch('/api/districts/request', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    if (!resp.ok) {
      var errData = await resp.json().catch(function() { return {}; });
      throw new Error(errData.message || 'Submission failed');
    }
    showToast('District request submitted! We\'ll review and add it soon.');

    // Reset form
    document.getElementById('detect-url').value = '';
    document.getElementById('district-name').value = '';
    document.getElementById('district-region').value = '';
    document.getElementById('detect-result').style.display = 'none';
    document.getElementById('add-district-form').style.display = 'none';

    // Refresh grid
    loadDistrictGrid();
  } catch (err) {
    console.error('Submit district error:', err);
    showToast('Error: ' + err.message, 'error');
  }
}

var gridDistricts = [];

async function loadDistrictGrid() {
  var grid = document.getElementById('district-grid');
  grid.innerHTML = '<div class="loading-indicator">Loading districts...</div>';

  try {
    var resp = await fetch('/api/districts');
    if (!resp.ok) throw new Error('Failed to load districts');
    var data = await resp.json();
    gridDistricts = data.districts || data || [];

    if (gridDistricts.length === 0) {
      grid.innerHTML = '<div class="loading-indicator">No districts tracked yet.</div>';
      return;
    }

    renderDistrictGrid();
  } catch (err) {
    console.error('Error loading district grid:', err);
    grid.innerHTML = '<div class="loading-indicator">Unable to load districts.</div>';
  }
}

function filterDistrictGrid() {
  renderDistrictGrid();
}

function renderDistrictGrid() {
  var grid = document.getElementById('district-grid');
  var searchVal = (document.getElementById('district-search') || {}).value;
  var filtered = gridDistricts;
  if (searchVal) {
    var q = searchVal.toLowerCase().trim();
    filtered = gridDistricts.filter(function(d) {
      return (d.name || '').toLowerCase().indexOf(q) !== -1;
    });
  }

  if (filtered.length === 0) {
    grid.innerHTML = '<div class="loading-indicator">No districts found.</div>';
    return;
  }

  // Group by region
  var groups = {};
  for (var i = 0; i < filtered.length; i++) {
    var d = filtered[i];
    var r = d.region || 'Other';
    if (!groups[r]) groups[r] = [];
    groups[r].push(d);
  }

  var regionNames = Object.keys(groups).sort();
  var html = '';
  for (var j = 0; j < regionNames.length; j++) {
    var region = regionNames[j];
    var dists = groups[region];
    html += '<details class="region-group">' +
      '<summary class="region-group-summary">' + escapeHTML(region) +
      ' <span class="region-group-count">(' + dists.length + ')</span></summary>' +
      '<div class="region-group-grid">';
    for (var k = 0; k < dists.length; k++) {
      var dist = dists[k];
      html += '<div class="district-card">' +
        '<div class="district-card-name">' + escapeHTML(dist.name || '') + '</div>' +
        '<span class="district-card-badge">' + escapeHTML(dist.scraper || 'Unknown') + '</span>' +
      '</div>';
    }
    html += '</div></details>';
  }
  grid.innerHTML = html;
}

// ===== Contact Form =====

async function submitContactForm(e) {
  e.preventDefault();
  var btn = document.getElementById('contact-submit-btn');
  var email = document.getElementById('contact-email').value.trim();
  var message = document.getElementById('contact-message').value.trim();
  var hp = document.getElementById('contact-website');
  var website = hp ? hp.value : '';

  if (!message) return;

  btn.disabled = true;
  btn.textContent = 'Sending...';

  try {
    var resp = await fetch('/api/contact', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({email: email, message: message, website: website})
    });
    if (!resp.ok) throw new Error('Failed to send');
    document.getElementById('contact-form').reset();
    btn.disabled = false;
    btn.textContent = 'Send';
    showToast('Thanks for the feedback! I\'ll take a look.');
  } catch (err) {
    console.error('Contact form error:', err);
    btn.disabled = false;
    btn.textContent = 'Send';
    showToast('Something went wrong. Please try again.', 'error');
  }
}

// ===== Gratitude Modal =====

function showGratitudeModal() {
  // Check if user dismissed within the last 7 days
  try {
    var dismissed = localStorage.getItem('gratitude_dismissed');
    if (dismissed) {
      var dismissedAt = parseInt(dismissed, 10);
      var sevenDays = 7 * 24 * 60 * 60 * 1000;
      if (Date.now() - dismissedAt < sevenDays) {
        return; // Still within cooldown
      }
    }
  } catch (_) { /* localStorage unavailable */ }

  var modal = document.getElementById('gratitude-modal');
  if (modal) {
    modal.style.display = 'flex';
    // Trap focus inside modal
    var main = document.querySelector('main');
    if (main) main.setAttribute('inert', '');
    // Focus first interactive element
    var firstBtn = modal.querySelector('a, button');
    if (firstBtn) firstBtn.focus();
    document.addEventListener('keydown', _gratitudeEscHandler);
  }
}

function _gratitudeEscHandler(e) {
  if (e.key === 'Escape') dismissGratitudeModal();
}

function closeGratitudeModal() {
  var modal = document.getElementById('gratitude-modal');
  if (modal) {
    modal.style.display = 'none';
    var main = document.querySelector('main');
    if (main) main.removeAttribute('inert');
    document.removeEventListener('keydown', _gratitudeEscHandler);
  }
}

function dismissGratitudeModal() {
  try { localStorage.setItem('gratitude_dismissed', String(Date.now())); } catch (_) {}
  closeGratitudeModal();
}

// ===== Search Autocomplete =====

function initSearchAutocomplete(input) {
  var dropdown = document.getElementById('search-autocomplete');
  var activeIdx = -1;

  // Common job title keywords for suggestions
  var JOB_KEYWORDS = [
    'Teacher', 'Principal', 'Assistant Principal', 'Counselor', 'Psychologist',
    'Special Education', 'Math', 'Science', 'English', 'Social Studies',
    'Elementary', 'Secondary', 'High School', 'Middle School',
    'Instructional Coach', 'Dean', 'Director', 'Coordinator',
    'Speech', 'Nurse', 'Librarian', 'Art', 'Music', 'PE',
    'ELL', 'Bilingual', 'Interventionist', 'Paraprofessional'
  ];

  function fuzzyMatch(text, query) {
    text = text.toLowerCase();
    query = query.toLowerCase();
    // Substring match
    if (text.indexOf(query) !== -1) return 2;
    // Word-prefix match: each query word starts a word in text
    var qWords = query.split(/\s+/);
    var tWords = text.split(/\s+/);
    var allMatch = qWords.every(function(qw) {
      return tWords.some(function(tw) { return tw.indexOf(qw) === 0; });
    });
    if (allMatch) return 1;
    return 0;
  }

  function highlightMatch(text, query) {
    if (!query) return escapeHTML(text);
    var lower = text.toLowerCase();
    var qLower = query.toLowerCase();
    var idx = lower.indexOf(qLower);
    if (idx === -1) return escapeHTML(text);
    return escapeHTML(text.slice(0, idx)) + '<mark>' + escapeHTML(text.slice(idx, idx + query.length)) + '</mark>' + escapeHTML(text.slice(idx + query.length));
  }

  function getSuggestions(query) {
    if (!query || query.length < 2) return [];
    var results = [];

    // Match districts
    for (var i = 0; i < allDistricts.length; i++) {
      var name = allDistricts[i].name || '';
      var score = fuzzyMatch(name, query);
      if (score > 0) results.push({ text: name, type: 'district', score: score });
    }

    // Match job keywords
    for (var j = 0; j < JOB_KEYWORDS.length; j++) {
      var kw = JOB_KEYWORDS[j];
      var kwScore = fuzzyMatch(kw, query);
      if (kwScore > 0) results.push({ text: kw, type: 'job', score: kwScore });
    }

    // Sort by score desc, then alphabetical
    results.sort(function(a, b) {
      if (b.score !== a.score) return b.score - a.score;
      return a.text.localeCompare(b.text);
    });

    return results.slice(0, 6);
  }

  function renderDropdown(suggestions, query) {
    if (suggestions.length === 0) {
      dropdown.style.display = 'none';
      input.setAttribute('aria-expanded', 'false');
      return;
    }
    var html = '';
    for (var i = 0; i < suggestions.length; i++) {
      var s = suggestions[i];
      html += '<li role="option" data-value="' + escapeHTML(s.text) + '" data-type="' + s.type + '">' +
        '<span>' + highlightMatch(s.text, query) + '</span>' +
        '<span class="ac-type">' + s.type + '</span></li>';
    }
    dropdown.innerHTML = html;
    dropdown.style.display = 'block';
    input.setAttribute('aria-expanded', 'true');
    activeIdx = -1;
  }

  function selectSuggestion(text, type) {
    if (type === 'district') {
      // Set the district filter dropdown and clear search text
      var districtSelect = document.getElementById('filter-district');
      // Find matching option
      for (var i = 0; i < districtSelect.options.length; i++) {
        if (districtSelect.options[i].value === text) {
          districtSelect.value = text;
          input.value = '';
          break;
        }
      }
      if (!districtSelect.value || districtSelect.value !== text) {
        // Fallback: just search for it
        input.value = text;
      }
    } else {
      input.value = text;
    }
    dropdown.style.display = 'none';
    input.setAttribute('aria-expanded', 'false');
    applyFilters();
  }

  function setActive(items, idx) {
    for (var i = 0; i < items.length; i++) items[i].classList.remove('ac-active');
    if (idx >= 0 && idx < items.length) {
      items[idx].classList.add('ac-active');
      items[idx].scrollIntoView({ block: 'nearest' });
    }
  }

  input.addEventListener('input', function() {
    var q = input.value.trim();
    renderDropdown(getSuggestions(q), q);
    debouncedApplyFilters();
  });

  input.addEventListener('keydown', function(e) {
    var items = dropdown.querySelectorAll('li');
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (dropdown.style.display === 'none') return;
      activeIdx = Math.min(activeIdx + 1, items.length - 1);
      setActive(items, activeIdx);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (dropdown.style.display === 'none') return;
      activeIdx = Math.max(activeIdx - 1, 0);
      setActive(items, activeIdx);
    } else if (e.key === 'Enter') {
      e.preventDefault();
      clearTimeout(_debounceTimer);
      if (activeIdx >= 0 && activeIdx < items.length) {
        selectSuggestion(items[activeIdx].dataset.value, items[activeIdx].dataset.type);
      } else {
        dropdown.style.display = 'none';
        input.setAttribute('aria-expanded', 'false');
        applyFilters();
      }
    } else if (e.key === 'Escape') {
      dropdown.style.display = 'none';
      input.setAttribute('aria-expanded', 'false');
    }
  });

  dropdown.addEventListener('mousedown', function(e) {
    // Prevent input blur before click registers
    e.preventDefault();
  });

  dropdown.addEventListener('click', function(e) {
    var li = e.target.closest('li');
    if (li) selectSuggestion(li.dataset.value, li.dataset.type);
  });

  // Close on outside click
  document.addEventListener('click', function(e) {
    if (!e.target.closest('.search-bar')) {
      dropdown.style.display = 'none';
      input.setAttribute('aria-expanded', 'false');
    }
  });
}

// ===== Alert Bar (scroll-triggered subscriber capture) =====

(function() {
  var bar = document.getElementById('alert-bar');
  var navbar = document.getElementById('navbar');
  var dismissBtn = document.getElementById('alert-bar-dismiss');
  if (!bar || !navbar) return;

  var DISMISS_DAYS = 7;
  var dismissedAt = parseInt(localStorage.getItem('alert-bar-dismissed-at') || '0', 10);
  var dismissed = localStorage.getItem('oneboard-subscribed') === '1' ||
    (dismissedAt > 0 && (Date.now() - dismissedAt) < DISMISS_DAYS * 86400000);
  var barVisible = false;

  function showBar() {
    barVisible = true;
    bar.classList.add('visible');
    // Measure actual bar height and push navbar down to match
    requestAnimationFrame(function() {
      navbar.style.top = bar.offsetHeight + 'px';
    });
  }

  function hideBar() {
    barVisible = false;
    bar.classList.remove('visible');
    navbar.style.top = '';
  }

  window.addEventListener('scroll', function() {
    if (dismissed) return;
    var jobsView = document.getElementById('view-jobs');
    var onJobsPage = jobsView && jobsView.style.display !== 'none';
    var show = window.scrollY > 300 && onJobsPage;
    if (show && !barVisible) showBar();
    else if (!show && barVisible) hideBar();
  }, { passive: true });

  // Recalculate bar height on resize (mobile orientation change, etc.)
  window.addEventListener('resize', function() {
    if (barVisible) navbar.style.top = bar.offsetHeight + 'px';
  }, { passive: true });

  dismissBtn.addEventListener('click', function() {
    dismissed = true;
    localStorage.setItem('alert-bar-dismissed-at', String(Date.now()));
    bar.classList.add('dismissed');
    hideBar();
  });
})();

function handleAlertBar(e) {
  e.preventDefault();
  var email = document.getElementById('alert-bar-email').value.trim();
  if (!email) return false;
  // Navigate to alerts view and pre-fill the email
  var alertEmail = document.getElementById('alert-email');
  if (alertEmail) alertEmail.value = email;
  showView('alerts');
  // Dismiss the bar after use
  var bar = document.getElementById('alert-bar');
  var navbar = document.getElementById('navbar');
  if (bar) { bar.classList.add('dismissed'); bar.classList.remove('visible'); }
  if (navbar) navbar.style.top = '';
  localStorage.setItem('alert-bar-dismissed-at', String(Date.now()));
  // Scroll to top so they see the form
  window.scrollTo({ top: 0, behavior: 'smooth' });
  // Focus the next unfilled field
  setTimeout(function() {
    var alertEmail = document.getElementById('alert-email');
    if (alertEmail) alertEmail.focus();
  }, 300);
  return false;
}

// ===== Init =====

document.addEventListener('DOMContentLoaded', function() {
  // Route to correct view from URL hash
  var initialView = getViewFromHash();
  if (initialView !== 'jobs') showView(initialView);

  renderCategoryPills();
  staggerReveal();
  loadStats();
  loadJobs();
  loadDistricts();
  loadDistrictGrid();
  loadPositions();

  // Search with debounce on typing, immediate on Enter + autocomplete
  var searchInput = document.getElementById('search-input');
  if (searchInput) {
    initSearchAutocomplete(searchInput);
  }

  // Detect URL on Enter key
  var detectUrlInput = document.getElementById('detect-url');
  if (detectUrlInput) {
    detectUrlInput.addEventListener('keydown', function(e) {
      if (e.key === 'Enter') {
        e.preventDefault();
        detectPlatform();
      }
    });
  }

  // Save last visit timestamp after a short delay (so NEW badges render first)
  setTimeout(saveLastVisit, 3000);

  // Hint that category pills scroll horizontally on mobile
  if (window.innerWidth <= 768) {
    var pills = document.getElementById('category-pills');
    if (pills) {
      setTimeout(function() {
        if (pills.scrollWidth > pills.clientWidth) {
          pills.scrollBy({ left: 50, behavior: 'smooth' });
          setTimeout(function() { pills.scrollBy({ left: -50, behavior: 'smooth' }); }, 500);
        }
      }, 1200);
    }
  }
});

// ===== Our Data View =====

var _dataViewInitialized = false;

function _dataZoomImg(src) {
  var lb = document.createElement('div');
  lb.className = 'data-lightbox';
  lb.innerHTML = '<img src="' + src + '">';
  lb.onclick = function() { lb.remove(); };
  document.body.appendChild(lb);
}

function initDataView() {
  // Bind flip cards every time (they may not have listeners yet)
  var cards = document.querySelectorAll('#view-data .flip-card');
  for (var i = 0; i < cards.length; i++) {
    if (!cards[i]._flipBound) {
      cards[i]._flipBound = true;
      (function(card) {
        card.addEventListener('click', function() { card.classList.toggle('flipped'); });
      })(cards[i]);
    }
  }

  if (_dataViewInitialized) {
    // Map already exists — just invalidate size in case container changed
    setTimeout(function() {
      if (window._dataMap) window._dataMap.invalidateSize();
    }, 150);
    return;
  }
  _dataViewInitialized = true;

  // Fetch live data from API, then render map + stats
  fetch('/api/data-coverage').then(function(r) { return r.json(); }).then(function(data) {
    var districts = data.districts;
    var stats = data.stats;

    // Update stat cards
    var els = document.querySelectorAll('#view-data .data-stat-value');
    if (els.length >= 4) {
      els[0].textContent = stats.district_count;
      els[1].textContent = stats.district_years;
      els[2].textContent = (stats.data_points / 1000).toFixed(1) + 'K';
      els[3].textContent = stats.teacher_coverage_pct + '%';
    }
    // Update coverage subheader
    var covP = document.querySelector('#view-data .data-section-header p');
    if (covP) covP.textContent = stats.district_count + ' Colorado school districts. Up to 12 years of salary history archived and queryable. ' + stats.teacher_coverage_pct + '% of the state\u2019s teachers.';

    // Delay map init so the container is visible
    setTimeout(function() {
      if (typeof L === 'undefined') return;

      var map = L.map('data-map', { zoomControl: true, scrollWheelZoom: false }).setView([39.0, -105.5], 7);
      L.tileLayer('https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}{r}.png', {
        attribution: '&copy; OpenStreetMap &copy; CARTO', subdomains: 'abcd', maxZoom: 19
      }).addTo(map);

      var maxS = 0;
      for (var i = 0; i < districts.length; i++) {
        if (districts[i].students > maxS) maxS = districts[i].students;
      }
      for (var i = 0; i < districts.length; i++) {
        var d = districts[i];
        var r = Math.max(6, Math.sqrt(d.students / maxS) * 36);
        var color = d.nu ? '#7e6b99' : (d.prod ? '#3a5a78' : '#b8956a');
        L.circleMarker([d.lat, d.lon], {
          radius: r, fillColor: color, color: '#fff', weight: 2, opacity: 1, fillOpacity: 0.75
        }).addTo(map).bindPopup(
          '<div style="font-family:Playfair Display,serif;font-size:15px;font-weight:700;color:#3a5a78;">' + d.name + '</div>' +
          '<div style="font-size:13px;color:#6b5c4d;">' + d.students.toLocaleString() + ' students</div>' +
          '<div style="margin-top:4px;"><span style="display:inline-block;padding:2px 8px;border-radius:4px;font-size:10px;font-weight:600;' +
          (d.nu ? 'background:#f0ecf5;color:#6b21a8;">Non-union' : (d.prod ? 'background:#e8eef4;color:#3a5a78;">In calculator' : 'background:#f5f0eb;color:#a89880;">Auditing in progress')) + '</span></div>'
        );
      }

      window._dataMap = map;
    }, 150);
  }).catch(function(err) { console.error('Failed to load data coverage:', err); });
}
