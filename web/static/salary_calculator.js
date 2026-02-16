// Salary Calculator Wizard Logic

let wizardData = {
  district: '',
  experience: 0,
  lane: '',
  nbct: false
};

// District selection
document.getElementById('calc-district').addEventListener('change', function(e) {
  wizardData.district = e.target.value;
  document.getElementById('step1-next').disabled = !e.target.value;
});

// Experience input
document.getElementById('calc-experience').addEventListener('input', function(e) {
  wizardData.experience = parseInt(e.target.value) || 0;
  document.getElementById('step2-next').disabled = !e.target.value || e.target.value < 0;
});

// Enter key handling
document.getElementById('calc-experience').addEventListener('keypress', function(e) {
  if (e.key === 'Enter' && !document.getElementById('step2-next').disabled) {
    e.preventDefault();
    nextStep(3);
  }
});

// Education lane selection
function selectLane(lane) {
  wizardData.lane = lane;
  document.querySelectorAll('.chip-option').forEach(chip => chip.classList.remove('chip-selected'));
  document.querySelector(`[data-value="${lane}"]`).classList.add('chip-selected');
  document.getElementById('calc-lane').value = lane;
  document.getElementById('step3-next').disabled = false;
}

// Wizard navigation
function nextStep(stepNum) {
  document.querySelectorAll('.wizard-step').forEach(step => step.style.display = 'none');
  document.getElementById(`step-${stepNum}`).style.display = 'block';

  // Show experience hint if applicable
  if (stepNum === 2 && wizardData.district) {
    fetchMaxExperience(wizardData.district);
  }
}

function prevStep(stepNum) {
  document.querySelectorAll('.wizard-step').forEach(step => step.style.display = 'none');
  document.getElementById(`step-${stepNum}`).style.display = 'block';
}

function resetCalculator() {
  wizardData = { district: '', experience: 0, lane: '', nbct: false };
  document.getElementById('calc-district').value = '';
  document.getElementById('calc-experience').value = '';
  document.getElementById('calc-lane').value = '';
  document.getElementById('cert-nbct').checked = false;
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

function displayResults(result) {
  const resultsDiv = document.getElementById('salary-results');

  let html = `
    <div style="background: linear-gradient(135deg, #1e3a5f 0%, #2d5a8e 100%); color: white; padding: 32px; border-radius: 8px; margin-bottom: 24px; text-align: center;">
      <div style="font-size: 14px; opacity: 0.9; margin-bottom: 8px;">${result.district}</div>
      <div style="font-size: 48px; font-weight: 700; margin-bottom: 4px;">$${result.total_salary.toLocaleString()}</div>
      <div style="font-size: 16px; opacity: 0.85;">Estimated Annual Salary</div>
    </div>

    <div style="background: #f7fafc; padding: 20px; border-radius: 8px; margin-bottom: 24px;">
      <h4 style="margin: 0 0 16px; color: #2c5282;">Breakdown</h4>
      <table style="width: 100%; border-collapse: collapse;">
        <tr style="border-bottom: 1px solid #e2e8f0;">
          <td style="padding: 12px 0; color: #555;">Base Salary</td>
          <td style="padding: 12px 0; text-align: right; font-weight: 600;">$${result.base_salary.toLocaleString()}</td>
        </tr>
        <tr style="border-bottom: 1px solid #e2e8f0;">
          <td style="padding: 12px 0; color: #555;">Experience Step</td>
          <td style="padding: 12px 0; text-align: right;">${result.credited_experience} years</td>
        </tr>
        <tr style="border-bottom: 1px solid #e2e8f0;">
          <td style="padding: 12px 0; color: #555;">Education Lane</td>
          <td style="padding: 12px 0; text-align: right;">${result.lane}</td>
        </tr>
  `;

  if (result.stipends && result.stipends.length > 0) {
    result.stipends.forEach(stipend => {
      html += `
        <tr style="border-bottom: 1px solid #e2e8f0;">
          <td style="padding: 12px 0; color: #555;">${stipend.name}</td>
          <td style="padding: 12px 0; text-align: right; color: #48bb78;">+$${stipend.amount.toLocaleString()}</td>
        </tr>
      `;
    });
  }

  html += `
      </table>
    </div>
  `;

  if (result.notes) {
    html += `
      <div style="background: #fff3cd; border-left: 4px solid #ffc107; padding: 16px; border-radius: 4px; margin-bottom: 24px;">
        <strong style="color: #856404;">Note:</strong> <span style="color: #856404;">${result.notes}</span>
      </div>
    `;
  }

  html += `
    <div style="font-size: 13px; color: #666; font-style: italic;">
      Based on the ${result.school_year} salary schedule. Always verify with the district's HR department.
    </div>
  `;

  resultsDiv.innerHTML = html;
  nextStep('results');
}
