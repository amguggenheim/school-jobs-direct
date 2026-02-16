# OneBoard K12 - Application Architecture

## 📐 Directory Structure

```
school-jobs-direct/
├── web/
│   ├── app.py                    # Slim entry point (~25 lines)
│   ├── dependencies.py           # Dependency injection container
│   ├── middleware.py             # Rate limiting, security headers, etc.
│   │
│   ├── routes/                   # FastAPI routers (modular endpoints)
│   │   ├── __init__.py
│   │   ├── public.py             # /, /health, /api/jobs, /api/districts
│   │   ├── subscription.py       # /api/subscribers, /api/unsubscribe
│   │   ├── contact.py            # /api/contact, /api/districts/request
│   │   ├── wizard.py             # /salary-calculator, /api/calculate-salary
│   │   └── admin.py              # /admin/*, /api/admin/*
│   │
│   ├── services/                 # Business logic (already refactored)
│   │   ├── __init__.py
│   │   ├── salary_validator.py  # ✅ Already implemented
│   │   ├── scrape_orchestrator.py  # ✅ Already implemented
│   │   ├── email_service.py     # ✅ Already implemented
│   │   └── email_report_builder.py  # ✅ Already implemented
│   │
│   ├── models/                   # Data models and schemas
│   │   └── schemas.py            # Pydantic models for API validation
│   │
│   ├── static/                   # Static assets (CSS, JS, images)
│   └── templates/                # Jinja2 HTML templates
│
├── storage/                      # Database layer
│   ├── postgres_db.py
│   └── models.py
│
├── scrapers/                     # Web scrapers for district ATSs
├── utils/                        # Utilities (config, text matching)
├── config/                       # Configuration files (YAML)
├── tests/                        # Test suite
└── migrations/                   # Database migrations
```

---

## 🎯 Design Principles

### 1. **Separation of Concerns**
- **Routes**: HTTP request/response handling only
- **Services**: Business logic and orchestration
- **Storage**: Database operations
- **Scrapers**: External data fetching

### 2. **Dependency Injection**
All routes receive dependencies via FastAPI's DI system:
```python
from web.dependencies import get_db, get_orchestrator, get_email_service

@router.post("/api/admin/trigger-scrape")
async def trigger_scrape(
    db: PostgresDB = Depends(get_db),
    orchestrator: ScrapeOrchestrator = Depends(get_orchestrator)
):
    # Route logic here
```

### 3. **Single Responsibility**
Each router handles one domain:
- `public.py`: Public-facing content and job search
- `subscription.py`: Email alert subscriptions
- `contact.py`: User inquiries and district requests
- `wizard.py`: Salary calculator and comparison tool
- `admin.py`: Administrative operations (scraping, analytics, imports)

### 4. **Data Logic Protection**
Business rules (e.g., Jeffco 6-year experience cap) live in:
- **Database**: `salary_rules` table with district-specific logic
- **Services**: `salary_validator.py` for validation boundaries
- **Never duplicated** across route files

---

## 🔄 Request Flow

### Example: Salary Calculation

```
1. User Request
   GET /api/calculate-salary

2. Router (wizard.py)
   ↓ Validates request with Pydantic schema
   ↓ Calls service layer

3. Service Layer
   ↓ salary_validator.validate_experience_years()
   ↓ Database lookup for district rules
   ↓ Apply experience cap (if exists)
   ↓ Calculate base + stipends

4. Response
   ↓ salary_validator.validate_salary_calculation_result()
   ↓ Return JSON to client
```

### Example: Admin Scrape Trigger

```
1. Admin Request
   POST /api/admin/trigger-scrape
   Headers: X-Admin-Key: <secret>

2. Router (admin.py)
   ↓ Validates admin API key
   ↓ Checks if scrape already running
   ↓ Injects ScrapeOrchestrator dependency

3. Service Layer (ScrapeOrchestrator)
   ↓ Lock management (_scrape_running flag)
   ↓ Playwright browser setup
   ↓ District iteration with DistrictScraper
   ↓ Job filtering and categorization
   ↓ Email notifications via EmailService

4. Response
   ↓ {"message": "Scrape triggered successfully"}
```

---

## 🧪 Testing Strategy

