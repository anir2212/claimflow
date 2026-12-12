"""One scored crash of the source database while a commit is in flight mid-dump.

Implements docs/COMMIT_CRASH_BACKUP_PROTOCOL.md exactly. The in-flight commit is a
hand-written XA transaction held between phase one and phase two over the
application's own tables, because this MySQL build is not a debug build and the API
does not expose two-phase commit.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
import uuid
from zoneinfo import ZoneInfo

import backup_restore_check as quiet


base = quiet.base
dbcheck = quiet.dbcheck
PROJECT = quiet.PROJECT
PROTOCOL = PROJECT / "docs/COMMIT_CRASH_BACKUP_PROTOCOL.md"
SOURCE_ROOT = PROJECT / "target/backup_commitcrash_20261210_source"
RESTORE_ROOT = PROJECT / "target/backup_commitcrash_20261210_restored"
PARTIAL_DUMP = PROJECT / "target/backup_commitcrash_20261210_partial.sql"
FRESH_DUMP = PROJECT / "target/backup_commitcrash_20261210_fresh.sql"
FIFO = PROJECT / "target/backup_commitcrash_20261210.pipe"
SOURCE_PORT, RESTORE_PORT, API_PORT = 13324, 13325, 18088
MYSQLDUMP = Path("/opt/anaconda3/bin/mysqldump")
DISK_FLOOR = 8 * 1024**3
CLAIMS = 20
SENTINEL = b"INSERT INTO `claims`"
MARKER = b"-- Dump completed"
BASE_AMOUNT = 1850
INFLIGHT_AMOUNT = 1975
LOCK_ERROR = "3572"


class InvalidRun(RuntimeError):
    """A declared setup, overlap or in-flight requirement was not met."""


def completion_markers(path: Path) -> int:
    """Count mysqldump's terminal marker; a complete dump carries exactly one."""
    return path.read_bytes().count(MARKER) if path.is_file() else 0


def restore_gate(path: Path) -> dict:
    """Decide whether a dump file may be restored at all.

    The gate is the pre-registered one: a dump with no completion marker is
    incomplete and must be refused without comparing it to any source.
    """
    size = path.stat().st_size if path.is_file() else 0
    markers = completion_markers(path)
    restorable = size > 0 and markers == 1
    return {"bytes": size, "completion_markers": markers,
            "restorable": restorable, "refused": not restorable}


def phase_two_atomic(before: dict, undecided: dict, after: dict) -> dict:
    """Score the two in-flight rows across the crash and phase two.

    Both rows must keep their original values while the commit is undecided and
    must change together once phase two completes. Either half-applied outcome
    fails.
    """
    original = {"amount_cents": str(BASE_AMOUNT), "job_last_error": "NULL"}
    committed_amount = str(INFLIGHT_AMOUNT)
    problems = []
    if before != original:
        problems.append("the two rows did not start at their declared values")
    if undecided != original:
        problems.append("the undecided in-flight commit changed a visible row")
    if after["amount_cents"] != committed_amount and after["job_last_error"] == "NULL":
        problems.append("phase two applied neither row")
    elif after["amount_cents"] != committed_amount:
        problems.append("phase two applied the job row only: half-applied commit")
    elif after["job_last_error"] == "NULL":
        problems.append("phase two applied the claim row only: half-applied commit")
    return {"ok": not problems, "problems": problems,
            "before": before, "undecided": undecided, "after": after}


def body(nonce: str, index: int) -> dict:
    """One synthetic claim payload.

    Every claim is acknowledged at 1850 cents, as the protocol requires. The
    first claim's synthetic receipt text declares the amount the in-flight
    commit will set (19.75), because the application's extraction step rejects a
    claim whose amount disagrees with its receipt total and routes it to human
    check. Without this, criterion 7 would be measuring that unrelated
    validation rule rather than the restore. The declared mutation, the
    acknowledged amount and every criterion are unchanged.
    """
    total = "19.75" if index == 0 else "18.50"
    return {"category": "meal", "amountCents": BASE_AMOUNT,
            "receiptText": f"Merchant: Commit Crash {nonce} {index}\n"
                           f"Date: 2026-12-10\nTotal: SGD {total}"}


