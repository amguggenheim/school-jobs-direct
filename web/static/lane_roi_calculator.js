/**
 * Degree ROI Calculator
 * Calculate return on investment for pursuing additional education.
 * Uses server-side compounding COLA math (default 2.5%/yr) — salaries at each
 * future step are inflated by (1 + COLA)^n, so the break-even and lifetime gain
 * reflect realistic purchasing-power growth, not a flat annual difference.
 */

const DEGREE_COSTS = {
  'BA→MA': {
    label: "Bachelor's → Master's",
    typical_low: 25000,
    typical_high: 45000,
    default: 35000,
    duration: 2
  },
  'MA→MA+15': {
    label: "Master's → MA+15",
    typical_low: 5000,
    typical_high: 12000,
    default: 8000,
    duration: 0.75
  },
  'MA→MA+30': {
    label: "Master's → MA+30",
    typical_low: 10000,
    typical_high: 20000,
    default: 15000,
    duration: 1.5
  },
  'MA+30→MA+45': {
    label: "MA+30 → MA+45",
    typical_low: 8000,
    typical_high: 15000,
    default: 12000,
    duration: 1
  },
  'MA+30→PhD': {
    label: "MA+30 → Doctorate",
    typical_low: 40000,
    typical_high: 80000,
    default: 60000,
    duration: 4
  }
};

/**
 * Calculate Degree ROI for a specific district.
 * Delegates to /api/salary-roi which applies compounding COLA and step
 * progression year-by-year rather than a flat annual-difference estimate.
 */
async function calculateLaneROI(district, currentLane, targetLane, experience, degreeCost, yearsRemaining) {
  try {
    const data = await fetch('/api/salary-roi', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        district,
        current_lane: currentLane,
        target_lane: targetLane,
        current_step: experience,
        years_left: yearsRemaining,
        degree_cost: degreeCost,
        // cola_rate defaults to 0.025 server-side
      })
    }).then(r => r.ok ? r.json() : null);

    if (!data) return null;

    const notRecognized = data.total_ma <= data.total_ba;
    const annualIncrease = notRecognized ? 0 : Math.round((data.total_ma - data.total_ba) / yearsRemaining);
    const percentIncrease = annualIncrease > 0
      ? (annualIncrease / Math.round(data.total_ba / yearsRemaining)) * 100
      : 0;
    const breakEvenYears = data.break_even_value ?? 999;
    const worthIt = !notRecognized && data.verdict === 'YES' && breakEvenYears < yearsRemaining;

    return {
      district,
      currentLane,
      targetLane,
      actualLane: data.target_lane,
      experience,
      currentSalary: Math.round(data.total_ba / yearsRemaining),
      targetSalary: Math.round(data.total_ma / yearsRemaining),
      annualIncrease,
      breakEvenYears,
      lifetimeGain: data.lifetime_gain,
      percentIncrease,
      degreeCost,
      yearsRemaining,
      colaRate: data.cola_rate,
      notRecognized,
      worthIt,
    };
  } catch (error) {
    console.error('Degree ROI calculation error:', error);
    return null;
  }
}

/**
 * Calculate ROI across multiple districts
 */
async function calculateMultiDistrictROI(districts, currentLane, targetLane, experience, degreeCost, yearsRemaining) {
  const promises = districts.map(district =>
    calculateLaneROI(district, currentLane, targetLane, experience, degreeCost, yearsRemaining)
  );

  const results = await Promise.all(promises);
  return results.filter(r => r !== null);
}

/**
 * Display Degree ROI results — dispatcher
 * Routes to single-card or multi-district comparison view.
 */
function displayLaneROIResults(results, requestedDistricts) {
  const container = document.getElementById('lane-roi-results');

  if (!results || results.length === 0) {
    container.innerHTML = '<p style="color: #6b5c4d;">No results found. Please check your inputs.</p>';
    return;
  }

  if (results.length === 1) {
    renderSingleROICard(container, results[0]);
  } else {
    renderMultiROIView(container, results, requestedDistricts || results.map(r => r.district));
  }
}

/**
 * Render the single-district ROI card (original view, unchanged).
 */
