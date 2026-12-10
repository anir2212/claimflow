"""One scored API commit overlapping a paused consistent MySQL logical dump."""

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
PROTOCOL = PROJECT / "docs/COMMITTED_WRITE_BACKUP_PROTOCOL.md"
SOURCE_ROOT = PROJECT / "target/backup_committed_20261210_source"
RESTORE_ROOT = PROJECT / "target/backup_committed_20261210_restored"
DUMP = PROJECT / "target/backup_committed_20261210.sql"
FIFO = PROJECT / "target/backup_committed_20261210.pipe"
SOURCE_PORT, RESTORE_PORT, API_PORT = 13322, 13323, 18087
MYSQLDUMP = Path("/opt/anaconda3/bin/mysqldump")
DISK_FLOOR = 6 * 1024**3
CLAIMS = 20
SENTINEL = b"INSERT INTO `claims`"


class InvalidRun(RuntimeError):
    """A declared setup or overlap requirement was not met."""


def preflight(jar: Path, source: base.MysqlServer,
              restored: base.MysqlServer, evidence: Path) -> list[str]:
    problems = []
    for path in (Path(base.MYSQLD), Path(base.MYSQL_CLI), MYSQLDUMP, jar, PROTOCOL):
        if not path.is_file():
            problems.append(f"missing required file: {path}")
    for path in (SOURCE_ROOT, RESTORE_ROOT, DUMP, FIFO, source.socket,
                 restored.socket, evidence):
        if path.exists():
            problems.append(f"refusing existing path: {path}")
    for port in (SOURCE_PORT, RESTORE_PORT, API_PORT):
        if not base.port_free(port):
            problems.append(f"port {port} is occupied")
    if base.free_bytes() <= DISK_FLOOR:
        problems.append("free disk at or below declared 6 GiB floor")
    return problems


def body(nonce: str, index: int) -> dict:
    return {"category": "meal", "amountCents": 1850,
            "receiptText": f"Merchant: Committed Backup {nonce} {index}\n"
                           "Date: 2026-12-10\nTotal: SGD 18.50"}


def read_dump(paused: threading.Event, resume: threading.Event,
              problems: list[str], bytes_read: list[int]) -> None:
    """Copy the FIFO in small chunks, pausing after claim output proves a snapshot."""
    try:
        window = b""
        with FIFO.open("rb", buffering=0) as pipe, DUMP.open("wb") as output:
            while chunk := pipe.read(256):
                output.write(chunk)
                bytes_read[0] += len(chunk)
                if not paused.is_set():
                    window = (window + chunk)[-512:]
                    if SENTINEL in window:
                        paused.set()
                        if not resume.wait(timeout=30):
                            problems.append("reader pause exceeded 30 seconds")
                            return
    except Exception as error:
        problems.append(f"dump reader: {type(error).__name__}: {error}")


