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
 * Display Degree ROI results
 */
function displayLaneROIResults(results) {
  const container = document.getElementById('lane-roi-results');

  if (results.length === 0) {
    container.innerHTML = '<p style="color: #666;">No results found. Please check your inputs.</p>';
    return;
  }

  // Sort by break-even time (fastest first)
  results.sort((a, b) => a.breakEvenYears - b.breakEvenYears);

  const best = results[0];
  const worst = results[results.length - 1];

  const experience = results[0].experience || 0;
  const degreeCost = results[0].degreeCost || 0;

  let html = `
    <div style="background: linear-gradient(135deg, #1e3a5f 0%, #2d5a8e 100%); color: white; padding: 32px; border-radius: 12px; margin-bottom: 24px; text-align: center;">
      <div style="margin-bottom: 16px;">
        <img src="/static/logo.png" alt="OneBoard" style="height: 32px; opacity: 0.95;">
      </div>
      <h3 style="margin: 0 0 16px; font-size: 1.5rem;">Degree ROI Analysis</h3>
      <div style="font-size: 1.1rem; opacity: 0.95;">
        ${results[0].currentLane} → ${results[0].targetLane}
      </div>
      <div style="font-size: 0.9rem; opacity: 0.85; margin-top: 8px;">
        ${experience} years of teaching experience • $${degreeCost.toLocaleString()} investment
      </div>
    </div>

    <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 16px; margin-bottom: 32px;">
      <div style="background: #e6f7ed; padding: 20px; border-radius: 10px; border-left: 4px solid #48bb78;">
        <div style="font-size: 0.85rem; color: #276749; margin-bottom: 4px;">Best District</div>
        <div style="font-size: 1.25rem; font-weight: 700; color: #1e3a5f; margin-bottom: 4px;">${best.district}</div>
        <div style="font-size: 0.9rem; color: #666;">Pays for itself in <strong>${best.breakEvenYears.toFixed(1)} years</strong></div>
        <div style="font-size: 0.9rem; color: #276749; font-weight: 700; margin-top: 6px;">+$${best.lifetimeGain.toLocaleString()} lifetime gain</div>
      </div>

      <div style="background: ${worst.worthIt ? '#fff3cd' : '#fee'}; padding: 20px; border-radius: 10px; border-left: 4px solid ${worst.worthIt ? '#ffc107' : '#f56565'};">
        <div style="font-size: 0.85rem; color: ${worst.worthIt ? '#856404' : '#c53030'}; margin-bottom: 4px;">${worst.worthIt ? 'Slowest' : 'Not Worth It'}</div>
        <div style="font-size: 1.25rem; font-weight: 700; color: #1e3a5f; margin-bottom: 4px;">${worst.district}</div>
        <div style="font-size: 0.9rem; color: #666;">
          ${worst.notRecognized
            ? 'Lane not recognized by district'
            : worst.worthIt
              ? `Takes <strong>${worst.breakEvenYears.toFixed(1)} years</strong> to break even`
              : `Won't pay for itself before retirement`
          }
        </div>
        ${!worst.notRecognized ? `<div style="font-size: 0.9rem; color: ${worst.lifetimeGain > 0 ? '#856404' : '#c53030'}; font-weight: 700; margin-top: 6px;">${worst.lifetimeGain > 0 ? '+' : ''}$${worst.lifetimeGain.toLocaleString()} lifetime gain</div>` : ''}
      </div>
    </div>

    <div style="background: white; border-radius: 12px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.1);">
      <table class="roi-results-table" style="width: 100%; border-collapse: collapse;">
        <thead>
          <tr style="background: #1e3a5f; color: white;">
            <th style="padding: 14px; text-align: left; font-weight: 600;">District</th>
            <th style="padding: 14px; text-align: right; font-weight: 600;">Annual Increase</th>
            <th style="padding: 14px; text-align: center; font-weight: 600;" class="hide-mobile-roi">Break-Even</th>
            <th style="padding: 14px; text-align: right; font-weight: 600;" class="hide-mobile-roi">Lifetime Gain</th>
            <th style="padding: 14px; text-align: center; font-weight: 600;">Worth It?</th>
          </tr>
        </thead>
        <tbody>
  `;

  results.forEach((result, index) => {
    const isBest = result === best;
    const isWorst = result === worst;
    const bgColor = isBest ? '#f0fdf4' : isWorst && !result.worthIt ? '#fef2f2' : index % 2 === 0 ? '#f9fafb' : 'white';
    const borderLeft = isBest ? '4px solid #48bb78' : isWorst && !result.worthIt ? '4px solid #f56565' : 'none';

    html += `
      <tr style="background: ${bgColor}; border-left: ${borderLeft};">
        <td style="padding: 14px; font-weight: 600; color: #2d3748;">
          ${result.district}
          ${isBest ? '<span style="color: #48bb78; font-size: 11px; margin-left: 6px;">⚡ BEST</span>' : ''}
          ${result.actualLane !== result.targetLane && !result.notRecognized
            ? `<div style="font-size: 0.75rem; color: #666; font-weight: 400; margin-top: 4px;">Max: ${result.actualLane}</div>`
            : ''
          }
        </td>
        <td style="padding: 14px; text-align: right; font-weight: 600; color: ${result.annualIncrease > 0 ? '#48bb78' : '#c53030'};">
          ${result.notRecognized
            ? '<span style="color: #c53030;">No increase</span><div style="font-size: 0.8rem; color: #c53030; font-weight: 400;">Lane not recognized</div>'
            : result.actualLane !== result.targetLane
              ? `+$${result.annualIncrease.toLocaleString()}/year<div style="font-size: 0.8rem; color: #e67e22; font-weight: 400;">To ${result.actualLane} (+${result.percentIncrease.toFixed(1)}%)</div>`
              : `+$${result.annualIncrease.toLocaleString()}/year<div style="font-size: 0.8rem; color: #666; font-weight: 400;">+${result.percentIncrease.toFixed(1)}%</div>`
          }
          <div class="mobile-roi-details" style="display: none; font-size: 11px; font-weight: 400; margin-top: 6px; color: #666;">
            ${result.notRecognized
              ? 'N/A • $0 lifetime gain'
              : result.breakEvenYears > result.yearsRemaining
                ? `Never breaks even • ${result.lifetimeGain > 0 ? '+' : ''}$${result.lifetimeGain.toLocaleString()} gain`
                : `${result.breakEvenYears.toFixed(1)} yr payback • +$${result.lifetimeGain.toLocaleString()} gain`
            }
          </div>
        </td>
        <td style="padding: 14px; text-align: center; font-weight: 600; font-size: 1.1rem; color: ${result.notRecognized ? '#999' : result.breakEvenYears < 5 ? '#48bb78' : result.breakEvenYears < 10 ? '#666' : '#c53030'};" class="hide-mobile-roi">
          ${result.notRecognized
            ? '<span style="color: #999;">N/A</span><div style="font-size: 0.75rem; font-weight: 400; color: #999;">No payback</div>'
            : result.breakEvenYears > result.yearsRemaining
              ? '<span style="color: #c53030;">Never</span><div style="font-size: 0.75rem; font-weight: 400; color: #c53030;">Before retirement</div>'
              : `${result.breakEvenYears.toFixed(1)}<div style="font-size: 0.75rem; font-weight: 400; color: #666;">years</div>`
          }
        </td>
        <td style="padding: 14px; text-align: right; font-weight: 600; color: ${result.lifetimeGain > 0 ? '#1e3a5f' : '#c53030'};" class="hide-mobile-roi">
          ${result.notRecognized
            ? '<span style="color: #c53030;">$0</span><div style="font-size: 0.8rem; color: #c53030; font-weight: 400;">Not worth it</div>'
            : `${result.lifetimeGain > 0 ? '+' : ''}$${result.lifetimeGain.toLocaleString()}<div style="font-size: 0.8rem; color: #666; font-weight: 400;">over ${result.yearsRemaining} years</div>`
          }
        </td>
        <td style="padding: 14px; text-align: center; font-size: 1.5rem;">
          ${result.worthIt ? '✅' : '❌'}
        </td>
      </tr>
    `;
  });

  html += `
        </tbody>
      </table>
    </div>

    <div style="background: #f7fafc; padding: 20px; border-radius: 10px; margin-top: 24px;">
      <h4 style="color: #1e3a5f; margin: 0 0 12px;">💡 Key Insights</h4>
      <ul style="margin: 0; padding-left: 20px; color: #555; line-height: 1.8;">
        ${(() => {
          // Check if any districts cap at a different lane than requested
          const cappedDistricts = results.filter(r => r.actualLane !== r.targetLane && !r.notRecognized);
          if (cappedDistricts.length > 0) {
            const uniqueLanes = [...new Set(cappedDistricts.map(r => r.actualLane))];
            if (uniqueLanes.length === 1) {
              // All districts cap at the same lane
              return `<li><strong>🎓 Lane Recognition:</strong> These districts recognize ${results[0].currentLane} → ${uniqueLanes[0]} (not ${results[0].targetLane}). Calculations show increase to their highest lane.</li>`;
            } else {
              // Districts cap at different lanes
              const laneInfo = cappedDistricts.map(r => `${r.district} (max: ${r.actualLane})`).join(', ');
              return `<li><strong>🎓 Lane Recognition:</strong> Some districts cap below ${results[0].targetLane}. See "Max:" labels for each district's highest recognized lane.</li>`;
            }
          }
          return '';
        })()}
        ${!worst.notRecognized && best.breakEvenYears < 100
          ? `<li><strong>Best ROI:</strong> ${best.district} pays for your degree ${Math.round(worst.breakEvenYears / best.breakEvenYears)}x faster than ${worst.district}</li>`
          : `<li><strong>Best ROI:</strong> ${best.district} offers the fastest payback at ${best.breakEvenYears.toFixed(1)} years</li>`
        }
        <li><strong>Annual Difference:</strong> ${best.district} pays $${(best.annualIncrease - worst.annualIncrease).toLocaleString()} more per year for your education</li>
        <li><strong>Career Impact:</strong> Over ${results[0].yearsRemaining} years, ${best.district} offers the fastest payback and best return on your degree investment.</li>
        ${worst.notRecognized
          ? `<li><strong>⚠️ Warning:</strong> ${worst.district} doesn't recognize the ${results[0].targetLane} lane - no salary increase</li>`
          : !worst.worthIt
            ? `<li><strong>⚠️ Warning:</strong> In ${worst.district}, this degree won't pay for itself before you retire</li>`
            : ''
        }
      </ul>
    </div>

    <div style="padding: 20px; background: #f7fafc; text-align: center; border-radius: 10px; margin-top: 16px; border-top: 1px solid #e2e8f0;">
      <div style="font-size: 13px; color: #666; margin-bottom: 6px; font-style: italic;">
        All calculations based on 2025-2026 salary schedules. Always verify with district HR.
      </div>
      <div style="font-size: 12px; color: #888; margin-bottom: 8px;">
        Lifetime gain and break-even account for a ${((results[0].colaRate ?? 0.025) * 100).toFixed(1)}% annual COLA compounded on each step — salaries grow each year even when you're already at the top of the schedule.
      </div>
      <div style="font-size: 14px; color: #2c5282; font-weight: 600;">
        oneboardk12.com
      </div>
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
