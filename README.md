# School Jobs Direct

A public K-12 school district job board. Aggregates job postings across multiple ATS platforms (Applitrack, RedRover, SchoolSpring, Oracle HCM, Workday, PeopleSoft) into one searchable site with daily email alerts.

## Deploy to Render

### 1. Push to GitHub
```bash
git init
git add .
git commit -m "Initial commit"
gh repo create school-jobs-direct --public --push
```

### 2. Create Render Account
Go to [render.com](https://render.com) and sign up (free).

### 3. Deploy via Blueprint
1. Click **New** > **Blueprint**
2. Connect your GitHub repo
3. Render will detect `render.yaml` and create:
   - A web service (with Docker)
   - A Postgres database
4. Set these environment variables in the Render dashboard:
   - `GMAIL_ADDRESS` — your Gmail address (for sending alerts)
   - `GMAIL_APP_PASSWORD` — Gmail App Password ([get one here](https://support.google.com/accounts/answer/185833))

### 4. Done
Your site will be live at `https://school-jobs-direct.onrender.com` (or similar).

The scraper runs automatically every day at 8:00 AM UTC.

## Local Development

```bash
# Install dependencies
pip install -r requirements.txt
playwright install chromium

# Set environment variables
export DATABASE_URL="postgresql://user:pass@localhost/schooljobs"
export GMAIL_ADDRESS="you@gmail.com"
export GMAIL_APP_PASSWORD="your-app-password"
export RUN_SCRAPER="true"

# Run
uvicorn web.app:app --reload
```

## Adding Districts

Districts can be added through the website's "Add District" page, or by editing `config/district_registry.yaml`.

## Supported ATS Platforms
- **Applitrack/Frontline** — most common in K-12
- **RedRover K12** — growing platform, requires Playwright
- **SchoolSpring/PowerSchool** — REST API
- **Oracle HCM Cloud** — large urban districts, requires Playwright
- **Workday** — JSON API
- **PeopleSoft** — requires Playwright
- **EdJoin** — REST API (California districts)
- **Infor/Paradox** — preloaded JSON
