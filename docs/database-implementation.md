# OwnBooks CAS – Database Implementation

## 1. Overview
Implemented the database layer for the OwnBooks CAS application using PostgreSQL, SQLAlchemy ORM and Alembic.

The database stores CAS report metadata, processing jobs, investment holdings, transactions, arbitrage fund reference data, processing results and configuration rules.

## 2. Technology Stack
- PostgreSQL 14 – Relational database
- Python – Backend programming
- SQLAlchemy – ORM and database operations
- Alembic – Database schema migrations
- Psycopg 3 – PostgreSQL driver
- Pytest – Testing

## 3. Database Schema

Seven tables were implemented:

| Table | Purpose |
|---|---|
| reports | Stores CAS report metadata |
| jobs | Tracks report processing jobs |
| holdings | Stores mutual fund holdings |
| transactions | Stores investment transactions |
| arbitrage_funds | Stores arbitrage fund reference data |
| results | Stores analysis results in JSON format |
| config_rules | Stores application configuration |

## 4. Database Integrity
Implemented:
- UUID primary keys.
- Foreign key relationships.
- Unique constraints to prevent duplicate records.
- Check constraints for valid statuses and non-negative financial values.
- Cascading relationships between dependent records.

Sensitive investor information is not stored directly. An opaque investor reference is used.

## 5. Database Indexing

Implemented single-column indexes on frequently queried fields, including report hashes, investor references, report IDs, holding IDs and ISINs.

Added two composite indexes:

1. `ix_transactions_holding_date` – (holding_id, txn_date)
2. `ix_arbitrage_funds_isin_nav_date` – (isin, nav_date)

These indexes target transaction retrieval by holding and NAV history retrieval by fund.

## 6. Database Migrations

Integrated Alembic to manage database schema changes.

Created and applied migrations for:
- Initial database schema.
- Report description column.
- Report status constraint.
- Holding financial constraints.
- Transaction NAV constraint.
- Arbitrage fund NAV constraint.
- Composite database indexes.

## 7. Performance Benchmarking

Used synthetic benchmark data:
- 1,000 holdings.
- 50,000 transactions.
- 10,000 arbitrage fund records.

Used PostgreSQL `EXPLAIN ANALYZE` to inspect query execution plans.

**Observations:**
- PostgreSQL used the existing holding ID index for transaction retrieval.
- PostgreSQL used the composite arbitrage fund index for ISIN and NAV-date retrieval.
- With bitmap scans disabled for diagnostic purposes, PostgreSQL performed a backward index scan on the composite arbitrage fund index without a separate sorting operation.

The benchmark records were rolled back after testing.

## 8. Testing

Executed the complete project test suite.

| Metric | Result |
|---|---:|
| Total tests | 138 |
| Passed | 138 |
| Failed | 0 |
| Warnings | 1 |

All 138 tests passed.

## 9. Conclusion

The database layer was implemented with relational integrity, validation constraints, indexing and migration management. Database connectivity, CRUD operations, relationships and constraints were tested successfully. Query execution plans were also examined using synthetic benchmark data.