FROM python:3.11-slim

# Install system dependencies for Playwright
RUN apt-get update && apt-get install -y \
    wget \
    gnupg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install Playwright and Chromium
RUN playwright install chromium && playwright install-deps chromium

# Copy application code
COPY . .

# Expose port
EXPOSE 10000

# Run the web app
CMD ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "10000"]
