// Salary Calculator Wizard Logic

// ── Salary info tooltip (ℹ button) ──────────────────────────────────────────
const _SALARY_TOOLTIP_TEXT = '<strong>Total Salary vs. Base Salary</strong><br><br>'
  + 'Base Salary is what the district\'s schedule pays for your experience step and education lane.<br><br>'
  + 'Total Salary adds any credential stipends you selected — such as National Board Certification (NBCT), bilingual/EL, SpEd, or doctoral bonuses.<br><br>'
  + 'If no stipends apply, the two numbers are the same.';

function showSalaryInfoTooltip(event) {
  event.stopPropagation();
  let popup = document.getElementById('_salary-info-popup');
  if (!popup) {
    popup = document.createElement('div');
    popup.id = '_salary-info-popup';
    popup.style.cssText = [
      'position:fixed',
      'z-index:9999',
      'background:#332e2a',
      'color:#fff',
      'padding:16px 18px',
      'border-radius:10px',
      'font-size:13px',
      'line-height:1.6',
      'max-width:310px',
      'box-shadow:0 6px 24px rgba(36,31,28,0.35)',
      'display:none',
    ].join(';');
    document.body.appendChild(popup);
    document.addEventListener('click', () => { popup.style.display = 'none'; });
  }
  popup.innerHTML = _SALARY_TOOLTIP_TEXT;
  popup.style.display = 'block';
  // Position below (or above) the ℹ icon
  const r = event.target.getBoundingClientRect();
  let left = Math.max(8, Math.min(r.left, window.innerWidth - 326));
  let top = r.bottom + 8;
  if (top + 180 > window.innerHeight) top = r.top - 188;
  popup.style.left = left + 'px';
  popup.style.top = top + 'px';
}
// ────────────────────────────────────────────────────────────────────────────

// ── Longevity / incentives notes tooltip ────────────────────────────────────
function _buildNotesHtml(result) {
  const lines = [];

  const longevityText = result.longevity_notes || (result.longevity_bonuses && result.longevity_bonuses.length > 0
    ? result.longevity_bonuses.map(b => {
        const thresh = b.years_threshold ?? b.step ?? '?';
        const typ = b.type === 'percent' ? `${b.amount}%` : `$${Number(b.amount).toLocaleString()}`;
        const recur = b.recurring === false ? ' (one-time)' : '/yr';
        return `After ${thresh} yrs: +${typ}${recur}`;
      }).join('\n')
    : '');

  if (longevityText) {
    lines.push('<strong>Longevity Bonuses</strong>');
    lines.push('<span style="font-size:11px;opacity:0.75;">Based on years at this district — not included in salary above.</span>');
    lines.push(longevityText.replace(/\n/g, '<br>'));
  }

  if (result.further_incentives_notes && result.further_incentives_notes.trim()) {
    if (lines.length) lines.push('<hr style="border:none;border-top:1px solid rgba(255,255,255,0.2);margin:8px 0;">');
    lines.push('<strong>Further Incentives</strong>');
    lines.push('<span style="font-size:11px;opacity:0.75;">School-type / location bonuses — verify with district.</span>');
    lines.push(result.further_incentives_notes.trim().replace(/\n/g, '<br>'));
  }

  return lines.join('<br>');
}

function showNotesTooltip(event, html) {
  event.stopPropagation();
  let popup = document.getElementById('_notes-popup');
  if (!popup) {
    popup = document.createElement('div');
    popup.id = '_notes-popup';
    popup.style.cssText = [
      'position:fixed',
      'z-index:9999',
      'background:#332e2a',
      'color:#fff',
      'padding:14px 16px',
      'border-radius:10px',
      'font-size:13px',
      'line-height:1.6',
      'max-width:320px',
      'box-shadow:0 6px 24px rgba(36,31,28,0.35)',
      'display:none',
    ].join(';');
    document.body.appendChild(popup);
    document.addEventListener('click', () => { popup.style.display = 'none'; });
  }
  popup.innerHTML = html;
  popup.style.display = 'block';
  const r = event.target.getBoundingClientRect();
  let left = Math.max(8, Math.min(r.left, window.innerWidth - 336));
  let top = r.bottom + 8;
  if (top + 220 > window.innerHeight) top = r.top - 228;
  popup.style.left = left + 'px';
  popup.style.top = top + 'px';
}
// ────────────────────────────────────────────────────────────────────────────

let calculatorMode = 'single'; // 'single' or 'compare'
let wizardData = {
  district: '',
  experience: 0,
  lane: '',
  credits: null,
  nbct: false,
  bilingual: false,
  sped: false,
  hard_to_fill: false
};
let compareDistricts = [];

