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
    const annualIncrease = notRecognized ? 0 : Math.round(data.current_year_ma - data.current_year_ba);
    const percentIncrease = annualIncrease > 0 && data.current_year_ba > 0
      ? (annualIncrease / data.current_year_ba) * 100
      : 0;
    const breakEvenYears = data.break_even_value ?? 999;
    const worthIt = !notRecognized && data.verdict === 'YES' && breakEvenYears < yearsRemaining;

    return {
      district,
      currentLane,
      targetLane,
      actualLane: data.target_lane,
      experience,
      currentSalary: data.current_year_ba,
      targetSalary: data.current_year_ma,
      annualIncrease,
      breakEvenYears,
      lifetimeGain: data.lifetime_gain,
      percentIncrease,
      degreeCost,
      yearsRemaining,
      colaRate: data.cola_rate,
      notRecognized,
      worthIt,
      no_cba: data.no_cba || false,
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
  const verdictColor = r.worthIt ? '#1e4232' : '#6b5c4d';
  const verdictBg    = r.worthIt ? '#e8f2ec' : '#f5f0eb';
  const verdictBorder = r.worthIt ? '#7daa8e' : '#ddd5c8';
  const verdictIconColor = r.worthIt ? '#4a8c63' : '#9c8870';

  const breakEvenText = r.notRecognized
    ? 'N/A'
    : r.breakEvenYears > r.yearsRemaining
      ? 'Never'
      : `${Math.round(r.breakEvenYears * 12)} mo`;

  const breakEvenColor = r.notRecognized || r.breakEvenYears > r.yearsRemaining
    ? '#c2410c'
    : '#241f1c';

  const laneLabel = r.actualLane !== r.targetLane && !r.notRecognized
    ? `${r.currentLane} → ${r.actualLane} <span style="font-size:0.8rem;opacity:0.75;">(max recognized lane)</span>`
    : `${r.currentLane} → ${r.targetLane}`;

  let html = `
    <div style="background: #f9f9f8; border: 2px solid #c4b8a8; box-shadow: 0 4px 16px rgba(36,31,28,0.10); padding: clamp(20px, 5vw, 32px) clamp(16px, 5vw, 32px); border-radius: 10px; margin-bottom: 20px; text-align: center;">
      <div style="margin-bottom: 10px; font-family: 'Playfair Display', Georgia, serif; font-size: 1.35rem; font-weight: 700; color: #332e2a; letter-spacing: -0.01em;">One<span style="color: #3a5a78;">Board</span></div>
      <div style="font-size: clamp(1.1rem, 4vw, 1.35rem); font-weight: 700; margin-bottom: 4px; color: #332e2a;">${r.district}${r.no_cba ? '<span onclick="event.stopPropagation();_showNoCbaTooltip(event)" style="cursor:pointer;color:#d97706;font-size:22px;margin-left:4px;font-weight:700;user-select:none;vertical-align:middle;line-height:0;" title="No step-by-step salary progression">*</span>' : ''}</div>
      <div style="font-size: clamp(0.85rem, 3vw, 1rem); color: #56493c; margin-bottom: 8px;">${laneLabel}</div>
      <div style="font-size: clamp(0.75rem, 2.5vw, 0.85rem); color: #8c7a64; line-height: 1.4;">${r.experience} yrs experience &nbsp;•&nbsp; $${r.degreeCost.toLocaleString()} investment &nbsp;•&nbsp; ${r.yearsRemaining} yrs remaining</div>
    </div>

    <div class="roi-stat-grid" style="display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-bottom: 20px;">
      <div style="background: #e8f2ec; border: 1px solid #7daa8e; border-radius: 10px; padding: 16px; text-align: center;">
        <div style="font-size: 0.75rem; color: #3a6b4e; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Annual Increase</div>
        <div style="font-size: 1.5rem; font-weight: 700; color: ${r.annualIncrease > 0 ? '#241f1c' : '#c2410c'};">
          ${r.notRecognized ? '—' : `+$${r.annualIncrease.toLocaleString()}`}
        </div>
        ${!r.notRecognized ? `<div style="font-size: 0.8rem; color: #5a8c6a; margin-top: 2px;">+${r.percentIncrease.toFixed(1)}% per year</div>` : '<div style="font-size:0.8rem;color:#c2410c;margin-top:2px;">Lane not recognized</div>'}
      </div>

      <div style="background: #f5f0eb; border: 1px solid #ddd5c8; border-radius: 10px; padding: 16px; text-align: center;">
        <div style="font-size: 0.75rem; color: #9c8870; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Break-Even</div>
        <div style="font-size: 1.5rem; font-weight: 700; color: ${breakEvenColor};">${breakEvenText}</div>
        <div style="font-size: 0.8rem; color: #7a6858; margin-top: 2px;">to recoup cost</div>
      </div>

      <div style="background: #e8f2ec; border: 1px solid #7daa8e; border-radius: 10px; padding: 16px; text-align: center;">
        <div style="font-size: 0.75rem; color: #3a6b4e; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Lifetime Gain</div>
        <div style="font-size: 1.5rem; font-weight: 700; color: ${r.lifetimeGain > 0 ? '#241f1c' : '#c2410c'};">
          ${r.notRecognized ? '—' : `${r.lifetimeGain > 0 ? '+' : ''}$${r.lifetimeGain.toLocaleString()}`}
        </div>
      </div>
    </div>

    <div style="background: ${verdictBg}; border: 1px solid ${verdictBorder}; border-radius: 10px; padding: 16px 20px; text-align: left; margin-bottom: 20px; display: flex; align-items: flex-start; gap: 12px;">
      <div style="flex-shrink: 0; margin-top: 1px;">${r.notRecognized
        ? '<svg width="24" height="24" viewBox="0 0 28 28" fill="none"><circle cx="14" cy="14" r="14" fill="#c2832b"/><path d="M14 8v7M14 18v1.5" stroke="white" stroke-width="2.5" stroke-linecap="round"/></svg>'
        : r.worthIt
          ? `<svg width="24" height="24" viewBox="0 0 28 28" fill="none"><circle cx="14" cy="14" r="14" fill="${verdictIconColor}"/><path d="M8 14l4 4 8-8" stroke="white" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`
          : `<svg width="24" height="24" viewBox="0 0 28 28" fill="none"><circle cx="14" cy="14" r="14" fill="${verdictIconColor}"/><path d="M9 9l10 10M19 9L9 19" stroke="white" stroke-width="2.5" stroke-linecap="round"/></svg>`
      }</div>
      <div>
        <div style="font-size: 1rem; font-weight: 700; color: ${verdictColor}; line-height: 1.3;">
          ${r.notRecognized ? 'Lane Not Recognized' : r.worthIt ? 'Worth It' : "Won't pay for itself before retirement"}
        </div>
        ${r.worthIt ? `<div style="font-size: 0.875rem; font-weight: 500; color: ${verdictColor}; margin-top: 3px; line-height: 1.3;">Pays for itself in ${Math.round(r.breakEvenYears * 12)} months</div>` : ''}
        ${r.worthIt ? `<div style="font-size:0.8rem;color:#56493c;margin-top:4px;">You'll net +$${r.lifetimeGain.toLocaleString()} after recouping the $${r.degreeCost.toLocaleString()} cost</div>` : ''}
      </div>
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
          ? `<li>Your $${r.degreeCost.toLocaleString()} investment breaks even in <strong>${Math.round(r.breakEvenYears * 12)} months</strong> — you have ${r.yearsRemaining} years left in your career.</li>`
          : !r.notRecognized
            ? `<li>At $${r.degreeCost.toLocaleString()} cost, the degree doesn't pay for itself within your ${r.yearsRemaining}-year career window.</li>`
            : ''
        }
        <li style="font-size:0.8rem;color:#8c7a64;">Calculations use 2025–26 salary schedules with a ${((r.colaRate ?? 0.025) * 100).toFixed(1)}% annual COLA. Always confirm lane placement with district HR.</li>
      </ul>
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
    return `${Math.round(r.breakEvenYears * 12)} mo`;
  }

  function breakEvenColor(r) {
    if (r.notRecognized || r.breakEvenYears > r.yearsRemaining) return '#c2410c';
    if (r.breakEvenYears < 5) return '#3a5a78';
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
    <div style="background: #f9f9f8; border: 2px solid #c4b8a8; box-shadow: 0 4px 16px rgba(36,31,28,0.10); padding: clamp(20px, 5vw, 32px) clamp(16px, 5vw, 32px); border-radius: 10px; margin-bottom: 20px; text-align: center;">
      <div style="margin-bottom: 10px; font-family: 'Playfair Display', Georgia, serif; font-size: 1.35rem; font-weight: 700; color: #332e2a; letter-spacing: -0.01em;">One<span style="color: #3a5a78;">Board</span></div>
      <div style="font-size: clamp(1.1rem, 4vw, 1.35rem); font-weight: 700; margin-bottom: 4px; color: #332e2a;">Degree ROI Comparison</div>
      <div style="font-size: clamp(0.85rem, 3vw, 1rem); color: #56493c; margin-bottom: 8px;">${best.currentLane} → ${best.targetLane} &nbsp;•&nbsp; ${sorted.length} districts</div>
      <div style="font-size: clamp(0.75rem, 2.5vw, 0.85rem); color: #8c7a64; line-height: 1.4;">${best.experience} yrs experience &nbsp;•&nbsp; $${best.degreeCost.toLocaleString()} investment &nbsp;•&nbsp; ${best.yearsRemaining} yrs remaining</div>
    </div>`;

  // --- Best / Worst summary cards ---
  html += `
    <div class="roi-summary-grid" style="display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 20px;">
      <div style="background: #e8f2ec; border: 1px solid #7daa8e; border-radius: 10px; padding: 16px; text-align: center;">
        <div style="font-size: 0.75rem; color: #3a6b4e; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Highest ROI</div>
        <div style="font-size: 1.1rem; font-weight: 700; color: #241f1c; margin-bottom: 2px;">${best.district}</div>
        <div style="font-size: 1.3rem; font-weight: 700; color: #241f1c;">+$${best.lifetimeGain.toLocaleString()}</div>
        <div style="font-size: 0.8rem; color: #5a8c6a;">lifetime gain</div>
      </div>
      <div style="background: #f5f0eb; border: 1px solid #ddd5c8; border-radius: 10px; padding: 16px; text-align: center;">
        <div style="font-size: 0.75rem; color: #b0a492; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Lowest ROI</div>
        <div style="font-size: 1.1rem; font-weight: 700; color: #8c7a64; margin-bottom: 2px;">${worst.district}</div>
        <div style="font-size: 1.3rem; font-weight: 700; color: #8c7a64;">${worst.lifetimeGain > 0 ? '+' : ''}$${worst.lifetimeGain.toLocaleString()}</div>
        <div style="font-size: 0.8rem; color: #a89880;">lifetime gain</div>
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
    const rowBg = isBest ? '#eef6f1' : (i % 2 === 0 ? '#faf8f5' : '#f5f0eb');

    html += `
          <tr style="background: ${rowBg}; border-bottom: 1px solid #ddd5c8;">
            <td style="padding: 10px 12px; font-weight: ${isBest ? '700' : '500'}; color: #241f1c;">
              ${r.district}${r.no_cba ? '<span onclick="event.stopPropagation();_showNoCbaTooltip(event)" style="cursor:pointer;color:#d97706;font-size:22px;margin-left:3px;font-weight:700;user-select:none;vertical-align:middle;line-height:0;" title="No step-by-step salary progression">*</span>' : ''}${isBest ? ' <span style="font-size:0.7rem;background:#4a8c63;color:white;padding:1px 6px;border-radius:4px;margin-left:4px;vertical-align:middle;">Best</span>' : ''}
              <div class="roi-mobile-detail" style="display:none;font-size:0.75rem;font-weight:400;color:#8c7a64;margin-top:3px;">
                ${r.notRecognized ? 'Lane not recognized' : `+$${r.annualIncrease.toLocaleString()}/yr • ${fmtBreakEven(r)} break-even`}
              </div>
            </td>
            <td style="padding: 10px 12px; text-align: right; font-weight: 600; color: ${r.annualIncrease > 0 ? '#241f1c' : '#c2410c'};" class="roi-hide-narrow">
              ${r.notRecognized ? '—' : `+$${r.annualIncrease.toLocaleString()}`}
            </td>
            <td style="padding: 10px 12px; text-align: right; font-weight: 600; color: ${r.notRecognized || r.breakEvenYears > r.yearsRemaining ? '#c2410c' : '#241f1c'};" class="roi-hide-narrow">
              ${fmtBreakEven(r)}
            </td>
            <td style="padding: 10px 12px; text-align: right; font-weight: 700; color: ${r.lifetimeGain > 0 ? '#241f1c' : '#c2410c'};">
              ${r.notRecognized ? '—' : `${r.lifetimeGain > 0 ? '+' : ''}$${r.lifetimeGain.toLocaleString()}`}
            </td>
            <td style="padding: 10px 12px; text-align: center;">
              ${r.notRecognized
                ? '<svg width="20" height="20" viewBox="0 0 28 28" fill="none"><circle cx="14" cy="14" r="14" fill="#c2832b"/><path d="M14 8v7M14 18v1.5" stroke="white" stroke-width="2.5" stroke-linecap="round"/></svg>'
                : r.worthIt
                  ? '<svg width="20" height="20" viewBox="0 0 28 28" fill="none"><circle cx="14" cy="14" r="14" fill="#4a8c63"/><path d="M8 14l4 4 8-8" stroke="white" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/></svg>'
                  : '<svg width="20" height="20" viewBox="0 0 28 28" fill="none"><circle cx="14" cy="14" r="14" fill="#9c8870"/><path d="M9 9l10 10M19 9L9 19" stroke="white" stroke-width="2.5" stroke-linecap="round"/></svg>'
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
        ? `Worth It — Pays for itself in ${Math.round(r.breakEvenYears * 12)} months`
        : "Won't pay for itself before retirement";

    const summaryIcon = r.notRecognized
      ? '<svg width="14" height="14" viewBox="0 0 28 28" fill="none" style="vertical-align:-2px;flex-shrink:0"><circle cx="14" cy="14" r="14" fill="#c2832b"/><path d="M14 8v7M14 18v1.5" stroke="white" stroke-width="2.5" stroke-linecap="round"/></svg>'
      : r.worthIt
        ? '<svg width="14" height="14" viewBox="0 0 28 28" fill="none" style="vertical-align:-2px;flex-shrink:0"><circle cx="14" cy="14" r="14" fill="#4a8c63"/><path d="M8 14l4 4 8-8" stroke="white" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/></svg>'
        : '<svg width="14" height="14" viewBox="0 0 28 28" fill="none" style="vertical-align:-2px;flex-shrink:0"><circle cx="14" cy="14" r="14" fill="#9c8870"/><path d="M9 9l10 10M19 9L9 19" stroke="white" stroke-width="2.5" stroke-linecap="round"/></svg>';
    const summaryVerdict = r.notRecognized
      ? 'Lane not recognized'
      : r.worthIt
        ? `Pays for itself in ${Math.round(r.breakEvenYears * 12)} months`
        : "Won't pay for itself";

    html += `
    <details style="border: 1px solid #d6cbbf; border-radius: 10px; margin-bottom: 10px; overflow: hidden;"${i === 0 ? ' open' : ''}>
      <summary style="padding: 12px 16px; cursor: pointer; background: #f5f0eb; display: flex; align-items: center; justify-content: space-between; gap: 8px; list-style: none;">
        <div style="min-width: 0;">
          <div style="font-weight: 600; color: #241f1c; font-size: 0.9rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${r.district}${r.no_cba ? '<span onclick="event.stopPropagation();_showNoCbaTooltip(event)" style="cursor:pointer;color:#d97706;font-size:22px;margin-left:3px;font-weight:700;user-select:none;vertical-align:middle;line-height:0;">*</span>' : ''}</div>
          <div style="font-size: 0.78rem; color: ${r.worthIt ? '#3a6b4e' : r.notRecognized ? '#c2832b' : '#6b5c4d'}; margin-top: 2px; display: flex; align-items: center; gap: 4px;">${summaryIcon} ${summaryVerdict}</div>
        </div>
        <span style="font-size: 0.75rem; color: #a39585; flex-shrink: 0;">details</span>
      </summary>
      <div style="padding: 16px 20px;">
        <div style="font-size: 0.85rem; color: #6b5c4d; margin-bottom: 12px;">${laneLabel} &nbsp;•&nbsp; ${r.experience} yrs exp</div>
        <div class="roi-stat-grid" style="display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-bottom: 12px;">
          <div style="background: #e8f2ec; border: 1px solid #7daa8e; border-radius: 8px; padding: 12px; text-align: center;">
            <div style="font-size: 0.7rem; color: #3a6b4e; font-weight: 600; text-transform: uppercase; margin-bottom: 4px;">Annual Increase</div>
            <div style="font-size: 1.15rem; font-weight: 700; color: ${r.annualIncrease > 0 ? '#241f1c' : '#c2410c'};">
              ${r.notRecognized ? '—' : `+$${r.annualIncrease.toLocaleString()}`}
            </div>
            ${!r.notRecognized ? `<div style="font-size:0.75rem;color:#5a8c6a;">+${r.percentIncrease.toFixed(1)}%/yr</div>` : ''}
          </div>
          <div style="background: #f5f0eb; border: 1px solid #ddd5c8; border-radius: 8px; padding: 12px; text-align: center;">
            <div style="font-size: 0.7rem; color: #9c8870; font-weight: 600; text-transform: uppercase; margin-bottom: 4px;">Break-Even</div>
            <div style="font-size: 1.15rem; font-weight: 700; color: ${r.notRecognized || r.breakEvenYears > r.yearsRemaining ? '#c2410c' : '#241f1c'};">${fmtBreakEven(r)}</div>
          </div>
          <div style="background: #e8f2ec; border: 1px solid #7daa8e; border-radius: 8px; padding: 12px; text-align: center;">
            <div style="font-size: 0.7rem; color: #3a6b4e; font-weight: 600; text-transform: uppercase; margin-bottom: 4px;">Lifetime Gain</div>
            <div style="font-size: 1.15rem; font-weight: 700; color: ${r.lifetimeGain > 0 ? '#241f1c' : '#c2410c'};">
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
            ? `<li>Breaks even in <strong>${Math.round(r.breakEvenYears * 12)} months</strong>.</li>`
            : !r.notRecognized
              ? `<li>Doesn't pay for itself within ${r.yearsRemaining} years.</li>`
              : ''
          }
        </ul>
      </div>
    </details>`;
  });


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


// Global exports
if (typeof window !== 'undefined') {
  window.calculateLaneROI = calculateLaneROI;
  window.calculateMultiDistrictROI = calculateMultiDistrictROI;
  window.displayLaneROIResults = displayLaneROIResults;
  window.renderSingleROICard = renderSingleROICard;
  window.renderMultiROIView = renderMultiROIView;
  window.DEGREE_COSTS = DEGREE_COSTS;
}
