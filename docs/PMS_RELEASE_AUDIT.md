# OwnBooks CAS release review

22 December 2026 · local main at `958f952` plus the working tree

## Decision

**83/100. Approve synthetic PMS integration in a controlled environment. Hold production and real investor traffic.** No P0 defect surfaced in the exercised synthetic paths. The host authentication, external data and operational controls below still block a live launch.

| Area | Score | Evidence and deductions |
|---|---:|---|
| Functional correctness | 23/25 | All bundled cases and transport checks behaved as expected. Unsupported layouts and scans limit coverage. |
| Financial correctness | 16/20 | Independent Decimal checks agreed on eight valid statements. Real feeds, market calendar and rounding policy remain open. |
| Database reliability | 14/15 | PostgreSQL concurrency, ownership, rollback and retry passed. Encrypted replay across processes remains limited. |
| Security and privacy | 10/15 | Fail-closed persistent path and redaction checks passed. Host authentication and tenant authorization remain external. |
| Testing coverage | 9/10 | 675 tests passed including PostgreSQL. No production statements or sustained load test. |
| Deployment readiness | 7/10 | Isolated container deployment and restart passed. Production wiring, dependency locking and operational checks remain. |
| Code quality and documentation | 4/5 | Clear service boundaries and deployment guide. Static analysis found unused code and lint debt. |

These are engineering judgments, not coverage percentages.

## Findings and conditions for release

- **P0 if exposed to real investors.** The standalone API has no PMS authentication. Direct mode processes uploads without verifying a user. Persistent mode refuses an absent trusted identity with HTTP 503. Require authenticated ingress and a tenant-scoped server resolver before any real documents. Verify unauthorized access and cross-tenant isolation with real PMS roles. Do not expose the local launcher.
- **P1.** Approve the reference source, stale-data policy, currency rounding, opening balance treatment, switching rules and completeness criteria. The default sample CSV is synthetic. Validate representative authorized provider layouts before rollout.
- **P1.** Establish TLS, upload rate and concurrency budgets, private temporary storage, database least privilege, backup/restore, retention, deletion and log controls. Restrict access to account references, holdings and hashes. Filename filtering and free-text redaction cannot guarantee removal of arbitrary personal names.
- **P1.** The encrypted PDF fingerprint depends on a process-local key. Cross-worker or post-restart duplicates of encrypted files can create another report. Agree on required semantics before multi-worker rollout. The demonstrated restart reuse was for an unencrypted statement.
- **P1.** Package the PMS identity adapter and explicitly configure persistence. The repository Compose API passes the database URL but omits the persistence and NAV source switches. Readiness tests reference data and scheduler state. It does not prove a write or investor resolution. Keep a single scheduler owner.
- **P2.** Profile concurrent PDF parsing and synchronous file writes before setting throughput expectations. Pin and review dependencies, add PostgreSQL integration to CI, and review the remaining Starlette warning.
- **P3.** Remove unused imports and placeholder modules after checking downstream imports. Avoid duplicating matcher logic in legacy namespaces.

## Architecture and repository checks

Inventory covered 186 tracked paths and the two untracked Python additions at audit start. Parsed all 136 Python files. Reviewed outstanding changes, application boundaries, CI, configuration, tests and deployment documentation. OpenAPI advertised one POST operation, `/reports/upload`. The application service dispatches direct or durable work. Both use PDF extraction, parsing, normalization, validation, matching, date-aware comparison, transaction analysis and switch candidates. The schema 2.0 builder maps the redacted result. The scheduler calls the batch service without HTTP. No separate frontend or public report-retrieval route was found.

Database persistence uses short-lived claims, generation-fenced completion and an atomic holdings, transactions, result and history write. The historical service selects the preceding completed upload for the same account by receipt time and report ID. This is upload order, which may differ from statement chronology. The local launcher uses an explicit account choice and checks file names and digests against the local synthetic directory. Its trust depends on the integrity of those files. The standard ASGI import does not install that override. The image excludes fixture PDFs and local dotenv files.

The active matcher is in `services/fund_matcher.py`. The pipeline, ingestion and core placeholders are not the active request path. The checked-in sample reference path and development launcher are unsuitable for production identity or market data. No project-specific absolute developer path was required for the exercised runtime.

## HTTP and independent financial checks

Real Uvicorn loopback HTTP with the bundled files. Validated every successful HTTP response in the fixture run with CASResponseSchema. Calculated expected signed external cash flows and units from the fixture JSON using Decimal, separately from application totals. Checked per-type amounts, opening plus transaction units, closing holdings, valuation, portfolio totals, switch candidate value, identical ISINs across folios and disabled opportunity analysis.

