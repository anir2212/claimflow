"""One-shot logical-backup restore check from BACKUP_RESTORE_PROTOCOL.md."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
import uuid
from zoneinfo import ZoneInfo

import crash_load_check as base
import db_crash_check as dbcheck


PROJECT = Path(__file__).resolve().parent.parent
PROTOCOL = PROJECT / "docs/BACKUP_RESTORE_PROTOCOL.md"
EVIDENCE = PROJECT / "evidence/backup_restore/first_2026-12-08.json"
SOURCE_ROOT = PROJECT / "target/backup_restore_20261208_source"
RESTORE_ROOT = PROJECT / "target/backup_restore_20261208_restored"
DUMP = PROJECT / "target/backup_restore_20261208.sql"
SOURCE_PORT = 13318
RESTORE_PORT = 13319
API_PORT = 18085
CLAIMS = 20
DISK_FLOOR = int(8.1 * 1024**3)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def sql_snapshot(server: base.MysqlServer) -> dict:
    snap = dbcheck.snapshot(server)
    snap["flyway_history"] = server.rows(
        "SELECT installed_rank, version, description, checksum, success "
        "FROM flyway_schema_history ORDER BY installed_rank")
    return snap


def stop_api(api: base.ApiInstance | None) -> None:
    if api and api.process and api.process.poll() is None:
        api.process.send_signal(signal.SIGTERM)
        try:
            api.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            api.process.kill()
            api.process.wait(timeout=10)


def preflight(jar: Path, source: base.MysqlServer, restored: base.MysqlServer) -> list[str]:
    problems = []
    for path in (Path(base.MYSQLD), Path(base.MYSQL_CLI),
                 Path("/opt/anaconda3/bin/mysqldump"), jar, PROTOCOL):
        if not path.is_file():
            problems.append(f"required file missing: {path}")
    for path in (SOURCE_ROOT, RESTORE_ROOT, DUMP, source.socket, restored.socket):
        if path.exists():
            problems.append(f"refusing existing path: {path}")
    for port in (SOURCE_PORT, RESTORE_PORT, API_PORT):
        if not base.port_free(port):
            problems.append(f"port {port} is occupied")
    if base.free_bytes() <= DISK_FLOOR:
        problems.append("free disk is at or below 8.1 GiB")
    return problems


def run() -> int:
    if EVIDENCE.exists():
        raise SystemExit(f"refusing to overwrite evidence: {EVIDENCE}")
    jar = PROJECT / "target" / base.JAR_NAME
    source = base.MysqlServer(SOURCE_ROOT, port=SOURCE_PORT)
    restored = base.MysqlServer(RESTORE_ROOT, port=RESTORE_PORT)
    source.socket = Path("/private/tmp") / f"claimflow-backup-src-{SOURCE_PORT}-{os.getpid()}.sock"
    restored.socket = Path("/private/tmp") / f"claimflow-backup-dst-{RESTORE_PORT}-{os.getpid()}.sock"
    report = {
        "protocol": str(PROTOCOL.relative_to(PROJECT)),
        "protocol_sha256": sha256(PROTOCOL),
        "project_commit_before_run": base.git_commit(PROJECT),
        "date_sgt": dt.datetime.now(ZoneInfo("Asia/Singapore")).date().isoformat(),
        "jar_sha256": sha256(jar) if jar.is_file() else None,
        "scope": "one quiet-point logical MySQL dump of synthetic pending claims; fresh restore",
        "checks": {},
        "events": {},
        "problems": [],
    }
    problems = preflight(jar, source, restored)
    if problems:
        report["verdict"] = "invalid"
        report["problems"] = problems
        EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({"verdict": "invalid", "problems": problems}))
        return 2

    api: base.ApiInstance | None = None
    created: list[Path] = []
    try:
        report["free_bytes_before"] = base.free_bytes()
        created.append(SOURCE_ROOT)
        source.initialise()
        source.start()
        source.create_schema()
        report["source_mysql_settings"] = source.settings()
        if report["source_mysql_settings"]["innodb_flush_log_at_trx_commit"] != 1:
            raise RuntimeError("source MySQL durability setting differs from protocol")
        api = base.ApiInstance("backup-source", API_PORT, jar, base.java_binary(PROJECT),
                               SOURCE_ROOT, f"jdbc:mysql://127.0.0.1:{SOURCE_PORT}/claimflow",
                               extra_args=("--claimflow.extraction.enabled=false",))
        api.start()
        healthy, seconds = api.wait_healthy(60)
        report["events"]["source_api_health"] = {"up": healthy, "seconds": round(seconds, 2)}
        if not healthy:
            raise RuntimeError("source API did not become healthy within 60 seconds")
        token = dbcheck.login(api)
        nonce = uuid.uuid4().hex[:12]
        submitted: list[dict] = []
        for index in range(CLAIMS):
            key = f"backup-{nonce}-{index}"
            body = {"category": "meal", "amountCents": 1850,
                    "receiptText": f"Merchant: Backup Check {nonce} {index}\n"
                                   "Date: 2026-12-08\nTotal: SGD 18.50"}
            status, response = dbcheck.http(api.base, "/api/claims/async", method="POST",
                                            body=body, token=token, key=key)
            submitted.append({"key": key, "body": body, "status": status,
                              "id": response.get("id")})
        ids = {row["id"] for row in submitted if row["id"]}
        report["checks"]["acknowledgements"] = {
            "count": len(submitted), "distinct_ids": len(ids),
            "statuses": [row["status"] for row in submitted],
        }
        if len(ids) != CLAIMS or len({row["key"] for row in submitted}) != CLAIMS or any(
                not 200 <= row["status"] < 300 for row in submitted):
            raise RuntimeError("not exactly 20 distinct acknowledged asynchronous claims")
        before = sql_snapshot(source)
        report["checks"]["source_snapshot"] = dbcheck.validate_snapshot(before, ids, final=False)
        if not report["checks"]["source_snapshot"]["ok"]:
            raise RuntimeError("source SQL snapshot failed exact-row validation")
        stop_api(api)
        api = None

        created.append(DUMP)
        with DUMP.open("wb") as stream:
            done = subprocess.run(["/opt/anaconda3/bin/mysqldump", "--no-defaults",
                                   f"--socket={source.socket}", "-u", "root",
                                   "--single-transaction", "--routines", "--triggers", "--events",
                                   "--databases", "claimflow"], stdout=stream,
                                  stderr=subprocess.PIPE, timeout=120)
        if done.returncode != 0:
            raise RuntimeError(f"mysqldump exited {done.returncode}: {done.stderr.decode(errors='replace')[-500:]}")
        report["events"]["dump"] = {"bytes": DUMP.stat().st_size, "sha256": sha256(DUMP)}
        if DUMP.stat().st_size == 0 or base.free_bytes() <= DISK_FLOOR:
            raise RuntimeError("dump empty or free disk at/below 8.1 GiB")

        created.append(RESTORE_ROOT)
        restored.initialise()
        restored.start()
        restored.create_schema()
        report["restored_mysql_settings"] = restored.settings()
        with DUMP.open("rb") as stream:
            imported = subprocess.run([base.MYSQL_CLI, "--no-defaults",
                                       f"--socket={restored.socket}", "-u", "root"],
                                      stdin=stream, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, timeout=120)
        if imported.returncode != 0:
            raise RuntimeError(f"mysql restore exited {imported.returncode}: {imported.stderr.decode(errors='replace')[-500:]}")
        after = sql_snapshot(restored)
        report["checks"]["restored_snapshot_equal"] = after == before
        report["checks"]["restored_snapshot"] = dbcheck.validate_snapshot(after, ids, final=False)
        if after != before or not report["checks"]["restored_snapshot"]["ok"]:
            raise RuntimeError("restored SQL differs from source before API restart")

        api = base.ApiInstance("backup-restored", API_PORT, jar, base.java_binary(PROJECT),
                               RESTORE_ROOT, f"jdbc:mysql://127.0.0.1:{RESTORE_PORT}/claimflow",
                               extra_args=("--claimflow.extraction.enabled=true",))
        api.start()
        healthy, seconds = api.wait_healthy(60)
        report["events"]["restored_api_health"] = {"up": healthy, "seconds": round(seconds, 2)}
        if not healthy:
            raise RuntimeError("restored API did not become healthy within 60 seconds")
        token = dbcheck.login(api)
        ready_seconds = dbcheck.until(
            lambda: dbcheck.validate_snapshot(sql_snapshot(restored), ids, final=True)["ok"], 60)
        final = sql_snapshot(restored)
        report["events"]["jobs_drained_in_seconds"] = ready_seconds
        report["checks"]["final_snapshot"] = dbcheck.validate_snapshot(final, ids, final=True)
        if ready_seconds is None or not report["checks"]["final_snapshot"]["ok"]:
            raise RuntimeError("restored API did not drain the exact pending job set")
        original = submitted[0]
        status, response = dbcheck.http(api.base, "/api/claims/async", method="POST",
                                        body=original["body"], token=token, key=original["key"])
        report["checks"]["replay"] = {"status": status,
                                       "same_id": response.get("id") == original["id"]}
        post_replay = sql_snapshot(restored)
        report["checks"]["replay"]["no_new_rows"] = post_replay == final
        if not (200 <= status < 300 and response.get("id") == original["id"]
                and post_replay == final):
            raise RuntimeError("idempotent replay changed restored state")
        if base.free_bytes() <= DISK_FLOOR:
            raise RuntimeError("free disk at/below 8.1 GiB after restore")
        report["verdict"] = "pass"
    except Exception as error:
        report["verdict"] = "fail"
        report["problems"].append(f"{type(error).__name__}: {error}")
        for server in (source, restored):
            if server.error_log.exists():
                report["events"][f"mysql_{server.port}_log_tail"] = server.error_log.read_text(errors="replace").splitlines()[-8:]
        if api and api.log.exists():
            report["events"]["api_log_tail"] = api.log.read_text(errors="replace").splitlines()[-8:]
    finally:
        stop_api(api)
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
        EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({"verdict": report["verdict"], "problems": report["problems"],
                          "evidence": str(EVIDENCE)}))
    return {"pass": 0, "fail": 1, "invalid": 2}[report["verdict"]]


if __name__ == "__main__":
    raise SystemExit(run())
