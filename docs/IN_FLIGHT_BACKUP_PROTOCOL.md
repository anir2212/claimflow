# In-flight transaction logical-backup check (9 December 2026)

Commit this protocol alone before writing the runner or starting a scored check.
This is a new, narrower experiment than the 8 December quiet-point restore. It
tests a MySQL single-transaction logical dump while one synthetic claim-row
update is uncommitted. It does not test a transaction interrupted during
commit, an application write during the dump, replica failover or power loss.

## Fixed setup and invalidity rules

- Use two new disposable MySQL 8.4 data directories on loopback ports 13320
  (source) and 13321 (restore), and one local API on 18086. Never connect to
  the everyday PostgreSQL or any existing project database. The API uses the
  existing packaged Java 21 JAR and its extraction poller is disabled while
  preparing the source. Stop it before the backup.
- Acknowledge 20 distinct valid asynchronous synthetic claims. Require exact
  `SUBMITTED` claims, `PENDING` jobs and one `SUBMITTED` audit per claim before
  touching the row. Record the JAR hash, MySQL settings and free disk. In this
  separately declared run, require more than 6 GiB free before and after the
  backup; the owner explicitly permitted work below the workspace's older
  8 GiB rule on 9 December. Preserve all earlier evidence and protocols.
- Open one transaction in a separate MySQL client. Update the first claim's
  `amount_cents` from 1850 to 1975 and keep the transaction uncommitted with
  `SELECT SLEEP(15)`. Prove another connection cannot acquire that claim row
  with `SELECT ... FOR UPDATE NOWAIT`; an unrelated SQL error invalidates the
  run. Do not expose the claim ID or receipt text in published evidence.
- While that transaction still holds the lock, take `mysqldump --no-defaults
  --single-transaction --routines --triggers --events --databases claimflow`
  over the source's private socket. The dump must finish before the writer
  commits. Hash the dump. Then allow the writer to commit and require the
  source row to read 1975. Never alter the older dump or evidence files.

## Acceptance criteria

1. The 20 acknowledgements have distinct IDs and keys, and the source's
   claims/jobs/audit/Flyway snapshot is exact before the held transaction.
2. The lock refusal proves the update was in flight, the dump completes while
   the writer is still active, and the writer subsequently commits. The source
   row changes from 1850 to 1975; no other source claim/job/audit row changes.
3. Import the dump into a new MySQL data directory. Before starting another
   API, its claims/jobs/audit/Flyway snapshot equals the pre-update snapshot
   exactly and the chosen amount is 1850. This tests exclusion of the
   uncommitted update from the consistent logical snapshot.
4. Start a fresh API with extraction polling enabled against the restored
   database. Within 60 seconds, all 20 jobs become `DONE`, all claims become
   `IN_REVIEW`, each claim has one `SUBMITTED` and one `EXTRACTED` audit, and
   replaying an original idempotency key returns its original ID without a
   new row or audit action.

Save a machine-readable verdict with protocol and JAR hashes, exact counts,
lock/dump/commit event order, and failure reasons. Save invalid and failed
attempts separately. Stop both APIs and MySQL processes and remove only their
new disposable directories and dump after evidence collection.
