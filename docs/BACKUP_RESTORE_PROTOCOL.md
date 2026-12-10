# Isolated MySQL logical-backup restore check (8 December 2026)

Commit this protocol before implementing or running the checker. The data is
synthetic. This is one quiet-point logical dump and restore, not replica
failover, a transaction interrupted during commit, a physical backup, or a
power-loss test.

## Fixed setup and safety

- Use two new disposable MySQL 8.4 data directories and distinct loopback
  ports 13318 (source) and 13319 (restore). Never touch port 5432 or a named
  project volume. Stop the source API before the dump.
- Use the existing packaged Java 21 JAR. With extraction polling disabled,
  acknowledge exactly 20 distinct valid asynchronous synthetic claims and
  require all 20 jobs to remain `PENDING`.
- Require more than 8.1 GiB free before and after the dump and restore.
  Record MySQL settings and the source JAR hash.
- Take `mysqldump --single-transaction --routines --triggers --events
  --databases claimflow` as MySQL root over the source's private socket.
  Hash the dump; do not publish its receipt text or credentials.

## Acceptance criteria

1. All 20 HTTP acknowledgements have distinct IDs and idempotency keys.
   Source SQL has exactly those claims and jobs, each `SUBMITTED`/`PENDING`,
   one `SUBMITTED` audit each, and no unsuccessful Flyway row.
2. Import the dump into a **new** MySQL data directory. Before starting an
   API, source and restored SQL snapshots match exactly for claims, jobs,
   audit actions and Flyway history; no additional row appears.
3. Start a new API with polling enabled against the restored database. Within
   60 seconds, all 20 claims become `IN_REVIEW`, all jobs become `DONE`,
   each claim has exactly one `SUBMITTED` and one `EXTRACTED` audit action,
   and no extra claim/job/audit row appears.
4. Replay one original idempotency key and payload against the new API: HTTP
   success returns the same claim ID and does not add a row or audit event.

Save a machine-readable verdict, exact counts, dump hash and failure reasons.
Preserve failed attempts. Stop both MySQL servers and APIs and remove only the
new data directories and dump after collecting evidence. The result says
nothing about backups taken during active writes or restore-time objectives.
