/**
 * Comparison Card Generator
 * Generates shareable salary comparison cards for social media
 */

// Color themes for customization
const THEMES = {
  ocean: {
    name: 'Warm Earth',
    primary: '#332e2a',
    secondary: '#3a5a78',
    accent: '#f5f0eb',
    text: '#ffffff'
  },
  forest: {
    name: 'Forest Green',
    primary: '#064e3b',
    secondary: '#10b981',
    accent: '#d1fae5',
    text: '#ffffff'
  },
  sunset: {
    name: 'Sunset Orange',
    primary: '#7c2d12',
    secondary: '#f97316',
    accent: '#ffedd5',
    text: '#ffffff'
  },
  midnight: {
    name: 'Midnight Purple',
    primary: '#4c1d95',
    secondary: '#8b5cf6',
    accent: '#ede9fe',
    text: '#ffffff'
  },
  crimson: {
    name: 'Crimson Red',
    primary: '#7f1d1d',
    secondary: '#ef4444',
    accent: '#fee2e2',
    text: '#ffffff'
  }
};

let currentTheme = 'ocean';
let currentYears = 20;
window.currentYears = 20; // Initialize global value

/**
 * Generate comparison card as PNG image
 */
async function generateComparisonCard(data) {
  const theme = THEMES[currentTheme];

  // Create hidden canvas container
  const cardContainer = document.createElement('div');
  cardContainer.id = 'share-card-container';
  cardContainer.style.position = 'absolute';
  cardContainer.style.left = '-9999px';
  cardContainer.style.width = '1080px';
  cardContainer.style.height = '1080px';
  document.body.appendChild(cardContainer);

  // Build card HTML
  cardContainer.innerHTML = `
    <div style="
      width: 1080px;
      height: 1080px;
      background: ${theme.primary};
      color: ${theme.text};
      padding: 80px 60px;
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      box-sizing: border-box;
    ">
      <!-- Header -->
      <div style="text-align: center;">
        <h1 style="font-size: 48px; font-weight: 700; margin: 0 0 16px; line-height: 1.2;">
          ${data.region} Teacher Salary
        </h1>
        <p style="font-size: 32px; opacity: 0.9; margin: 0;">
          ${data.credentials}
        </p>
      </div>

      <!-- Comparison -->
      <div style="background: rgba(255,255,255,0.1); border-radius: 24px; padding: 48px; margin: 40px 0;">
        <!-- Highest -->
        <div style="margin-bottom: 48px;">
          <div style="font-size: 22px; opacity: 0.75; margin-bottom: 12px; text-transform: uppercase; letter-spacing: 2px; font-weight: 600;">Highest Paying</div>
          <div style="font-size: 40px; font-weight: 700; margin-bottom: 8px;">
            ${data.highest.district}
          </div>
          <div style="font-size: 56px; font-weight: 700; color: ${theme.secondary};">
            $${data.highest.annual.toLocaleString()}/year
          </div>
        </div>

        <!-- Divider -->
        <div style="height: 2px; background: rgba(255,255,255,0.2); margin: 32px 0;"></div>

        <!-- Lowest -->
        <div>
          <div style="font-size: 22px; opacity: 0.75; margin-bottom: 12px; text-transform: uppercase; letter-spacing: 2px; font-weight: 600;">Lowest Paying</div>
          <div style="font-size: 40px; font-weight: 700; margin-bottom: 8px;">
            ${data.lowest.district}
          </div>
          <div style="font-size: 56px; font-weight: 700;">
            $${data.lowest.annual.toLocaleString()}/year
          </div>
        </div>
      </div>

      <!-- Big Stat -->
      <div style="background: ${theme.secondary}; border-radius: 24px; padding: 40px; text-align: center;">
        <div style="font-size: 32px; margin-bottom: 16px; opacity: 0.95;">
          That's a <strong style="font-size: 72px; display: block; margin: 16px 0; line-height: 1;">
            $${data.difference.toLocaleString()}
          </strong> difference over ${currentYears} years!
        </div>
      </div>

      <!-- Footer -->
      <div style="text-align: center; margin-top: 40px;">
        <div style="font-size: 28px; opacity: 0.8; margin-bottom: 12px;">
          Compare your salary at
        </div>
        <div style="font-size: 40px; font-weight: 700;">
          OneBoard.com/salary-calculator
        </div>
      </div>
    </div>
  `;

  // Convert to image using html2canvas
  try {
    const canvas = await html2canvas(cardContainer.querySelector('div'), {
      scale: 2,
      backgroundColor: theme.primary,
      width: 1080,
      height: 1080
    });

    // Clean up
    document.body.removeChild(cardContainer);

    // Convert to blob
    return new Promise((resolve) => {
      canvas.toBlob(resolve, 'image/png');
    });
  } catch (error) {
    console.error('Error generating card:', error);
    document.body.removeChild(cardContainer);
    throw error;
  }
}

/**
 * Share card via Web Share API or download
 */
