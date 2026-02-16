```
# 🎯 OneBoard K12 - Developer Handover Guide

**Welcome to the team!** This guide will get you from zero to productive in 30 minutes.

---

## 📁 Quick Reference: Where Everything Lives

| **What You Need** | **Where It Lives** | **File** |
|-------------------|-------------------|----------|
| Add a new API endpoint | `web/routes/` | Choose appropriate router |
| Change scraping logic | `web/services/scrape_orchestrator.py` | ScrapeOrchestrator class |
| Modify email templates | `web/services/email_report_builder.py` | EmailReportBuilder methods |
| Add data validation | `web/services/salary_validator.py` | Validation functions |
| Database queries | `storage/postgres_db.py` | PostgresDB class |
| Add a new district | `config/district_registry.yaml` | YAML config |
| Run tests | `tests/` | `pytest tests/` |
| Environment config | `.env` | Copy from `.env.example` |
| Dependency injection | `web/dependencies.py` | Singleton instances |
| Middleware (rate limiting, etc.) | `web/middleware.py` | Middleware functions |

---

## 🚀 Quick Start (5 Minutes)

### 1. Clone and Setup

```bash
git clone <repo-url>
cd school-jobs-direct

# Copy environment template
cp .env.example .env

# Edit .env with your credentials
# DATABASE_URL, GMAIL_ADDRESS, GMAIL_APP_PASSWORD, ADMIN_API_KEY

# Install dependencies
pip install -r requirements.txt

# Run database migrations
psql $DATABASE_URL < migrations/001_add_scraper_failures.sql

# Start development server
uvicorn web.app:app --reload --port 8000
```

### 2. Verify It Works

```bash
# Health check
curl http://localhost:8000/health

# Get jobs
curl http://localhost:8000/api/jobs

# Open browser
open http://localhost:8000
```

---

## 📐 Application Architecture

### **Modular Structure** (New as of Phase 3 refactoring)

```
web/
├── app.py                    # ⭐ SLIM ENTRY POINT (25 lines)
├── dependencies.py           # Dependency injection container
├── middleware.py             # Rate limiting, security headers
│
├── routes/                   # 🛤️ FastAPI routers (HTTP layer)
│   ├── public.py             # Homepage, job search, SEO
│   ├── wizard.py             # Salary calculator
│   ├── admin.py              # Admin operations
│   ├── subscription.py       # Email alerts
│   └── contact.py            # Contact forms
│
├── services/                 # 🧠 Business logic (domain layer)
│   ├── scrape_orchestrator.py   # Scraping coordination
│   ├── email_service.py          # Email sending
│   ├── email_report_builder.py   # HTML email generation
│   └── salary_validator.py       # Data validation
│
├── static/                   # CSS, JS, images
└── templates/                # Jinja2 HTML templates
```

### **Why This Structure?**

✅ **Testable**: Each module can be unit tested in isolation
✅ **Maintainable**: Single Responsibility Principle
✅ **Scalable**: Easy to add new features without touching existing code
✅ **Acquisition-Ready**: Professional structure that impresses buyers

---

## 🎓 Common Tasks

### Task 1: Add a New API Endpoint

**Example: Add bookmarking feature**

**Step 1**: Choose the appropriate router
```bash
# Public feature? → web/routes/public.py
# Admin feature? → web/routes/admin.py
# New domain? → Create web/routes/bookmarks.py
```

**Step 2**: Define the route
```python
# web/routes/public.py

@router.post("/api/bookmarks")
async def create_bookmark(
    job_id: str,
    user_email: str,
    db: PostgresDB = Depends(get_db)  # ← Dependency injection
):
    db.add_bookmark(job_id, user_email)
    return {"message": "Bookmark added"}
```

**Step 3**: Add database method
```python
# storage/postgres_db.py

def add_bookmark(self, job_id: str, user_email: str):
    with self._cursor() as cur:
        cur.execute(
            "INSERT INTO bookmarks (job_id, user_email) VALUES (%s, %s)",
            (job_id, user_email)
        )
```

**Step 4**: Write tests
```python
# tests/test_routes/test_public.py

