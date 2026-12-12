# Binary-log point-in-time recovery between two known writes (11 December 2026)

Commit this protocol alone before implementing the runner or making a scored run. The
author chose this scenario and every setting below after seeing the five earlier
passing results: the 8 December quiet-point dump and restore, the 9 December dump
taken while one claim update was held uncommitted, the 10 December dump that correctly
excluded a later committed API write, the 10 December crash of the source database
while one commit was in flight mid-dump, and the 11 December replica failover. That
failover run deliberately left one transaction, GTID `7861b05c-f4c7-11f1-9559-4527f451bbb5:47`,
durable in its dead primary's binary log and never replayed, and named binary-log
point-in-time recovery as the next step. This protocol does **not** recover that exact
transaction — it belongs to a different, already-removed data directory from a
different run, under a GTID scheme this scenario does not need — but it is the reason
this scenario is written now rather than deferred again. Nothing below was tuned
against a PITR result, because none exists yet.

Before writing this file the author ran one throwaway exploratory spike on this host,
outside the project and deleted afterwards, using one disposable single MySQL 8.4
instance (`--log-bin=binlog --server-id=1`, no replica, no GTID) and one dummy table
with three integer-keyed rows — never the application, never the packaged JAR, never a
claim. It confirmed, in order: that `SHOW BINARY LOG STATUS` reports an exact binlog
file and byte position immediately after a commit; that
`mysqldump --single-transaction --source-data=2` embeds a
`CHANGE REPLICATION SOURCE TO SOURCE_LOG_FILE=..., SOURCE_LOG_POS=...` comment naming
the exact position of the dump's own consistent snapshot, which on this build equalled
the position captured independently right after the last row the snapshot could see;
and that `mysqlbinlog --start-position=N --stop-position=M` cuts the binary log at an
exact byte boundary — replaying up to a captured position excluded the very next
transaction entirely, and resuming replay from that same position afterwards applied
the excluded transaction exactly once, with no gap and no duplicate. No criterion below
was tuned against an application result, because no such result exists.

It tests a boundary none of the five earlier results touched: recovery of the
application's own database to a **declared point in time strictly between two known
writes**, built from one full logical backup plus the one source server's own binary
log, read and replayed after the server that produced them is gone. Two synthetic
application writes bound the point exactly: claim **A**, acknowledged immediately
before the declared point, and claim **B**, acknowledged immediately after it and
standing in for an unwanted write discovered later (an operator mistake or a bug). A
passing run must restore a database that contains A and does **not** contain B — the
falsifiable half that a test which merely replays every binary log to the end could
never fail — and must then show that continuing the very same replay past that point
does recover B, proving the earlier boundary was a chosen cut and not a gap, a missed
transaction, or a failure to catch up.

One disposable MySQL 8.4 instance as the sole source of both the backup and the binary
log, on one laptop, one disk, one kernel, is **not** a production disaster-recovery
claim. There is no physical backup tool, no binlog archiving pipeline or server, no
point-in-time orchestrator, and no automation choosing the recovery point: the runner
declares it and reaches it by hand. There is no GTID and no replica — this run's cut is
a byte position in one binary log file, which is sufficient for a single declared point
and is not a claim about multi-source or multi-file recovery; the run requires and
records that both the backup and the declared point fall inside the one binlog file the
source is currently writing, and treats binlog rotation as a reason the attempt is
invalid rather than something the checker papers over. It is not a recovery-time or
recovery-point objective, not a test of binlog corruption or a storage/power failure,
not a crash at an undecided commit (that is the separate, already-scored commit-in-flight
protocol), not a network partition, not receipt OCR, and not a manual screen-reader pass.

## Fixed setup and validity

- Start one new disposable MySQL 8.4 data directory as the **source** on port 13324
  with `--server-id=1 --log-bin=binlog`, and, later in the run, a second new disposable
  data directory as the **restore target** on port 13325 with no replication options.
  Run the packaged Java 21 API on port 18088. Never connect to the everyday PostgreSQL,
  to any container, or to any existing project database or volume. Kill only the one
  `mysqld` process id this run started as the source. Preserve all earlier evidence,
  dumps and protocols.
