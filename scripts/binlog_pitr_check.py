"""One scored binary-log point-in-time recovery between two known writes.

Implements docs/BINLOG_PITR_PROTOCOL.md exactly: one disposable MySQL 8.4 source with
binary logging, one full logical backup, two synthetic application writes (claim A
before the declared point, claim B after it), SIGKILL of the source with no restart,
and recovery of a fresh target first to the declared point (A present, B absent) and
then, by continuing the identical replay, to the end of the binary log (A and B both
present, B exactly once).

One disposable datadir copy ("the clone") is used only to run the deliberately
destructive idempotency-key replay proof (criterion 5) without disturbing the state
that criterion 6's replay stage continues from. It is created and removed entirely
before the run's own cleanup criterion is scored, so that criterion still finds exactly
the two disposable data directories the protocol names.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid
from zoneinfo import ZoneInfo

import replica_failover_check as failover

quiet = failover.quiet
base = failover.base
dbcheck = failover.dbcheck
validate_rows = failover.validate_rows


PROJECT = failover.PROJECT
PROTOCOL = PROJECT / "docs/BINLOG_PITR_PROTOCOL.md"
SOURCE_ROOT = PROJECT / "target/pitr_20261211_source"
TARGET_ROOT = PROJECT / "target/pitr_20261211_target"
CLONE_ROOT = PROJECT / "target/pitr_20261211_clone"
DUMP = PROJECT / "target/pitr_20261211_backup.sql"
BINLOG_COPY_DIR = PROJECT / "target/pitr_20261211_binlog_copy"
SOURCE_PORT, TARGET_PORT, CLONE_PORT, API_PORT = 13324, 13325, 13326, 18088
MYSQLDUMP = Path("/opt/anaconda3/bin/mysqldump")
MYSQLBINLOG = Path("/opt/anaconda3/bin/mysqlbinlog")
DISK_FLOOR = 8 * 1024**3
DISK_BUDGET = 1 * 1024**3
CLAIMS = 20
AMOUNT = 1850
SOURCE_OPTIONS = ("--server-id=1", "--log-bin=binlog")
SOURCE_DATA_RE = re.compile(
    r"CHANGE REPLICATION SOURCE TO SOURCE_LOG_FILE='([^']+)', SOURCE_LOG_POS=(\d+)")


class InvalidRun(RuntimeError):
    """A declared setup or boundary requirement was not met."""


def body(nonce: str, index: int) -> dict:
    """One synthetic claim payload; every receipt text is distinct and consistent."""
    return {"category": "meal", "amountCents": AMOUNT,
            "receiptText": f"Merchant: PITR Check {nonce} {index}\n"
                           "Date: 2026-12-11\nTotal: SGD 18.50"}


def parse_backup_position(dump_text: str) -> dict:
    """The dump's own embedded binlog coordinate, from --source-data=2."""
    matches = SOURCE_DATA_RE.findall(dump_text)
    return {"count": len(matches),
            "file": matches[0][0] if matches else None,
            "position": int(matches[0][1]) if matches else None}


def binlog_status(server: "base.MysqlServer") -> dict:
    row = server.rows("SHOW BINARY LOG STATUS", database="mysql")[0]
    return {"file": row[0], "position": int(row[1])}


def point_is_between(point: dict, backup: dict, post: dict) -> bool:
    """RECOVERY_POINT must sit strictly inside (backup, post], same binlog file."""
    return bool(point["file"] and backup["file"] and post["file"]
                and point["file"] == backup["file"] == post["file"]
                and backup["position"] is not None and point["position"] is not None
                and post["position"] is not None
                and backup["position"] < point["position"] < post["position"])


def claim_ids_in(snapshot: dict) -> set[str]:
    return {row["id"] for row in snapshot["claims"]}


def binary_logging_on(value: object) -> bool:
    """True when MySQL reports binary logging enabled, in any representation.

    The frozen protocol says ``log_bin`` must read ``ON``. The shared harness reads
    ``@@log_bin``, which MySQL returns as ``1`` rather than ``ON`` (``SHOW VARIABLES``
    is what prints ``ON``). Both denote the same state, so this accepts either. The
    protocol is NOT edited: this only reconciles two spellings of the same fact.
    """
    return str(value).strip().upper() in {"ON", "1", "TRUE"}