// Mode switching
function switchMode(mode) {
  calculatorMode = mode;

  // Update button styles and ARIA
  document.getElementById('mode-single').classList.toggle('mode-active', mode === 'single');
  document.getElementById('mode-compare').classList.toggle('mode-active', mode === 'compare');
  document.getElementById('mode-single').setAttribute('aria-checked', mode === 'single' ? 'true' : 'false');
  document.getElementById('mode-compare').setAttribute('aria-checked', mode === 'compare' ? 'true' : 'false');
  document.getElementById('mode-single').style.background = mode === 'single' ? 'white' : 'transparent';
  document.getElementById('mode-single').style.boxShadow = mode === 'single' ? '0 1px 3px rgba(0,0,0,0.1)' : 'none';
  document.getElementById('mode-compare').style.background = mode === 'compare' ? 'white' : 'transparent';
  document.getElementById('mode-compare').style.boxShadow = mode === 'compare' ? '0 1px 3px rgba(0,0,0,0.1)' : 'none';

  // Toggle district selection UI
  document.getElementById('single-district-select').style.display = mode === 'single' ? 'block' : 'none';
  document.getElementById('compare-district-select').style.display = mode === 'compare' ? 'block' : 'none';

  // Update step title
  document.getElementById('step1-title').textContent = mode === 'single'
    ? 'Select District'
    : 'Select Districts to Compare';

  // Reset wizard to step 1
  document.querySelectorAll('#salary-calculator-section .wizard-step').forEach(step => step.style.display = 'none');
  document.getElementById('step-1').style.display = 'block';

  // Reset and update button state
  if (mode === 'single') {
    updateSingleDistrictButton();
  } else {
    updateCompareButton();
  }
}

// Update compare button based on selections
function updateCompareButton() {
  const checkboxes = document.querySelectorAll('input[name="compare-district"]:checked');
  compareDistricts = Array.from(checkboxes).map(cb => cb.value);
  const count = compareDistricts.length;

  document.getElementById('compare-district-count').textContent =
    count === 0 ? 'Select at least 2 districts' :
    count === 1 ? 'Select at least 1 more district' :
    count > 4 ? `Too many selected (${count}/4) - uncheck some` :
    `${count} districts selected`;

  document.getElementById('step1-next').disabled = count < 2 || count > 4;
}

function updateSingleDistrictButton() {
  const selected = document.getElementById('calc-district').value;
  document.getElementById('step1-next').disabled = !selected;
}

// District selection
document.getElementById('calc-district').addEventListener('change', function(e) {
  wizardData.district = e.target.value;
  if (calculatorMode === 'single') {
    document.getElementById('step1-next').disabled = !e.target.value;
  }
});

// Experience input
document.getElementById('calc-experience').addEventListener('input', function(e) {
  let experience = parseInt(e.target.value) || 0;

  // Clear validation error on typing
  e.target.classList.remove('input-error');

  // Hard cap at 40 years
  if (experience > 40) {
    e.target.value = 40;
    experience = 40;
  }

  wizardData.experience = experience;
  document.getElementById('step2-next').disabled = !e.target.value || e.target.value < 0;
});

// Enter key handling
document.getElementById('calc-experience').addEventListener('keypress', function(e) {
  if (e.key === 'Enter' && !document.getElementById('step2-next').disabled) {
    e.preventDefault();
    nextStep(3);
  }
});

// Education lane / degree selection
function selectLane(degree) {
  wizardData.lane = degree;
  wizardData.credits = null;

  document.querySelectorAll('.chip-option').forEach(chip => chip.classList.remove('chip-selected'));
  document.querySelector(`[data-value="${degree}"]`).classList.add('chip-selected');
  document.getElementById('calc-lane').value = degree;
  document.getElementById('step3-next').disabled = false;

  const showSlider = degree === 'BA' || degree === 'MA';
  const sliderSection = document.getElementById('credits-slider-section');
  sliderSection.style.display = showSlider ? 'block' : 'none';
  if (showSlider) {
    document.getElementById('credits-slider').value = 0;
    wizardData.credits = 0;
    _updateCreditsDisplay(degree, 0);
  }
}

function updateCredits(value) {
  const credits = parseInt(value);
  wizardData.credits = credits;
  document.getElementById('credits-slider').setAttribute('aria-valuenow', credits);
  _updateCreditsDisplay(wizardData.lane, credits);
}

function _updateCreditsDisplay(degree, credits) {
  document.getElementById('credits-display').textContent = credits === 0 ? '0' : credits;
  document.getElementById('credits-hint').textContent = credits === 0
    ? `${degree} base lane — no additional credits`
    : `${degree} + ${credits} credits — we'll find the best matching column per district`;
}

// Wizard navigation
function nextStep(stepNum) {
  // Validate experience on step 2 → 3 advancement
  if (stepNum === 3) {
    const expInput = document.getElementById('calc-experience');
    if (!expInput.value || parseInt(expInput.value) < 0) {
      expInput.classList.add('input-error');
      expInput.focus();
      return;
    }
  }

  document.querySelectorAll('#salary-calculator-section .wizard-step').forEach(step => step.style.display = 'none');
  document.getElementById(`step-${stepNum}`).style.display = 'block';

  // Show experience hint if applicable
  if (stepNum === 2 && wizardData.district) {
    fetchMaxExperience(wizardData.district);
  }
}

function prevStep(stepNum) {
  document.querySelectorAll('#salary-calculator-section .wizard-step').forEach(step => step.style.display = 'none');
  document.getElementById(`step-${stepNum}`).style.display = 'block';
}

function resetCalculator() {
  wizardData = { district: '', experience: 0, lane: '', nbct: false, bilingual: false, sped: false, hard_to_fill: false };
  comparisonResults = [];
  window.shareCardData = null;
  document.getElementById('calc-district').value = '';
  document.getElementById('calc-experience').value = '';
  document.getElementById('calc-lane').value = '';
  document.getElementById('cert-nbct').checked = false;
  const bilingualEl = document.getElementById('cert-bilingual');
  if (bilingualEl) bilingualEl.checked = false;
  const spedEl = document.getElementById('cert-sped');
  if (spedEl) spedEl.checked = false;
  const htfEl = document.getElementById('cert-hard-to-fill');
  if (htfEl) htfEl.checked = false;
  document.querySelectorAll('.chip-option').forEach(chip => chip.classList.remove('chip-selected'));
  document.getElementById('step1-next').disabled = true;
  document.getElementById('step2-next').disabled = true;
  document.getElementById('step3-next').disabled = true;

  nextStep(1);
}

