// All Districts Salary Comparison

const CA_LANE_LABELS = {
  'BA': "Bachelor's (BA/BS)",
  'BA+15': 'BA + 15 Credits',
  'MA': "Master's (MA/MS)",
  'MA+15': 'MA + 15 Credits',
  'MA+30': 'MA + 30 Credits',
  'MA+45': 'MA + 45 Credits',
  'MA+60': 'MA + 60 Credits',
  'MA+90': 'MA + 90 Credits',
  'PhD': 'Doctorate (PhD/EdD)'
};

function caValidate() {
  const exp = document.getElementById('ca-experience').value;
  const lane = document.getElementById('ca-lane').value;
  const btn = document.getElementById('ca-calculate-btn');
  btn.disabled = !(exp !== '' && parseInt(exp) >= 0 && lane);
}

function caSelectLane(lane) {
  document.querySelectorAll('.ca-chip').forEach(c => c.classList.remove('chip-selected'));
  const chip = document.querySelector(`.ca-chip[data-value="${lane}"]`);
  if (chip) chip.classList.add('chip-selected');
  document.getElementById('ca-lane').value = lane;
  caValidate();
}

document.addEventListener('DOMContentLoaded', function () {
  const expInput = document.getElementById('ca-experience');
  if (expInput) {
    expInput.addEventListener('input', caValidate);
    expInput.addEventListener('keypress', function (e) {
      if (e.key === 'Enter' && !document.getElementById('ca-calculate-btn').disabled) {
        e.preventDefault();
        runCompareAll();
      }
    });
  }
});