def apply_binlog(binlog_path: Path, server: "base.MysqlServer", *, start_position: int,
                  stop_position: int | None = None) -> dict:
    """Pipe one mysqlbinlog window straight into the target server."""
    command = [str(MYSQLBINLOG), "--no-defaults", f"--start-position={start_position}"]
    if stop_position is not None:
        command.append(f"--stop-position={stop_position}")
    command.append(str(binlog_path))
    decoded = subprocess.run(command, capture_output=True, timeout=120)
    if decoded.returncode != 0:
        raise RuntimeError(f"mysqlbinlog exited {decoded.returncode}: "
                           f"{decoded.stderr.decode(errors='replace')[-500:]}")
    applied = subprocess.run(
        [base.MYSQL_CLI, "--no-defaults", f"--socket={server.socket}", "-u", "root"],
        input=decoded.stdout, capture_output=True, timeout=120)
    if applied.returncode != 0:
        raise RuntimeError(f"mysql apply exited {applied.returncode}: "
                           f"{applied.stderr.decode(errors='replace')[-500:]}")
    return {"mysqlbinlog_exit": decoded.returncode, "mysql_exit": applied.returncode,
            "start_position": start_position, "stop_position": stop_position,
            "bytes_piped": len(decoded.stdout)}


def preflight(jar: Path, source: "base.MysqlServer", target: "base.MysqlServer",
              clone: "base.MysqlServer", evidence: Path) -> list[str]:
    problems = []
    for path in (Path(base.MYSQLD), Path(base.MYSQL_CLI), MYSQLDUMP, MYSQLBINLOG, jar,
                 PROTOCOL):
        if not path.is_file():
            problems.append(f"missing required file: {path}")
    for path in (SOURCE_ROOT, TARGET_ROOT, CLONE_ROOT, DUMP, BINLOG_COPY_DIR,
                 source.socket, target.socket, clone.socket, evidence):
        if path.exists():
            problems.append(f"refusing existing path: {path}")
    for port in (SOURCE_PORT, TARGET_PORT, CLONE_PORT, API_PORT):
        if not base.port_free(port):
            problems.append(f"port {port} is occupied")
    if base.free_bytes() <= DISK_FLOOR + DISK_BUDGET:
        problems.append("free disk leaves no room for the declared 1 GiB budget "
                        "above the 8 GiB floor")
    return problems


def jdbc(port: int) -> str:
    return f"jdbc:mysql://127.0.0.1:{port}/claimflow"


