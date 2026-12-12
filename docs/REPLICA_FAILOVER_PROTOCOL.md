# Replica failover after an abrupt loss of the primary (11 December 2026)

Commit this protocol alone before implementing the runner or making a scored run. The
author chose this scenario and every setting below after seeing the four earlier
passing results: the 8 December quiet-point dump and restore, the 9 December dump
taken while one claim update was held uncommitted, the 10 December dump that correctly
excluded a later committed API write, and the 10 December crash of the source database
while one commit was in flight mid-dump. Nothing here was tuned against a result of
this scenario, because none exists yet.

Before writing this file the author ran two throwaway exploratory spikes on this host,
outside the project and deleted afterwards, to confirm that the mechanics the protocol
depends on exist here at all: that two local MySQL 8.4 instances replicate over TCP
with GTIDs and `caching_sha2_password`, that stopping the applier alone leaves received
transactions in the relay log and out of the tables, that stopping the receiver as well
leaves later transactions unreceived, that an applier started with the source already
dead still drains its relay log, that promotion by `RESET REPLICA ALL` plus clearing
read-only yields a writable server, and that `GTID_SUBTRACT` and
`mysqlbinlog --include-gtids` can name and decode the transactions the replica never
received. Those spikes used two dummy tables and two integer rows, never the
application, never the packaged JAR and never a claim; no criterion below was tuned
against an application result, because no such result exists.

It tests a boundary none of the four touched: the primary is killed with `SIGKILL` and
is **never restarted**, a replica that had been applying its binary log is promoted in
its place, and the run makes a verifiable statement about what the promoted replica
does and does not contain. Replication here is **asynchronous**, so it has a window in
which a transaction is acknowledged to the client by the primary and is not yet on the
replica. This protocol does not gloss that window: it opens it deliberately, in two
declared stages, and measures the data loss it causes.

Two instances on one laptop, one disk, one kernel, with promotion typed by the runner,
are **not** a production high-availability claim. There is no semi-synchronous
replication, no Group Replication or InnoDB Cluster, no orchestrator, no proxy, no
virtual address and no client-side failover: the application is repointed by stopping
the API against the dead primary and starting a new API against the promoted replica.
The run does not test a network partition, storage or power loss, binary-log
point-in-time recovery, receipt OCR, or any recovery-time or recovery-point objective.

## Fixed setup and validity

- Start one new disposable MySQL 8.4 data directory as the **primary** on port 13324
  with `--server-id=1 --log-bin=binlog --gtid-mode=ON --enforce-gtid-consistency=ON
  --log-replica-updates`, and a second new disposable data directory as the **replica**
  on port 13325 with `--server-id=2` and the same binary-log and GTID options plus
  `--read-only=ON --super-read-only=ON --skip-replica-start`. Run the packaged Java 21
  API on port 18088. Never connect to the everyday PostgreSQL, to any container, or to
  any existing project database or volume. Kill only the one `mysqld` process id this
  run started as the primary. Preserve all earlier evidence, dumps and protocols.
- Create the `claimflow` schema and the replication user on the **primary only**, and
  let the replica receive the schema, the Flyway migrations and every row through
  replication. Point the replica at the primary with
  `CHANGE REPLICATION SOURCE TO ... SOURCE_AUTO_POSITION=1, GET_SOURCE_PUBLIC_KEY=1`
  and `START REPLICA`.
- Require `innodb_flush_log_at_trx_commit` and `sync_binlog` to both read 1 and
  `gtid_mode` to read `ON` on both servers, and record the full MySQL settings of both
  and the JAR SHA-256. Declare a disk budget of **1.5 GiB** for the two data
  directories, their binary and relay logs and the API logs together; require more than
  8 GiB free before the kill and after cleanup. The workspace floor is 8 GiB.
- Acknowledge exactly 20 distinct valid asynchronous synthetic claims through the API
  against the primary with extraction polling disabled, each with a distinct
  idempotency key, each 1850 cents with a synthetic receipt declaring SGD 18.50, and
  require the exact pre-window snapshot on the primary: 20 `SUBMITTED` claims, 20
  `PENDING` jobs, one `SUBMITTED` audit action each, and no unsuccessful Flyway row.
  All receipts are synthetic text written by the runner.
- Open the asynchronous window in two declared stages, each through the API so the
  write is a real acknowledged application write:
  1. `STOP REPLICA SQL_THREAD`, leaving the receiver running. Acknowledge claim **R**.
     R is then *received and not applied*: it is in the replica's relay log and not in
     its tables.
  2. `STOP REPLICA IO_THREAD` as well. Acknowledge claim **U**. U is then *neither
     received nor applied*: the replica never saw it.
- Record the primary's `@@gtid_executed` and its full application snapshot while it is
  still alive, immediately before the kill. The primary is never restarted in the
  scored run, so every later statement about it comes from that recorded snapshot and
  from its binary log read offline with `mysqlbinlog`.
- The failover trigger is `SIGKILL` of the primary `mysqld` process id this run
  started. Promotion is then, in order: `START REPLICA SQL_THREAD` to drain the relay
  log with the source already gone; `STOP REPLICA`; `RESET REPLICA ALL`; clear
  `super_read_only` and `read_only`.