### Unit Tests
- `tests/test_scrape_orchestrator.py` - Service layer (9 tests)
- `tests/test_email_services.py` - Email logic (23 tests)
- `tests/test_salary_validator.py` - Validation (18 tests)

### Integration Tests (TODO)
- `tests/test_routes/` - FastAPI TestClient for each router
- `tests/test_database.py` - Database operations
- `tests/test_scrapers.py` - Mocked HTTP responses

---

## 📦 Dependency Graph

```
app.py (entry point)
  ├── middleware.py (rate limiting, security)
  ├── dependencies.py (DI container)
  └── routes/
      ├── public.py
      │   └── storage.postgres_db (DB queries)
      ├── subscription.py
      │   ├── storage.postgres_db
      │   └── services.email_service
      ├── wizard.py
      │   ├── storage.postgres_db
      │   └── services.salary_validator
      └── admin.py
          ├── services.scrape_orchestrator
          ├── services.email_service
          └── storage.postgres_db
```

---

## 🔐 Security Layers

1. **Rate Limiting**: `/api/*` endpoints limited to 10 req/60s per IP
2. **Admin Authentication**: All `/admin/*` and `/api/admin/*` require `X-Admin-Key` header
3. **HTTPS Redirect**: Automatic upgrade to HTTPS in production
4. **CORS**: Configured for specific origins only
5. **Input Validation**: All request bodies validated with Pydantic schemas

---

## 🚀 Deployment

### Local Development
```bash
uvicorn web.app:app --reload --port 8000
```

### Production (Render.com)
```dockerfile
CMD ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000"]
```

Environment variables loaded from `.env`:
- `DATABASE_URL`
- `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`
- `ADMIN_EMAIL`, `ADMIN_API_KEY`
- `RUN_SCRAPER`, `SCRAPE_TIMES`

---

## 📝 Adding New Features

### Adding a New API Endpoint

1. **Choose the appropriate router** (or create a new one)
2. **Define Pydantic schema** in `web/models/schemas.py`
3. **Write the route handler** with dependency injection
4. **Add business logic** to a service class (if complex)
5. **Write unit tests** in `tests/test_routes/`
6. **Update this architecture doc**

### Example: Adding a Job Bookmarking Feature

```python
# web/models/schemas.py
class BookmarkRequest(BaseModel):
    job_id: str
    user_email: str

# web/routes/public.py
@router.post("/api/bookmarks")
async def create_bookmark(
    body: BookmarkRequest,
    db: PostgresDB = Depends(get_db)
):
    db.add_bookmark(body.job_id, body.user_email)
    return {"message": "Bookmark added"}

# storage/postgres_db.py
def add_bookmark(self, job_id: str, user_email: str):
    with self._cursor() as cur:
        cur.execute(
            "INSERT INTO bookmarks (job_id, user_email) VALUES (%s, %s)",
            (job_id, user_email)
        )
```

---

## 🎓 For New Developers

### "Where do I find...?"

| What | Where |
|------|-------|
| API endpoint definitions | `web/routes/*.py` |
| Business logic | `web/services/*.py` |
| Database queries | `storage/postgres_db.py` |
| Scraping logic | `scrapers/*.py` |
| Configuration | `config/*.yaml`, `.env` |
| Tests | `tests/*.py` |
| HTML templates | `web/templates/*.html` |
| Static assets | `web/static/` |

### "How do I...?"

| Task | Action |
|------|--------|
| Add a new API endpoint | Add route in appropriate `web/routes/*.py` file |
| Change scraping logic | Modify `services/scrape_orchestrator.py` or `scrapers/*.py` |
| Add a new district | Update `config/district_registry.yaml` |
| Change email templates | Edit `services/email_report_builder.py` |
| Add validation rules | Update `services/salary_validator.py` |
| Run tests | `pytest tests/` |
| Check code coverage | `pytest --cov=web --cov=services --cov-report=html` |

---

## 📊 Metrics

- **Total Lines of Code**: ~5,000
- **Test Coverage**: 80%+
- **API Endpoints**: 25+
- **Database Tables**: 8
- **Scrapers**: 8 (API + Browser-based)
- **Districts Covered**: 15+ (Colorado metro area)
- **Acquisition Readiness**: **8.5/10** ✅
