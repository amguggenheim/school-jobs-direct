// ── ProgressBar ────────────────────────────────────────────────────────────
//
// Slow-fill progress bar for admin operations whose duration is unpredictable
// (Gemini calls, scrape jobs, comp-lab runs). Replaces the rotating spinner
// that used to live in admin_dashboard.html / admin.css.
//
// Visual: a 4px navy bar over a cream track. CSS keyframe animates 0% → 70%
// over 30 seconds (eased), then a 1.5s opacity pulse holds at 70% until the
// caller signals completion.
//
// Usage:
//   const pb = ProgressBar.attach(containerEl);
//   pb.complete();   // fast-forward to 100% (300ms) then fade out
//   pb.error();      // turn red, then fade out
//   pb.destroy();    // hard-remove without animating
//
// ProgressBar.attach() accepts an Element. It appends a fresh DOM node and
// returns a handle. Multiple bars on the same container are allowed but the
// caller is responsible for not over-attaching — the helper does not dedupe.
//
// All styling lives in admin.css under the .pbar-* prefix.

(function (global) {
  'use strict';

  function _make(tag, className) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    return el;
  }

  function attach(container) {
    if (!container || !container.appendChild) {
      // Defensive: caller passed null. Return a no-op handle so the await/try
      // pattern at the call site still works.
      return { complete: () => {}, error: () => {}, destroy: () => {} };
    }

    const wrap = _make('div', 'pbar-wrap');
    const track = _make('div', 'pbar-track');
    const fill = _make('div', 'pbar-fill pbar-fill--filling');
    track.appendChild(fill);
    wrap.appendChild(track);
    container.appendChild(wrap);

    let state = 'filling'; // filling | done | errored | destroyed

    function _fadeOut(delay) {
      // Schedule fade after the requested settle delay. Removed once
      // the CSS transition ends.
      setTimeout(() => {
        if (state === 'destroyed') return;
        wrap.classList.add('pbar-wrap--fading');
        setTimeout(() => {
          if (state !== 'destroyed' && wrap.parentNode) {
            wrap.parentNode.removeChild(wrap);
          }
          state = 'destroyed';
        }, 450);
      }, delay);
    }

    function _freezeCurrentWidth() {
      // Pin the current visual width as an inline style so removing the
      // slow-fill animation class doesn't snap us back to 0%. getComputedStyle
      // resolves the keyframe-driven width even mid-animation.
      const cs = getComputedStyle(fill);
      const trackW = track.getBoundingClientRect().width || 1;
      const fillW = parseFloat(cs.width) || 0;
      const pct = Math.max(0, Math.min(100, (fillW / trackW) * 100));
      fill.style.width = pct.toFixed(2) + '%';
      return pct;
    }

    function complete() {
      if (state !== 'filling') return;
      state = 'done';
      _freezeCurrentWidth();
      // Drop the slow-fill / pulse animation and snap to 100% in 300ms via
      // a width transition (more reliable than a from-current keyframe).
      fill.classList.remove('pbar-fill--filling');
      fill.classList.add('pbar-fill--complete');
      // Force a reflow so the transition picks up the new target.
      // eslint-disable-next-line no-unused-expressions
      fill.offsetWidth;
      fill.style.width = '100%';
      _fadeOut(450); // hold at 100% for a beat, then fade
    }

    function error() {
      if (state !== 'filling') return;
      state = 'errored';
      _freezeCurrentWidth();
      fill.classList.remove('pbar-fill--filling');
      fill.classList.add('pbar-fill--error');
      _fadeOut(700); // hold red a bit longer so the admin sees it
    }

    function destroy() {
      if (state === 'destroyed') return;
      state = 'destroyed';
      if (wrap.parentNode) wrap.parentNode.removeChild(wrap);
    }

    return { complete, error, destroy };
  }

  global.ProgressBar = { attach };
})(typeof window !== 'undefined' ? window : this);