async function fetchMaxExperience(district) {
  try {
    const resp = await fetch(`/api/salary-rules/${encodeURIComponent(district)}`);
    if (resp.ok) {
      const data = await resp.json();
      const maxExp = data.max_entry_experience;
      if (maxExp) {
        document.getElementById('experience-hint').innerHTML =
          `<strong>Note:</strong> ${district} allows a maximum of ${maxExp} years of experience credit for new hires.`;
        document.getElementById('experience-hint').style.display = 'block';
      }
    }
  } catch (err) {
    console.error('Failed to fetch max experience:', err);
  }
}

async function calculateSalary() {
  wizardData.nbct = document.getElementById('cert-nbct').checked;
  wizardData.bilingual = document.getElementById('cert-bilingual')?.checked || false;
  wizardData.sped = document.getElementById('cert-sped')?.checked || false;
  wizardData.hard_to_fill = document.getElementById('cert-hard-to-fill')?.checked || false;

  if (calculatorMode === 'compare') {
    await calculateComparison();
    return;
  }

  try {
    const resp = await fetch('/api/calculate-salary', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(wizardData)
    });

    if (!resp.ok) {
      throw new Error('Calculation failed');
    }

    const result = await resp.json();
    displayResults(result);
  } catch (err) {
    console.error('Calculate error:', err);
    alert('Unable to calculate salary. Please try again.');
  }
}

async function calculateComparison() {
  const nbct = document.getElementById('cert-nbct').checked;
  const bilingual = document.getElementById('cert-bilingual')?.checked || false;
  const sped = document.getElementById('cert-sped')?.checked || false;
  const hard_to_fill = document.getElementById('cert-hard-to-fill')?.checked || false;
  const experience = wizardData.experience;
  const lane = wizardData.lane;

  try {
    // Calculate for each selected district
    const promises = compareDistricts.map(async district => {
      try {
        const response = await fetch('/api/calculate-salary', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ district, experience, lane, nbct, bilingual, sped, hard_to_fill, credits: wizardData.credits })
        });

        if (!response.ok) {
          const errorText = await response.text();
          console.error(`Failed to calculate for ${district}:`, response.status, errorText);
          return null;
        }

        return await response.json();
      } catch (err) {
        console.error(`Error calculating for ${district}:`, err);
        return null;
      }
    });

    const results = await Promise.all(promises);
    const validResults = results.filter(r => r !== null);
    const failedDistricts = compareDistricts.filter((_, i) => results[i] === null);

    if (validResults.length === 0) {
      const names = failedDistricts.join(', ');
      alert(`No salary data found for the selected districts (${names}). Salary schedules may not yet be available for these districts.`);
      return;
    }

    if (validResults.length < 2) {
      const names = failedDistricts.join(', ');
      alert(`Salary data is missing for: ${names}. Need at least 2 districts to compare.`);
      return;
    }

    if (failedDistricts.length > 0) {
      console.warn('Some districts had no salary data:', failedDistricts);
    }

    await displayComparisonResults(validResults);
  } catch (err) {
    console.error('Comparison error:', err);
    alert('Unable to calculate comparison. Please try again.');
  }
}

