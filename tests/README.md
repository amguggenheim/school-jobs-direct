# OneBoard K12 Test Suite

Unit and integration tests for the OneBoardK12 codebase.

## Running Tests

### Install Test Dependencies
```bash
pip install pytest pytest-cov pytest-asyncio
```

### Run All Tests
```bash
pytest
```

### Run with Coverage
```bash
pytest --cov=web --cov=scrapers --cov=storage --cov-report=html
```

### Run Specific Test File
```bash
pytest tests/test_salary_validator.py
```

### Run with Verbose Output
```bash
pytest -v
```

## Test Structure

```
tests/
├── test_salary_validator.py     # Salary validation unit tests
├── test_scrape_orchestrator.py  # Scrape orchestration service tests
├── test_email_services.py       # Email report builder and service tests
├── test_salary_calculator.py    # (TODO) Salary calculation integration tests
├── test_scrapers.py              # (TODO) Scraper unit tests
├── test_database.py              # (TODO) Database layer tests
└── fixtures/                     # (TODO) Test data fixtures
```

## Writing Tests

### Test Naming Convention
- Test files: `test_*.py`
- Test classes: `Test*`
- Test methods: `test_*`

### Example Test

```python
import pytest
from web.services.salary_validator import validate_salary_amount, SalaryValidationError

def test_valid_salary():
    \"\"\"Valid salary should not raise exception.\"\"\"
    validate_salary_amount(
        amount=65000,
        district="Test District",
        lane="MA",
        experience=5
    )

def test_invalid_salary():
    \"\"\"Invalid salary should raise SalaryValidationError.\"\"\"
    with pytest.raises(SalaryValidationError):
        validate_salary_amount(
            amount=0,
            district="Test District",
            lane="MA",
            experience=5
        )
```

## Test Coverage Goals

- **Critical Path**: 90%+ coverage
  - Salary calculation
  - Data validation
  - Email sending
- **Scrapers**: 70%+ coverage
  - Parser logic
  - Error handling
- **API Endpoints**: 80%+ coverage
  - Request/response validation
  - Error cases

## CI/CD Integration

### GitHub Actions (Future)
```yaml
name: Tests
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v2
      - uses: actions/setup-python@v2
      - run: pip install -r requirements.txt
      - run: pytest --cov
```

## Current Status

✅ **Implemented**:
- Salary validator unit tests (18 test cases)
- Scrape orchestrator unit tests (9 test cases)
  - ScrapeResult data container
  - PlaywrightContext lifecycle management
  - DistrictScraper retry logic
  - ScrapeOrchestrator integration
- Email services unit tests (23 test cases)
  - EmailReportBuilder HTML section builders
  - EmailConfig environment loading
  - EmailService SMTP integration

⏳ **TODO**:
- Salary calculator integration tests
- Scraper unit tests (mocked HTTP responses)
- Database layer tests (use test database)
- API endpoint tests (use FastAPI TestClient)
