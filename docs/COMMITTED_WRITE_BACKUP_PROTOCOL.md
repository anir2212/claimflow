# Committed application write during logical backup (10 December 2026)

Commit this protocol alone before implementing the runner or making a scored run. The
author chose this follow-up after seeing the 8 December quiet-point pass and 9
December held-uncommitted-update pass. It tests a different boundary: an API
submission that commits after a MySQL consistent dump snapshot has begun and
before the dump process ends. It does not test a database crash during commit,
replica failover, storage loss, or receipt OCR.

## Fixed setup and validity

- Start two new disposable MySQL 8.4 directories on ports 13322 and 13323, and
  the packaged Java 21 API on 18087. Use a new synthetic set of 20 distinct
  asynchronous claims, with extraction polling disabled while preparing and
  dumping. Require their exact `SUBMITTED` claim, `PENDING` job, audit and Flyway
  snapshot. Preserve earlier evidence. Require more than 6 GiB free before and
  after the run; the owner waived the older workspace 8 GiB floor.
- Add a disposable `zz_backup_padding` table with at least 1 MiB of generated
  text. It exists only to keep the dump writer active while the reader pauses;
  it is not an application table or measured workload.
- Run `mysqldump --no-defaults --single-transaction --routines --triggers
  --events --databases claimflow` to a new FIFO. Copy the FIFO bytes to a saved
  dump, reading in bounded chunks. Once the reader has seen the first
  `INSERT INTO \`claims\`` record, pause it. The protocol treats that record as
  proof that the consistent snapshot began and the original claims were read.
  If the dump has already exited, the sentinel is absent, or the pause cannot
  keep the dump alive, mark the attempt **invalid**, not passed.
- While the dump remains alive and the reader is paused, submit one additional
  valid synthetic claim through the live API with a distinct idempotency key.
  Require an HTTP success and a committed claim/job/audit row in the source;
  record the event order without publishing the key, receipt or claim ID.
  Resume the reader and require the dump to exit successfully. Keep failed or
  invalid attempt evidence under a distinct label.

## Acceptance

1. Exactly 20 base API acknowledgements are distinct, and their pre-dump SQL
   snapshot matches the declared pending-job state. The concurrent submission
   commits while the dump process is still active, leaving exactly 21 source
   claims/jobs with the extra row.
2. A fresh import of the completed dump has the **exact pre-dump 20-claim**
   application snapshot, excluding the later committed API write. Compare the
   full claim, job, audit and selected Flyway rows, not only counts.
3. A fresh API with extraction enabled drains the restored 20 jobs within 60
   seconds. Each has one extraction audit event; the 21st claim is absent.
   Replaying an original key returns its original ID and creates no new row.
4. Record the protocol/JAR/dump hashes, the event order, exact counts, verdict
   and limits in JSON. Stop only this run's API and MySQL processes, and remove
   its FIFO, dump and disposable database directories after saving evidence.

A passing run establishes one InnoDB logical-snapshot boundary with synthetic
claims on one laptop. It is not a recovery-time objective or a proof of all
possible transaction interleavings.