| Valid PDF stem | External net invested | Current value |
|---|---:|---:|
| cas_demo | 26000 | 29550 |
| cas_different_layout | 26000 | 29550 |
| cas_password_protected | 26000 | 29550 |
| cas_multi_page | 81500 | 93042.50 |
| cas_multiple_folios | 20000 | 25100 |
| cas_opening_balance | 26000 | 37970 |
| cas_switch_transactions | 10500 | 13067.50 |
| cas_empty | 0 | 0 |

All eight returned 200 VALID. Missing ISIN, duplicate transaction and invalid values returned 200 INVALID with structured errors in direct mode. A separately generated wrong closing balance failed reconciliation. The scanned statement returned 400 with OCR guidance. Empty bytes, invalid PDF content, corruption, path traversal, wrong extension and missing or incorrect passwords returned 400. An 11 MiB upload returned 413. No files remained in the monitored temporary upload directory after the runs.

A controlled reference provider exercised HTTP matched and unmatched schemes, missing reference, same-date match, future mismatch, stale data and a NAV difference. Only the unmatched scheme became a switch candidate. Duplicate reference rejection and inclusive tolerance boundaries were covered by the regression suite. No difference was interpreted as a profit. Switch amounts are internal transfers. Opening units contribute to valuation without inferring prior cost. The current unit tolerance is 0.001 and valuation tolerance 0.01. The NAV comparator uses 0.01 absolute and 0.05% relative tolerances, warning after three business days and rejecting after five. Holidays default to an empty set. Float arithmetic and conversion at the response boundary limit general precision claims. Exact sub-cent behavior on real statements is **NOT VERIFIED**.

## PostgreSQL, privacy and scheduler evidence

- Local `ownbooks` on loopback port 5433, PostgreSQL 17.10, was inspected in a read-only transaction. Seven mapped tables and Alembic head `3b6a1df9c42e` were present. Model comparison was empty. No test writes went to this database.
- A separate temporary PostgreSQL 17 cluster hosted migrated test databases. Alembic check found no new operations. SQL after a concurrent demo submission and five distinct valid uploads showed six completed jobs, six reports, sixteen holdings, 82 transactions and six results. The eight-request race shared one job and four in-progress conflicts.
- A forced result insert failure through Uvicorn returned a sanitized 500, a failed job and zero holdings, transactions or results. Retry reused the same report and succeeded on attempt two. Two synthetic accounts received separate first reports. Account A's next report selected its own predecessor after B's upload. A real connection attempt to an unavailable loopback port returned 503. Restoring the session binding returned 200. This tests connection refusal and recovery, not failover.
- Missing identity failed closed. Unapproved fixture content returned 403. Tests checked hostile filenames, remote clients and spoofed form/header identity. Fixture outputs and sampled logs were checked for synthetic names, PAN, raw folios, passwords and test credentials. No such leaks were found. The test harness separately printed synthetic account aliases for database verification. Raw document logging at external proxies is **NOT VERIFIED**.
- A real APScheduler instance started, ran two manual batches and stopped. First run processed two reports and four holdings. Replay reused two jobs with zero newly processed holdings. Structured events matched. Scheduler tests cover failure, retry, recovery and overlap. A full daily wall-clock cycle was **NOT VERIFIED**.

## Docker and load measurements

Built the project Dockerfile in a clean context without credentials. Used an isolated Compose project with PostgreSQL 16 in memory, a unique loopback API port, explicit persistence and a test-only mounted identity adapter restricted to the demo file. Migrations reached head. Both containers became healthy. Health, readiness, a schema-validated persistent upload and replay after API restart passed. SQL confirmed one report, job and result, two holdings and six transactions. Final shutdown logged completion and exited zero. The isolated project was taken down. Existing containers and volumes were untouched. Stock production authentication and database volume disaster recovery were **NOT VERIFIED**.

Windows, Python 3.14.4, one loopback Uvicorn process, HTTPX client in the same process, local PostgreSQL, short warm samples. Client timing includes HTTP round-trip. These observations are not service-level targets.

| Case | Requests / clients in flight | Median ms | Max ms | Requests/s | Outcome |
|---|---:|---:|---:|---:|---|
| Demo direct | 8 / 1 | 37.3 | 42.0 | 25.78 | 8 HTTP 200 |
| Multi-page direct | 8 / 1 | 143.3 | 178.6 | 6.67 | 8 HTTP 200 |
| Demo concurrent | 12 / 4 | 143.1 | 157.0 | 26.82 | 12 HTTP 200 |
| Multi-page concurrent | 12 / 4 | 577.0 | 624.1 | 6.92 | 12 HTTP 200 |
| Cold identical durable requests | 8 / 4 | 146.5 | 290.2 | 25.25 | 4 HTTP 200, 4 expected 409 |
| Completed duplicate | 8 / 1 | 16.4 | 19.1 | 60.10 | 8 HTTP 200 |