- Require `innodb_flush_log_at_trx_commit` and `sync_binlog` to both read 1 and
  `log_bin` to read `ON` on the source, and record the full MySQL settings of both
  servers and the JAR SHA-256. Declare a disk budget of **1 GiB** for both data
  directories, the dump file and the copied binary log together; require more than
  8 GiB free before the kill and after cleanup. The workspace floor is 8 GiB.
- Acknowledge exactly 20 distinct valid asynchronous synthetic baseline claims through
  the API against the source with extraction polling disabled, each with a distinct
  idempotency key, each 1850 cents with a synthetic receipt declaring SGD 18.50, and
  require the exact pre-backup snapshot: 20 `SUBMITTED` claims, 20 `PENDING` jobs, one
  `SUBMITTED` audit action each, and no unsuccessful Flyway row. All receipts are
  synthetic text written by the runner.
- Take the full backup: `mysqldump --no-defaults --single-transaction --source-data=2
  --routines --triggers --events --databases claimflow` into a saved file. Parse its
  single embedded `CHANGE REPLICATION SOURCE TO SOURCE_LOG_FILE=..., SOURCE_LOG_POS=...`
  comment as **BACKUP_POS**, the declared starting coordinate for every later binlog
  replay in this run. The attempt is invalid if the dump contains zero or more than one
  such comment, or if it names a binlog file other than the one currently open.
- Acknowledge claim **A** through the API with a distinct idempotency key. Immediately
  after its 2xx response, call `SHOW BINARY LOG STATUS` on the source and record its
  file and position as **RECOVERY_POINT** — the declared point in time, reached because
  the runner has not yet issued any further write.
- Acknowledge claim **B** through the API with a distinct idempotency key, standing in
  for the unwanted write discovered after the fact. Immediately after its 2xx response,
  record the source's position again as **POST_B_POSITION**, used only to size and
  bound the offline binlog decode, never as a cut point.
- Record the source's full application snapshot a final time, while it is still alive,
  as **PRIMARY_FINAL** (20 baseline claims plus A and B). Copy the one binlog file
  spanning BACKUP_POS to POST_B_POSITION to a separate saved path the restore steps read
  offline; the source is never read again after the kill.
- The disaster trigger is `SIGKILL` of the source `mysqld` process id this run started.
  The source is never restarted in the scored run. Every later recovery step reads only
  the saved dump file and the saved copy of the binary log, never the source again.
- Build the restore target, import the dump, then replay the saved binary log in two
  declared stages, both with `mysqlbinlog` reading the saved copy and piping into the
  restore target:
  1. `--start-position=BACKUP_POS --stop-position=RECOVERY_POINT` — the point-in-time
     stage. Bring up a fresh API against the target at this stage before going further.
  2. `--start-position=RECOVERY_POINT` to the end of the saved file — the catch-up
     stage, applied only after the point-in-time stage has been scored. Bring up a
     second fresh API against the target once this stage is applied.
- An attempt is **invalid**, not failed, if: either server fails to start, `log_bin` is
  not `ON` on the source, or a durability setting is not 1; there are not exactly 20
  distinct acknowledged baseline claims or the pre-backup snapshot is not exact; the
  dump's embedded coordinate is missing, duplicated, or names a different binlog file;
  claim A or claim B is not acknowledged with a 2xx and a distinct id and key;
  RECOVERY_POINT is not strictly greater than BACKUP_POS and strictly less than
  POST_B_POSITION, or its binlog file differs from BACKUP_POS's; the run's own source
  `mysqld` process id is already gone at the kill; a required port is occupied or an
  evidence file for the label already exists; or free disk reaches 8 GiB. Invalid
  attempts are saved under their own label and may be retried without changing any
  criterion in this file. The first attempt that reaches a scored verdict is the result
  and stays reported whatever it says.

## Acceptance

1. **The backup is real, exact, and self-describing.** `innodb_flush_log_at_trx_commit`
   and `sync_binlog` both read 1 and `log_bin` reads `ON` on the source; there are
   exactly 20 distinct acknowledged baseline claims with the exact pre-backup snapshot;
   the saved dump exits 0, is larger than zero bytes, and contains exactly one
   `SOURCE_LOG_FILE`/`SOURCE_LOG_POS` coordinate naming the binlog file the source is
   still writing.
