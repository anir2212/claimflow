"""Scored logical-backup check with one uncommitted MySQL claim-row update."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import uuid
from zoneinfo import ZoneInfo

import backup_restore_check as quiet


base = quiet.base
dbcheck = quiet.dbcheck
PROJECT = quiet.PROJECT
PROTOCOL = PROJECT / "docs/IN_FLIGHT_BACKUP_PROTOCOL.md"
SOURCE_ROOT = PROJECT / "target/backup_inflight_20261209_source"
RESTORE_ROOT = PROJECT / "target/backup_inflight_20261209_restored"
DUMP = PROJECT / "target/backup_inflight_20261209.sql"
SOURCE_PORT = 13320
RESTORE_PORT = 13321
API_PORT = 18086
CLAIMS = 20
DISK_FLOOR = 6 * 1024**3
MYSQLDUMP = Path("/opt/anaconda3/bin/mysqldump")


class InvalidRun(RuntimeError):
    """The declared setup or overlap condition was not met."""


def amount(server: base.MysqlServer, claim_id: str) -> int:
    safe_id = str(uuid.UUID(claim_id))
    rows = server.rows(f"SELECT amount_cents FROM claims WHERE id = '{safe_id}'")
    if len(rows) != 1:
        raise RuntimeError("selected claim amount did not return exactly one row")
    return int(rows[0][0])


def lock_is_held(server: base.MysqlServer, claim_id: str) -> bool:
    safe_id = str(uuid.UUID(claim_id))
    command = [base.MYSQL_CLI, "--no-defaults", f"--socket={server.socket}",
               "-u", "root", "--database", "claimflow", "-e",
               f"SELECT id FROM claims WHERE id = '{safe_id}' FOR UPDATE NOWAIT"]
    done = subprocess.run(command, capture_output=True, text=True, timeout=5)
    if done.returncode == 0:
        return False
    if "3572" in done.stderr or "NOWAIT" in done.stderr:
        return True
    raise InvalidRun("lock probe failed for a reason other than NOWAIT refusal")


def preflight(jar: Path, source: base.MysqlServer,
              restored: base.MysqlServer, evidence: Path) -> list[str]:
    problems = []
    for path in (Path(base.MYSQLD), Path(base.MYSQL_CLI), MYSQLDUMP, jar, PROTOCOL):
        if not path.is_file():
            problems.append(f"missing required file: {path}")
    for path in (SOURCE_ROOT, RESTORE_ROOT, DUMP, source.socket, restored.socket,
                 evidence):
        if path.exists():
            problems.append(f"refusing existing path: {path}")
    for port in (SOURCE_PORT, RESTORE_PORT, API_PORT):
        if not base.port_free(port):
            problems.append(f"port {port} is occupied")
    if base.free_bytes() <= DISK_FLOOR:
        problems.append("free disk is at or below protocol's 6 GiB floor")
    return problems


def run(label: str) -> int:
    if not label.isidentifier():
        raise SystemExit("label must be a Python identifier")
    evidence = PROJECT / "evidence/backup_restore" / f"in_flight_{label}_2026-12-09.json"
    jar = PROJECT / "target" / base.JAR_NAME
    source = base.MysqlServer(SOURCE_ROOT, port=SOURCE_PORT)
    restored = base.MysqlServer(RESTORE_ROOT, port=RESTORE_PORT)
    source.socket = Path("/private/tmp") / f"claimflow-inflight-src-{SOURCE_PORT}-{os.getpid()}.sock"
    restored.socket = Path("/private/tmp") / f"claimflow-inflight-dst-{RESTORE_PORT}-{os.getpid()}.sock"
    report = {
        "protocol": str(PROTOCOL.relative_to(PROJECT)),
        "protocol_sha256": quiet.sha256(PROTOCOL),
        "project_commit_before_run": base.git_commit(PROJECT),
        "date_sgt": dt.datetime.now(ZoneInfo("Asia/Singapore")).date().isoformat(),
        "jar_sha256": quiet.sha256(jar) if jar.is_file() else None,
        "scope": "single-transaction dump with one held uncommitted synthetic claim update",
        "checks": {}, "events": {}, "problems": [],
    }
    problems = preflight(jar, source, restored, evidence)
    if problems:
        report["verdict"] = "invalid"
        report["problems"] = problems
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({"verdict": "invalid", "problems": problems}))
        return 2

    api: base.ApiInstance | None = None
    writer: subprocess.Popen | None = None
    created: list[Path] = []
    try:
        report["free_bytes_before"] = base.free_bytes()
        created.append(SOURCE_ROOT)
        source.initialise()
        source.start()
        source.create_schema()
        report["source_mysql_settings"] = source.settings()
        if report["source_mysql_settings"]["innodb_flush_log_at_trx_commit"] != 1:
            raise InvalidRun("source MySQL durability setting differs from protocol")

        api = base.ApiInstance("inflight-source", API_PORT, jar,
                               base.java_binary(PROJECT), SOURCE_ROOT,
                               f"jdbc:mysql://127.0.0.1:{SOURCE_PORT}/claimflow",
                               extra_args=("--claimflow.extraction.enabled=false",))
        api.start()
        healthy, seconds = api.wait_healthy(60)
        report["events"]["source_api_health"] = {"up": healthy,
                                                    "seconds": round(seconds, 2)}
        if not healthy:
            raise InvalidRun("source API did not become healthy")
        token = dbcheck.login(api)
        nonce = uuid.uuid4().hex[:12]
        submitted = []
        for index in range(CLAIMS):
            key = f"inflight-{nonce}-{index}"
            body = {"category": "meal", "amountCents": 1850,
                    "receiptText": f"Merchant: Inflight Check {nonce} {index}\n"
                                   "Date: 2026-12-09\nTotal: SGD 18.50"}
            status, response = dbcheck.http(api.base, "/api/claims/async",
                                            method="POST", body=body, token=token, key=key)
            submitted.append({"key": key, "body": body, "status": status,
                              "id": response.get("id")})
        ids = {row["id"] for row in submitted if row["id"]}
        report["checks"]["acknowledgements"] = {
            "count": len(submitted), "distinct_ids": len(ids),
            "success_count": sum(200 <= row["status"] < 300 for row in submitted),
        }
        if len(ids) != CLAIMS or len({row["key"] for row in submitted}) != CLAIMS or any(
                not 200 <= row["status"] < 300 for row in submitted):
            raise InvalidRun("not exactly 20 distinct acknowledged claims")
        first_id = str(uuid.UUID(submitted[0]["id"]))
        before = quiet.sql_snapshot(source)
        report["checks"]["before"] = dbcheck.validate_snapshot(before, ids, final=False)
        report["checks"]["before"]["selected_amount"] = amount(source, first_id)
        if not report["checks"]["before"]["ok"] or amount(source, first_id) != 1850:
            raise InvalidRun("source snapshot did not match the declared initial state")
        quiet.stop_api(api)
        api = None

        statement = (f"START TRANSACTION; UPDATE claims SET amount_cents = 1975 "
                     f"WHERE id = '{first_id}'; SELECT SLEEP(15); COMMIT;")
        writer = subprocess.Popen(
            [base.MYSQL_CLI, "--no-defaults", f"--socket={source.socket}",
             "-u", "root", "--database", "claimflow", "--batch", "-e", statement],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        deadline = time.monotonic() + 5
        held = False
        while time.monotonic() < deadline and writer.poll() is None:
            if lock_is_held(source, first_id):
                held = True
                break
            time.sleep(0.1)
        report["events"]["held_lock_observed"] = held
        if not held or writer.poll() is not None:
            raise InvalidRun("writer row lock was not observed before the dump")

        created.append(DUMP)
        dump_started = time.monotonic()
        with DUMP.open("wb") as stream:
            dumped = subprocess.run(
                [str(MYSQLDUMP), "--no-defaults", f"--socket={source.socket}",
                 "-u", "root", "--single-transaction", "--routines", "--triggers",
                 "--events", "--databases", "claimflow"],
                stdout=stream, stderr=subprocess.PIPE, timeout=120,
            )
        dump_seconds = time.monotonic() - dump_started
        writer_still_running = writer.poll() is None
        report["events"]["dump"] = {
            "seconds": round(dump_seconds, 3), "bytes": DUMP.stat().st_size,
            "sha256": quiet.sha256(DUMP), "writer_still_running_at_end": writer_still_running,
        }
        if dumped.returncode != 0:
            raise RuntimeError(f"mysqldump exited {dumped.returncode}: "
                               f"{dumped.stderr.decode(errors='replace')[-400:]}")
        if not writer_still_running:
            raise InvalidRun("writer committed before the dump ended")
        if DUMP.stat().st_size == 0:
            raise RuntimeError("dump was empty")
        stdout, stderr = writer.communicate(timeout=30)
        report["events"]["writer_commit"] = {
            "exit_code": writer.returncode, "sleep_result_zero": "0" in stdout,
            "source_amount_after": amount(source, first_id),
        }
        if writer.returncode != 0 or amount(source, first_id) != 1975:
            raise RuntimeError(f"writer did not commit: {stderr[-400:]}")
        if quiet.sql_snapshot(source) != before:
            raise RuntimeError("source claim/job/audit/Flyway rows changed unexpectedly")

        created.append(RESTORE_ROOT)
        restored.initialise()
        restored.start()
        restored.create_schema()
        report["restored_mysql_settings"] = restored.settings()
        with DUMP.open("rb") as stream:
            imported = subprocess.run(
                [base.MYSQL_CLI, "--no-defaults", f"--socket={restored.socket}",
                 "-u", "root"], stdin=stream, capture_output=True, timeout=120,
            )
        if imported.returncode != 0:
            raise RuntimeError(f"mysql restore exited {imported.returncode}: "
                               f"{imported.stderr.decode(errors='replace')[-400:]}")
        after = quiet.sql_snapshot(restored)
        report["checks"]["restored_snapshot_equal"] = after == before
        report["checks"]["restored_snapshot"] = dbcheck.validate_snapshot(
            after, ids, final=False)
        report["checks"]["restored_snapshot"]["selected_amount"] = amount(restored, first_id)
        if after != before or not report["checks"]["restored_snapshot"]["ok"] or (
                amount(restored, first_id) != 1850):
            raise RuntimeError("restored snapshot includes the uncommitted update or differs")

        api = base.ApiInstance("inflight-restored", API_PORT, jar,
                               base.java_binary(PROJECT), RESTORE_ROOT,
                               f"jdbc:mysql://127.0.0.1:{RESTORE_PORT}/claimflow",
                               extra_args=("--claimflow.extraction.enabled=true",))
        api.start()
        healthy, seconds = api.wait_healthy(60)
        report["events"]["restored_api_health"] = {"up": healthy,
                                                      "seconds": round(seconds, 2)}
        if not healthy:
            raise RuntimeError("restored API did not become healthy")
        token = dbcheck.login(api)
        drained = dbcheck.until(
            lambda: dbcheck.validate_snapshot(quiet.sql_snapshot(restored), ids,
                                               final=True)["ok"], 60)
        final = quiet.sql_snapshot(restored)
        report["events"]["jobs_drained_in_seconds"] = drained
        report["checks"]["final_snapshot"] = dbcheck.validate_snapshot(final, ids,
                                                                          final=True)
        if drained is None or not report["checks"]["final_snapshot"]["ok"]:
            raise RuntimeError("restored jobs did not drain exactly once")
        original = submitted[0]
        status, response = dbcheck.http(api.base, "/api/claims/async", method="POST",
                                        body=original["body"], token=token,
                                        key=original["key"])
        report["checks"]["replay"] = {
            "status": status, "same_id": response.get("id") == first_id,
            "no_new_rows": quiet.sql_snapshot(restored) == final,
        }
        if not (200 <= status < 300 and report["checks"]["replay"]["same_id"]
                and report["checks"]["replay"]["no_new_rows"]):
            raise RuntimeError("idempotent replay changed restored state")
        if base.free_bytes() <= DISK_FLOOR:
            raise InvalidRun("free disk reached the protocol's 6 GiB floor")
        report["verdict"] = "pass"
    except Exception as error:
        report["verdict"] = "invalid" if isinstance(error, InvalidRun) else "fail"
        report["problems"].append(f"{type(error).__name__}: {error}")
    finally:
        quiet.stop_api(api)
        if writer and writer.poll() is None:
            writer.terminate()
            try:
                writer.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                writer.kill()
                writer.communicate(timeout=10)
        restored.stop()
        source.stop()
        for path in reversed(created):
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        report["free_bytes_after_cleanup"] = base.free_bytes()
        report["disposable_paths_removed"] = all(not p.exists() for p in
                                                   (SOURCE_ROOT, RESTORE_ROOT, DUMP))
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({"verdict": report["verdict"], "problems": report["problems"],
                          "evidence": str(evidence)}))
    return {"pass": 0, "fail": 1, "invalid": 2}[report["verdict"]]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="first")
    args = parser.parse_args()
    raise SystemExit(run(args.label))
