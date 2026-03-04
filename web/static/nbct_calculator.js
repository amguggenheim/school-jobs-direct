/**
 * NBCT Value Calculator
 * Compare the value of National Board Certification across districts.
 * 2-step wizard: (1) Education + Experience + Districts  (2) Results
 */

let nbctData = {
  lane: '',
  experience: 0,
  districts: []
};

// ── Lane chip selection ──────────────────────────────────────────────────────
function nbctSelectLane(lane) {
  nbctData.lane = lane;
  document.querySelectorAll('#nbct-step-1 .chip-option').forEach(c => c.classList.remove('chip-selected'));
  document.querySelector(`#nbct-step-1 [data-value="${lane}"]`).classList.add('chip-selected');
  updateNBCTCalculateButton();
}

// ── Experience input ─────────────────────────────────────────────────────────
function initNBCTExperience() {
  const input = document.getElementById('nbct-experience');
  if (!input) return;
  input.addEventListener('input', function() {
    this.classList.remove('input-error');
    let val = parseInt(this.value);
    if (val > 40) { this.value = 40; val = 40; }
    nbctData.experience = val || 0;
    updateNBCTCalculateButton();
  });
}

// ── District checkbox handling ───────────────────────────────────────────────
function updateNBCTDistrictCount() {
  const selected = document.querySelectorAll('input[name="nbct-district"]:checked');
  const countEl = document.getElementById('nbct-district-count');
  const n = selected.length;
  nbctData.districts = Array.from(selected).map(cb => cb.value);

  if (n >= 1 && n <= 4) {
    countEl.textContent = n === 1 ? selected[0].value + ' selected' : `${n} districts selected`;
    countEl.style.color = '#3a5a78';
  } else if (n > 4) {
    countEl.textContent = `Too many selected (${n}/4) -- uncheck some`;
    countEl.style.color = '#e53e3e';
  } else {
    countEl.textContent = 'Select 1-4 districts';
    countEl.style.color = '#6b5c4d';
  }
  updateNBCTCalculateButton();
}

function updateNBCTCalculateButton() {
  const btn = document.getElementById('nbct-calculate-btn');
  if (!btn) return;
  const expInput = document.getElementById('nbct-experience');
  const exp = parseInt(expInput.value);
  const valid = nbctData.lane &&
                exp >= 0 && expInput.value !== '' &&
                nbctData.districts.length >= 1 &&
                nbctData.districts.length <= 4;
  btn.disabled = !valid;
}

// ── Calculate NBCT value ─────────────────────────────────────────────────────
async function calculateNBCT() {
  const expInput = document.getElementById('nbct-experience');
  if (!nbctData.lane) return;
  if (!expInput.value || parseInt(expInput.value) < 0) {
    expInput.classList.add('input-error');
    expInput.focus();
    return;
  }

  const experience = parseInt(expInput.value);
  const lane = nbctData.lane;
  const districts = nbctData.districts;
  const yearsRemaining = parseInt(document.getElementById('nbct-years-slider').value) || 25;

  const btn = document.getElementById('nbct-calculate-btn');
  btn.disabled = true;
  btn.textContent = 'Calculating...';

  try {
    const results = await Promise.all(districts.map(async district => {
      // Parallel: salary with NBCT, without NBCT, lifetime with, lifetime without
      const [withNBCT, withoutNBCT, lifetimeWith, lifetimeWithout] = await Promise.all([
        fetch('/api/calculate-salary', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ district, experience, lane, nbct: true })
        }).then(r => r.ok ? r.json() : null),

        fetch('/api/calculate-salary', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ district, experience, lane, nbct: false })
        }).then(r => r.ok ? r.json() : null),

        fetch('/api/calculate-lifetime-earnings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ district, experience, lane, nbct: true, years_remaining: yearsRemaining })
        }).then(r => r.ok ? r.json() : null),

        fetch('/api/calculate-lifetime-earnings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ district, experience, lane, nbct: false, years_remaining: yearsRemaining })
        }).then(r => r.ok ? r.json() : null)
      ]);

      if (!withNBCT || !withoutNBCT) return null;

      const annualGain = withNBCT.total_salary - withoutNBCT.total_salary;
      const lifetimeGain = (lifetimeWith && lifetimeWithout)
        ? lifetimeWith.lifetime_earnings - lifetimeWithout.lifetime_earnings
        : annualGain * yearsRemaining;

      return {
        district,
        annualGain,
        lifetimeGain,
        salaryWithNBCT: withNBCT.total_salary,
        salaryWithoutNBCT: withoutNBCT.total_salary,
        lane: withNBCT.lane,
        yearsRemaining
      };
    }));

    const valid = results.filter(r => r !== null);
    if (valid.length === 0) {
      alert('Unable to calculate NBCT value for the selected districts.');
      return;
    }

    // Save state for slider recalculation
    window.nbctCalcState = { districts, lane, experience };

    displayNBCTResults(valid);

    // Show results, hide step 1
    document.getElementById('nbct-step-1').style.display = 'none';
    document.getElementById('nbct-results').style.display = 'block';
  } catch (err) {
    console.error('NBCT calculation error:', err);
    alert('Error calculating NBCT value: ' + err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = 'Calculate NBCT Value';
  }
}