- An attempt is **invalid**, not failed, if: either server fails to start or
  `gtid_mode` is not `ON` on both; a durability setting is not 1; replication does not
  reach a zero-lag quiet point within 30 seconds of the 20th acknowledgement; the
  replica accepts a direct write while it is still a read-only replica; there are not
  exactly 20 distinct acknowledged pre-window claims or the pre-window snapshot is not
  exact; claim R or claim U is not acknowledged with a 2xx and a distinct id; stage one
  does not leave R received and unapplied, or stage two does not leave U unreceived;
  the run's own primary `mysqld` process id is already gone at the kill; a required port
  is occupied or an evidence file for the label already exists; or free disk reaches
  8 GiB. Invalid attempts are saved under their own label and may be retried without
  changing any criterion in this file. The first attempt that reaches a scored verdict
  is the result and stays reported whatever it says.

## Acceptance

1. **Replication is real and caught up before the window.** Both replication threads
   report `ON`; the replica's configured source is port 13324 with auto-position 1;
   `gtid_mode` is `ON` and both durability settings are 1 on both servers; a direct
   `INSERT` on the replica as `root` is refused with MySQL error 1290 while it is a
   replica; and within 30 seconds of the 20th acknowledgement the replica holds the
   identical application snapshot to the primary — the same 20 `SUBMITTED` claims, 20
   `PENDING` jobs, 20 `SUBMITTED` audit rows and the same Flyway history — with
   `GTID_SUBTRACT(primary executed, replica executed)` empty.
2. **The asynchronous window is opened and measured in both declared stages.** After
   stage one the replica's received GTID set covers transactions its executed set does
   not, and claim R's id is absent from the replica's tables while present on the
   primary. After stage two the replica's received set does not cover claim U's
   transaction, and claim U's id is absent from both the replica's tables and its relay
   log. Both claims were acknowledged by the API with a 2xx and a distinct claim id.
3. **The failover trigger removes the primary and the application loses its database.**
   The kill reports the run's own primary `mysqld` process id; the API that was serving
   against the primary reports unhealthy within 30 seconds; and the primary is not
   started again at any point in the scored run.
4. **The promoted replica applies the backlog it had already received.** With the
   source already dead, `START REPLICA SQL_THREAD` drains the relay log within 60
   seconds: claim R becomes present on the replica with its exact claim, job and audit
   rows, and claim U is still absent.
5. **Promotion yields an independent writable server with no divergence.** After
   `STOP REPLICA`, `RESET REPLICA ALL` and clearing read-only, `SHOW REPLICA STATUS`
   returns no row, and `GTID_SUBTRACT(promoted executed, primary executed before the
   kill)` is **empty** — the promoted replica executed nothing the primary had not
   executed. A write probe on a disposable table then succeeds, proving the server is
   writable, and that probe is removed again before the application snapshot is scored.
6. **The loss is exact, non-zero, and attributable to the window rather than to a lost
   commit.** `GTID_SUBTRACT(primary executed before the kill, promoted executed)` is
   **not** empty; its transaction count is recorded. The promoted replica's application
   snapshot equals the primary's recorded pre-kill snapshot with exactly claim U's
   claim, job and audit rows removed: 21 claims, 21 jobs, 21 audit rows, claim U's id
   absent, every other id and value identical. Decoding exactly that lost GTID set from
   the dead primary's binary log with
   `mysqlbinlog -v --base64-output=DECODE-ROWS --include-gtids` prints claim U's id and
   prints **no** other acknowledged claim id, so the acknowledged write was durable on
   the primary and was lost to the failover window, not to a failed commit.
7. **The application serves the promoted replica, and the loss is user-visible.** A
   fresh API with extraction enabled against the promoted replica becomes healthy
   within 60 seconds and, within 60 seconds, all 21 surviving claims are `IN_REVIEW`,
   all 21 jobs are `DONE`, and each of those claims has exactly one `SUBMITTED` and one
   `EXTRACTED` audit action with no extra or orphan row. Replaying one pre-window
   idempotency key with its original payload returns that claim's original id and adds
   no claim, job or audit row. Replaying **claim U's** original key and payload is
   accepted and returns a claim id **different** from the id the primary acknowledged,
   and leaves 22 claims: the acknowledged-then-lost claim's deduplication is gone, which
   is the user-visible consequence of the window and is recorded as such.
8. **Evidence and cleanup.** Record the protocol SHA-256, the project commit the run
   ran from, the JAR SHA-256, both servers' MySQL settings, the replication
   configuration, every GTID set at every stage, the killed process id, the event order
   and timings, the exact counts at each stage, the lost GTID set and its decoded
   binary-log extract, the free disk before and after, the verdict and every failure
   reason in JSON. Stop only this run's API and `mysqld` processes and remove only this
   run's two disposable data directories and sockets. Never remove or edit an earlier
   dump, evidence file or protocol.

A passing run establishes, on one laptop with synthetic claims, that a replica which
had been applying a primary's binary log can be promoted after the primary is killed
and never returns; that it then contains every transaction it had already received,
including one it had received and not yet applied at the moment of the kill; that it
does **not** contain a transaction the primary had acknowledged to a client inside the
asynchronous replication window, and that the size of that loss is exactly measurable
as a GTID set and visible to a client as a lost idempotency key; and that the
application runs unmodified against the promoted server. It is not a high-availability
claim, not a recovery-point or recovery-time objective, not a statement about any other
hardware or about a real network partition, and not a claim that the lost transaction is
unrecoverable: it was located in the dead primary's binary log but deliberately not
replayed, because binary-log point-in-time recovery is a separate, separately frozen
scenario.