def run(label: str) -> int:
    if not label.isidentifier():
        raise SystemExit("label must be a Python identifier")
    evidence = PROJECT / "evidence/backup_restore" / f"committed_{label}_2026-12-10.json"
    jar = PROJECT / "target" / base.JAR_NAME
    source = base.MysqlServer(SOURCE_ROOT, port=SOURCE_PORT)
    restored = base.MysqlServer(RESTORE_ROOT, port=RESTORE_PORT)
    source.socket = Path("/private/tmp") / f"claimflow-commit-src-{SOURCE_PORT}-{os.getpid()}.sock"
    restored.socket = Path("/private/tmp") / f"claimflow-commit-dst-{RESTORE_PORT}-{os.getpid()}.sock"
    report = {
        "protocol": str(PROTOCOL.relative_to(PROJECT)),
        "protocol_sha256": quiet.sha256(PROTOCOL),
        "project_commit_before_run": base.git_commit(PROJECT),
        "date_sgt": dt.datetime.now(ZoneInfo("Asia/Singapore")).date().isoformat(),
        "jar_sha256": quiet.sha256(jar) if jar.is_file() else None,
        "scope": "one synthetic API commit while consistent dump is active",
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
        report["source_mysql_settings"] = source.settings()
        if report["source_mysql_settings"]["innodb_flush_log_at_trx_commit"] != 1:
            raise InvalidRun("source MySQL durability setting differs from protocol")
        api = base.ApiInstance("committed-source", API_PORT, jar,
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
            key = f"committed-{nonce}-{index}"
            payload = body(nonce, index)
            status, response = dbcheck.http(api.base, "/api/claims/async", method="POST",
                                            body=payload, token=token, key=key)
            submitted.append({"key": key, "body": payload, "status": status,
                              "id": response.get("id")})
        ids = {row["id"] for row in submitted if row["id"]}
        report["checks"]["base_acknowledgements"] = {
            "count": len(submitted), "distinct_ids": len(ids),
            "success_count": sum(200 <= row["status"] < 300 for row in submitted),
        }
        if len(ids) != CLAIMS or len({row["key"] for row in submitted}) != CLAIMS or any(
                not 200 <= row["status"] < 300 for row in submitted):
            raise InvalidRun("not exactly 20 distinct acknowledged base claims")
        before = quiet.sql_snapshot(source)
        report["checks"]["before"] = dbcheck.validate_snapshot(before, ids, final=False)
        if not report["checks"]["before"]["ok"]:
            raise InvalidRun("base SQL state was not exact")

        # The generated padding is excluded from the application snapshot. Its
        # size keeps mysqldump blocked at the FIFO after the claims sentinel.
        source.rows("CREATE TABLE zz_backup_padding (id INT PRIMARY KEY, payload MEDIUMTEXT)")
        values = ",".join(f"({i}, REPEAT('x', 65536))" for i in range(20))
        source.rows(f"INSERT INTO zz_backup_padding (id, payload) VALUES {values}")
        padding_bytes = int(source.rows(
            "SELECT SUM(OCTET_LENGTH(payload)) FROM zz_backup_padding")[0][0])
        report["events"]["padding_bytes"] = padding_bytes
        if padding_bytes < 1024**2:
            raise InvalidRun("dump padding below 1 MiB")

        os.mkfifo(FIFO, mode=0o600)
        created.append(FIFO)
        created.append(DUMP)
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
        active_at_pause = dump_process.poll() is None
        report["events"]["snapshot_sentinel_seen"] = True
        report["events"]["dump_active_at_pause"] = active_at_pause
        if not active_at_pause or reader_problems:
            raise InvalidRun("dump did not remain active at the claim sentinel")

        extra_key = f"committed-{nonce}-extra"
        extra_status, extra_response = dbcheck.http(
            api.base, "/api/claims/async", method="POST",
            body=body(nonce, CLAIMS), token=token, key=extra_key)
        extra_id = extra_response.get("id")
        source_after = quiet.sql_snapshot(source)
        source_ids = {row["id"] for row in source_after["claims"]}
        extra_committed = (200 <= extra_status < 300 and extra_id is not None and
                           source_ids == ids | {extra_id} and
                           len(source_after["jobs"]) == CLAIMS + 1 and
                           len(source_after["audit"]) == CLAIMS + 1 and
                           all(row["status"] == "PENDING" for row in source_after["jobs"]))
        report["checks"]["concurrent_commit"] = {
            "http_status": extra_status, "source_claims": len(source_after["claims"]),
            "source_jobs": len(source_after["jobs"]),
            "source_audit_events": len(source_after["audit"]),
            "committed_while_dump_active": extra_committed and dump_process.poll() is None,
        }
        if not report["checks"]["concurrent_commit"]["committed_while_dump_active"]:
            raise InvalidRun("extra API write did not commit while dump was active")
        resume.set()
        reader.join(timeout=30)
        if reader.is_alive() or reader_problems:
            raise RuntimeError(f"dump reader did not finish: {reader_problems}")
        _, dump_stderr = dump_process.communicate(timeout=30)
        report["events"]["dump"] = {
            "exit_code": dump_process.returncode, "bytes": DUMP.stat().st_size,
            "sha256": quiet.sha256(DUMP), "reader_bytes": bytes_read[0],
        }
        if dump_process.returncode != 0 or DUMP.stat().st_size == 0:
            raise RuntimeError(f"dump failed: {dump_stderr.decode(errors='replace')[-400:]}")
        quiet.stop_api(api)
        api = None

        created.append(RESTORE_ROOT)
        restored.initialise()
        restored.start()
        restored.create_schema()
        report["restored_mysql_settings"] = restored.settings()
        with DUMP.open("rb") as stream:
            imported = subprocess.run(
                [base.MYSQL_CLI, "--no-defaults", f"--socket={restored.socket}",
                 "-u", "root"], stdin=stream, capture_output=True, timeout=120)
        if imported.returncode != 0:
            raise RuntimeError(f"restore failed: {imported.stderr.decode(errors='replace')[-400:]}")
        after = quiet.sql_snapshot(restored)
        report["checks"]["restored_snapshot_equal"] = after == before
        report["checks"]["restored"] = dbcheck.validate_snapshot(after, ids, final=False)
        if after != before or not report["checks"]["restored"]["ok"]:
            raise RuntimeError("restored application snapshot differs from base state")

        api = base.ApiInstance("committed-restored", API_PORT, jar,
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
        report["events"]["jobs_drained_in_seconds"] = drained
        report["checks"]["final"] = dbcheck.validate_snapshot(final, ids, final=True)
        if drained is None or not report["checks"]["final"]["ok"]:
            raise RuntimeError("restored pending jobs did not drain exactly once")
        original = submitted[0]
        replay_status, replay_response = dbcheck.http(
            api.base, "/api/claims/async", method="POST", body=original["body"],
            token=token, key=original["key"])
        report["checks"]["replay"] = {
            "http_status": replay_status,
            "same_id": replay_response.get("id") == original["id"],
            "no_new_rows": quiet.sql_snapshot(restored) == final,
        }
        if not (200 <= replay_status < 300 and
                report["checks"]["replay"]["same_id"] and
                report["checks"]["replay"]["no_new_rows"]):
            raise RuntimeError("idempotent replay changed restored state")
        if base.free_bytes() <= DISK_FLOOR:
            raise InvalidRun("free disk reached 6 GiB floor")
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
        for path in reversed(created):
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        report["free_bytes_after_cleanup"] = base.free_bytes()
        report["disposable_paths_removed"] = all(not p.exists() for p in
                                                  (SOURCE_ROOT, RESTORE_ROOT, DUMP, FIFO))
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