2. **Two known writes bound one declared point exactly once.** Claim A and claim B are
   each acknowledged with a 2xx and a distinct id and key; RECOVERY_POINT is captured
   strictly after A's response and strictly before B's request in the recorded event
   order; RECOVERY_POINT names the same binlog file as BACKUP_POS; its byte position is
   strictly greater than BACKUP_POS and strictly less than POST_B_POSITION.
3. **The disaster trigger removes the source irreversibly.** The kill reports the run's
   own source `mysqld` process id; the API that was serving against the source reports
   unhealthy within 30 seconds; the source is not started again at any point in the
   scored run; and every recovery step after the kill is shown operating on the saved
   dump file and the saved binary log copy, not on the source.
4. **Recovery to the declared point contains A and omits B.** Importing the dump into
   the fresh restore target and replaying `--start-position=BACKUP_POS
   --stop-position=RECOVERY_POINT` yields exactly 21 claims — the 20 baseline claims
   plus A — with A's id present, B's id absent, and the full claims/jobs/audit snapshot
   equal to the source's own recorded snapshot taken after A and before B.
5. **The application serves the point-in-time-recovered state, and the omission is
   user-visible.** A fresh API with extraction enabled against the stopped-at-point
   target becomes healthy within 60 seconds and, within 60 seconds, drains exactly 21
   jobs with each of the 21 claims `IN_REVIEW` and exactly one `SUBMITTED` and one
   `EXTRACTED` audit action each. Replaying claim A's original idempotency key and
   payload returns A's original id and adds no row. Replaying claim B's original
   idempotency key and payload is accepted and returns a claim id **different** from
   the id the source acknowledged, because the recovered database never received it —
   the user-visible proof that recovery stopped before B.
6. **Continuing the same replay recovers B exactly once, proving the cut was a choice.**
   Resuming `mysqlbinlog --start-position=RECOVERY_POINT` to the end of the same saved
   binary log file and applying it to the same target yields exactly 22 claims, equal
   to PRIMARY_FINAL, with B's id present exactly once — not duplicated by the two-stage
   replay and not missing.
7. **The fully caught-up recovery also serves, and the earlier absence is shown to have
   been temporary.** A second fresh API against the now fully-replayed target becomes
   healthy within 60 seconds and, within 60 seconds, drains all 22 jobs with each claim
   `IN_REVIEW` and its exact one-`SUBMITTED`-one-`EXTRACTED` audit pair. Replaying claim
   B's original idempotency key and payload now returns B's **original** id and adds no
   row — the same key that criterion 5 showed was unresolvable at the declared point is
   now resolved identically to how the source itself would have resolved it, which is
   the proof that the point-in-time cut was a recovery choice and not a permanent loss.
8. **Evidence and cleanup.** Record the protocol SHA-256, the project commit the run
   ran from, the JAR SHA-256, both servers' MySQL settings, the dump's embedded
   coordinate, RECOVERY_POINT and POST_B_POSITION, the killed process id, the event
   order and timings, the exact counts at each stage, the free disk before and after,
   the verdict and every failure reason in JSON. Stop only this run's API and `mysqld`
   processes and remove only this run's dump file, binary-log copy, sockets and two
   disposable data directories. Never remove or edit an earlier dump, evidence file or
   protocol.

A passing run establishes, on one laptop with synthetic claims, that a database can be
rebuilt from one full logical backup plus its source's own binary log to a declared
point strictly between two known writes, after the source that produced both artifacts
is gone; that the recovered database provably contains everything up to that point and
provably omits everything after it, down to one specific write whose absence is visible
to a client replaying its own idempotency key; that continuing the identical replay past
the declared point recovers the omitted write exactly once; and that the application
runs unmodified against the recovered database at both stages. It is not a
recovery-time or recovery-point objective, not a statement about any other hardware, a
real disk or power failure, a network partition, binlog corruption, multi-file or
multi-source recovery, or a claim that any point in time can be reached — only the one
declared and reached in this run.