async function shareComparisonCard(data) {
  // Show loading state
  const shareBtn = document.getElementById('share-btn');
  const originalText = shareBtn.innerHTML;
  shareBtn.innerHTML = '⏳ Generating...';
  shareBtn.disabled = true;

  try {
    const blob = await generateComparisonCard(data);
    const file = new File([blob], 'salary-comparison.png', { type: 'image/png' });

    // Try native share
    if (navigator.share && navigator.canShare({ files: [file] })) {
      await navigator.share({
        title: `${data.region} Teacher Salary Comparison`,
        text: `I compared teacher salaries across ${data.region}. The gap is shocking! Check it out:`,
        files: [file]
      });
    } else {
      // Fallback: Download image
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'salary-comparison.png';
      a.click();
      URL.revokeObjectURL(url);

      showToast('Image downloaded! Share it on social media.', 'success');
    }
  } catch (error) {
    console.error('Share error:', error);
    showToast('Failed to generate share card. Please try again.', 'error');
  } finally {
    shareBtn.innerHTML = originalText;
    shareBtn.disabled = false;
  }
}

/**
 * Copy share text to clipboard
 */
function copyShareText(data) {
  const text = `🏆 ${data.region} Teacher Salary Comparison

${data.credentials}

🏆 Highest: ${data.highest.district} - $${data.highest.annual.toLocaleString()}/year
❌ Lowest: ${data.lowest.district} - $${data.lowest.annual.toLocaleString()}/year

That's a $${data.difference.toLocaleString()} difference over ${currentYears} years!

Compare your salary: OneBoard.com/salary-calculator`;

  navigator.clipboard.writeText(text).then(() => {
    showToast('Share text copied to clipboard!', 'success');
  }).catch(() => {
    showToast('Failed to copy text', 'error');
  });
}

/**
 * Share to specific platform
 */
function shareToReddit(data) {
  const title = `${data.region} Teacher Salary Comparison - The gap is shocking`;
  const text = `**My Credentials:** ${data.credentials}

🏆 **Highest paying:** ${data.highest.district} - $${data.highest.annual.toLocaleString()}/year
❌ **Lowest paying:** ${data.lowest.district} - $${data.lowest.annual.toLocaleString()}/year

**That's a $${data.difference.toLocaleString()} difference over ${currentYears} years!**

I used [OneBoard.com/salary-calculator](https://oneboard.com/salary-calculator) to compare all districts.

What's your district paying? Drop it below 👇`;

  const url = `https://reddit.com/r/Teachers/submit?title=${encodeURIComponent(title)}&text=${encodeURIComponent(text)}`;
  window.open(url, '_blank');
}

function shareToTwitter(data) {
  const text = `I compared teacher salaries across ${data.region}.

🏆 Highest: $${data.highest.annual.toLocaleString()}
❌ Lowest: $${data.lowest.annual.toLocaleString()}

That's $${data.difference.toLocaleString()} over ${currentYears} years! 🤯

Compare yours:`;

  const url = `https://twitter.com/intent/tweet?text=${encodeURIComponent(text)}&url=${encodeURIComponent('https://oneboard.com/salary-calculator')}`;
  window.open(url, '_blank');
}

function shareToFacebook() {
  const url = `https://www.facebook.com/sharer/sharer.php?u=${encodeURIComponent('https://oneboard.com/salary-calculator')}`;
  window.open(url, '_blank', 'width=600,height=400');
}

/**
 * Show toast notification
 */
function showToast(message, type = 'info') {
  const container = document.getElementById('toast-container');
  if (!container) return;

  const toast = document.createElement('div');
  toast.className = `toast toast-${type}`;
  toast.innerHTML = `
    <span>${message}</span>
    <button class="toast-close" onclick="this.parentElement.remove()">×</button>
  `;

  container.appendChild(toast);

  setTimeout(() => {
    toast.classList.add('toast-out');
    setTimeout(() => toast.remove(), 250);
  }, 4000);
}

/**
 * Update theme
 */
function updateTheme(themeName) {
  currentTheme = themeName;

  // Update UI
  document.querySelectorAll('.theme-option').forEach(opt => {
    opt.classList.remove('theme-selected');
  });
  document.querySelector(`[data-theme="${themeName}"]`).classList.add('theme-selected');

  // Update preview (if visible)
  const preview = document.getElementById('theme-preview');
  if (preview) {
    const theme = THEMES[themeName];
    preview.style.background = theme.primary;
    preview.querySelector('.theme-preview-accent').style.background = theme.secondary;
  }
}

/**
 * Update years slider
 */
function updateYearsSlider(years) {
  currentYears = years;
  window.currentYears = years; // Ensure global scope for recalculation
  document.getElementById('years-value').textContent = `${years} years`;

  // Recalculate totals
  recalculateComparison();
}

/**
 * Initialize on page load
 */
if (typeof window !== 'undefined') {
  window.generateComparisonCard = generateComparisonCard;
  window.shareComparisonCard = shareComparisonCard;
  window.copyShareText = copyShareText;
  window.shareToReddit = shareToReddit;
  window.shareToTwitter = shareToTwitter;
  window.shareToFacebook = shareToFacebook;
  window.updateTheme = updateTheme;
  window.updateYearsSlider = updateYearsSlider;
  window.THEMES = THEMES;
}