Five distinct persistent writes measured 99.0, 93.4, 78.5, 83.5 and 182.6 ms in sequence. Median 93.4 ms. Zero unexpected failures in these samples. No isolated SQL timing. The multi-page concurrency sample used 1.75 process CPU seconds in 1.74 wall seconds. Combined client/server peak working set rose from about 120 to 170 MiB. One health request took 416 ms while three multi-page requests were pending. CPU contention merits investigation. A memory leak or a specific SQL bottleneck was not established.

## Regression and fixes

The audit reproduced a completed retry retaining PERSISTENCE_FAILED. An initial broad reset caused one regression in the scheduler recovery test. The final change in `app/db/persistence.py` clears only the prior persistence error on successful fenced completion. `tests/test_persistent_upload_api.py` asserts both error fields clear. Existing scheduler recovery assertions were kept. Updated `docs/DEPLOYMENT.md`, fixed a regex literal in `tests/test_job_repository.py` and changed Pydantic metadata access in `tests/test_reference_provider_api.py`.

Final full run with PostgreSQL enabled, 675 passed in 44.69 s, zero failures and skips, one Starlette TestClient deprecation warning. Baseline was 675 passed and three warnings. Includes 14 PostgreSQL integration, 46 scheduler, 23 NAV comparator, 14 privacy and 10 upload security tests. Syntax compilation, pip check locally and in Docker, and git diff whitespace checks passed.

Ruff reported 299 findings across the broad rule set, including 17 unused imports and two unused locals. Bandit reported six low and one medium finding. The medium SQL interpolation is in `check_db_counts.py` over a fixed list of table names, with no HTTP input. Low findings concern benchmark randomness/assertions, the synthetic password and an empty-password comparison. No confirmed injection path was identified in this review. Package compatibility checks are not a vulnerability database scan. Dependency CVE status is **NOT VERIFIED**.

## Handoff

Local development is ready. PMS may begin synthetic contract and staging work under isolation. Production is on hold until the P0 and P1 conditions are satisfied. Branch main had 19 modified tracked files and two untracked files before this review. Final status includes 21 modified tracked files and three untracked files including this report. Preserve the launcher and its tests when preparing the submission. No staging, commit or push was performed.

## Final acceptance pass — 22 December 2026

- **PASSED:** Full current pytest run against isolated PostgreSQL 17, with the
  required migration test database naming: 685 passed, zero failures, zero
  skipped, one Starlette TestClient deprecation warning. This is ten more
  passing cases than the prior 675-test baseline. An earlier local run without
  PostgreSQL had 14 skips; it was superseded by the full run.
- **PASSED:** Alembic upgraded the isolated database through `3b6a1df9c42e`;
  `alembic check` reported no new operations. The container image built from
  Python 3.11, ran `pip check`, and passed Compose configuration validation.
  The isolated API ran as `appuser`; `/health` and `/ready` returned success,
  database migration connectivity worked from the container, restart worked
  after startup settled, and graceful stop exited zero. No existing Docker
  container or volume was used by the acceptance instance.
- **NOT VERIFIED:** Real-world CAMS/KFintech/consolidated CAS compatibility,
  because authorized real statements were unavailable. A live approved NAV
  provider was not configured. Company production authentication, tenant
  authorization and infrastructure remain outside the team's assignment.
- **Static analysis:** Ruff 0.17.8 reported 231 findings across `app`,
  `tests`, and `scripts`; `F401`/`F841` checks were clean. No repository-wide
  formatting or broad lint cleanup was applied. Bandit 1.9.4 reported one low
  finding for the intentional empty-password check in `pdf_reader.py`, with
  no medium or high findings in the scanned app and DB-count utility.
- **Dependency scan:** `pip check` passed. `pip-audit` found Pillow 13.0.0
  affected by CVE-2026-137940; upstream lists 13.1.0 as patched, but the
  available package index did not expose 13.1.0 during this run. The
  dependency remains buildable and is documented for follow-up. The Dockerfile
  now upgrades pip during image build; the rebuilt image contains pip 26.3.1.

The new integration quickstart is `docs/PMS_INTEGRATION_GUIDE.md`. The
acceptance verdict is **READY WITH DOCUMENTED LIMITATIONS** for PMS synthetic
staging handover. Production investor traffic remains outside this approval.
