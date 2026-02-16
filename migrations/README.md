# Database Migrations

SQL migration files for OneBoard K12 database schema changes.

## Usage

### Manual Application
```bash
psql $DATABASE_URL < migrations/001_add_scraper_failures.sql
```

### Check Applied Migrations
```sql
-- List all tables
\dt

-- Check if scraper_failures exists
SELECT COUNT(*) FROM scraper_failures;
```

## Migration Files

| File | Description | Date |
|------|-------------|------|
| `001_add_scraper_failures.sql` | Add scraper failure tracking | 2026-02-16 |

## Future: Automated Migrations

Consider adding a migration tool like Alembic or Flyway for production:

```bash
# Alembic example
alembic revision -m "Add scraper_failures"
alembic upgrade head
```