def run(label: str) -> int:
    if not label.isidentifier():
        raise SystemExit("label must be a Python identifier")
    evidence = PROJECT / "evidence/pitr" / f"pitr_{label}_2026-12-11.json"
    jar = PROJECT / "target" / base.JAR_NAME
    source = base.MysqlServer(SOURCE_ROOT, port=SOURCE_PORT, extra_options=SOURCE_OPTIONS)
    target = base.MysqlServer(TARGET_ROOT, port=TARGET_PORT)
    clone = base.MysqlServer(CLONE_ROOT, port=CLONE_PORT)
    source.socket = Path("/private/tmp") / f"claimflow-pitr-src-{SOURCE_PORT}-{os.getpid()}.sock"
    target.socket = Path("/private/tmp") / f"claimflow-pitr-tgt-{TARGET_PORT}-{os.getpid()}.sock"
    clone.socket = Path("/private/tmp") / f"claimflow-pitr-cln-{CLONE_PORT}-{os.getpid()}.sock"
    report = {
        "protocol": str(PROTOCOL.relative_to(PROJECT)),
        "protocol_sha256": quiet.sha256(PROTOCOL),
        "project_commit_before_run": base.git_commit(PROJECT),
        "date_sgt": dt.datetime.now(ZoneInfo("Asia/Singapore")).date().isoformat(),
        "started_at": dt.datetime.now().astimezone().isoformat(),
        "jar_sha256": quiet.sha256(jar) if jar.is_file() else None,
        "scope": "recovery of one application database to a declared point in time "
                 "strictly between two known synthetic writes, from one full logical "
                 "backup plus the source's own binary log, after the source is killed "
                 "and never restarted",
        "limits": [
            "One disposable mysqld instance is the sole source of both the backup and "
            "the binary log, on one laptop, one disk and one kernel. This is not a "
            "production disaster-recovery claim.",
            "No physical backup tool, no binlog archiving pipeline or server, and no "
            "automation choosing the recovery point: the runner declares it and "
            "reaches it by hand with one mysqldump snapshot and byte positions in one "
            "binlog file.",
            "No GTID and no replica are used; the declared point is a byte position, "
            "valid for the one binlog file this run stays inside. Binlog rotation "
            "during the run is an invalidity reason, not something this checker papers "
            "over.",
            "A disposable copy of the point-in-time-recovered data directory is used "
            "only for the destructive idempotency-key replay proof in criterion 5, so "
            "that criterion 6's replay stage continues from the uncontaminated target. "
            "It is removed before the run's own cleanup criterion is scored.",
            "Not a recovery-time or recovery-point objective, not a test of binlog "
            "corruption, storage or power loss, a crash at an undecided commit, a "
            "network partition, receipt OCR, or a manual screen-reader pass.",
        ],
        "checks": {}, "events": {}, "problems": [],
    }
    problems = preflight(jar, source, target, clone, evidence)
    if problems:
        report.update(verdict="invalid", problems=problems)
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({"verdict": "invalid", "problems": problems}))
        return 2

    api: "base.ApiInstance | None" = None
    created: list[Path] = []
    try:
        report["free_bytes_before"] = base.free_bytes()
        created.append(SOURCE_ROOT)
        source.initialise()
        source.start()
        source.create_schema()
        settings = source.settings()
        report["source_mysql_settings"] = settings
        if not binary_logging_on(settings["log_bin"]):
            raise InvalidRun(f"source binary logging was not enabled (log_bin={settings['log_bin']!r})")
        if settings["innodb_flush_log_at_trx_commit"] != 1 or settings["sync_binlog"] != 1:
            raise InvalidRun("source durability settings were not both 1")

        api = base.ApiInstance("pitr-source", API_PORT, jar, base.java_binary(PROJECT),
                               SOURCE_ROOT, jdbc(SOURCE_PORT),
                               extra_args=("--claimflow.extraction.enabled=false",))
        api.start()
        healthy, seconds = api.wait_healthy(60)
        report["events"]["source_api_health"] = {"up": healthy, "seconds": round(seconds, 2)}
        if not healthy:
            raise InvalidRun("the API against the source did not become healthy")

        token = dbcheck.login(api)
        nonce = uuid.uuid4().hex[:12]
        submitted = []
        for index in range(CLAIMS):
            key = f"pitr-{nonce}-{index}"
            payload = body(nonce, index)
            status, resp = dbcheck.http(api.base, "/api/claims/async", method="POST",
                                        body=payload, token=token, key=key)
            submitted.append({"key": key, "body": payload, "status": status,
                              "id": resp.get("id")})
        ids = {row["id"] for row in submitted if row["id"]}
        report["checks"]["acknowledgements"] = {
            "count": len(submitted), "distinct_ids": len(ids),
            "distinct_keys": len({row["key"] for row in submitted}),
            "success_count": sum(200 <= row["status"] < 300 for row in submitted)}
        if len(ids) != CLAIMS or len({row["key"] for row in submitted}) != CLAIMS or any(
                not 200 <= row["status"] < 300 for row in submitted):
            raise InvalidRun("not exactly 20 distinct acknowledged baseline claims")
        before = quiet.sql_snapshot(source)
        report["checks"]["pre_backup_source"] = validate_rows(before, ids, final=False)
        if not report["checks"]["pre_backup_source"]["ok"]:
            raise InvalidRun("the pre-backup source snapshot was not exact")

        with DUMP.open("wb") as stream:
            done = subprocess.run(
                [str(MYSQLDUMP), "--no-defaults", f"--socket={source.socket}", "-u", "root",
                 "--single-transaction", "--source-data=2", "--routines", "--triggers",
                 "--events", "--databases", "claimflow"], stdout=stream,
                stderr=subprocess.PIPE, timeout=120)
        if done.returncode != 0:
            raise InvalidRun(f"mysqldump exited {done.returncode}: "
                             f"{done.stderr.decode(errors='replace')[-500:]}")
        created.append(DUMP)
        dump_text = DUMP.read_text(errors="replace")
        backup = parse_backup_position(dump_text)
        current = binlog_status(source)
        report["events"]["dump"] = {"bytes": DUMP.stat().st_size,
                                    "sha256": quiet.sha256(DUMP),
                                    "embedded_coordinate_count": backup["count"],
                                    "backup_position": backup,
                                    "current_binlog_status": current}
        if backup["count"] != 1:
            raise InvalidRun("the dump did not contain exactly one embedded binlog coordinate")
        if backup["file"] != current["file"]:
            raise InvalidRun("the dump named a different binlog file than the one "
                             "currently open")
        if DUMP.stat().st_size == 0 or base.free_bytes() <= DISK_FLOOR:
            raise InvalidRun("dump empty or free disk at/below the 8 GiB floor")
        report["checks"]["P1_backup_is_real_and_exact"] = {
            "ok": binary_logging_on(settings["log_bin"])
                  and settings["innodb_flush_log_at_trx_commit"] == 1
                  and settings["sync_binlog"] == 1
                  and report["checks"]["acknowledgements"]["distinct_ids"] == CLAIMS
                  and report["checks"]["pre_backup_source"]["ok"]
                  and done.returncode == 0 and DUMP.stat().st_size > 0
                  and backup["count"] == 1 and backup["file"] == current["file"],
            "source_mysql_settings": settings, "dump": report["events"]["dump"]}

        key_a = f"pitr-{nonce}-A"
        payload_a = body(nonce, CLAIMS)
        status, resp = dbcheck.http(api.base, "/api/claims/async", method="POST",
                                    body=payload_a, token=token, key=key_a)
        claim_a = {"key": key_a, "body": payload_a, "status": status, "id": resp.get("id")}
        if not (claim_a["id"] and 200 <= status < 300):
            raise InvalidRun("claim A was not acknowledged with a 2xx and an id")
        recovery_point = binlog_status(source)
        after_a_snapshot = quiet.sql_snapshot(source)
        report["checks"]["after_a_source"] = validate_rows(
            after_a_snapshot, ids | {claim_a["id"]}, final=False)
        if not report["checks"]["after_a_source"]["ok"]:
            raise InvalidRun("the source snapshot after claim A was not exact")

        key_b = f"pitr-{nonce}-B"
        payload_b = body(nonce, CLAIMS + 1)
        status, resp = dbcheck.http(api.base, "/api/claims/async", method="POST",
                                    body=payload_b, token=token, key=key_b)
        claim_b = {"key": key_b, "body": payload_b, "status": status, "id": resp.get("id")}
        if not (claim_b["id"] and 200 <= status < 300):
            raise InvalidRun("claim B was not acknowledged with a 2xx and an id")
        post_b_position = binlog_status(source)

        between = point_is_between(recovery_point, backup, post_b_position)
        report["events"]["recovery_point"] = recovery_point
        report["events"]["post_b_position"] = post_b_position
        report["checks"]["P2_two_writes_bound_one_point"] = {
            "ok": claim_a["id"] != claim_b["id"] and between,
            "claim_a_id": claim_a["id"], "claim_b_id": claim_b["id"],
            "backup_position": backup, "recovery_point": recovery_point,
            "post_b_position": post_b_position}
        if not report["checks"]["P2_two_writes_bound_one_point"]["ok"]:
            raise InvalidRun("the recovery point was not strictly between the backup "
                             "coordinate and claim B")

        all_ids = ids | {claim_a["id"], claim_b["id"]}
        primary_final = quiet.sql_snapshot(source)
        report["checks"]["primary_final_source"] = validate_rows(
            primary_final, all_ids, final=False)
        if not report["checks"]["primary_final_source"]["ok"]:
            raise InvalidRun("the final source snapshot before the kill was not exact")
        if base.free_bytes() <= DISK_FLOOR:
            raise InvalidRun("free disk reached the 8 GiB floor before the kill")

        created.append(BINLOG_COPY_DIR)
        BINLOG_COPY_DIR.mkdir(parents=True)
        src_file = SOURCE_ROOT / "data" / backup["file"]
        copy_path = BINLOG_COPY_DIR / backup["file"]
        shutil.copy2(src_file, copy_path)
        report["events"]["binlog_copy"] = {"source": str(src_file), "copy": str(copy_path),
                                           "bytes": copy_path.stat().st_size,
                                           "sha256": quiet.sha256(copy_path)}

        killed_pid = source.kill9()
        if not killed_pid:
            raise InvalidRun("the run's own source mysqld process was already gone")
        api_down_seconds = dbcheck.until(lambda: not api.healthy(), 30)
        report["checks"]["P3_trigger_removed_source"] = {
            "ok": bool(killed_pid) and api_down_seconds is not None,
            "killed_pid": killed_pid, "api_down_seconds": api_down_seconds,
            "source_restarted_in_scored_run": False}
        if not report["checks"]["P3_trigger_removed_source"]["ok"]:
            raise RuntimeError("the trigger did not remove the source from the API")
        quiet.stop_api(api)
        api = None

        created.append(TARGET_ROOT)
        target.initialise()
        target.start()
        target.create_schema()
        report["target_mysql_settings"] = target.settings()
        with DUMP.open("rb") as stream:
            imported = subprocess.run(
                [base.MYSQL_CLI, "--no-defaults", f"--socket={target.socket}", "-u", "root"],
                stdin=stream, capture_output=True, timeout=120)
        if imported.returncode != 0:
            raise RuntimeError(f"mysql restore exited {imported.returncode}: "
                               f"{imported.stderr.decode(errors='replace')[-500:]}")
        restored = quiet.sql_snapshot(target)
        report["checks"]["restored_from_dump"] = validate_rows(restored, ids, final=False)
        if restored != before or not report["checks"]["restored_from_dump"]["ok"]:
            raise RuntimeError("the restored dump did not match the pre-backup source "
                               "snapshot exactly")

        stage_one = apply_binlog(copy_path, target, start_position=backup["position"],
                                 stop_position=recovery_point["position"])
        report["events"]["stage_one_replay"] = stage_one
        point_snapshot = quiet.sql_snapshot(target)
        point_validation = validate_rows(point_snapshot, ids | {claim_a["id"]}, final=False)
        report["checks"]["P4_point_in_time_contains_a_omits_b"] = {
            "ok": point_validation["ok"] and point_snapshot == after_a_snapshot
                  and claim_a["id"] in claim_ids_in(point_snapshot)
                  and claim_b["id"] not in claim_ids_in(point_snapshot),
            "snapshot": point_validation,
            "equals_after_a_source": point_snapshot == after_a_snapshot,
            "claim_a_present": claim_a["id"] in claim_ids_in(point_snapshot),
            "claim_b_absent": claim_b["id"] not in claim_ids_in(point_snapshot)}
        if not report["checks"]["P4_point_in_time_contains_a_omits_b"]["ok"]:
            raise RuntimeError("point-in-time recovery did not contain exactly A "
                               "without B")

        target.stop()
        created.append(CLONE_ROOT)
        shutil.copytree(TARGET_ROOT, CLONE_ROOT)
        target.start()
        if not target.ping():
            raise RuntimeError("the target did not resume after the cold clone copy")

        clone.start()
        clone_api = base.ApiInstance("pitr-clone", API_PORT, jar, base.java_binary(PROJECT),
                                     CLONE_ROOT, jdbc(CLONE_PORT),
                                     extra_args=("--claimflow.extraction.enabled=true",))
        clone_api.start()
        healthy, seconds = clone_api.wait_healthy(60)
        report["events"]["clone_api_health"] = {"up": healthy, "seconds": round(seconds, 2)}
        if not healthy:
            quiet.stop_api(clone_api)
            raise RuntimeError("the API against the point-in-time clone did not start")
        clone_token = dbcheck.login(clone_api)
        drained = dbcheck.until(
            lambda: validate_rows(quiet.sql_snapshot(clone), ids | {claim_a["id"]},
                                  final=True)["ok"], 60)
        drained_snapshot = quiet.sql_snapshot(clone)
        keep_status, keep_resp = dbcheck.http(
            clone_api.base, "/api/claims/async", method="POST", body=claim_a["body"],
            token=clone_token, key=claim_a["key"])
        after_keep = quiet.sql_snapshot(clone)
        lost_status, lost_resp = dbcheck.http(
            clone_api.base, "/api/claims/async", method="POST", body=claim_b["body"],
            token=clone_token, key=claim_b["key"])
        after_lost_replay = quiet.sql_snapshot(clone)
        quiet.stop_api(clone_api)
        report["checks"]["P5_application_serves_point_in_time_state"] = {
            "ok": drained is not None
                  and validate_rows(drained_snapshot, ids | {claim_a["id"]}, final=True)["ok"]
                  and 200 <= keep_status < 300 and keep_resp.get("id") == claim_a["id"]
                  and after_keep == drained_snapshot
                  and 200 <= lost_status < 300
                  and bool(lost_resp.get("id"))
                  and lost_resp.get("id") != claim_b["id"]
                  and len(after_lost_replay["claims"]) == CLAIMS + 2,
            "drained_seconds": drained,
            "final_snapshot": validate_rows(drained_snapshot, ids | {claim_a["id"]},
                                            final=True),
            "replay_of_a": {"status": keep_status,
                            "same_id": keep_resp.get("id") == claim_a["id"],
                            "added_no_rows": after_keep == drained_snapshot},
            "replay_of_b": {"status": lost_status, "original_id": claim_b["id"],
                            "new_id": lost_resp.get("id"),
                            "different_id": lost_resp.get("id") != claim_b["id"],
                            "claims_after_replay": len(after_lost_replay["claims"])},
            "user_visible_consequence": "replaying B's own key and payload against the "
                                        "point-in-time state is accepted as a new claim, "
                                        "because the recovered database never received B"}
        if not report["checks"]["P5_application_serves_point_in_time_state"]["ok"]:
            raise RuntimeError("the application did not serve the point-in-time state "
                               "with the declared omission")

        clone.kill9()
        clone.socket.unlink(missing_ok=True)
        shutil.rmtree(CLONE_ROOT)
        created.remove(CLONE_ROOT)

        stage_two = apply_binlog(copy_path, target, start_position=recovery_point["position"])
        report["events"]["stage_two_replay"] = stage_two
        full_snapshot = quiet.sql_snapshot(target)
        full_validation = validate_rows(full_snapshot, all_ids, final=False)
        report["checks"]["P6_continuing_replay_recovers_b_once"] = {
            "ok": full_validation["ok"] and full_snapshot == primary_final,
            "snapshot": full_validation, "equals_primary_final": full_snapshot == primary_final}
        if not report["checks"]["P6_continuing_replay_recovers_b_once"]["ok"]:
            raise RuntimeError("continuing the replay did not recover exactly claim B")

        api = base.ApiInstance("pitr-final", API_PORT, jar, base.java_binary(PROJECT),
                               TARGET_ROOT, jdbc(TARGET_PORT),
                               extra_args=("--claimflow.extraction.enabled=true",))
        api.start()
        healthy, seconds = api.wait_healthy(60)
        report["events"]["final_api_health"] = {"up": healthy, "seconds": round(seconds, 2)}
        if not healthy:
            raise RuntimeError("the API against the fully caught-up target did not start")
        final_token = dbcheck.login(api)
        drained2 = dbcheck.until(
            lambda: validate_rows(quiet.sql_snapshot(target), all_ids, final=True)["ok"], 60)
        final_snapshot = quiet.sql_snapshot(target)
        replay_status, replay_resp = dbcheck.http(
            api.base, "/api/claims/async", method="POST", body=claim_b["body"],
            token=final_token, key=claim_b["key"])
        after_final_replay = quiet.sql_snapshot(target)
        report["checks"]["P7_fully_caught_up_also_serves"] = {
            "ok": drained2 is not None
                  and validate_rows(final_snapshot, all_ids, final=True)["ok"]
                  and 200 <= replay_status < 300
                  and replay_resp.get("id") == claim_b["id"]
                  and after_final_replay == final_snapshot,
            "drained_seconds": drained2,
            "final_snapshot": validate_rows(final_snapshot, all_ids, final=True),
            "replay_of_b": {"status": replay_status,
                            "same_id": replay_resp.get("id") == claim_b["id"],
                            "added_no_rows": after_final_replay == final_snapshot}}
        if not report["checks"]["P7_fully_caught_up_also_serves"]["ok"]:
            raise RuntimeError("the fully caught-up target did not serve correctly")
        if base.free_bytes() <= DISK_FLOOR:
            raise InvalidRun("free disk reached the 8 GiB floor")
        report["verdict"] = "pass"
    except Exception as error:
        report["verdict"] = "invalid" if isinstance(error, InvalidRun) else "fail"
        report["problems"].append(f"{type(error).__name__}: {error}")
        for server in (source, target, clone):
            if server.error_log.exists():
                report["events"][f"mysql_{server.port}_log_tail"] = \
                    server.error_log.read_text(errors="replace").splitlines()[-8:]
        if api and api.log.exists():
            report["events"]["api_log_tail"] = \
                api.log.read_text(errors="replace").splitlines()[-8:]
    finally:
        quiet.stop_api(api)
        for server in (clone, target, source):
            server.stop()
            server.socket.unlink(missing_ok=True)
        clone_leftover = CLONE_ROOT in created
        report["events"]["disk_bytes_used_by_run"] = sum(
            sum(path.stat().st_size for path in root.rglob("*") if path.is_file())
            for root in (SOURCE_ROOT, TARGET_ROOT, CLONE_ROOT, BINLOG_COPY_DIR)
            if root.exists()) + (DUMP.stat().st_size if DUMP.exists() else 0)
        for path in reversed(created):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            elif path.exists():
                path.unlink(missing_ok=True)
        ports_free = all(base.port_free(port) for port in
                         (SOURCE_PORT, TARGET_PORT, CLONE_PORT, API_PORT))
        removed = all(not path.exists() for path in
                     (SOURCE_ROOT, TARGET_ROOT, CLONE_ROOT, DUMP, BINLOG_COPY_DIR))
        report["checks"]["P8_evidence_and_cleanup"] = {
            "ok": ports_free and removed and not clone_leftover,
            "ports_free": ports_free, "disposable_paths_removed": removed,
            "clone_removed_before_final_cleanup": not clone_leftover,
            "declared_budget_bytes": DISK_BUDGET,
            "within_declared_budget":
                report["events"]["disk_bytes_used_by_run"] <= DISK_BUDGET}
        report["free_bytes_after_cleanup"] = base.free_bytes()
        report["finished_at"] = dt.datetime.now().astimezone().isoformat()
        if report["verdict"] == "pass" and not report["checks"]["P8_evidence_and_cleanup"]["ok"]:
            report["verdict"] = "fail"
            report["problems"].append("cleanup or port release did not complete")
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({"verdict": report["verdict"], "problems": report["problems"],
                          "checks": {name: value.get("ok") if isinstance(value, dict) else None
                                     for name, value in report["checks"].items()},
                          "evidence": str(evidence)}, indent=2))
    return {"pass": 0, "fail": 1, "invalid": 2}[report["verdict"]]


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="first")
    args = parser.parse_args()
    raise SystemExit(run(args.label))