def test_create_bookmark():
    response = client.post("/api/bookmarks", json={
        "job_id": "abc123",
        "user_email": "user@example.com"
    })
    assert response.status_code == 200
```

---

### Task 2: Modify Salary Calculator Logic

**⚠️ CRITICAL**: Experience caps (e.g., Jeffco 6-year limit) are **NEVER hardcoded**

**Where the logic lives**:
1. **Database**: `salary_rules.max_entry_experience` column
2. **Route**: `web/routes/wizard.py::calculate_salary()`
3. **Validation**: `web/services/salary_validator.py`

**Example: Change how experience caps are applied**

```python
# web/routes/wizard.py (line ~130)

# Current logic:
credited_exp = min(experience, max_exp) if max_exp else experience

# If you need to change this, modify HERE and ONLY here
# The experience cap comes from the database, not code
```

**Testing the change**:
```bash
# Test with real district
curl -X POST http://localhost:8000/api/calculate-salary \
  -H "Content-Type: application/json" \
  -d '{
    "district": "Jefferson County R-1",
    "experience": 15,
    "lane": "MA",
    "nbct": false
  }'

# Should return credited_experience: 6 (Jeffco's cap)
```

---

### Task 3: Add a New District

**Step 1**: Add to database
```sql
INSERT INTO districts (name, url, scraper, region, city_state, active)
VALUES (
    'New District Name',
    'https://new-district.com/careers',
    'applitrack',  -- or 'redrover', 'workday', etc.
    'Colorado',
    'Denver, CO',
    TRUE
);
```

**Step 2**: Test the scraper
```bash
curl "http://localhost:8000/api/admin/scrape-test?district=New+District+Name" \
  -H "X-Admin-Key: your-admin-key"
```

**Step 3**: If scraper works, it's live! 🎉
```bash
# Trigger full scrape
curl -X POST "http://localhost:8000/api/admin/trigger-scrape" \
  -H "X-Admin-Key: your-admin-key"
```

---

### Task 4: Change Email Templates

**All email HTML is in**: `web/services/email_report_builder.py`

**Example: Add a new section to scrape audit emails**

```python
# web/services/email_report_builder.py

def add_my_new_section(self, data: List[dict]) -> "EmailReportBuilder":
    """Add my custom section."""
    if not data:
        return self

    html = (
        f"<h2>My New Section</h2>"
        f"<p>Custom content here...</p>"
    )
    self.sections.append(html)
    return self
```

**Use it**:
```python
# web/services/email_service.py

builder = EmailReportBuilder()
builder.add_auto_disabled_section(...)
builder.add_my_new_section(my_data)  # ← Your new section
html = builder.build()
```

---

### Task 5: Add Validation Rules

**All validation logic is in**: `web/services/salary_validator.py`

**Example: Add validation for stipends**

```python
# web/services/salary_validator.py

def validate_stipend(stipend_name: str, amount: int) -> None:
    """Validate stipend amount."""
    if amount < 0:
        raise SalaryValidationError(f"Stipend {stipend_name} cannot be negative")

    if amount > 10_000:  # Max $10k per stipend
        raise SalaryValidationError(f"Stipend {stipend_name} exceeds maximum $10,000")
```

**Use it in routes**:
```python
# web/routes/wizard.py

from services.salary_validator import validate_stipend