// ── Display results ──────────────────────────────────────────────────────────
function displayNBCTResults(results) {
  const container = document.getElementById('nbct-results-content');

  // Sort by annual gain descending
  const sorted = [...results].sort((a, b) => b.annualGain - a.annualGain);
  const best = sorted[0];
  const yearsRemaining = sorted[0].yearsRemaining;

  const laneLabels = {
    'BA': "Bachelor's", 'MA': "Master's", 'PhD': 'Doctorate (PhD)', 'EdD': 'Doctorate (EdD)'
  };

  let html = '';

  // Header card
  html += `
    <div style="background: #f9f9f8; border: 2px solid #c4b8a8; box-shadow: 0 4px 16px rgba(36,31,28,0.10); padding: clamp(20px, 5vw, 32px) clamp(16px, 5vw, 32px); border-radius: 10px; margin-bottom: 20px; text-align: center;">
      <div style="margin-bottom: 10px; font-family: 'Playfair Display', Georgia, serif; font-size: 1.35rem; font-weight: 700; color: #332e2a; letter-spacing: -0.01em;">One<span style="color: #3a5a78;">Board</span></div>
      <div style="font-size: clamp(1.1rem, 4vw, 1.35rem); font-weight: 700; margin-bottom: 4px; color: #332e2a;">NBCT Value Comparison</div>
      <div style="font-size: clamp(0.75rem, 2.5vw, 0.85rem); color: #8c7a64; line-height: 1.4;">${nbctData.experience} yrs experience &nbsp;&bull;&nbsp; ${laneLabels[nbctData.lane] || nbctData.lane} &nbsp;&bull;&nbsp; ${sorted.length} district${sorted.length > 1 ? 's' : ''}</div>
    </div>`;

  // Best district callout (only if multiple districts and best has a gain)
  if (sorted.length > 1 && best.annualGain > 0) {
    html += `
      <div style="background: #e8f2ec; border: 1px solid #7daa8e; border-radius: 10px; padding: 16px; text-align: center; margin-bottom: 20px;">
        <div style="font-size: 0.75rem; color: #3a6b4e; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Best NBCT Value</div>
        <div style="font-size: 1.1rem; font-weight: 700; color: #241f1c; margin-bottom: 2px;">${best.district}</div>
        <div style="font-size: 1.3rem; font-weight: 700; color: #241f1c;">+$${best.annualGain.toLocaleString()}/year</div>
        <div style="font-size: 0.8rem; color: #5a8c6a;">+$${best.lifetimeGain.toLocaleString()} over ${yearsRemaining} years</div>
      </div>`;
  }

  // Per-district cards
  sorted.forEach(r => {
    const hasGain = r.annualGain > 0;
    const cardBg = hasGain ? '#f9f9f8' : '#fffbeb';
    const cardBorder = hasGain ? '#c4b8a8' : '#f59e0b';
    const cardClass = hasGain ? '' : ' nbct-warning-card';

    html += `
      <div class="${cardClass}" style="background: ${cardBg}; border: 2px solid ${cardBorder}; border-radius: 10px; padding: 20px; margin-bottom: 12px; box-shadow: 0 2px 8px rgba(36,31,28,0.06);">
        <div style="font-size: 1rem; font-weight: 700; color: #241f1c; margin-bottom: 8px;">${r.district}</div>`;

    if (hasGain) {
      html += `
        <div class="roi-stat-grid" style="display: grid; grid-template-columns: 1fr 1fr; gap: 12px;">
          <div style="background: #e8f2ec; border: 1px solid #7daa8e; border-radius: 8px; padding: 12px; text-align: center;">
            <div style="font-size: 0.7rem; color: #3a6b4e; font-weight: 600; text-transform: uppercase; margin-bottom: 4px;">Annual NBCT Gain</div>
            <div style="font-size: 1.3rem; font-weight: 700; color: #241f1c;">+$${r.annualGain.toLocaleString()}</div>
            <div style="font-size: 0.75rem; color: #5a8c6a;">per year</div>
          </div>
          <div style="background: #e8f2ec; border: 1px solid #7daa8e; border-radius: 8px; padding: 12px; text-align: center;">
            <div style="font-size: 0.7rem; color: #3a6b4e; font-weight: 600; text-transform: uppercase; margin-bottom: 4px;">Lifetime NBCT Gain</div>
            <div style="font-size: 1.3rem; font-weight: 700; color: #241f1c;">+$${r.lifetimeGain.toLocaleString()}</div>
            <div style="font-size: 0.75rem; color: #5a8c6a;">over ${r.yearsRemaining} years</div>
          </div>
        </div>
        <div style="font-size: 0.8rem; color: #8c7a64; margin-top: 10px;">Salary: $${r.salaryWithoutNBCT.toLocaleString()} &rarr; $${r.salaryWithNBCT.toLocaleString()} with NBCT</div>`;
    } else {
      html += `
        <div style="background: #fef3c7; border: 1px solid #f59e0b; border-radius: 8px; padding: 12px 16px; display: flex; align-items: flex-start; gap: 10px;">
          <span style="font-size: 1.2rem; flex-shrink: 0; line-height: 1;">&#9888;</span>
          <div>
            <div style="font-weight: 600; color: #92400e; font-size: 0.9rem;">${r.district} does not currently offer an NBCT stipend bonus</div>
            <div style="font-size: 0.8rem; color: #b45309; margin-top: 4px;">Salary stays at $${r.salaryWithoutNBCT.toLocaleString()} regardless of NBCT status.</div>
          </div>
        </div>`;
    }

    html += `</div>`;
  });

  // Footer note
  html += `
    <div style="margin-top: 12px; font-size: 0.8rem; color: #8c7a64; text-align: center;">
      Based on 2025-26 salary schedules. Always confirm NBCT stipend availability with district HR.
    </div>
    <div style="text-align: center; padding: 12px 0 4px; font-size: 13px; color: #8c7a64; font-weight: 600;">
      oneboardk12.com
    </div>`;

  container.innerHTML = html;
}