def read_dump(paused: threading.Event, resume: threading.Event,
              problems: list[str], bytes_read: list[int]) -> None:
    """Copy the FIFO in small chunks, pausing after claim output proves a snapshot."""
    try:
        window = b""
        with FIFO.open("rb", buffering=0) as pipe, PARTIAL_DUMP.open("wb") as output:
            while chunk := pipe.read(256):
                output.write(chunk)
                bytes_read[0] += len(chunk)
                if not paused.is_set():
                    window = (window + chunk)[-512:]
                    if SENTINEL in window:
                        paused.set()
                        if not resume.wait(timeout=60):
                            problems.append("reader pause exceeded 60 seconds")
                            return
    except Exception as error:
        problems.append(f"dump reader: {type(error).__name__}: {error}")


def sql_error(server: base.MysqlServer, statement: str) -> str:
    """Run one statement and return the client's stderr, which may be empty."""
    done = subprocess.run(
        [base.MYSQL_CLI, "--no-defaults", f"--socket={server.socket}", "-u", "root",
         "--batch", "--skip-column-names", "--database", "claimflow", "-e", statement],
        capture_output=True, text=True, timeout=120)
    return done.stderr.strip() if done.returncode != 0 else ""


def inflight_rows(server: base.MysqlServer, claim_id: str) -> dict:
    """Read the two rows the in-flight transaction changes, as the client prints them."""
    amount = server.rows(
        f"SELECT amount_cents FROM claims WHERE id = '{claim_id}'")[0][0]
    last_error = server.rows(
        f"SELECT last_error FROM extraction_jobs WHERE claim_id = '{claim_id}'")[0][0]
    return {"amount_cents": amount, "job_last_error": last_error}


def xa_recovered(server: base.MysqlServer) -> list[str]:
    return [row[3] for row in server.rows("XA RECOVER") if len(row) > 3]


def preflight(jar: Path, source: base.MysqlServer,
              restored: base.MysqlServer, evidence: Path) -> list[str]:
    problems = []
    for path in (Path(base.MYSQLD), Path(base.MYSQL_CLI), MYSQLDUMP, jar, PROTOCOL):
        if not path.is_file():
            problems.append(f"missing required file: {path}")
    for path in (SOURCE_ROOT, RESTORE_ROOT, PARTIAL_DUMP, FRESH_DUMP, FIFO,
                 source.socket, restored.socket, evidence):
        if path.exists():
            problems.append(f"refusing existing path: {path}")
    for port in (SOURCE_PORT, RESTORE_PORT, API_PORT):
        if not base.port_free(port):
            problems.append(f"port {port} is occupied")
    if base.free_bytes() <= DISK_FLOOR:
        problems.append("free disk at or below the declared 8 GiB floor")
    return problems