async function runCompareAll() {
  const exp = parseInt(document.getElementById('ca-experience').value) || 0;
  const lane = document.getElementById('ca-lane').value;
  const nbct = document.getElementById('ca-nbct').checked;

  if (!lane) return;

  const btn = document.getElementById('ca-calculate-btn');
  btn.disabled = true;
  btn.textContent = 'Comparing...';

  try {
    const url = `/api/salary-compare?lane=${encodeURIComponent(lane)}&experience=${exp}&nbct=${nbct}`;
    const resp = await fetch(url);
    if (!resp.ok) throw new Error(`Server error: ${resp.status}`);
    const data = await resp.json();

    renderCompareAll(data.results, { exp, lane, nbct });
    document.getElementById('ca-step-1').style.display = 'none';
    document.getElementById('ca-results').style.display = 'block';
  } catch (err) {
    console.error('Compare all error:', err);
    showToast('Error comparing districts. Please try again.', 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Compare All Districts →';
  }
}

function renderCompareAll(results, params) {
  const container = document.getElementById('compare-all-results');

  if (!results || results.length === 0) {
    container.innerHTML = `
      <div style="padding: 40px; text-align: center; color: #666; background: #f5f0eb; border-radius: 8px;">
        No salary data found for this education level and experience. Try a different lane.
      </div>`;
    return;
  }

  const highest = results[0].total_salary;
  const lowest = results[results.length - 1].total_salary;
  const spread = highest - lowest;
  const laneLabel = CA_LANE_LABELS[params.lane] || params.lane;
  const credLine = `${params.exp} yr${params.exp !== 1 ? 's' : ''} experience · ${laneLabel}${params.nbct ? ' · NBCT' : ''}`;

  let html = `
    <div style="background: #ffffff; border: 2px solid #c4b8a8; border-bottom: 1px solid #ddd5c8; box-shadow: 0 4px 16px rgba(36,31,28,0.10); padding: clamp(20px, 4vw, 36px); border-radius: 12px 12px 0 0; text-align: center;">
      <div style="margin-bottom: 10px; font-family: 'Playfair Display', Georgia, serif; font-size: 1.35rem; font-weight: 700; color: #332e2a; letter-spacing: -0.01em;">One<span style="color: #3a5a78;">Board</span></div>
      <div style="font-size: 11px; color: #8c7a64; margin-bottom: 6px; text-transform: uppercase; letter-spacing: 1.5px;">All Districts Comparison</div>
      <div style="font-size: clamp(14px, 3vw, 18px); font-weight: 600; margin-bottom: 24px; color: #56493c;">${credLine}</div>
      <div style="display: flex; justify-content: center; gap: clamp(16px, 4vw, 48px); flex-wrap: wrap;">
        <div>
          <div style="font-size: 11px; color: #3a6b4e; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 4px; font-weight: 600;">Highest</div>
          <div style="font-size: clamp(22px, 5vw, 32px); font-weight: 700; color: #241f1c;">$${highest.toLocaleString()}</div>
          <div style="font-size: 12px; color: #5a8c6a; margin-top: 2px;">${results[0].district}</div>
        </div>
        <div style="border-left: 1px solid #ddd5c8; height: 60px; align-self: center;"></div>
        <div>
          <div style="font-size: 11px; color: #9c8870; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 4px; font-weight: 600;">Range</div>
          <div style="font-size: clamp(22px, 5vw, 32px); font-weight: 700; color: #241f1c;">$${spread.toLocaleString()}</div>
          <div style="font-size: 12px; color: #8c7a64; margin-top: 2px;">${results.length} districts</div>
        </div>
        <div style="border-left: 1px solid #ddd5c8; height: 60px; align-self: center;"></div>
        <div>
          <div style="font-size: 11px; color: #b0a492; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 4px; font-weight: 600;">Lowest</div>
          <div style="font-size: clamp(22px, 5vw, 32px); font-weight: 700; color: #8c7a64;">$${lowest.toLocaleString()}</div>
          <div style="font-size: 12px; color: #a89880; margin-top: 2px;">${results[results.length - 1].district}</div>
        </div>
      </div>
    </div>

    <div style="overflow-x: auto; border-radius: 0 0 12px 12px; border: 2px solid #c4b8a8; border-top: none;">
      <table style="width: 100%; border-collapse: collapse; background: #faf8f5; min-width: 480px;">
        <thead>
          <tr style="background: #f5f0eb; color: #9c8870;">
            <th style="padding: 12px 16px; text-align: center; width: 36px; font-weight: 600;">#</th>
            <th style="padding: 12px 16px; text-align: left; font-weight: 600;">District</th>
            <th style="padding: 12px 16px; text-align: right; font-weight: 600; white-space: nowrap;">Base Salary</th>
            <th style="padding: 12px 16px; text-align: right; font-weight: 600;">Stipends</th>
            <th style="padding: 12px 16px; text-align: right; font-weight: 700; white-space: nowrap;">Total</th>
          </tr>
        </thead>
        <tbody>
  `;

  results.forEach((r, i) => {
    const rowBg = i === 0 ? '#d9ede1' : i % 2 === 0 ? '#e8f2ec' : '#f8f8f6';
    const rowStyle = i === 0 ? 'border-left: 3px solid #332e2a;' : '';
    const rankColor = '#241f1c';

    const stipendsApplied = r.stipends_applied.length
      ? r.stipends_applied.map(s => `<span style="color:#332e2a;">+$${s.amount.toLocaleString()} ${s.name}</span>`).join('<br>')
      : '—';

    const stipendsAvail = r.stipends_available.length
      ? `<div style="font-size:11px;color:#94a3b8;margin-top:3px;">Also: ${r.stipends_available.map(s => `${s.name} $${s.amount.toLocaleString()}`).join(', ')}</div>`
      : '';

    html += `
      <tr style="background: ${rowBg}; border-bottom: 1px solid #c4b8a8; ${rowStyle}">
        <td style="padding: 12px 16px; text-align: center; font-weight: 700; font-size: 15px; color: ${rankColor};">${i + 1}</td>
        <td style="padding: 12px 16px;">
          <div style="font-weight: 600; color: #1e293b;">${r.district}</div>
          <div style="font-size: 12px; color: #64748b; margin-top: 2px;">${r.school_year}${r.lane !== params.lane ? ` · Placed in ${r.lane}` : ''}</div>
          ${r.notes ? `<div style="font-size: 11px; color: #d97706; margin-top: 2px;">⚠ ${r.notes}</div>` : ''}
          ${stipendsAvail}
        </td>
        <td style="padding: 12px 16px; text-align: right; color: #475569; font-size: 15px;">$${r.base_salary.toLocaleString()}</td>
        <td style="padding: 12px 16px; text-align: right; font-size: 13px; line-height: 1.6;">${stipendsApplied}</td>
        <td style="padding: 12px 16px; text-align: right; font-weight: 700; font-size: clamp(15px, 3vw, 18px); color: #332e2a;">$${r.total_salary.toLocaleString()}</td>
      </tr>
    `;
  });

  html += `
        </tbody>
      </table>
    </div>
    <div style="font-size: 12px; color: #94a3b8; margin-top: 12px; font-style: italic; text-align: center; padding: 0 8px;">
      Based on 2025–26 salary schedules. Stipends shown are those you qualify for based on your credentials. Always verify final offer with district HR.
    </div>
  `;

  container.innerHTML = html;
}

function resetCompareAll() {
  document.getElementById('ca-experience').value = '';
  document.getElementById('ca-nbct').checked = false;
  document.querySelectorAll('.ca-chip').forEach(c => c.classList.remove('chip-selected'));
  document.getElementById('ca-lane').value = '';
  document.getElementById('ca-calculate-btn').disabled = true;
  document.getElementById('ca-results').style.display = 'none';
  document.getElementById('ca-step-1').style.display = 'block';
  window.scrollTo({ top: 0, behavior: 'smooth' });
}
