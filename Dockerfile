FROM python:3.11-slim

# Create non-root user early so Playwright installs to their home
RUN useradd -m -u 1000 appuser

# Install system dependencies for Playwright
RUN apt-get update && apt-get install -y \
    wget \
    gnupg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install Playwright system deps as root, then browser as appuser
RUN playwright install-deps chromium
USER appuser
RUN playwright install chromium

# Copy application code
COPY --chown=appuser:appuser . .

# Expose port
EXPOSE 10000

# Run the web app
CMD ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "10000"]
