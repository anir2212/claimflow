# Commit-in-flight database crash during a logical backup (10 December 2026)

Commit this protocol alone before implementing the runner or making a scored run. The
author chose this scenario and every setting below after seeing the three earlier
passing results: the 8 December quiet-point dump and restore, the 9 December dump
taken while one claim update was held uncommitted, and the 10 December dump that
correctly excluded a later committed API write. Nothing here was tuned against a
result of this scenario, because none exists yet.

It tests a boundary none of those three touched: the source database is killed with
`SIGKILL` while a consistent logical dump is still running **and** one commit is in
flight. "In flight" means precisely one point in the commit path: a transaction that
has completed phase one (`XA PREPARE`) and not phase two, so it is durably logged,
holds its row locks, is invisible to readers, and has never been acknowledged to any
client. The application does not expose two-phase commit and this MySQL build is not
a debug build, so there is no way to hold the API's own commit at a named internal
sync point on this machine. The in-flight transaction is therefore a hand-written XA
transaction over the application's own tables, and this run proves the database's
commit-in-flight recovery boundary and the backup boundary, **not** the application's
commit code path. It does not test replica failover, storage or power loss, binary-log
point-in-time recovery, a crash between the engine prepare and the binary-log write,
receipt OCR, or any recovery-time objective.

## Fixed setup and validity

- Start one new disposable MySQL 8.4 data directory as the source on port 13324 and,
  later in the run, a second new disposable directory as the restore target on port
  13325. Run the packaged Java 21 API on port 18088. Never connect to the everyday
  PostgreSQL, to any container, or to any existing project database or volume. Kill
  only the one `mysqld` process id this run started. Preserve all earlier evidence,
  dumps and protocols.
- Require `innodb_flush_log_at_trx_commit` and `sync_binlog` to both read 1 on the
  source before the kill and after the restart, and record the full MySQL settings and
  the JAR SHA-256. Require more than 8 GiB free disk before the kill and after
  cleanup; the workspace floor is 8 GiB on 10 December, higher than the 6 GiB the owner
  waived for the 9 and 10 December runs.
- Acknowledge exactly 20 distinct valid asynchronous synthetic claims through the API
  with extraction polling disabled, each with a distinct idempotency key, and require
  the exact pre-dump snapshot: 20 `SUBMITTED` claims, 20 `PENDING` jobs, one
  `SUBMITTED` audit action each, and no unsuccessful Flyway row. All receipts are
  synthetic text written by the runner.
- Add a disposable `zz_backup_padding` table holding at least 1 MiB of generated text.
  It exists only to keep the dump writer busy while the reader is paused; it is not an
  application table and not a measured workload.
- Run `mysqldump --no-defaults --single-transaction --routines --triggers --events
  --databases claimflow` into a new FIFO and copy the FIFO to a saved file in bounded
  chunks. Pause the reader once it has seen the first ``INSERT INTO `claims` `` record,
  which the protocol treats as proof that the consistent snapshot began and the
  original claims were read.
- With the reader paused, open the in-flight commit in one separate MySQL session:
  `XA START`, `UPDATE claims SET amount_cents = 1975` for the first acknowledged claim
  (from 1850), `UPDATE extraction_jobs SET last_error = '<marker>'` for that claim's
  job (from `NULL`), `XA END`, `XA PREPARE`. Two rows in two tables make the atomicity
  question real. Prove the commit is in flight and undecided: `XA RECOVER` must list
  the transaction id, and a `SELECT ... FOR UPDATE NOWAIT` from another connection on
  that claim row must fail with MySQL error 3572.
- Then `SIGKILL` the source `mysqld` process id. Resume the reader. Restart `mysqld` on
  the same data directory, unlinking only the stale socket file the killed process left.
- An attempt is **invalid**, not failed, if: the claim sentinel is not seen within 15
  seconds; the dump process is not alive at the pause or at the kill; `XA PREPARE` does
  not succeed, `XA RECOVER` does not list the transaction id before the kill, or the
  `NOWAIT` probe returns anything other than lock error 3572; there are not exactly 20
  distinct acknowledged claims or the pre-dump snapshot is not exact; the run's own
  `mysqld` process id is already gone at the kill; a durability setting is not 1; or
  free disk reaches 8 GiB. Invalid attempts are saved under their own label and may be
  retried without changing any criterion in this file. The first attempt that reaches a
  scored verdict is the result and stays reported whatever it says.

## Acceptance

1. **Crash spanning the dump.** The dump process is alive at the pause and at the kill;
   the kill reports the run's own `mysqld` process id; `mysqldump` then exits non-zero;
   and the live API becomes unhealthy within 30 seconds of losing the database.
2. **The backup is detectably unusable.** The saved partial dump is larger than zero
   bytes and contains **zero** `Dump completed` markers, so its incompleteness is
   detectable without a source to compare against. The runner must refuse to restore a
   dump with no completion marker and must record that refusal.
3. **The in-flight commit survives undecided and is not applied.** The restarted source
   logs XA crash recovery and reports one prepared transaction; `XA RECOVER` still
   lists the same transaction id; the first claim's amount still reads 1850 and its
   job's `last_error` still reads `NULL`; and the full claims, jobs, audit and Flyway
   snapshot equals the pre-dump snapshot exactly.
4. **Acknowledged writes are durable and the service returns.** All 20 acknowledged
   claims, their 20 `PENDING` jobs and their 20 `SUBMITTED` audit rows are present
   after crash recovery with no extra or orphan row, and the still-running API returns
   to health within 60 seconds of the restart and reports the same 20 claim ids as
   `SUBMITTED`.
5. **Phase two completes atomically.** `XA COMMIT` of the recovered transaction id
   succeeds, and afterwards **both** rows have changed together: the amount reads 1975
   and the job's `last_error` reads the marker. No other claim, job or audit row
   changes. A half-applied outcome, in either direction, fails this criterion.
6. **A fresh backup of the recovered source restores exactly.** A new dump of the
   recovered source exits 0 with exactly one completion marker; imported into a new,
   empty data directory it produces a snapshot equal to the recovered source snapshot,
   including the committed 1975 amount and the marker.
7. **The restored database serves.** A fresh API with extraction enabled against the
   restored directory becomes healthy, and within 60 seconds all 20 claims are
   `IN_REVIEW`, all 20 jobs are `DONE`, and each claim has exactly one `SUBMITTED` and
   one `EXTRACTED` audit action with no extra row. Replaying one original idempotency
   key and payload returns that claim's original id and adds no claim, job or audit row.
8. **Evidence and cleanup.** Record the protocol, JAR, partial-dump and fresh-dump
   SHA-256 values, the MySQL settings before and after, the killed process id, the
   event order, the exact counts, the two mutated values before and after phase two,
   the free disk before and after, the verdict and every failure reason in JSON. Stop
   only this run's API and `mysqld` processes and remove only this run's FIFO, dumps and
   two disposable data directories. Never remove or edit an earlier dump, evidence file
   or protocol.

A passing run establishes, on one laptop with synthetic claims, that one InnoDB
commit held between phase one and phase two is neither lost nor half-applied when the
server is killed mid-backup, that the acknowledged writes before it survive, that the
dump interrupted by the crash is detectably not a backup, and that a fresh dump of the
recovered directory restores exactly and serves. It is not a durability guarantee for
other hardware, a recovery-time objective, a statement about replicas, or a proof of
all commit-path interleavings.