// ── Career length slider recalculation ───────────────────────────────────────
async function updateNBCTYearsSlider(years) {
  const yrs = parseInt(years);
  const yrsEl = document.getElementById('nbct-years-value');
  if (yrsEl) yrsEl.textContent = `${yrs} years`;

  if (!window.nbctCalcState) return;
  const { districts, lane, experience } = window.nbctCalcState;

  const container = document.getElementById('nbct-results-content');
  if (container) container.innerHTML = '<p style="text-align:center;padding:40px;color:#666;">Recalculating...</p>';

  const results = await Promise.all(districts.map(async district => {
    const [withNBCT, withoutNBCT, lifetimeWith, lifetimeWithout] = await Promise.all([
      fetch('/api/calculate-salary', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ district, experience, lane, nbct: true })
      }).then(r => r.ok ? r.json() : null),

      fetch('/api/calculate-salary', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ district, experience, lane, nbct: false })
      }).then(r => r.ok ? r.json() : null),

      fetch('/api/calculate-lifetime-earnings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ district, experience, lane, nbct: true, years_remaining: yrs })
      }).then(r => r.ok ? r.json() : null),

      fetch('/api/calculate-lifetime-earnings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ district, experience, lane, nbct: false, years_remaining: yrs })
      }).then(r => r.ok ? r.json() : null)
    ]);

    if (!withNBCT || !withoutNBCT) return null;

    const annualGain = withNBCT.total_salary - withoutNBCT.total_salary;
    const lifetimeGain = (lifetimeWith && lifetimeWithout)
      ? lifetimeWith.lifetime_earnings - lifetimeWithout.lifetime_earnings
      : annualGain * yrs;

    return {
      district,
      annualGain,
      lifetimeGain,
      salaryWithNBCT: withNBCT.total_salary,
      salaryWithoutNBCT: withoutNBCT.total_salary,
      lane: withNBCT.lane,
      yearsRemaining: yrs
    };
  }));

  const valid = results.filter(r => r !== null);
  if (valid.length > 0) displayNBCTResults(valid);
}

// ── Reset ────────────────────────────────────────────────────────────────────
function resetNBCTCalculator() {
  window.nbctCalcState = null;
  nbctData = { lane: '', experience: 0, districts: [] };

  // Reset UI
  document.querySelectorAll('#nbct-step-1 .chip-option').forEach(c => c.classList.remove('chip-selected'));
  const expInput = document.getElementById('nbct-experience');
  if (expInput) expInput.value = '';

  document.querySelectorAll('input[name="nbct-district"]').forEach(cb => cb.checked = false);
  const countEl = document.getElementById('nbct-district-count');
  if (countEl) {
    countEl.textContent = 'Select 1-4 districts';
    countEl.style.color = '#6b5c4d';
  }

  const btn = document.getElementById('nbct-calculate-btn');
  if (btn) btn.disabled = true;

  const slider = document.getElementById('nbct-years-slider');
  if (slider) slider.value = 25;
  const yrsEl = document.getElementById('nbct-years-value');
  if (yrsEl) yrsEl.textContent = '25 years';

  // Show step 1, hide results
  document.getElementById('nbct-step-1').style.display = 'block';
  document.getElementById('nbct-results').style.display = 'none';

  window.scrollTo({ top: 0, behavior: 'smooth' });
}

// ── Init ─────────────────────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', initNBCTExperience);