def run(label: str) -> int:
    if not label.isidentifier():
        raise SystemExit("label must be a Python identifier")
    evidence = (PROJECT / "evidence/backup_restore"
                / f"commit_crash_{label}_2026-12-10.json")
    jar = PROJECT / "target" / base.JAR_NAME
    source = base.MysqlServer(SOURCE_ROOT, port=SOURCE_PORT)
    restored = base.MysqlServer(RESTORE_ROOT, port=RESTORE_PORT)
    source.socket = Path("/private/tmp") / f"claimflow-cc-src-{SOURCE_PORT}-{os.getpid()}.sock"
    restored.socket = Path("/private/tmp") / f"claimflow-cc-dst-{RESTORE_PORT}-{os.getpid()}.sock"
    report = {
        "protocol": str(PROTOCOL.relative_to(PROJECT)),
        "protocol_sha256": quiet.sha256(PROTOCOL),
        "project_commit_before_run": base.git_commit(PROJECT),
        "date_sgt": dt.datetime.now(ZoneInfo("Asia/Singapore")).date().isoformat(),
        "started_at": dt.datetime.now().astimezone().isoformat(),
        "jar_sha256": quiet.sha256(jar) if jar.is_file() else None,
        "scope": "SIGKILL of the source database while a dump runs and one XA "
                 "transaction is prepared but not committed; synthetic claims",
        "implementation_notes": [
            "The in-flight commit is a hand-written XA transaction held between "
            "phase one and phase two, because this MySQL build is not a debug "
            "build and the API does not expose two-phase commit. This run scores "
            "the database's commit-in-flight recovery and the backup boundary, "
            "not the application's own commit code path.",
            "The first claim's synthetic receipt text declares 19.75 so that the "
            "amount the in-flight commit sets agrees with its receipt; the "
            "application's extraction step otherwise routes an amount/receipt "
            "mismatch to human check, which is not what criterion 7 measures.",
            "The replayed idempotency key is the second claim's, not the first "
            "one's, because replaying the first claim's original 1850-cent "
            "payload against its committed 1975-cent row is a different-claim "
            "conflict by design.",
        ],
        "checks": {}, "events": {}, "problems": [],
    }
    problems = preflight(jar, source, restored, evidence)
    if problems:
        report.update(verdict="invalid", problems=problems)
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({"verdict": "invalid", "problems": problems}))
        return 2

    api: base.ApiInstance | None = None
    dump_process: subprocess.Popen | None = None
    reader: threading.Thread | None = None
    paused, resume = threading.Event(), threading.Event()
    reader_problems: list[str] = []
    bytes_read = [0]
    created: list[Path] = []
    try:
        report["free_bytes_before"] = base.free_bytes()
        created.append(SOURCE_ROOT)
        source.initialise()
        source.start()
        source.create_schema()
        report["source_mysql_settings_before"] = source.settings()
        if any(report["source_mysql_settings_before"][name] != 1 for name in
               ("innodb_flush_log_at_trx_commit", "sync_binlog")):
            raise InvalidRun("source durability settings were not both 1")
        api = base.ApiInstance("commitcrash-source", API_PORT, jar,
                               base.java_binary(PROJECT), SOURCE_ROOT,
                               f"jdbc:mysql://127.0.0.1:{SOURCE_PORT}/claimflow",
                               extra_args=("--claimflow.extraction.enabled=false",))
        api.start()
        healthy, seconds = api.wait_healthy(60)
        report["events"]["source_api_health"] = {"up": healthy, "seconds": round(seconds, 2)}
        if not healthy:
            raise InvalidRun("source API did not become healthy")
        token = dbcheck.login(api)
        nonce = uuid.uuid4().hex[:12]
        submitted = []
        for index in range(CLAIMS):
            key = f"commitcrash-{nonce}-{index}"
            payload = body(nonce, index)
            status, response = dbcheck.http(api.base, "/api/claims/async", method="POST",
                                            body=payload, token=token, key=key)
            submitted.append({"key": key, "body": payload, "status": status,
                              "id": response.get("id")})
        ids = {row["id"] for row in submitted if row["id"]}
        report["checks"]["acknowledgements"] = {
            "count": len(submitted), "distinct_ids": len(ids),
            "distinct_keys": len({row["key"] for row in submitted}),
            "success_count": sum(200 <= row["status"] < 300 for row in submitted),
        }
        if len(ids) != CLAIMS or len({row["key"] for row in submitted}) != CLAIMS or any(
                not 200 <= row["status"] < 300 for row in submitted):
            raise InvalidRun("not exactly 20 distinct acknowledged claims")
        before = quiet.sql_snapshot(source)
        report["checks"]["before"] = dbcheck.validate_snapshot(before, ids, final=False)
        if not report["checks"]["before"]["ok"]:
            raise InvalidRun("pre-dump SQL state was not exact")
        target_claim = submitted[0]["id"]
        rows_before = inflight_rows(source, target_claim)

        # The padding is not an application table. It only keeps mysqldump writing
        # while the reader is paused, so the dump is still alive at the kill.
        source.rows("CREATE TABLE zz_backup_padding (id INT PRIMARY KEY, payload MEDIUMTEXT)")
        for index in range(20):
            source.rows("INSERT INTO zz_backup_padding (id, payload) VALUES "
                        f"({index}, REPEAT('x', 65536))")
        padding_bytes = int(source.rows(
            "SELECT SUM(OCTET_LENGTH(payload)) FROM zz_backup_padding")[0][0])
        report["events"]["padding_bytes"] = padding_bytes
        if padding_bytes < 1024**2:
            raise InvalidRun("dump padding below 1 MiB")

        os.mkfifo(FIFO, mode=0o600)
        created += [FIFO, PARTIAL_DUMP]
        reader = threading.Thread(target=read_dump,
                                 args=(paused, resume, reader_problems, bytes_read),
                                 daemon=True)
        reader.start()
        with FIFO.open("wb", buffering=0) as pipe_writer:
            dump_process = subprocess.Popen(
                [str(MYSQLDUMP), "--no-defaults", f"--socket={source.socket}",
                 "-u", "root", "--single-transaction", "--routines", "--triggers",
                 "--events", "--databases", "claimflow"],
                stdout=pipe_writer, stderr=subprocess.PIPE,
            )
        if not paused.wait(timeout=15):
            raise InvalidRun("claim INSERT sentinel was not seen in 15 seconds")
        time.sleep(0.1)
        report["events"]["snapshot_sentinel_seen"] = True
        report["events"]["dump_active_at_pause"] = dump_process.poll() is None
        if not report["events"]["dump_active_at_pause"] or reader_problems:
            raise InvalidRun("dump did not remain active at the claim sentinel")

        # Phase one of a commit, held: durably logged, locked, invisible, unacknowledged.
        xid = f"cf-commitcrash-{nonce}"
        marker = f"in-flight-commit-{nonce}"
        source.sql(
            f"XA START '{xid}'; "
            f"UPDATE claims SET amount_cents = {INFLIGHT_AMOUNT} "
            f"WHERE id = '{target_claim}'; "
            f"UPDATE extraction_jobs SET last_error = '{marker}' "
            f"WHERE claim_id = '{target_claim}'; "
            f"XA END '{xid}'; XA PREPARE '{xid}';", database="claimflow")
        recovered_before_kill = xa_recovered(source)
        nowait = sql_error(
            source, f"SELECT id FROM claims WHERE id = '{target_claim}' FOR UPDATE NOWAIT")
        rows_undecided = inflight_rows(source, target_claim)
        report["events"]["in_flight"] = {
            "xid_listed_before_kill": xid in recovered_before_kill,
            "nowait_lock_error_3572": LOCK_ERROR in nowait,
            "nowait_stderr": nowait[:200],
            "dump_active_at_kill": dump_process.poll() is None,
        }
        if not report["events"]["in_flight"]["xid_listed_before_kill"]:
            raise InvalidRun("XA RECOVER did not list the prepared transaction")
        if not report["events"]["in_flight"]["nowait_lock_error_3572"]:
            raise InvalidRun("NOWAIT probe did not report lock error 3572")
        if not report["events"]["in_flight"]["dump_active_at_kill"]:
            raise InvalidRun("dump was not alive at the kill")
        if base.free_bytes() <= DISK_FLOOR:
            raise InvalidRun("free disk reached the 8 GiB floor before the kill")

        killed_pid = source.kill9()
        report["events"]["kill"] = {"signal": "SIGKILL", "pid": killed_pid}
        if not killed_pid:
            raise InvalidRun("the run's own mysqld process was already gone")
        resume.set()
        reader.join(timeout=60)
        _, dump_stderr = dump_process.communicate(timeout=60)
        gate = restore_gate(PARTIAL_DUMP)
        api_down_seconds = dbcheck.until(lambda: not api.healthy(), 30)
        report["events"]["partial_dump"] = {
            "exit_code": dump_process.returncode,
            "stderr": dump_stderr.decode(errors="replace").strip()[-300:],
            "sha256": quiet.sha256(PARTIAL_DUMP), "reader_bytes": bytes_read[0],
            **gate,
        }
        report["events"]["api_down_seconds"] = api_down_seconds
        report["checks"]["C1_crash_spanned_dump"] = {
            "ok": bool(killed_pid) and dump_process.returncode != 0
                  and api_down_seconds is not None,
            "dump_exit_code": dump_process.returncode,
            "api_down_seconds": api_down_seconds, "killed_pid": killed_pid,
        }
        report["checks"]["C2_partial_dump_refused"] = {
            "ok": gate["bytes"] > 0 and gate["completion_markers"] == 0
                  and gate["refused"], **gate,
        }
        if not report["checks"]["C1_crash_spanned_dump"]["ok"]:
            raise RuntimeError("the crash did not span an active dump as declared")
        if not report["checks"]["C2_partial_dump_refused"]["ok"]:
            raise RuntimeError("the interrupted dump was not detectably incomplete")
        if reader_problems:
            raise RuntimeError(f"dump reader problems: {reader_problems}")

        source.socket.unlink(missing_ok=True)
        log_offset = source.error_log.stat().st_size
        restart_started = time.monotonic()
        source.start()
        report["events"]["source_restart_seconds"] = round(
            time.monotonic() - restart_started, 2)
        report["source_mysql_settings_after"] = source.settings()
        with source.error_log.open("r", errors="replace") as handle:
            handle.seek(log_offset)
            restart_log = handle.read()
        xa_log_lines = [line.split("] ")[-1] for line in restart_log.splitlines()
                        if "XA crash recovery" in line or "prepared XA transaction" in line]
        prepared_logged = any("prepared XA transaction" in line for line in xa_log_lines)
        recovered_after_kill = xa_recovered(source)
        rows_after_crash = inflight_rows(source, target_claim)
        after_crash = quiet.sql_snapshot(source)
        report["events"]["xa_recovery_log_lines"] = xa_log_lines
        report["checks"]["C3_inflight_undecided"] = {
            "ok": xid in recovered_after_kill and prepared_logged
                  and rows_after_crash == rows_before and after_crash == before,
            "xid_listed_after_restart": xid in recovered_after_kill,
            "prepared_transaction_logged_on_restart": prepared_logged,
            "rows_unchanged": rows_after_crash == rows_before,
            "snapshot_equals_pre_dump": after_crash == before,
        }
        same_api_up = dbcheck.until(api.healthy, 60)
        api_states = dbcheck.states(api, dbcheck.login(api), sorted(ids)) \
            if same_api_up is not None else {}
        durable_sql = dbcheck.validate_snapshot(after_crash, ids, final=False)
        report["events"]["same_api_up_seconds"] = same_api_up
        report["checks"]["C4_acknowledged_durable"] = {
            "ok": durable_sql["ok"] and same_api_up is not None
                  and dbcheck.all_states(api_states, "SUBMITTED", ids)
                  and all(report["source_mysql_settings_after"][name] == 1 for name in
                          ("innodb_flush_log_at_trx_commit", "sync_binlog")),
            "sql": durable_sql, "same_api_up_seconds": same_api_up,
            "api_reported_submitted": dbcheck.all_states(api_states, "SUBMITTED", ids),
        }
        if not report["checks"]["C3_inflight_undecided"]["ok"]:
            raise RuntimeError("the in-flight commit did not survive undecided")
        if not report["checks"]["C4_acknowledged_durable"]["ok"]:
            raise RuntimeError("acknowledged claims did not survive the crash exactly")

        quiet.stop_api(api)
        api = None
        source.sql(f"XA COMMIT '{xid}'", database="claimflow")
        rows_after_commit = inflight_rows(source, target_claim)
        after_commit = quiet.sql_snapshot(source)
        atomic = phase_two_atomic(rows_before, rows_after_crash, rows_after_commit)
        report["checks"]["C5_phase_two_atomic"] = {
            "ok": atomic["ok"] and after_commit == before
                  and xid not in xa_recovered(source),
            "atomicity": atomic,
            "other_rows_unchanged": after_commit == before,
            "xid_resolved": xid not in xa_recovered(source),
        }
        if not report["checks"]["C5_phase_two_atomic"]["ok"]:
            raise RuntimeError("phase two of the in-flight commit was not atomic")

        created.append(FRESH_DUMP)
        with FRESH_DUMP.open("wb") as handle:
            fresh = subprocess.run(
                [str(MYSQLDUMP), "--no-defaults", f"--socket={source.socket}",
                 "-u", "root", "--single-transaction", "--routines", "--triggers",
                 "--events", "--databases", "claimflow"],
                stdout=handle, stderr=subprocess.PIPE, timeout=300)
        fresh_gate = restore_gate(FRESH_DUMP)
        report["events"]["fresh_dump"] = {
            "exit_code": fresh.returncode,
            "stderr": fresh.stderr.decode(errors="replace").strip()[-300:],
            "sha256": quiet.sha256(FRESH_DUMP), **fresh_gate,
        }
        if fresh.returncode != 0 or not fresh_gate["restorable"]:
            report["checks"]["C6_fresh_backup_restores"] = {
                "ok": False, "fresh_dump": report["events"]["fresh_dump"]}
            raise RuntimeError("the fresh dump of the recovered source is not complete")

        created.append(RESTORE_ROOT)
        restored.initialise()
        restored.start()
        restored.create_schema()
        report["restored_mysql_settings"] = restored.settings()
        with FRESH_DUMP.open("rb") as stream:
            imported = subprocess.run(
                [base.MYSQL_CLI, "--no-defaults", f"--socket={restored.socket}",
                 "-u", "root"], stdin=stream, capture_output=True, timeout=300)
        if imported.returncode != 0:
            raise RuntimeError(
                f"restore failed: {imported.stderr.decode(errors='replace')[-300:]}")
        restored_snapshot = quiet.sql_snapshot(restored)
        restored_rows = inflight_rows(restored, target_claim)
        report["checks"]["C6_fresh_backup_restores"] = {
            "ok": restored_snapshot == after_commit
                  and restored_rows == rows_after_commit,
            "snapshot_equals_recovered_source": restored_snapshot == after_commit,
            "committed_rows_present": restored_rows == rows_after_commit,
            "fresh_dump": report["events"]["fresh_dump"],
        }
        if not report["checks"]["C6_fresh_backup_restores"]["ok"]:
            raise RuntimeError("the restored snapshot differs from the recovered source")

        api = base.ApiInstance("commitcrash-restored", API_PORT, jar,
                               base.java_binary(PROJECT), RESTORE_ROOT,
                               f"jdbc:mysql://127.0.0.1:{RESTORE_PORT}/claimflow",
                               extra_args=("--claimflow.extraction.enabled=true",))
        api.start()
        healthy, seconds = api.wait_healthy(60)
        report["events"]["restored_api_health"] = {"up": healthy, "seconds": round(seconds, 2)}
        if not healthy:
            raise RuntimeError("restored API did not become healthy")
        token = dbcheck.login(api)
        drained = dbcheck.until(
            lambda: dbcheck.validate_snapshot(quiet.sql_snapshot(restored), ids,
                                              final=True)["ok"], 60)
        final = quiet.sql_snapshot(restored)
        # The replayed key is the second claim, not the one the in-flight commit
        # changed: replaying the first claim's original 1850-cent payload against
        # its now committed 1975-cent row is a different-claim conflict by design,
        # which would test the idempotency rule rather than the restore.
        original = submitted[1]
        replay_status, replay_response = dbcheck.http(
            api.base, "/api/claims/async", method="POST", body=original["body"],
            token=token, key=original["key"])
        final_after_replay = quiet.sql_snapshot(restored)
        final_sql = dbcheck.validate_snapshot(final, ids, final=True)
        report["events"]["jobs_drained_in_seconds"] = drained
        report["checks"]["C7_restored_serves"] = {
            "ok": drained is not None and final_sql["ok"]
                  and 200 <= replay_status < 300
                  and replay_response.get("id") == original["id"]
                  and final_after_replay == final,
            "sql": final_sql, "drained_seconds": drained,
            "replay_http_status": replay_status,
            "replay_same_id": replay_response.get("id") == original["id"],
            "replay_added_no_rows": final_after_replay == final,
        }
        if not report["checks"]["C7_restored_serves"]["ok"]:
            raise RuntimeError("the restored database did not drain and replay exactly")
        if base.free_bytes() <= DISK_FLOOR:
            raise InvalidRun("free disk reached the 8 GiB floor")
        report["verdict"] = "pass"
    except Exception as error:
        report["verdict"] = "invalid" if isinstance(error, InvalidRun) else "fail"
        report["problems"].append(f"{type(error).__name__}: {error}")
    finally:
        resume.set()
        if dump_process and dump_process.poll() is None:
            dump_process.terminate()
            try:
                dump_process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                dump_process.kill()
                dump_process.communicate(timeout=5)
        if reader:
            reader.join(timeout=5)
        quiet.stop_api(api)
        restored.stop()
        source.stop()
        source.socket.unlink(missing_ok=True)
        restored.socket.unlink(missing_ok=True)
        for path in reversed(created):
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        ports_free = all(base.port_free(port) for port in
                         (SOURCE_PORT, RESTORE_PORT, API_PORT))
        removed = all(not path.exists() for path in
                      (SOURCE_ROOT, RESTORE_ROOT, PARTIAL_DUMP, FRESH_DUMP, FIFO))
        report["checks"]["C8_evidence_and_cleanup"] = {
            "ok": ports_free and removed, "ports_free": ports_free,
            "disposable_paths_removed": removed}
        report["free_bytes_after_cleanup"] = base.free_bytes()
        report["finished_at"] = dt.datetime.now().astimezone().isoformat()
        if report["verdict"] == "pass" and not report["checks"][
                "C8_evidence_and_cleanup"]["ok"]:
            report["verdict"] = "fail"
            report["problems"].append("cleanup or port release did not complete")
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({"verdict": report["verdict"], "problems": report["problems"],
                          "checks": {name: value.get("ok")
                                     for name, value in report["checks"].items()},
                          "evidence": str(evidence)}, indent=2))
    return {"pass": 0, "fail": 1, "invalid": 2}[report["verdict"]]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="first")
    args = parser.parse_args()
    raise SystemExit(run(args.label))