function renderSingleROICard(container, r) {
  const verdictColor = r.worthIt ? '#4d6a3b' : '#8c7a64';
  const verdictBg    = r.worthIt ? '#eef4ea' : '#f5f0eb';
  const verdictBorder = r.worthIt ? '#4d6a3b' : '#c9bfb3';

  const breakEvenText = r.notRecognized
    ? 'N/A'
    : r.breakEvenYears > r.yearsRemaining
      ? 'Never'
      : `${r.breakEvenYears.toFixed(1)} yrs`;

  const breakEvenColor = r.notRecognized || r.breakEvenYears > r.yearsRemaining
    ? '#c2410c'
    : r.breakEvenYears < 5 ? '#4d6a3b' : r.breakEvenYears < 10 ? '#6b5c4d' : '#c2410c';

  const laneLabel = r.actualLane !== r.targetLane && !r.notRecognized
    ? `${r.currentLane} → ${r.actualLane} <span style="font-size:0.8rem;opacity:0.75;">(max recognized lane)</span>`
    : `${r.currentLane} → ${r.targetLane}`;

  let html = `
    <div style="background: #faf8f5; border: 1px solid #ede5db; padding: clamp(20px, 5vw, 28px) clamp(16px, 5vw, 32px); border-radius: 10px; margin-bottom: 20px; text-align: center;">
      <div style="margin-bottom: 12px; font-family: 'Playfair Display', Georgia, serif; font-size: 1.2rem; font-weight: 700; color: #332e2a;">One<span style="color: #4d6a3b;">Board</span></div>
      <div style="font-family: 'Playfair Display', Georgia, serif; font-size: clamp(1.1rem, 4vw, 1.35rem); font-weight: 700; margin-bottom: 4px; color: #332e2a;">${r.district}</div>
      <div style="font-size: clamp(0.85rem, 3vw, 1rem); color: #56493c; margin-bottom: 8px;">${laneLabel}</div>
      <div style="font-size: clamp(0.75rem, 2.5vw, 0.85rem); color: #8c7a64; line-height: 1.4;">${r.experience} yrs experience &nbsp;•&nbsp; $${r.degreeCost.toLocaleString()} investment &nbsp;•&nbsp; ${r.yearsRemaining} yrs remaining</div>
    </div>

    <div class="roi-stat-grid" style="display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-bottom: 20px;">
      <div style="background: #f5f0eb; border: 1px solid #d6cbbf; border-radius: 10px; padding: 16px; text-align: center;">
        <div style="font-size: 0.75rem; color: #8c7a64; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Annual Increase</div>
        <div style="font-size: 1.5rem; font-weight: 700; color: ${r.annualIncrease > 0 ? '#4d6a3b' : '#c2410c'};">
          ${r.notRecognized ? '—' : `+$${r.annualIncrease.toLocaleString()}`}
        </div>
        ${!r.notRecognized ? `<div style="font-size: 0.8rem; color: #6b5c4d; margin-top: 2px;">+${r.percentIncrease.toFixed(1)}% per year</div>` : '<div style="font-size:0.8rem;color:#c2410c;margin-top:2px;">Lane not recognized</div>'}
      </div>

      <div style="background: #f5f0eb; border: 1px solid #d6cbbf; border-radius: 10px; padding: 16px; text-align: center;">
        <div style="font-size: 0.75rem; color: #8c7a64; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Break-Even</div>
        <div style="font-size: 1.5rem; font-weight: 700; color: ${breakEvenColor};">${breakEvenText}</div>
        <div style="font-size: 0.8rem; color: #6b5c4d; margin-top: 2px;">to recoup cost</div>
      </div>

      <div style="background: #f5f0eb; border: 1px solid #d6cbbf; border-radius: 10px; padding: 16px; text-align: center;">
        <div style="font-size: 0.75rem; color: #8c7a64; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Lifetime Gain</div>
        <div style="font-size: 1.5rem; font-weight: 700; color: ${r.lifetimeGain > 0 ? '#332e2a' : '#c2410c'};">
          ${r.notRecognized ? '—' : `${r.lifetimeGain > 0 ? '+' : ''}$${r.lifetimeGain.toLocaleString()}`}
        </div>
        <div style="font-size: 0.8rem; color: #6b5c4d; margin-top: 2px;">over ${r.yearsRemaining} years</div>
      </div>
    </div>

    <div style="background: ${verdictBg}; border: 2px solid ${verdictBorder}; border-radius: 10px; padding: 20px; text-align: center; margin-bottom: 20px;">
      <div style="margin-bottom: 8px;">${r.notRecognized
        ? '<svg width="28" height="28" viewBox="0 0 28 28" fill="none"><circle cx="14" cy="14" r="14" fill="#c2832b"/><path d="M14 8v7M14 18v1.5" stroke="white" stroke-width="2.5" stroke-linecap="round"/></svg>'
        : r.worthIt
          ? '<svg width="28" height="28" viewBox="0 0 28 28" fill="none"><circle cx="14" cy="14" r="14" fill="#4d6a3b"/><path d="M8 14l4 4 8-8" stroke="white" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/></svg>'
          : '<svg width="28" height="28" viewBox="0 0 28 28" fill="none"><circle cx="14" cy="14" r="14" fill="#a39585"/><path d="M9 9l10 10M19 9L9 19" stroke="white" stroke-width="2.5" stroke-linecap="round"/></svg>'
      }</div>
      <div style="font-size: 1.1rem; font-weight: 700; color: ${verdictColor};">
        ${r.notRecognized
          ? 'Lane Not Recognized'
          : r.worthIt
            ? `Worth It — pays for itself in ${r.breakEvenYears.toFixed(1)} years`
            : "Won't pay for itself before retirement"
        }
      </div>
      ${r.worthIt ? `<div style="font-size:0.9rem;color:#56493c;margin-top:6px;">You'll net +$${r.lifetimeGain.toLocaleString()} after recouping the $${r.degreeCost.toLocaleString()} cost</div>` : ''}
    </div>

    <div style="background: #f5f0eb; padding: 18px 20px; border-radius: 10px; margin-bottom: 4px;">
      <h4 style="color: #332e2a; margin: 0 0 10px; font-size: 0.95rem;">Key Takeaways</h4>
      <ul style="margin: 0; padding-left: 18px; color: #56493c; line-height: 1.9; font-size: 0.9rem;">
        ${r.notRecognized
          ? `<li><strong>Lane not recognized:</strong> ${r.district} doesn't have a ${r.targetLane} column — no salary increase for this path.</li>`
          : r.actualLane !== r.targetLane
            ? `<li><strong>Lane capped at ${r.actualLane}:</strong> ${r.district} recognizes up to ${r.actualLane}, not ${r.targetLane}. ROI shown is for the highest available lane.</li>`
            : ''
        }
        ${!r.notRecognized ? `<li>Moving from <strong>${r.currentLane} → ${r.actualLane}</strong> adds <strong>$${r.annualIncrease.toLocaleString()}/year</strong> at your experience level.</li>` : ''}
        ${!r.notRecognized && r.breakEvenYears <= r.yearsRemaining
          ? `<li>Your $${r.degreeCost.toLocaleString()} investment breaks even in <strong>${r.breakEvenYears.toFixed(1)} years</strong> — you have ${r.yearsRemaining} years left in your career.</li>`
          : !r.notRecognized
            ? `<li>At $${r.degreeCost.toLocaleString()} cost, the degree doesn't pay for itself within your ${r.yearsRemaining}-year career window.</li>`
            : ''
        }
        <li style="font-size:0.8rem;color:#8c7a64;">Calculations use 2025–26 salary schedules with a ${((r.colaRate ?? 0.025) * 100).toFixed(1)}% annual COLA. Always confirm lane placement with district HR.</li>
      </ul>
    </div>

    <div id="nbct-roi-section" style="border: 1px solid #d6cbbf; border-radius: 10px; overflow: hidden; margin-bottom: 4px;">
      <button onclick="toggleNBCTSection('${r.district}', ${r.currentSalary}, ${r.yearsRemaining})"
        id="nbct-toggle-btn"
        style="width:100%; background:#f5f0eb; border:none; padding:14px 20px; text-align:left; cursor:pointer; font-size:0.9rem; font-weight:600; color:#332e2a; display:flex; align-items:center; justify-content:space-between;">
        <span><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:5px;"><circle cx="12" cy="8" r="6"/><path d="M15.477 12.89L17 22l-5-3-5 3 1.523-9.11"/></svg>Also calculate NBCT certification ROI</span>
        <span id="nbct-toggle-arrow" style="font-size:0.75rem; color:#a39585;">▼ Show</span>
      </button>
      <div id="nbct-roi-content" style="display:none; padding:20px; border-top:1px solid #d6cbbf;">
        <div style="display:flex; align-items:center; gap:12px; margin-bottom:16px; flex-wrap:wrap;">
          <label style="font-size:0.85rem; color:#56493c; white-space:nowrap;">Certification cost ($)</label>
          <input id="nbct-cost-input" type="number" value="2500" min="0" max="20000" step="100"
            style="width:110px; padding:7px 10px; border:1px solid #d6cbbf; border-radius:6px; font-size:0.9rem;">
          <button onclick="runNBCTROI('${r.district}', ${r.currentSalary}, ${r.yearsRemaining})"
            style="padding:7px 18px; background:#4d6a3b; color:white; border:none; border-radius:6px; cursor:pointer; font-size:0.85rem; font-weight:600;">
            Calculate
          </button>
        </div>
        <div id="nbct-roi-result"></div>
      </div>
    </div>

    <div style="text-align: center; padding: 12px 0 4px; font-size: 13px; color: #8c7a64; font-weight: 600;">
      oneboardk12.com
    </div>
  `;

  container.innerHTML = html;
}

/**
 * Render multi-district ROI comparison view (2–4 districts).
 */
function renderMultiROIView(container, results, requestedDistricts) {
  // Sort by lifetime gain descending (best ROI first)
  const sorted = [...results].sort((a, b) => b.lifetimeGain - a.lifetimeGain);
  const best = sorted[0];
  const worst = sorted[sorted.length - 1];

  // Check for missing districts (requested but no data returned)
  const returnedNames = new Set(results.map(r => r.district));
  const missing = (requestedDistricts || []).filter(d => !returnedNames.has(d));

  // Helper: format break-even for table
  function fmtBreakEven(r) {
    if (r.notRecognized) return 'N/A';
    if (r.breakEvenYears > r.yearsRemaining) return 'Never';
    return `${r.breakEvenYears.toFixed(1)} yrs`;
  }

  function breakEvenColor(r) {
    if (r.notRecognized || r.breakEvenYears > r.yearsRemaining) return '#c2410c';
    if (r.breakEvenYears < 5) return '#4d6a3b';
    if (r.breakEvenYears < 10) return '#6b5c4d';
    return '#c2410c';
  }

  let html = '';

  // --- Missing district warning ---
  if (missing.length > 0) {
    html += `
      <div style="background:#fef3c7; border:1px solid #f59e0b; border-radius:8px; padding:12px 16px; margin-bottom:16px; font-size:0.85rem; color:#92400e;">
        <strong>Data Unavailable:</strong> ${missing.join(', ')} — salary data not found for this education path. Results shown for the remaining districts.
      </div>`;
  }

  // --- Header card ---
  html += `
    <div style="background: #faf8f5; border: 1px solid #ede5db; padding: clamp(20px, 5vw, 28px) clamp(16px, 5vw, 32px); border-radius: 10px; margin-bottom: 20px; text-align: center;">
      <div style="margin-bottom: 12px; font-family: 'Playfair Display', Georgia, serif; font-size: 1.2rem; font-weight: 700; color: #332e2a;">One<span style="color: #4d6a3b;">Board</span></div>
      <div style="font-family: 'Playfair Display', Georgia, serif; font-size: clamp(1.1rem, 4vw, 1.35rem); font-weight: 700; margin-bottom: 4px; color: #332e2a;">Degree ROI Comparison</div>
      <div style="font-size: clamp(0.85rem, 3vw, 1rem); color: #56493c; margin-bottom: 8px;">${best.currentLane} → ${best.targetLane} &nbsp;•&nbsp; ${sorted.length} districts</div>
      <div style="font-size: clamp(0.75rem, 2.5vw, 0.85rem); color: #8c7a64; line-height: 1.4;">${best.experience} yrs experience &nbsp;•&nbsp; $${best.degreeCost.toLocaleString()} investment &nbsp;•&nbsp; ${best.yearsRemaining} yrs remaining</div>
    </div>`;

  // --- Best / Worst summary cards ---
  html += `
    <div class="roi-summary-grid" style="display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 20px;">
      <div style="background: #eef4ea; border: 2px solid #4d6a3b; border-radius: 10px; padding: 16px; text-align: center;">
        <div style="font-size: 0.75rem; color: #8c7a64; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Highest ROI</div>
        <div style="font-size: 1.1rem; font-weight: 700; color: #332e2a; margin-bottom: 2px;">${best.district}</div>
        <div style="font-size: 1.3rem; font-weight: 700; color: #4d6a3b;">+$${best.lifetimeGain.toLocaleString()}</div>
        <div style="font-size: 0.8rem; color: #6b5c4d;">lifetime gain</div>
      </div>
      <div style="background: #faf8f5; border: 2px solid #c9bfb3; border-radius: 10px; padding: 16px; text-align: center;">
        <div style="font-size: 0.75rem; color: #8c7a64; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Lowest ROI</div>
        <div style="font-size: 1.1rem; font-weight: 700; color: #332e2a; margin-bottom: 2px;">${worst.district}</div>
        <div style="font-size: 1.3rem; font-weight: 700; color: #56493c;">${worst.lifetimeGain > 0 ? '+' : ''}$${worst.lifetimeGain.toLocaleString()}</div>
        <div style="font-size: 0.8rem; color: #6b5c4d;">lifetime gain</div>
      </div>
    </div>`;

  // --- Comparison table ---
  html += `
    <div style="overflow-x: auto; margin-bottom: 20px;">
      <table class="roi-compare-table" style="width: 100%; border-collapse: collapse; font-size: 0.85rem;">
        <thead>
          <tr style="background: #f5f0eb; border-bottom: 2px solid #d6cbbf;">
            <th style="padding: 10px 12px; text-align: left; color: #8c7a64; font-weight: 600; font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.04em;">District</th>
            <th style="padding: 10px 12px; text-align: right; color: #8c7a64; font-weight: 600; font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.04em;" class="roi-hide-narrow">Annual Increase</th>
            <th style="padding: 10px 12px; text-align: right; color: #8c7a64; font-weight: 600; font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.04em;" class="roi-hide-narrow">Break-Even</th>
            <th style="padding: 10px 12px; text-align: right; color: #8c7a64; font-weight: 600; font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.04em;">Lifetime Gain</th>
            <th style="padding: 10px 12px; text-align: center; color: #8c7a64; font-weight: 600; font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.04em;">Verdict</th>
          </tr>
        </thead>
        <tbody>`;

  sorted.forEach((r, i) => {
    const isBest = i === 0;
    const rowBg = isBest ? '#eef4ea' : (i % 2 === 0 ? '#ffffff' : '#f5f0eb');
    html += `
          <tr style="background: ${rowBg}; border-bottom: 1px solid #d6cbbf;">
            <td style="padding: 10px 12px; font-weight: ${isBest ? '700' : '500'}; color: #332e2a;">
              ${r.district}${isBest ? ' <span style="font-size:0.7rem;background:#4d6a3b;color:white;padding:1px 6px;border-radius:4px;margin-left:4px;vertical-align:middle;">Highest</span>' : ''}
              <div class="roi-mobile-detail" style="display:none;font-size:0.75rem;font-weight:400;color:#8c7a64;margin-top:3px;">
                ${r.notRecognized ? 'Lane not recognized' : `+$${r.annualIncrease.toLocaleString()}/yr • ${fmtBreakEven(r)} break-even`}
              </div>
            </td>
            <td style="padding: 10px 12px; text-align: right; font-weight: 600; color: ${r.annualIncrease > 0 ? '#4d6a3b' : '#c2410c'};" class="roi-hide-narrow">
              ${r.notRecognized ? '—' : `+$${r.annualIncrease.toLocaleString()}`}
            </td>
            <td style="padding: 10px 12px; text-align: right; font-weight: 600; color: ${breakEvenColor(r)};" class="roi-hide-narrow">
              ${fmtBreakEven(r)}
            </td>
            <td style="padding: 10px 12px; text-align: right; font-weight: 700; color: ${r.lifetimeGain > 0 ? '#332e2a' : '#c2410c'};">
              ${r.notRecognized ? '—' : `${r.lifetimeGain > 0 ? '+' : ''}$${r.lifetimeGain.toLocaleString()}`}
            </td>
            <td style="padding: 10px 12px; text-align: center;">
              ${r.notRecognized
                ? '<svg width="20" height="20" viewBox="0 0 28 28" fill="none"><circle cx="14" cy="14" r="14" fill="#c2832b"/><path d="M14 8v7M14 18v1.5" stroke="white" stroke-width="2.5" stroke-linecap="round"/></svg>'
                : r.worthIt
                  ? '<svg width="20" height="20" viewBox="0 0 28 28" fill="none"><circle cx="14" cy="14" r="14" fill="#4d6a3b"/><path d="M8 14l4 4 8-8" stroke="white" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/></svg>'
                  : '<svg width="20" height="20" viewBox="0 0 28 28" fill="none"><circle cx="14" cy="14" r="14" fill="#a39585"/><path d="M9 9l10 10M19 9L9 19" stroke="white" stroke-width="2.5" stroke-linecap="round"/></svg>'
              }
            </td>
          </tr>`;
  });

  html += `
        </tbody>
      </table>
    </div>`;

  // --- Collapsible detail cards ---
  sorted.forEach((r, i) => {
    const laneLabel = r.actualLane !== r.targetLane && !r.notRecognized
      ? `${r.currentLane} → ${r.actualLane} (max recognized)`
      : `${r.currentLane} → ${r.targetLane}`;

    const verdictText = r.notRecognized
      ? 'Lane Not Recognized'
      : r.worthIt
        ? `Worth It — pays for itself in ${r.breakEvenYears.toFixed(1)} years`
        : "Won't pay for itself before retirement";

    html += `
    <details style="border: 1px solid #d6cbbf; border-radius: 10px; margin-bottom: 10px; overflow: hidden;"${i === 0 ? ' open' : ''}>
      <summary style="padding: 14px 20px; cursor: pointer; font-weight: 600; color: #332e2a; font-size: 0.95rem; background: #f5f0eb; display: flex; align-items: center; justify-content: space-between;">
        <span>${r.district} — ${r.notRecognized
          ? '<svg width="15" height="15" viewBox="0 0 28 28" fill="none" style="vertical-align:-3px"><circle cx="14" cy="14" r="14" fill="#c2832b"/><path d="M14 8v7M14 18v1.5" stroke="white" stroke-width="2.5" stroke-linecap="round"/></svg> Lane not recognized'
          : r.worthIt
            ? '<svg width="15" height="15" viewBox="0 0 28 28" fill="none" style="vertical-align:-3px"><circle cx="14" cy="14" r="14" fill="#4d6a3b"/><path d="M8 14l4 4 8-8" stroke="white" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/></svg> ' + verdictText
            : '<svg width="15" height="15" viewBox="0 0 28 28" fill="none" style="vertical-align:-3px"><circle cx="14" cy="14" r="14" fill="#a39585"/><path d="M9 9l10 10M19 9L9 19" stroke="white" stroke-width="2.5" stroke-linecap="round"/></svg> ' + verdictText
        }</span>
        <span style="font-size: 0.8rem; color: #a39585;">details</span>
      </summary>
      <div style="padding: 16px 20px;">
        <div style="font-size: 0.85rem; color: #6b5c4d; margin-bottom: 12px;">${laneLabel} &nbsp;•&nbsp; ${r.experience} yrs exp</div>
        <div class="roi-stat-grid" style="display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-bottom: 12px;">
          <div style="background: #f5f0eb; border-radius: 8px; padding: 12px; text-align: center;">
            <div style="font-size: 0.7rem; color: #8c7a64; font-weight: 600; text-transform: uppercase; margin-bottom: 4px;">Annual Increase</div>
            <div style="font-size: 1.15rem; font-weight: 700; color: ${r.annualIncrease > 0 ? '#4d6a3b' : '#c2410c'};">
              ${r.notRecognized ? '—' : `+$${r.annualIncrease.toLocaleString()}`}
            </div>
            ${!r.notRecognized ? `<div style="font-size:0.75rem;color:#6b5c4d;">+${r.percentIncrease.toFixed(1)}%/yr</div>` : ''}
          </div>
          <div style="background: #f5f0eb; border-radius: 8px; padding: 12px; text-align: center;">
            <div style="font-size: 0.7rem; color: #8c7a64; font-weight: 600; text-transform: uppercase; margin-bottom: 4px;">Break-Even</div>
            <div style="font-size: 1.15rem; font-weight: 700; color: ${breakEvenColor(r)};">${fmtBreakEven(r)}</div>
          </div>
          <div style="background: #f5f0eb; border-radius: 8px; padding: 12px; text-align: center;">
            <div style="font-size: 0.7rem; color: #8c7a64; font-weight: 600; text-transform: uppercase; margin-bottom: 4px;">Lifetime Gain</div>
            <div style="font-size: 1.15rem; font-weight: 700; color: ${r.lifetimeGain > 0 ? '#332e2a' : '#c2410c'};">
              ${r.notRecognized ? '—' : `${r.lifetimeGain > 0 ? '+' : ''}$${r.lifetimeGain.toLocaleString()}`}
            </div>
          </div>
        </div>
        <ul style="margin: 0; padding-left: 18px; color: #56493c; line-height: 1.8; font-size: 0.85rem;">
          ${r.notRecognized
            ? `<li><strong>Lane not recognized:</strong> ${r.district} doesn't have a ${r.targetLane} column.</li>`
            : r.actualLane !== r.targetLane
              ? `<li><strong>Lane capped at ${r.actualLane}:</strong> ${r.district} recognizes up to ${r.actualLane}, not ${r.targetLane}.</li>`
              : ''
          }
          ${!r.notRecognized ? `<li>${r.currentLane} → ${r.actualLane} adds <strong>$${r.annualIncrease.toLocaleString()}/year</strong>.</li>` : ''}
          ${!r.notRecognized && r.breakEvenYears <= r.yearsRemaining
            ? `<li>Breaks even in <strong>${r.breakEvenYears.toFixed(1)} years</strong>.</li>`
            : !r.notRecognized
              ? `<li>Doesn't pay for itself within ${r.yearsRemaining} years.</li>`
              : ''
          }
        </ul>
      </div>
    </details>`;
  });

  // --- NBCT section (attached to best-ROI district) ---
  html += `
    <div id="nbct-roi-section" style="border: 1px solid #d6cbbf; border-radius: 10px; overflow: hidden; margin-bottom: 4px; margin-top: 12px;">
      <button onclick="toggleNBCTSection('${best.district}', ${best.currentSalary}, ${best.yearsRemaining})"
        id="nbct-toggle-btn"
        style="width:100%; background:#f5f0eb; border:none; padding:14px 20px; text-align:left; cursor:pointer; font-size:0.9rem; font-weight:600; color:#332e2a; display:flex; align-items:center; justify-content:space-between;">
        <span><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:5px;"><circle cx="12" cy="8" r="6"/><path d="M15.477 12.89L17 22l-5-3-5 3 1.523-9.11"/></svg>NBCT certification ROI (${best.district})</span>
        <span id="nbct-toggle-arrow" style="font-size:0.75rem; color:#a39585;">▼ Show</span>
      </button>
      <div id="nbct-roi-content" style="display:none; padding:20px; border-top:1px solid #d6cbbf;">
        <div style="display:flex; align-items:center; gap:12px; margin-bottom:16px; flex-wrap:wrap;">
          <label style="font-size:0.85rem; color:#56493c; white-space:nowrap;">Certification cost ($)</label>
          <input id="nbct-cost-input" type="number" value="2500" min="0" max="20000" step="100"
            style="width:110px; padding:7px 10px; border:1px solid #d6cbbf; border-radius:6px; font-size:0.9rem;">
          <button onclick="runNBCTROI('${best.district}', ${best.currentSalary}, ${best.yearsRemaining})"
            style="padding:7px 18px; background:#4d6a3b; color:white; border:none; border-radius:6px; cursor:pointer; font-size:0.85rem; font-weight:600;">
            Calculate
          </button>
        </div>
        <div id="nbct-roi-result"></div>
      </div>
    </div>`;

  // --- COLA note + footer ---
  html += `
    <div style="margin-top: 12px; font-size: 0.8rem; color: #8c7a64; text-align: center;">
      Calculations use 2025–26 salary schedules with a ${((best.colaRate ?? 0.025) * 100).toFixed(1)}% annual COLA. Always confirm lane placement with district HR.
    </div>
    <div style="text-align: center; padding: 12px 0 4px; font-size: 13px; color: #8c7a64; font-weight: 600;">
      oneboardk12.com
    </div>`;

  container.innerHTML = html;
}

function toggleNBCTSection(district, baseSalary, yearsRemaining) {
  const content = document.getElementById('nbct-roi-content');
  const arrow = document.getElementById('nbct-toggle-arrow');
  const hidden = content.style.display === 'none';
  content.style.display = hidden ? 'block' : 'none';
  arrow.textContent = hidden ? '▲ Hide' : '▼ Show';
}

async function runNBCTROI(district, baseSalary, yearsRemaining) {
  const costInput = document.getElementById('nbct-cost-input');
  const certCost = parseFloat(costInput.value) || 2500;
  const resultEl = document.getElementById('nbct-roi-result');
  resultEl.innerHTML = '<p style="color:#8c7a64;font-size:0.85rem;">Loading stipend data…</p>';

  try {
    const rules = await fetch(`/api/salary-rules/${encodeURIComponent(district)}`)
      .then(r => r.ok ? r.json() : null);

    if (!rules) {
      resultEl.innerHTML = '<p style="color:#c53030;font-size:0.85rem;">Could not load district rules.</p>';
      return;
    }

    const stipends = rules.stipends || {};
    let nbctAmount = 0;

    if (stipends.nbct) {
      nbctAmount = parseFloat(stipends.nbct);
    } else if (stipends.nbct_pct) {
      nbctAmount = Math.round(baseSalary * parseFloat(stipends.nbct_pct) / 100);
    } else if (stipends.national_board) {
      nbctAmount = parseFloat(stipends.national_board);
    }

    if (!nbctAmount) {
      resultEl.innerHTML = '<p style="color:#6b5c4d;font-size:0.9rem;">This district does not offer an NBCT stipend.</p>';
      return;
    }

    const lifetimeGain = Math.round(nbctAmount * yearsRemaining - certCost);
    const breakEvenYears = certCost / nbctAmount;
    const worthIt = breakEvenYears < yearsRemaining;
    const breakEvenText = breakEvenYears < 1
      ? `${Math.round(breakEvenYears * 12)} months`
      : `${breakEvenYears.toFixed(1)} years`;

    const stipendNote = stipends.nbct_pct
      ? `${stipends.nbct_pct}% of base salary`
      : `flat $${nbctAmount.toLocaleString()}/year`;

    resultEl.innerHTML = `
      <div class="roi-stat-grid" style="display:grid; grid-template-columns:repeat(3,1fr); gap:10px; margin-bottom:14px;">
        <div style="background:#eef4ea; border-radius:8px; padding:12px; text-align:center;">
          <div style="font-size:0.7rem; color:#8c7a64; font-weight:600; text-transform:uppercase; margin-bottom:4px;">Annual Stipend</div>
          <div style="font-size:1.2rem; font-weight:700; color:#4d6a3b;">+$${nbctAmount.toLocaleString()}</div>
          <div style="font-size:0.75rem; color:#6b5c4d;">${stipendNote}</div>
        </div>
        <div style="background:#f5f0eb; border-radius:8px; padding:12px; text-align:center;">
          <div style="font-size:0.7rem; color:#8c7a64; font-weight:600; text-transform:uppercase; margin-bottom:4px;">Break-Even</div>
          <div style="font-size:1.2rem; font-weight:700; color:${worthIt ? '#332e2a' : '#c2410c'};">${breakEvenText}</div>
          <div style="font-size:0.75rem; color:#6b5c4d;">to recoup $${certCost.toLocaleString()}</div>
        </div>
        <div style="background:#f5f0eb; border-radius:8px; padding:12px; text-align:center;">
          <div style="font-size:0.7rem; color:#8c7a64; font-weight:600; text-transform:uppercase; margin-bottom:4px;">Lifetime Gain</div>
          <div style="font-size:1.2rem; font-weight:700; color:${lifetimeGain > 0 ? '#332e2a' : '#c2410c'};">${lifetimeGain > 0 ? '+' : ''}$${lifetimeGain.toLocaleString()}</div>
          <div style="font-size:0.75rem; color:#6b5c4d;">over ${yearsRemaining} years</div>
        </div>
      </div>
      <div style="background:${worthIt ? '#eef4ea' : '#f5f0eb'}; border:1px solid ${worthIt ? '#4d6a3b' : '#c9bfb3'}; border-radius:7px; padding:10px 14px; font-size:0.85rem; color:${worthIt ? '#4d6a3b' : '#8c7a64'}; font-weight:600; display:flex; align-items:center; gap:8px;">
        <svg width="18" height="18" viewBox="0 0 28 28" fill="none">${worthIt ? '<circle cx="14" cy="14" r="14" fill="#4d6a3b"/><path d="M8 14l4 4 8-8" stroke="white" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>' : '<circle cx="14" cy="14" r="14" fill="#a39585"/><path d="M9 9l10 10M19 9L9 19" stroke="white" stroke-width="2.5" stroke-linecap="round"/>'}</svg>
        ${worthIt ? `Worth it — NBCT pays for itself in ${breakEvenText} and nets +$${lifetimeGain.toLocaleString()} over your career.` : `At $${certCost.toLocaleString()}, this district's stipend won't recoup the cost before retirement.`}
      </div>
    `;
  } catch (e) {
    resultEl.innerHTML = '<p style="color:#c53030;font-size:0.85rem;">Error loading stipend data.</p>';
  }
}

// Global exports
if (typeof window !== 'undefined') {
  window.calculateLaneROI = calculateLaneROI;
  window.calculateMultiDistrictROI = calculateMultiDistrictROI;
  window.displayLaneROIResults = displayLaneROIResults;
  window.renderSingleROICard = renderSingleROICard;
  window.renderMultiROIView = renderMultiROIView;
  window.DEGREE_COSTS = DEGREE_COSTS;
  window.toggleNBCTSection = toggleNBCTSection;
  window.runNBCTROI = runNBCTROI;
}
