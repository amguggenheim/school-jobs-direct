FROM python:3.11-slim

# Install system dependencies for Playwright
RUN apt-get update && apt-get install -y \
    wget \
    gnupg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Create non-root user first so Playwright installs land in its home.
# Chromium is the largest process running in the container and the most
# attractive target for a sandbox escape — running as root means a break
# gets DATABASE_URL, GOOGLE_API_KEY, etc. Running as appuser contains the
# blast radius to what the app process needs.
RUN groupadd --system --gid 1001 appuser \
    && useradd --system --uid 1001 --gid appuser --create-home --shell /usr/sbin/nologin appuser \
    && chown appuser:appuser /app

# Install Python dependencies (as root, so they land in the system site-packages)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install Playwright system deps (must run as root — installs apt packages)
RUN playwright install-deps chromium

# Switch to non-root user before installing the browser binary so it lands
# in /home/appuser/.cache/ms-playwright (writable at runtime).
USER appuser
RUN playwright install chromium

# Copy application code (owned by appuser)
USER root
COPY --chown=appuser:appuser . /app
USER appuser

# Expose port
EXPOSE 10000

# Run the web app
CMD ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "10000"]
