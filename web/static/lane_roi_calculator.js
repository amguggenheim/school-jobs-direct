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
 * Display Degree ROI results — single district card
 */
function displayLaneROIResults(results) {
  const container = document.getElementById('lane-roi-results');

  if (results.length === 0) {
    container.innerHTML = '<p style="color: #666;">No results found. Please check your inputs.</p>';
    return;
  }

  const r = results[0];
  const verdictColor = r.worthIt ? '#48bb78' : '#f56565';
  const verdictBg    = r.worthIt ? '#f0fdf4' : '#fef2f2';
  const verdictBorder = r.worthIt ? '#48bb78' : '#f56565';

  const breakEvenText = r.notRecognized
    ? 'N/A'
    : r.breakEvenYears > r.yearsRemaining
      ? 'Never'
      : `${r.breakEvenYears.toFixed(1)} yrs`;

  const breakEvenColor = r.notRecognized || r.breakEvenYears > r.yearsRemaining
    ? '#c53030'
    : r.breakEvenYears < 5 ? '#48bb78' : r.breakEvenYears < 10 ? '#666' : '#c53030';

  const laneLabel = r.actualLane !== r.targetLane && !r.notRecognized
    ? `${r.currentLane} → ${r.actualLane} <span style="font-size:0.8rem;opacity:0.75;">(max recognized lane)</span>`
    : `${r.currentLane} → ${r.targetLane}`;

  let html = `
    <div style="background: linear-gradient(135deg, #1e3a5f 0%, #2d5a8e 100%); color: white; padding: 28px 32px; border-radius: 12px; margin-bottom: 20px; text-align: center;">
      <div style="margin-bottom: 12px;">
        <img src="/static/logo.png" alt="OneBoard" style="height: 28px; opacity: 0.95;">
      </div>
      <div style="font-size: 1.35rem; font-weight: 700; margin-bottom: 4px;">${r.district}</div>
      <div style="font-size: 1rem; opacity: 0.9; margin-bottom: 8px;">${laneLabel}</div>
      <div style="font-size: 0.85rem; opacity: 0.75;">${r.experience} yrs experience &nbsp;•&nbsp; $${r.degreeCost.toLocaleString()} investment &nbsp;•&nbsp; ${r.yearsRemaining} yrs remaining</div>
    </div>

    <div style="display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-bottom: 20px;">
      <div style="background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 16px; text-align: center;">
        <div style="font-size: 0.75rem; color: #64748b; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Annual Increase</div>
        <div style="font-size: 1.5rem; font-weight: 700; color: ${r.annualIncrease > 0 ? '#16a34a' : '#c53030'};">
          ${r.notRecognized ? '—' : `+$${r.annualIncrease.toLocaleString()}`}
        </div>
        ${!r.notRecognized ? `<div style="font-size: 0.8rem; color: #666; margin-top: 2px;">+${r.percentIncrease.toFixed(1)}% per year</div>` : '<div style="font-size:0.8rem;color:#c53030;margin-top:2px;">Lane not recognized</div>'}
      </div>

      <div style="background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 16px; text-align: center;">
        <div style="font-size: 0.75rem; color: #64748b; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Break-Even</div>
        <div style="font-size: 1.5rem; font-weight: 700; color: ${breakEvenColor};">${breakEvenText}</div>
        <div style="font-size: 0.8rem; color: #666; margin-top: 2px;">to recoup cost</div>
      </div>

      <div style="background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 16px; text-align: center;">
        <div style="font-size: 0.75rem; color: #64748b; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;">Lifetime Gain</div>
        <div style="font-size: 1.5rem; font-weight: 700; color: ${r.lifetimeGain > 0 ? '#1e3a5f' : '#c53030'};">
          ${r.notRecognized ? '—' : `${r.lifetimeGain > 0 ? '+' : ''}$${r.lifetimeGain.toLocaleString()}`}
        </div>
        <div style="font-size: 0.8rem; color: #666; margin-top: 2px;">over ${r.yearsRemaining} years</div>
      </div>
    </div>

    <div style="background: ${verdictBg}; border: 2px solid ${verdictBorder}; border-radius: 10px; padding: 20px; text-align: center; margin-bottom: 20px;">
      <div style="font-size: 2rem; margin-bottom: 6px;">${r.worthIt ? '✅' : '❌'}</div>
      <div style="font-size: 1.1rem; font-weight: 700; color: ${verdictColor};">
        ${r.notRecognized
          ? 'Lane Not Recognized'
          : r.worthIt
            ? `Worth It — pays for itself in ${r.breakEvenYears.toFixed(1)} years`
            : "Won't pay for itself before retirement"
        }
      </div>
      ${r.worthIt ? `<div style="font-size:0.9rem;color:#555;margin-top:6px;">You'll net +$${r.lifetimeGain.toLocaleString()} after recouping the $${r.degreeCost.toLocaleString()} cost</div>` : ''}
    </div>

    <div style="background: #f7fafc; padding: 18px 20px; border-radius: 10px; margin-bottom: 4px;">
      <h4 style="color: #1e3a5f; margin: 0 0 10px; font-size: 0.95rem;">Key Takeaways</h4>
      <ul style="margin: 0; padding-left: 18px; color: #555; line-height: 1.9; font-size: 0.9rem;">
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
        <li style="font-size:0.8rem;color:#888;">Calculations use 2025–26 salary schedules with a ${((r.colaRate ?? 0.025) * 100).toFixed(1)}% annual COLA. Always confirm lane placement with district HR.</li>
      </ul>
    </div>

    <div style="text-align: center; padding: 12px 0 4px; font-size: 13px; color: #a0aec0; font-weight: 600;">
      oneboardk12.com
    </div>
  `;

  container.innerHTML = html;
}

// Global exports
if (typeof window !== 'undefined') {
  window.calculateLaneROI = calculateLaneROI;
  window.calculateMultiDistrictROI = calculateMultiDistrictROI;
  window.displayLaneROIResults = displayLaneROIResults;
  window.DEGREE_COSTS = DEGREE_COSTS;
}