validate_stipend("NBCT", 3000)  # ✅ OK
validate_stipend("Bonus", -500)  # ❌ Raises SalaryValidationError
```

---

## 🧪 Testing

### Run All Tests
```bash
pytest tests/ -v
```

### Run Specific Test File
```bash
pytest tests/test_scrape_orchestrator.py -v
```

### Run With Coverage
```bash
pytest --cov=web --cov=services --cov-report=html
open htmlcov/index.html
```

### Current Test Coverage
- ✅ Salary validator: 18 tests
- ✅ Scrape orchestrator: 9 tests
- ✅ Email services: 23 tests
- **Total: 50 tests, all passing** ✨

---

## 🔒 Security

### Admin Endpoints
All `/admin/*` and `/api/admin/*` endpoints require authentication:

```bash
# Correct ✅
curl -H "X-Admin-Key: your-secret-key" \
  http://localhost:8000/api/admin/trigger-scrape

# Fails with 403 ❌
curl http://localhost:8000/api/admin/trigger-scrape
```

### Generate Admin API Key
```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
# Add to .env as ADMIN_API_KEY
```

### Rate Limiting
- `/api/*` endpoints: 10 requests per 60 seconds per IP
- Configured in `web/middleware.py::rate_limit_middleware()`

---

## 🐛 Debugging

### Enable Debug Logging
```python
# web/app.py or any module
import logging
logging.basicConfig(level=logging.DEBUG)
```

### Check Database
```bash
psql $DATABASE_URL

# View tables
\dt

# Check jobs
SELECT COUNT(*) FROM jobs;

# Check districts
SELECT name, active, scraper FROM districts;
```

### Test a Single Scraper
```bash
# From Python shell
python3
>>> from scrapers.registry import get_scraper
>>> config = {"name": "DPS", "url": "...", "scraper": "applitrack"}
>>> scraper = get_scraper(config, {})
>>> listings = scraper.fetch_listings()
>>> len(listings)
```

---

## 📚 Key Concepts

### Dependency Injection

**Don't do this** ❌:
```python
@router.get("/api/jobs")
async def get_jobs():
    db = PostgresDB(os.environ.get("DATABASE_URL"))  # Bad!
    return db.get_all_jobs()
```

**Do this instead** ✅:
```python
from web.dependencies import get_db

@router.get("/api/jobs")
async def get_jobs(db: PostgresDB = Depends(get_db)):  # Good!
    return db.get_all_jobs()
```

**Why?** Singleton pattern, easier testing (can inject mocks), cleaner code.

---

### Service-Oriented Architecture

**Routes** = HTTP layer (request/response handling)
**Services** = Business logic (calculations, orchestration)
**Storage** = Database layer (queries only)

**Flow**:
```
HTTP Request → Route → Service → Storage → Database
                ↓         ↓         ↓
            Validation  Logic   Queries
```

---

### Data Logic Protection

**❌ NEVER hardcode business rules in multiple places**

**Bad**:
```python
# web/routes/wizard.py
if district == "Jefferson County R-1":
    credited_exp = min(experience, 6)  # HARDCODED!

# web/routes/admin.py
if district == "Jefferson County R-1":
    credited_exp = min(experience, 6)  # DUPLICATED!
```

**Good**:
```python
# Database (single source of truth)
SELECT max_entry_experience FROM salary_rules WHERE district_name = %s

# Code (reads from database)
credited_exp = min(experience, max_exp) if max_exp else experience
```

---

## 🚢 Deployment

### Local Development
```bash
uvicorn web.app:app --reload --port 8000
```

### Production (Render.com)
```dockerfile
CMD ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000"]
```

Environment variables set in Render dashboard.

---

## 📞 Getting Help

### Documentation
- **Architecture**: `ARCHITECTURE.md`
- **API Docs**: http://localhost:8000/api/docs (Swagger UI)
- **Test Docs**: `tests/README.md`

### Code Comments
Every module has docstrings explaining:
- What it does
- How to use it
- Example usage

### Ask Questions
- **GitHub Issues**: For bugs and feature requests
- **Code Comments**: Use `# TODO:` and `# FIXME:` liberally

---

## ✅ Checklist for New Features

Before submitting a PR, ensure:

- [ ] Code follows existing patterns (dependency injection, service layer)
- [ ] Business logic is in `services/`, not `routes/`
- [ ] Database queries are in `storage/postgres_db.py`
- [ ] Added unit tests (target: 80%+ coverage)
- [ ] Updated relevant documentation
- [ ] Tested locally with `pytest tests/`
- [ ] Ran full scrape with `curl -X POST /api/admin/trigger-scrape`
- [ ] No hardcoded values (use config files or database)

---

## 🎉 You're Ready!

**Next Steps**:
1. Read `ARCHITECTURE.md` for deep dive
2. Run `pytest tests/ -v` to see tests pass
3. Pick a task from the TODO list
4. Make something awesome! 🚀

**Questions?** Open an issue or ask the team.

**Welcome aboard!** 🎓
```