function displayResults(result) {
  const resultsDiv = document.getElementById('salary-results');

  let html = `
    <div style="background: #f9f9f8; border: 2px solid #c4b8a8; box-shadow: 0 4px 16px rgba(36,31,28,0.10); padding: clamp(20px, 4vw, 32px); border-radius: 10px; margin-bottom: 20px; text-align: center;">
      <div style="margin-bottom: 10px; font-family: 'Playfair Display', Georgia, serif; font-size: 1.35rem; font-weight: 700; color: #332e2a; letter-spacing: -0.01em;">One<span style="color: #3a5a78;">Board</span></div>
      <div style="font-size: clamp(12px, 3vw, 14px); color: #8c7a64; margin-bottom: 6px; word-break: break-word;">${result.district}</div>
      <div style="font-size: clamp(28px, 9vw, 44px); font-weight: 700; margin-bottom: 2px; line-height: 1.1; color: #332e2a;">$${result.total_salary.toLocaleString()}</div>
    </div>

    <div style="background: #f5f0eb; padding: 20px; border-radius: 8px; margin-bottom: 24px;">
      <h4 style="margin: 0 0 16px; color: #44403c;">Breakdown</h4>
      <table style="width: 100%; border-collapse: collapse;">
        <tr style="border-bottom: 1px solid #d6cbbf;">
          <td style="padding: 12px 0; color: #56493c;">Base Salary</td>
          <td style="padding: 12px 0; text-align: right; font-weight: 600;">$${result.base_salary.toLocaleString()}</td>
        </tr>
        <tr style="border-bottom: 1px solid #d6cbbf;">
          <td style="padding: 12px 0; color: #56493c;">Experience Step${result.notes ? ` <span onclick="showNotesTooltip(event, ${JSON.stringify(result.notes).replace(/"/g, '&quot;')})" style="cursor:pointer;color:#8c7a64;font-size:12px;user-select:none;" title="Placement note">ℹ</span>` : ''}</td>
          <td style="padding: 12px 0; text-align: right;">${result.credited_experience} years</td>
        </tr>
        <tr style="border-bottom: 1px solid #d6cbbf;">
          <td style="padding: 12px 0; color: #56493c;">Education Lane</td>
          <td style="padding: 12px 0; text-align: right;">${result.lane}</td>
        </tr>
  `;

  if (result.stipends && result.stipends.length > 0) {
    result.stipends.forEach(stipend => {
      html += `
        <tr style="border-bottom: 1px solid #d6cbbf;">
          <td style="padding: 12px 0; color: #56493c;">${stipend.name}</td>
          <td style="padding: 12px 0; text-align: right; color: #332e2a;">+$${stipend.amount.toLocaleString()}</td>
        </tr>
      `;
    });
  }

  html += `
      </table>
    </div>
  `;

  if (result.signon_bonuses && result.signon_bonuses.length > 0) {
    const signonTotal = result.signon_bonuses.reduce((sum, b) => sum + b.amount, 0);
    html += `
      <div style="background: #fff8f0; border: 1px solid #fbd38d; border-radius: 8px; padding: 16px; margin-bottom: 24px;">
        <div style="font-size: 13px; font-weight: 700; color: #744210; margin-bottom: 4px; text-transform: uppercase; letter-spacing: 0.5px;">⭐ Sign-On Bonuses (one-time)</div>
        <div style="font-size: 12px; color: #92400e; margin-bottom: 12px;">Not included in annual salary above — paid once at hire</div>
    `;
    result.signon_bonuses.forEach(bonus => {
      html += `
        <div style="display: flex; justify-content: space-between; padding: 6px 0; border-bottom: 1px solid #fde68a;">
          <span style="color: #744210; font-size: 14px;">${bonus.name}</span>
          <span style="font-weight: 700; color: #744210; font-size: 14px;">$${bonus.amount.toLocaleString()}</span>
        </div>
      `;
    });
    if (result.signon_bonuses.length > 1) {
      html += `
        <div style="display: flex; justify-content: space-between; padding: 8px 0 0; font-weight: 700; color: #744210; font-size: 15px;">
          <span>Total Sign-On</span><span>$${signonTotal.toLocaleString()}</span>
        </div>
      `;
    }
    html += `</div>`;
  }

  const longevityText = (result.longevity_notes || '').trim() || (result.longevity_bonuses && result.longevity_bonuses.length > 0
    ? result.longevity_bonuses.map(b => {
        const thresh = b.years_threshold ?? b.step ?? '?';
        const typ = b.type === 'percent' ? `${b.amount}%` : `$${Number(b.amount).toLocaleString()}`;
        const recur = b.recurring === false ? ' (one-time)' : '/yr';
        return `After ${thresh} yrs: +${typ}${recur}`;
      }).join('\n')
    : '');
  if (longevityText) {
    html += `
      <details style="background:#f5f0eb;border:1px solid #d6cbbf;border-radius:8px;margin-bottom:16px;">
        <summary style="padding:10px 14px;font-size:13px;font-weight:600;color:#56493c;cursor:pointer;list-style:none;display:flex;align-items:center;gap:6px;">
          Longevity Bonuses
          <span style="margin-left:auto;font-size:11px;font-weight:400;color:#8c7a64;">not included in salary above</span>
        </summary>
        <div style="padding:0 14px 12px;">
          <div style="font-size:12px;color:#6b5c4d;margin-bottom:6px;">Based on years at this district specifically.</div>
          <div style="font-size:13px;color:#56493c;line-height:1.6;white-space:pre-line;">${longevityText}</div>
        </div>
      </details>
    `;
  }

  if (result.further_incentives_notes && result.further_incentives_notes.trim()) {
    html += `
      <details style="background:#f5f0eb;border:1px solid #d6cbbf;border-radius:8px;margin-bottom:16px;">
        <summary style="padding:10px 14px;font-size:13px;font-weight:600;color:#56493c;cursor:pointer;list-style:none;display:flex;align-items:center;gap:6px;">
          Further Incentives
          <span style="margin-left:auto;font-size:11px;font-weight:400;color:#8c7a64;">school-type / location bonuses — verify with district</span>
        </summary>
        <div style="padding:0 14px 12px;">
          <div style="font-size:13px;color:#56493c;line-height:1.6;white-space:pre-line;">${result.further_incentives_notes.trim()}</div>
        </div>
      </details>
    `;
  }

  html += `
    <div style="font-size: 13px; color: #6b5c4d; font-style: italic;">
      Based on the ${result.school_year} salary schedule. Always verify with the district's HR department.
    </div>
  `;

  resultsDiv.innerHTML = html;
  nextStep('results');
}

// Store comparison results globally for recalculation
let comparisonResults = [];

async function displayComparisonResults(results) {
  // Store for recalculation
  comparisonResults = results;

  const resultsDiv = document.getElementById('salary-results');

  // Sort by total salary descending
  results.sort((a, b) => b.total_salary - a.total_salary);

  const highest = results[0].total_salary;
  const lowest = results[results.length - 1].total_salary;

  // Lane display mapping
  const laneDisplay = {
    'BA': 'Bachelor\'s',
    'BA+15': 'BA + 15 credits',
    'BA+30': 'BA + 30 credits',
    'BA+45': 'BA + 45 credits',
    'BA+60': 'BA + 60 credits',
    'BA+90': 'BA + 90 credits',
    'MA': 'Master\'s',
    'MA+15': 'MA + 15 credits',
    'MA+30': 'MA + 30 credits',
    'MA+45': 'MA + 45 credits',
    'MA+60': 'MA + 60 credits',
    'MA+90': 'MA + 90 credits',
    'PhD': 'Doctorate'
  };

  let html = `
    <div style="display: flex; flex-direction: column; gap: 28px; max-width: 100%; overflow: hidden; box-sizing: border-box;">
    <!-- Screenshot-worthy comparison card -->
    <div style="background: #f9f9f8; border-radius: 12px; overflow: hidden; border: 2px solid #c4b8a8; box-shadow: 0 4px 16px rgba(36,31,28,0.10); box-sizing: border-box; max-width: 100%;">
      <!-- OneBoard branded header -->
      <div style="background: #f9f9f8; padding: clamp(10px, 3vw, 18px); text-align: center; border-bottom: 1px solid #ddd5c8; box-sizing: border-box;">
        <div style="margin-bottom: 4px; font-family: 'Playfair Display', Georgia, serif; font-size: 1.1rem; font-weight: 700; color: #332e2a; letter-spacing: -0.01em;">One<span style="color: #3a5a78;">Board</span></div>
        <div style="font-size: clamp(17px, 4.5vw, 24px); font-weight: 800; letter-spacing: -0.5px; margin-bottom: 3px; color: #241f1c;">Salary Comparison</div>
        <div style="font-size: clamp(11px, 2.5vw, 13px); font-weight: 500; color: #8c7a64; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${wizardData.experience} yrs experience &nbsp;•&nbsp; ${laneDisplay[wizardData.lane] || wizardData.lane}</div>

        <div class="salary-summary-grid" style="display: grid; grid-template-columns: 1fr 1fr; gap: clamp(6px, 2vw, 12px); margin-top: 10px;">
          <div style="background: #e8f2ec; border: 1px solid #7daa8e; padding: clamp(6px, 2vw, 12px); border-radius: 8px; box-sizing: border-box;">
            <div style="font-size: 10px; color: #3a6b4e; margin-bottom: 3px; text-transform: uppercase; letter-spacing: 0.5px; font-weight: 600;">Highest</div>
            <div style="font-size: clamp(14px, 4.5vw, 20px); font-weight: 700; margin-bottom: 2px; color: #241f1c;">$${highest.toLocaleString()}</div>
            <div style="font-size: 12px; color: #5a8c6a; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${results[0].district}</div>
          </div>
          <div style="background: #f5f0eb; border: 1px solid #ddd5c8; padding: clamp(6px, 2vw, 12px); border-radius: 8px; box-sizing: border-box;">
            <div style="font-size: 10px; color: #b0a492; margin-bottom: 3px; text-transform: uppercase; letter-spacing: 0.5px; font-weight: 600;">Lowest</div>
            <div style="font-size: clamp(14px, 4.5vw, 20px); font-weight: 700; margin-bottom: 2px; color: #8c7a64;">$${lowest.toLocaleString()}</div>
            <div style="font-size: 12px; color: #a89880; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${results[results.length - 1].district}</div>
          </div>
        </div>
      </div>

    <div class="comparison-grid" style="background: #faf8f5; border-radius: 8px; overflow: hidden;">
      <!-- Header row (hidden on mobile via CSS) -->
      <div class="cg-header">
        <div>District</div>
        <div style="text-align: right; white-space: nowrap;">Total Salary <span onclick="showSalaryInfoTooltip(event)" style="cursor:pointer;opacity:0.75;font-size:13px;user-select:none;">ℹ</span></div>
        <div style="text-align: right;">Base Salary <span onclick="showSalaryInfoTooltip(event)" style="cursor:pointer;opacity:0.75;font-size:13px;user-select:none;">ℹ</span></div>
        <div style="text-align: center;">Exp.</div>
        <div style="text-align: center;">Lane</div>
      </div>
  `;

  results.forEach((result, index) => {
    const isHighest = result.total_salary === highest;
    const isLowest = result.total_salary === lowest;
    const bgColor = isHighest ? '#d9ede1' : index % 2 === 1 ? '#f5f2ee' : '#faf8f5';
    html += `
      <div class="cg-row" style="background: ${bgColor}; border-bottom: 1px solid #c4b8a8;">
        <div class="cg-district">
          ${result.district}
          ${isHighest ? '<span style="color: #3a6b4e; font-size: 11px; margin-left: 6px; font-weight: 600;">Highest</span>' : ''}
          ${isLowest && results.length > 2 ? '<span style="color: #8c7a64; font-size: 11px; margin-left: 6px; font-weight: 600;">Lowest</span>' : ''}
          ${result.signon_bonuses && result.signon_bonuses.length > 0
            ? `<div style="font-size: 11px; color: #d97706; margin-top: 2px;">⭐ ${result.signon_bonuses.map(b => `$${b.amount.toLocaleString()} ${b.name}`).join(' · ')} (one-time)</div>`
            : ''}
          <div class="cg-mobile-detail" style="font-size: 12px; font-weight: 400; margin-top: 4px; color: #6b5c4d;">
            ${result.credited_experience} yrs • ${result.lane}
          </div>
        </div>
        <div class="cg-salary">
          $${result.total_salary.toLocaleString()}
          ${result.stipends && result.stipends.length > 0
            ? `<div style="font-size: 11px; font-weight: 400; color: #6b5c4d; margin-top: 2px; line-height: 1.4;">${result.stipends.map(s => `+$${s.amount.toLocaleString()} ${s.name}`).join('<br>')}</div>`
            : ''}
          <div class="cg-mobile-detail" style="font-size: 12px; font-weight: 400; margin-top: 3px; color: #6b5c4d;">
            Base: $${result.base_salary.toLocaleString()}
          </div>
        </div>
        <div class="cg-base cg-desktop-only" style="text-align: right; color: #6b5c4d; font-size: 14px;">
          $${result.base_salary.toLocaleString()}
        </div>
        <div class="cg-exp cg-desktop-only" style="text-align: center; color: #6b5c4d; font-size: 14px;">
          ${result.credited_experience} yrs${result.notes ? ` <span onclick="showNotesTooltip(event, ${JSON.stringify(result.notes).replace(/"/g, '&quot;')})" style="cursor:pointer;color:#8c7a64;font-size:11px;user-select:none;" title="Placement note">ℹ</span>` : ''}
        </div>
        <div class="cg-lane cg-desktop-only" style="text-align: center; color: #6b5c4d; font-size: 14px;">
          ${result.lane}
        </div>
      </div>
    `;

  });

  // Longevity section
  const districtsWithLongevity = results.filter(r =>
    (r.longevity_notes && r.longevity_notes.trim()) || (r.longevity_bonuses && r.longevity_bonuses.length > 0)
  );
  let longevitySection = '';
  if (districtsWithLongevity.length > 0) {
    const longevityRows = results.filter(r => {
      const text = r.longevity_notes || (r.longevity_bonuses && r.longevity_bonuses.length > 0
        ? r.longevity_bonuses.map(b => {
            const thresh = b.years_threshold ?? b.step ?? '?';
            const typ = b.type === 'percent' ? `${b.amount}%` : `$${Number(b.amount).toLocaleString()}`;
            const recur = b.recurring === false ? ' (one-time)' : '/yr';
            return `After ${thresh} yrs: +${typ}${recur}`;
          }).join(' · ')
        : '');
      return !!text;
    }).map(r => {
      const text = r.longevity_notes || r.longevity_bonuses.map(b => {
        const thresh = b.years_threshold ?? b.step ?? '?';
        const typ = b.type === 'percent' ? `${b.amount}%` : `$${Number(b.amount).toLocaleString()}`;
        const recur = b.recurring === false ? ' (one-time)' : '/yr';
        return `After ${thresh} yrs: +${typ}${recur}`;
      }).join(' · ');
      return `<tr><td style="padding:8px 12px;font-weight:600;font-size:13px;color:#56493c;border-bottom:1px solid #d6cbbf;">${r.district}</td><td style="padding:8px 12px;font-size:13px;color:#56493c;white-space:pre-line;border-bottom:1px solid #d6cbbf;">${text}</td></tr>`;
    }).join('');
    longevitySection = `
      <div style="background:#f9f9f8;border:2px solid #c4b8a8;border-radius:10px;overflow:hidden;box-shadow:0 4px 16px rgba(36,31,28,0.10);box-sizing:border-box;max-width:100%;">
        <details>
          <summary style="padding:12px 16px;font-size:13px;font-weight:600;color:#56493c;cursor:pointer;list-style:none;display:flex;align-items:center;gap:6px;">
            Longevity Bonuses
            <span style="margin-left:auto;font-size:11px;font-weight:400;color:#8c7a64;">not included in salary figures above</span>
          </summary>
          <div style="padding:0 16px 14px;border-top:1px solid #d6cbbf;">
            <div style="font-size:11px;color:#6b5c4d;margin:10px 0;">Based on years at that specific district.</div>
            <table style="width:100%;border-collapse:collapse;">
              <thead><tr style="background:#f5f0eb;"><th style="padding:6px 12px;text-align:left;font-size:11px;font-weight:700;color:#56493c;text-transform:uppercase;letter-spacing:.4px;">District</th><th style="padding:6px 12px;text-align:left;font-size:11px;font-weight:700;color:#56493c;text-transform:uppercase;letter-spacing:.4px;">Longevity Bonuses</th></tr></thead>
              <tbody>${longevityRows}</tbody>
            </table>
          </div>
        </details>
      </div>`;
  }

  // Further incentives section
  const districtsWithFI = results.filter(r => r.further_incentives_notes && r.further_incentives_notes.trim());
  let furtherIncentivesSection = '';
  if (districtsWithFI.length > 0) {
    const fiRows = districtsWithFI.map(r =>
      `<tr><td style="padding:8px 12px;font-weight:600;font-size:13px;color:#56493c;border-bottom:1px solid #d6cbbf;">${r.district}</td><td style="padding:8px 12px;font-size:13px;color:#56493c;white-space:pre-line;border-bottom:1px solid #d6cbbf;">${r.further_incentives_notes.trim()}</td></tr>`
    ).join('');
    furtherIncentivesSection = `
      <div style="background:#f9f9f8;border:2px solid #c4b8a8;border-radius:10px;overflow:hidden;box-shadow:0 4px 16px rgba(36,31,28,0.10);box-sizing:border-box;max-width:100%;">
        <details>
          <summary style="padding:12px 16px;font-size:13px;font-weight:600;color:#56493c;cursor:pointer;list-style:none;display:flex;align-items:center;gap:6px;">
            Further Incentives
            <span style="margin-left:auto;font-size:11px;font-weight:400;color:#8c7a64;">school-type / location bonuses — verify with district</span>
          </summary>
          <div style="padding:0 16px 14px;border-top:1px solid #d6cbbf;">
            <table style="width:100%;border-collapse:collapse;">
              <thead><tr style="background:#f5f0eb;"><th style="padding:6px 12px;text-align:left;font-size:11px;font-weight:700;color:#56493c;text-transform:uppercase;letter-spacing:.4px;">District</th><th style="padding:6px 12px;text-align:left;font-size:11px;font-weight:700;color:#56493c;text-transform:uppercase;letter-spacing:.4px;">Further Incentives</th></tr></thead>
              <tbody>${fiRows}</tbody>
            </table>
          </div>
        </details>
      </div>`;
  }

  html += `
    </div>

      <!-- OneBoard footer -->
      <div style="padding: 14px 24px; background: #f9f9f8; text-align: center; border-top: 1px solid #ddd5c8;">
        <div style="font-size: 12px; color: #8c7a64; font-style: italic;">
          Based on 2025-2026 salary schedules. Verify with district HR.
        </div>
        <div style="font-size: 13px; color: #9c8870; font-weight: 600; margin-top: 4px;">
          oneboardk12.com
        </div>
      </div>
    </div>

    ${longevitySection}
    ${furtherIncentivesSection}

    <!-- Lifetime earnings difference (separate box) -->
    <div style="background: #f9f9f8; border: 2px solid #c4b8a8; border-radius: 10px; padding: 24px; text-align: center; box-shadow: 0 4px 16px rgba(36,31,28,0.10); box-sizing: border-box; max-width: 100%;">
      <div style="font-size: 14px; color: #9c8870; text-transform: uppercase; letter-spacing: 1px; font-weight: 600; margin-bottom: 8px;">Lifetime Earnings Difference</div>
      <div id="lifetime-diff-districts" style="font-size: 13px; color: #6b5c4d; margin-bottom: 6px;"></div>
      <div id="lifetime-diff-amount" style="font-size: clamp(26px, 6vw, 36px); font-weight: 700; color: #332e2a;"></div>
      <div id="lifetime-diff-context" style="font-size: 13px; color: #8c7a64; margin-top: 4px;"></div>
    </div>
    </div>
  `;

  resultsDiv.innerHTML = html;

  // Force-clamp width on mobile to prevent overflow
  if (window.innerWidth < 900) {
    resultsDiv.style.overflow = 'hidden';
    resultsDiv.style.maxWidth = '100%';
    resultsDiv.style.width = '100%';
  }

  // Populate share card data and show share section
  await populateShareCardData(results);

  nextStep('results');
}

/**
 * Populate share card data and show share UI
 */
async function populateShareCardData(results) {
  const highest = results[0];
  const lowest = results[results.length - 1];

  // Get credentials for display
  const laneDisplay = {
    'BA': 'Bachelor\'s',
    'BA+15': 'BA + 15 credits',
    'BA+30': 'BA + 30 credits',
    'BA+45': 'BA + 45 credits',
    'BA+60': 'BA + 60 credits',
    'BA+90': 'BA + 90 credits',
    'MA': 'Master\'s',
    'MA+15': 'MA + 15 credits',
    'MA+30': 'MA + 30 credits',
    'MA+45': 'MA + 45 credits',
    'MA+60': 'MA + 60 credits',
    'MA+90': 'MA + 90 credits',
    'PhD': 'Doctorate'
  };

  const certLabels = [wizardData.nbct ? 'NBCT' : null, wizardData.bilingual ? 'Bilingual' : null].filter(Boolean).join(', ');
  const credentials = `${laneDisplay[wizardData.lane] || wizardData.lane}, ${wizardData.experience} years${certLabels ? ', ' + certLabels : ''}`;

  // Determine region (Colorado or Chicago)
  const region = results[0].district.includes('Township') || results[0].district.includes('HSD')
    ? 'Chicago Metro'
    : 'Colorado';

  // Calculate lifetime earnings with step increases (default 20 years, updated by slider)
  const years = window.currentYears || 20;
  const annualDiff = highest.total_salary - lowest.total_salary;

  // Fetch actual lifetime earnings for both districts
  let lifetimeDiff = annualDiff * years; // Fallback to simple calculation
  try {
    const [highestLifetime, lowestLifetime] = await Promise.all([
      fetch('/api/calculate-lifetime-earnings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          district: highest.district,
          experience: wizardData.experience,
          lane: wizardData.lane,
          years_remaining: years,
          nbct: wizardData.nbct || false,
          bilingual: wizardData.bilingual || false,
          sped: wizardData.sped || false,
          hard_to_fill: wizardData.hard_to_fill || false
        })
      }).then(r => r.ok ? r.json() : null),

      fetch('/api/calculate-lifetime-earnings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          district: lowest.district,
          experience: wizardData.experience,
          lane: wizardData.lane,
          years_remaining: years,
          nbct: wizardData.nbct || false,
          bilingual: wizardData.bilingual || false,
          sped: wizardData.sped || false,
          hard_to_fill: wizardData.hard_to_fill || false
        })
      }).then(r => r.ok ? r.json() : null)
    ]);

    if (highestLifetime && lowestLifetime) {
      lifetimeDiff = highestLifetime.lifetime_earnings - lowestLifetime.lifetime_earnings;
    }
  } catch (err) {
    console.error('Failed to fetch lifetime earnings, using simple calculation:', err);
  }

  // Set global share data
  window.shareCardData = {
    region: region,
    credentials: credentials,
    highest: {
      district: highest.district,
      annual: highest.total_salary
    },
    lowest: {
      district: lowest.district,
      annual: lowest.total_salary
    },
    difference: lifetimeDiff,
    annualDifference: annualDiff
  };

  // Initialize lifetime difference display
  const lifetimeAmountEl = document.getElementById('lifetime-diff-amount');
  const lifetimeContextEl = document.getElementById('lifetime-diff-context');
  const lifetimeDistrictsEl = document.getElementById('lifetime-diff-districts');

  // Handle negative differences (when "lowest" current salary ends up paying more lifetime)
  const absLifetimeDiff = Math.abs(lifetimeDiff);
  const higherDistrict = lifetimeDiff >= 0 ? highest.district : lowest.district;
  const lowerDistrict = lifetimeDiff >= 0 ? lowest.district : highest.district;

  if (lifetimeDistrictsEl) {
    lifetimeDistrictsEl.textContent = `${higherDistrict} pays more in lifetime earnings than ${lowerDistrict} by:`;
  }
  if (lifetimeAmountEl) {
    lifetimeAmountEl.textContent = `$${absLifetimeDiff.toLocaleString()}`;
  }
  if (lifetimeContextEl) {
    lifetimeContextEl.textContent = `over ${years} years`;
  }

}

/**
 * Recalculate comparison when slider changes
 */
async function recalculateComparison() {
  if (comparisonResults.length > 0 && window.shareCardData) {
    const years = window.currentYears || 20;

    // Recalculate with proper step increases
    const lifetimeAmountEl = document.getElementById('lifetime-diff-amount');
    const lifetimeContextEl = document.getElementById('lifetime-diff-context');

    // Show loading state
    if (lifetimeAmountEl) {
      lifetimeAmountEl.textContent = 'Calculating...';
    }

    try {
      const [highestLifetime, lowestLifetime] = await Promise.all([
        fetch('/api/calculate-lifetime-earnings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            district: window.shareCardData.highest.district,
            experience: wizardData.experience,
            lane: wizardData.lane,
            years_remaining: years,
            nbct: wizardData.nbct || false,
            bilingual: wizardData.bilingual || false,
            sped: wizardData.sped || false,
            hard_to_fill: wizardData.hard_to_fill || false,
          })
        }).then(r => r.ok ? r.json() : null),

        fetch('/api/calculate-lifetime-earnings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            district: window.shareCardData.lowest.district,
            experience: wizardData.experience,
            lane: wizardData.lane,
            years_remaining: years,
            nbct: wizardData.nbct || false,
            bilingual: wizardData.bilingual || false,
            sped: wizardData.sped || false,
            hard_to_fill: wizardData.hard_to_fill || false,
          })
        }).then(r => r.ok ? r.json() : null)
      ]);

      let newDifference;
      if (highestLifetime && lowestLifetime) {
        newDifference = highestLifetime.lifetime_earnings - lowestLifetime.lifetime_earnings;
      } else {
        // Fallback to simple calculation
        newDifference = window.shareCardData.annualDifference * years;
      }

      window.shareCardData.difference = newDifference;

      // Handle negative differences
      const absNewDiff = Math.abs(newDifference);
      const higherDistrict = newDifference >= 0 ? window.shareCardData.highest.district : window.shareCardData.lowest.district;
      const lowerDistrict = newDifference >= 0 ? window.shareCardData.lowest.district : window.shareCardData.highest.district;

      const lifetimeDistrictsEl = document.getElementById('lifetime-diff-districts');
      if (lifetimeDistrictsEl) {
        lifetimeDistrictsEl.textContent = `${higherDistrict} pays more in lifetime earnings than ${lowerDistrict} by:`;
      }
      if (lifetimeAmountEl) {
        lifetimeAmountEl.textContent = `$${absNewDiff.toLocaleString()}`;
      }
      if (lifetimeContextEl) {
        lifetimeContextEl.textContent = `over ${years} years`;
      }
    } catch (err) {
      console.error('Failed to recalculate lifetime earnings:', err);
      // Fallback to simple calculation
      const newDifference = window.shareCardData.annualDifference * years;
      window.shareCardData.difference = newDifference;

      const absNewDiff = Math.abs(newDifference);
      const higherDistrict = newDifference >= 0 ? window.shareCardData.highest.district : window.shareCardData.lowest.district;
      const lowerDistrict = newDifference >= 0 ? window.shareCardData.lowest.district : window.shareCardData.highest.district;

      const lifetimeDistrictsEl = document.getElementById('lifetime-diff-districts');
      if (lifetimeDistrictsEl) {
        lifetimeDistrictsEl.textContent = `${higherDistrict} pays more in lifetime earnings than ${lowerDistrict} by:`;
      }
      if (lifetimeAmountEl) {
        lifetimeAmountEl.textContent = `$${absNewDiff.toLocaleString()}`;
      }
      if (lifetimeContextEl) {
        lifetimeContextEl.textContent = `over ${years} years`;
      }
    }
  }
}

