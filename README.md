# ClaimFlow

ClaimFlow follows an expense claim from employee submission to manager review and finance payment. The Spring Boot API and React console keep policy decisions, receipt checks and an audit trail together, including when a submission is retried or its text needs a person's correction.

## Why this project

Expense claims become difficult when the same receipt arrives twice, a background job stops, or a reviewer needs to explain a decision later. The project makes those cases visible and recoverable in a local system. Its working receipt input is a text transcription. An image endpoint now feeds OCR text through the same rules, but no OCR engine is bundled, so image reading itself remains open.

## Current milestones

| Area | What works today | Next question |
|---|---|---|
| Claim workflow | Employee, manager and finance routes; fixture JWT roles; database audit history | How should company identity and permissions replace the demo login? |
| Receipt processing | Idempotent submission, duplicate guard, database-backed text job, retries and correction queue | How accurate is actual image OCR on a separately labeled receipt set? |
| Receipt image seam and benchmark contract | `POST /api/claims/image` validates PNG/JPEG bytes and passes OCR text through the existing job, parser, amount, duplicate and correction rules behind an `OcrAdapter` interface. A labelled-receipt manifest validator and field-accuracy scorer (`dev.claimflow.benchmark`) are tested on a synthetic fixture | No OCR engine is bundled (the endpoint returns 503), so no OCR accuracy is measured. The next step is an authorized, human-labelled receipt set and a real adapter scored on it |
| Receipt upload in the console | Since 24 October an employee can attach a PNG or JPEG receipt (5 MiB). The browser checks size, type and leading bytes, shows progress and explains 400, 413, 503 and network failures; each claim records whether its receipt came as text or an image | With no OCR engine the server answers 503 and no claim is created; uploaded image bytes are not stored |
| Multi-instance state changes | Decisions, payments, receipt corrections and extraction lock the claim row (`SELECT … FOR UPDATE`) with a version column as a backstop, and conflicts return 409. A pre-registered two-instance check against one MySQL found that, before the fix, 22 of 40 claims accepted two or three decisions and 15 of 22 approved claims were paid more than once; after it, every criterion passed. A separate ten-minute run on 7 November passed C1–C9 on 3,085 acknowledged claims despite three scheduled API kills | These are bounded synthetic runs on one laptop. A separate 11 December asynchronous replica check deliberately lost one acknowledged transaction during manual failover; automated failover, network partitions and longer external workloads remain open |
| Database crash recovery | A frozen 11 November check recovered 20 acknowledged pending jobs after a single-node MySQL `SIGKILL` and restart; D1–D6 passed. On 10 December a database kill during a dump left a hand-written prepared XA commit whole and undecided, and the incomplete dump was refused | This tests a database process kill with an authored commit boundary, not the API's own commit path or power/storage loss. The latter was assessed as blocked on this machine |
| Logical backup and restore | An 8 December quiet-point dump restored exact claim, job and audit rows and drained 20/20 pending jobs. A separate 9 December dump excluded a held uncommitted row update. On 10 December another dump excluded a later claim committed through the live API. On 11 December binary-log recovery to a declared position kept claim A and omitted later claim B; continuing replay recovered B exactly once (P1–P8 passed) | All are local synthetic checks on one machine. No off-host backup, automated recovery-point choice, real receipts or production disaster-recovery objective is claimed |
| Review and operations | Five local Chrome flows, including two accessibility flows, a generated OpenAPI contract, claim-transition, decision-latency and upload metrics, and six Prometheus alert rules tested by promtool. An automated audit of 35 console states found zero axe-core violations after fixes | Thresholds are untuned, there is no Alertmanager route, and no alert has fired outside test fixtures. A manual screen-reader pass and testing with disabled users remain open; no WCAG conformance is claimed |

## Run locally

You need Java 21, Maven, Node.js 22+; Docker for the MySQL profile.

```sh
./mvnw verify
cd frontend
npm ci
npm test
npm run build
```

Start the API with `./mvnw spring-boot:run` and, in a second terminal, run `cd frontend && npm run dev` to use the local console. The backend exposes OpenAPI at `/v3/api-docs` and Prometheus metrics at `/actuator/prometheus`: job counts, `claimflow_claim_transitions_total`, `claimflow_approval_latency_seconds` and `claimflow_receipt_uploads_total`, recorded only after the database commit. `ops/prometheus/` holds the alert rules, their promtool tests and scrape configs; `docker compose --profile monitoring up` adds a local Prometheus on 127.0.0.1:19090. The dated [two-instance](docs/MULTI_WORKER_PROTOCOL.md), [API crash and load](docs/CRASH_LOAD_PROTOCOL.md), [database crash](docs/DB_CRASH_PROTOCOL.md), [quiet-point backup](docs/BACKUP_RESTORE_PROTOCOL.md), [held-write backup](docs/IN_FLIGHT_BACKUP_PROTOCOL.md), [committed-write backup](docs/COMMITTED_WRITE_BACKUP_PROTOCOL.md), [commit-in-flight crash](docs/COMMIT_CRASH_BACKUP_PROTOCOL.md), [replica failover](docs/REPLICA_FAILOVER_PROTOCOL.md) and [binary-log point-in-time](docs/BINLOG_PITR_PROTOCOL.md) protocols describe the bounded checks and how to repeat them. The frontend has a Chrome end-to-end suite (`npm run test:e2e`). The recorded local checks before 17 December include 77 Maven tests, 25 Vitest tests, five Chrome flows and the dated recovery cases in [results](RESULTS.md); the first invalid PITR preflight is preserved separately from the passing scored run. On 17 December, after two fixes, 78 backend tests (on JDK 26, without the coverage gate) and 26 Vitest tests passed; the Chrome flows were not rerun.

## Repository map

`src/` is the API and domain logic; `frontend/` contains the review UI; `scripts/` holds MySQL and browser smoke checks.

## Scope

Receipt extraction reads text supplied by the user. The image endpoint and console upload have no OCR engine behind them, and production identity is outside the current implementation. The async worker uses a database-backed queue, and the default H2 database loses its contents on restart. The MySQL profile supports the bounded persistence checks in [results](RESULTS.md). Demo users and keys are for loopback-only use. The automated accessibility audit is not a substitute for a manual screen-reader pass.
