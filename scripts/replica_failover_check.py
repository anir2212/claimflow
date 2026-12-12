"""One scored failover from a killed primary to a promoted asynchronous replica.

Implements docs/REPLICA_FAILOVER_PROTOCOL.md exactly. Two disposable local MySQL 8.4
instances replicate with GTIDs over TCP; the asynchronous window is opened in two
declared stages, one claim received but not applied and one claim never received; the
primary is killed with SIGKILL and never restarted; the replica is promoted by hand and
the application is repointed at it. Two instances on one laptop are not a
high-availability claim, and the replication window is measured rather than glossed.
"""

from __future__ import annotations

import argparse
from collections import Counter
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
PROTOCOL = PROJECT / "docs/REPLICA_FAILOVER_PROTOCOL.md"
PRIMARY_ROOT = PROJECT / "target/failover_20261211_primary"
REPLICA_ROOT = PROJECT / "target/failover_20261211_replica"
PRIMARY_PORT, REPLICA_PORT, API_PORT = 13324, 13325, 18088
MYSQLBINLOG = Path("/opt/anaconda3/bin/mysqlbinlog")
DISK_FLOOR = 8 * 1024**3
DISK_BUDGET = int(1.5 * 1024**3)
CLAIMS = 20
AMOUNT = 1850
REPL_USER, REPL_PASSWORD = "repl", "repl-local-only"
READ_ONLY_ERROR = "1290"
PRIMARY_OPTIONS = ("--server-id=1", "--log-bin=binlog", "--gtid-mode=ON",
                   "--enforce-gtid-consistency=ON", "--log-replica-updates")
REPLICA_OPTIONS = ("--server-id=2", "--log-bin=binlog", "--gtid-mode=ON",
                   "--enforce-gtid-consistency=ON", "--log-replica-updates",
                   "--read-only=ON", "--super-read-only=ON", "--skip-replica-start")


class InvalidRun(RuntimeError):
    """A declared setup, replication or window requirement was not met."""


def clean_gtid(raw: str) -> str:
    """A GTID set as one line.

    The client wraps long sets, so the raw text can contain newlines; every GTID
    comparison in this run is made on the whitespace-free form.
    """
    return "".join(raw.split())


def gtid_count(gtid_set: str) -> int:
    """Count the transactions a GTID set names, across UUIDs and intervals."""
    total = 0
    for part in clean_gtid(gtid_set).split(","):
        if not part or ":" not in part:
            continue
        for interval in part.split(":")[1:]:
            if "-" in interval:
                low, high = interval.split("-", 1)
                total += int(high) - int(low) + 1
            else:
                total += 1
    return total


def strip_claim(snapshot: dict, claim_id: str) -> dict:
    """The same snapshot with one claim's claim, job and audit rows removed."""
    return {
        "claims": [row for row in snapshot["claims"] if row["id"] != claim_id],
        "jobs": [row for row in snapshot["jobs"] if row["claim_id"] != claim_id],
        "audit": [row for row in snapshot["audit"] if row["claim_id"] != claim_id],
        "flyway_unsuccessful": snapshot["flyway_unsuccessful"],
        "flyway_history": snapshot["flyway_history"],
    }


def validate_rows(data: dict, expected: set[str], *, final: bool) -> dict:
    """Exact-row validation for an arbitrary claim-id set.

    dbcheck.validate_snapshot is fixed at the 20 claims the earlier protocols
    acknowledge; this run scores 21 surviving claims, so the same rules are applied
    to the set the caller names.
    """
    claim_ids = [row["id"] for row in data["claims"]]
    state = "IN_REVIEW" if final else "SUBMITTED"
    job_state = "DONE" if final else "PENDING"
    wanted = Counter({"SUBMITTED": 1, "EXTRACTED": 1} if final else {"SUBMITTED": 1})
    audits: dict[str, Counter] = {}
    for row in data["audit"]:
        audits.setdefault(row["claim_id"], Counter())[row["action"]] += 1
    problems = []
    if len(claim_ids) != len(expected) or set(claim_ids) != expected:
        problems.append("claim ID set differs from the expected set")
    if any(row["state"] != state for row in data["claims"]):
        problems.append(f"one or more claims are not {state}")
    if len(data["jobs"]) != len(expected) or {
            row["claim_id"] for row in data["jobs"]} != expected:
        problems.append("job ID set differs from the expected set")
    if any(row["status"] != job_state for row in data["jobs"]):
        problems.append(f"one or more jobs are not {job_state}")
    if set(audits) != expected or any(audits.get(claim_id) != wanted
                                      for claim_id in expected):
        problems.append("audit chains differ from the exact expected actions")
    if data["flyway_unsuccessful"]:
        problems.append("unsuccessful Flyway migration row exists")
    return {"ok": not problems, "problems": problems,
            "claims": len(data["claims"]), "jobs": len(data["jobs"]),
            "audit_events": len(data["audit"]), "expected_claims": len(expected),
            "flyway_unsuccessful": data["flyway_unsuccessful"]}


def lost_names_only(decoded: str, target_id: str, other_ids: set[str]) -> dict:
    """Score the decoded binary-log extract of the lost GTID set.

    It must name the claim the replica never received and no claim that survived.
    """
    leaked = sorted(claim_id for claim_id in other_ids if claim_id in decoded)
    return {"ok": target_id in decoded and not leaked,
            "lost_claim_present": target_id in decoded,
            "surviving_claim_ids_present": leaked}


def body(nonce: str, index: int) -> dict:
    """One synthetic claim payload; every receipt text is distinct and consistent."""
    return {"category": "meal", "amountCents": AMOUNT,
            "receiptText": f"Merchant: Replica Failover {nonce} {index}\n"
                           f"Date: 2026-12-11\nTotal: SGD 18.50"}


def sql_error(server: base.MysqlServer, statement: str, database: str = "claimflow") -> str:
    """Run one statement and return the client's stderr, which may be empty."""
    done = subprocess.run(
        [base.MYSQL_CLI, "--no-defaults", f"--socket={server.socket}", "-u", "root",
         "--batch", "--skip-column-names", "--database", database, "-e", statement],
        capture_output=True, text=True, timeout=120)
    return done.stderr.strip() if done.returncode != 0 else ""


def scalar(server: base.MysqlServer, statement: str) -> str:
    """One scalar, whitespace-free, so wrapped GTID sets compare correctly."""
    return clean_gtid(server.sql(statement, database="mysql"))


def executed(server: base.MysqlServer) -> str:
    return scalar(server, "SELECT @@gtid_executed")


def subtract(server: base.MysqlServer, left: str, right: str) -> str:
    """GTID_SUBTRACT evaluated on a live server; '' means the left set is covered."""
    value = scalar(server, f"SELECT GTID_SUBTRACT('{left}','{right}')")
    return "" if value in ("", "NULL") else value


def received(server: base.MysqlServer) -> str:
    """The GTID content of the replica's relay log, as the receiver reports it."""
    return clean_gtid(server.sql(
        "SELECT RECEIVED_TRANSACTION_SET FROM "
        "performance_schema.replication_connection_status", database="mysql"))


def thread_states(server: base.MysqlServer) -> dict:
    return {
        "receiver": clean_gtid(server.sql(
            "SELECT SERVICE_STATE FROM "
            "performance_schema.replication_connection_status", database="mysql")),
        "applier": clean_gtid(server.sql(
            "SELECT SERVICE_STATE FROM "
            "performance_schema.replication_applier_status", database="mysql")),
        "applier_last_error": server.sql(
            "SELECT LAST_ERROR_MESSAGE FROM "
            "performance_schema.replication_applier_status_by_worker LIMIT 1",
            database="mysql").strip(),
    }


def replication_settings(server: base.MysqlServer) -> dict:
    row = server.rows("SELECT @@gtid_mode, @@enforce_gtid_consistency, @@server_id, "
                      "@@read_only, @@super_read_only, @@log_replica_updates",
                      database="mysql")[0]
    return {"gtid_mode": row[0], "enforce_gtid_consistency": row[1],
            "server_id": int(row[2]), "read_only": int(row[3]),
            "super_read_only": int(row[4]), "log_replica_updates": int(row[5])}


def source_configuration(server: base.MysqlServer) -> dict:
    rows = server.rows("SELECT HOST, PORT, AUTO_POSITION FROM "
                       "performance_schema.replication_connection_configuration",
                       database="mysql")
    if not rows:
        return {}
    return {"host": rows[0][0], "port": int(rows[0][1]),
            "auto_position": int(rows[0][2])}


def claim_present(server: base.MysqlServer, claim_id: str) -> bool:
    return int(server.rows(
        f"SELECT COUNT(*) FROM claims WHERE id = '{claim_id}'")[0][0]) == 1


def binlog_files(root: Path) -> list[str]:
    return sorted(str(path) for path in (root / "data").glob("binlog.0*"))


def decode_lost(root: Path, lost: str) -> dict:
    """Decode exactly the lost GTID set from the dead primary's binary log."""
    files = binlog_files(root)
    done = subprocess.run(
        [str(MYSQLBINLOG), "--no-defaults", "-v", "--base64-output=DECODE-ROWS",
         f"--include-gtids={lost}", *files],
        capture_output=True, text=True, timeout=300)
    return {"files": files, "exit_code": done.returncode,
            "stderr": done.stderr.strip()[-300:], "output": done.stdout}


def preflight(jar: Path, primary: base.MysqlServer, replica: base.MysqlServer,
              evidence: Path) -> list[str]:
    problems = []
    for path in (Path(base.MYSQLD), Path(base.MYSQL_CLI), MYSQLBINLOG, jar, PROTOCOL):
        if not path.is_file():
            problems.append(f"missing required file: {path}")
    for path in (PRIMARY_ROOT, REPLICA_ROOT, primary.socket, replica.socket, evidence):
        if path.exists():
            problems.append(f"refusing existing path: {path}")
    for port in (PRIMARY_PORT, REPLICA_PORT, API_PORT):
        if not base.port_free(port):
            problems.append(f"port {port} is occupied")
    if base.free_bytes() <= DISK_FLOOR + DISK_BUDGET:
        problems.append("free disk leaves no room for the declared 1.5 GiB budget "
                        "above the 8 GiB floor")
    return problems


def run(label: str) -> int:
    if not label.isidentifier():
        raise SystemExit("label must be a Python identifier")
    evidence = PROJECT / "evidence/replica_failover" / f"failover_{label}_2026-12-11.json"
    jar = PROJECT / "target" / base.JAR_NAME
    primary = base.MysqlServer(PRIMARY_ROOT, port=PRIMARY_PORT,
                               extra_options=PRIMARY_OPTIONS)
    replica = base.MysqlServer(REPLICA_ROOT, port=REPLICA_PORT,
                               extra_options=REPLICA_OPTIONS)
    primary.socket = Path("/private/tmp") / f"claimflow-fo-pri-{PRIMARY_PORT}-{os.getpid()}.sock"
    replica.socket = Path("/private/tmp") / f"claimflow-fo-rep-{REPLICA_PORT}-{os.getpid()}.sock"
    report = {
        "protocol": str(PROTOCOL.relative_to(PROJECT)),
        "protocol_sha256": quiet.sha256(PROTOCOL),
        "project_commit_before_run": base.git_commit(PROJECT),
        "date_sgt": dt.datetime.now(ZoneInfo("Asia/Singapore")).date().isoformat(),
        "started_at": dt.datetime.now().astimezone().isoformat(),
        "jar_sha256": quiet.sha256(jar) if jar.is_file() else None,
        "scope": "SIGKILL of an asynchronous GTID primary that is never restarted, "
                 "promotion of its replica, and measurement of what the promoted "
                 "replica does and does not contain; synthetic claims",
        "limits": [
            "Two disposable mysqld instances on one laptop, one disk and one kernel. "
            "This is not a production high-availability claim.",
            "Replication is asynchronous. The window between a primary's "
            "acknowledgement and a replica's apply is opened deliberately here and "
            "measured; it is not closed by semi-synchronous replication, Group "
            "Replication or any orchestrator, none of which is used.",
            "Promotion is typed by this runner. There is no proxy, virtual address "
            "or client-side failover: the application is repointed by starting a new "
            "API process against the promoted replica.",
            "The lost transaction is located in the dead primary's binary log and "
            "deliberately not replayed; binary-log point-in-time recovery is a "
            "separate scenario and is not scored here.",
        ],
        "checks": {}, "events": {}, "gtid": {}, "problems": [],
    }
    problems = preflight(jar, primary, replica, evidence)
    if problems:
        report.update(verdict="invalid", problems=problems)
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({"verdict": "invalid", "problems": problems}))
        return 2

    api: base.ApiInstance | None = None
    created: list[Path] = []
    try:
        report["free_bytes_before"] = base.free_bytes()
        created += [PRIMARY_ROOT, REPLICA_ROOT]
        primary.initialise()
        primary.start()
        primary.create_schema()
        replica.initialise()
        replica.start()
        report["primary_mysql_settings"] = {**primary.settings(),
                                            **replication_settings(primary)}
        report["replica_mysql_settings"] = {**replica.settings(),
                                            **replication_settings(replica)}
        for name, settings in (("primary", report["primary_mysql_settings"]),
                               ("replica", report["replica_mysql_settings"])):
            if settings["gtid_mode"] != "ON":
                raise InvalidRun(f"{name} gtid_mode was not ON")
            if any(settings[key] != 1 for key in ("innodb_flush_log_at_trx_commit",
                                                  "sync_binlog")):
                raise InvalidRun(f"{name} durability settings were not both 1")

        primary.sql(f"CREATE USER '{REPL_USER}'@'%' IDENTIFIED BY '{REPL_PASSWORD}'; "
                    f"GRANT REPLICATION SLAVE ON *.* TO '{REPL_USER}'@'%'; "
                    "FLUSH PRIVILEGES;")
        replica.sql("CHANGE REPLICATION SOURCE TO SOURCE_HOST='127.0.0.1', "
                    f"SOURCE_PORT={PRIMARY_PORT}, SOURCE_USER='{REPL_USER}', "
                    f"SOURCE_PASSWORD='{REPL_PASSWORD}', SOURCE_AUTO_POSITION=1, "
                    "GET_SOURCE_PUBLIC_KEY=1; START REPLICA;")
        connected = dbcheck.until(
            lambda: thread_states(replica) == {"receiver": "ON", "applier": "ON",
                                               "applier_last_error": ""}, 30)
        report["events"]["replication_threads_up_seconds"] = connected
        report["events"]["replication_threads"] = thread_states(replica)
        report["events"]["replica_source_configuration"] = source_configuration(replica)
        if connected is None:
            raise InvalidRun("replication threads did not both report ON in 30 seconds")

        api = base.ApiInstance("failover-primary", API_PORT, jar,
                               base.java_binary(PROJECT), PRIMARY_ROOT,
                               f"jdbc:mysql://127.0.0.1:{PRIMARY_PORT}/claimflow",
                               extra_args=("--claimflow.extraction.enabled=false",))
        api.start()
        healthy, seconds = api.wait_healthy(60)
        report["events"]["primary_api_health"] = {"up": healthy,
                                                  "seconds": round(seconds, 2)}
        if not healthy:
            raise InvalidRun("the API against the primary did not become healthy")
        token = dbcheck.login(api)
        nonce = uuid.uuid4().hex[:12]
        submitted = []
        for index in range(CLAIMS):
            key = f"failover-{nonce}-{index}"
            payload = body(nonce, index)
            status, response = dbcheck.http(api.base, "/api/claims/async", method="POST",
                                            body=payload, token=token, key=key)
            submitted.append({"key": key, "body": payload, "status": status,
                              "id": response.get("id")})
        ids = {row["id"] for row in submitted if row["id"]}
        report["checks"]["acknowledgements"] = {
            "count": len(submitted), "distinct_ids": len(ids),
            "distinct_keys": len({row["key"] for row in submitted}),
            "success_count": sum(200 <= row["status"] < 300 for row in submitted)}
        if len(ids) != CLAIMS or len({row["key"] for row in submitted}) != CLAIMS or any(
                not 200 <= row["status"] < 300 for row in submitted):
            raise InvalidRun("not exactly 20 distinct acknowledged pre-window claims")
        before = quiet.sql_snapshot(primary)
        report["checks"]["pre_window_primary"] = validate_rows(before, ids, final=False)
        if not report["checks"]["pre_window_primary"]["ok"]:
            raise InvalidRun("the pre-window primary snapshot was not exact")

        primary_quiet = executed(primary)
        caught_up = dbcheck.until(
            lambda: subtract(replica, primary_quiet, executed(replica)) == "", 30)
        replica_quiet_snapshot = quiet.sql_snapshot(replica)

        # A replica must refuse a direct application write while it is a replica.
        # The probe is a valid claim insert, so only read-only can refuse it.
        read_only_probe = sql_error(
            replica, "INSERT INTO claims (id, employee_id, category, amount_cents, "
                     "state, idempotency_key, created_at, updated_at) VALUES "
                     f"('{uuid.uuid4()}', 'probe', 'meal', 1, 'SUBMITTED', "
                     f"'read-only-probe-{nonce}', NOW(), NOW())")
        report["events"]["replica_read_only_probe"] = {
            "refused_with_1290": READ_ONLY_ERROR in read_only_probe,
            "stderr": read_only_probe[:200]}
        if not report["events"]["replica_read_only_probe"]["refused_with_1290"]:
            raise InvalidRun("the replica did not refuse a direct write with error 1290")

        report["gtid"]["primary_at_quiet_point"] = primary_quiet
        report["gtid"]["replica_at_quiet_point"] = executed(replica)
        report["events"]["replica_caught_up_seconds"] = caught_up
        report["checks"]["R1_replication_real_and_caught_up"] = {
            "ok": caught_up is not None
                  and report["events"]["replication_threads"] == {
                      "receiver": "ON", "applier": "ON", "applier_last_error": ""}
                  and report["events"]["replica_source_configuration"].get("port")
                      == PRIMARY_PORT
                  and report["events"]["replica_source_configuration"].get(
                      "auto_position") == 1
                  and report["events"]["replica_read_only_probe"][
                      "refused_with_1290"]
                  and replica_quiet_snapshot == before
                  and validate_rows(replica_quiet_snapshot, ids, final=False)["ok"],
            "caught_up_seconds": caught_up,
            "replica_snapshot_equals_primary": replica_quiet_snapshot == before,
            "replica_snapshot": validate_rows(replica_quiet_snapshot, ids, final=False),
            "lag_gtids_at_quiet_point": subtract(replica, primary_quiet,
                                                 executed(replica)),
        }
        if caught_up is None:
            raise InvalidRun("the replica did not reach a zero-lag quiet point in 30 s")
        if not report["checks"]["R1_replication_real_and_caught_up"]["ok"]:
            raise RuntimeError("replication was not real and caught up before the window")

        # Stage one: the applier is stopped, the receiver keeps running, so the next
        # acknowledged claim reaches the relay log and not the tables.
        replica.sql("STOP REPLICA SQL_THREAD", database="mysql")
        stage_one_threads = thread_states(replica)
        received_key = f"failover-{nonce}-received"
        received_payload = body(nonce, CLAIMS)
        status, response = dbcheck.http(api.base, "/api/claims/async", method="POST",
                                        body=received_payload, token=token,
                                        key=received_key)
        claim_r = {"key": received_key, "body": received_payload, "status": status,
                   "id": response.get("id")}
        gap_seen = dbcheck.until(
            lambda: subtract(replica, received(replica), executed(replica)) != "", 15)
        report["gtid"]["replica_received_after_stage_one"] = received(replica)
        report["gtid"]["replica_executed_after_stage_one"] = executed(replica)
        report["events"]["stage_one"] = {
            "threads": stage_one_threads, "claim_r_status": status,
            "claim_r_id": claim_r["id"],
            "relay_log_gap_seconds": gap_seen,
            "relay_log_gap_gtids": subtract(replica, received(replica),
                                            executed(replica)),
            "claim_r_on_primary": claim_present(primary, claim_r["id"] or ""),
            "claim_r_on_replica": claim_present(replica, claim_r["id"] or ""),
        }
        if not (claim_r["id"] and 200 <= status < 300):
            raise InvalidRun("claim R was not acknowledged with a 2xx and an id")
        if stage_one_threads["receiver"] != "ON" or stage_one_threads["applier"] != "OFF":
            raise InvalidRun("stage one did not leave the receiver on and applier off")
        if gap_seen is None or not report["events"]["stage_one"]["claim_r_on_primary"] \
                or report["events"]["stage_one"]["claim_r_on_replica"]:
            raise InvalidRun("stage one did not leave claim R received and unapplied")

        # Stage two: the receiver is stopped as well, so the next acknowledged claim
        # never reaches the replica at all.
        replica.sql("STOP REPLICA IO_THREAD", database="mysql")
        stage_two_threads = thread_states(replica)
        received_before_u = received(replica)
        gtid_before_u = executed(primary)
        unreceived_key = f"failover-{nonce}-unreceived"
        unreceived_payload = body(nonce, CLAIMS + 1)
        status, response = dbcheck.http(api.base, "/api/claims/async", method="POST",
                                        body=unreceived_payload, token=token,
                                        key=unreceived_key)
        claim_u = {"key": unreceived_key, "body": unreceived_payload, "status": status,
                   "id": response.get("id")}
        gtid_after_u = executed(primary)
        u_gtids = subtract(primary, gtid_after_u, gtid_before_u)
        received_after_u = received(replica)
        report["gtid"]["claim_u_transactions"] = u_gtids
        report["gtid"]["replica_received_after_stage_two"] = received_after_u
        report["events"]["stage_two"] = {
            "threads": stage_two_threads, "claim_u_status": status,
            "claim_u_id": claim_u["id"],
            "claim_u_gtid_count": gtid_count(u_gtids),
            "claim_u_unreceived_gtids": subtract(replica, u_gtids, received_after_u),
            "received_set_unchanged": received_after_u == received_before_u,
            "claim_u_on_primary": claim_present(primary, claim_u["id"] or ""),
            "claim_u_on_replica": claim_present(replica, claim_u["id"] or ""),
        }
        if not (claim_u["id"] and 200 <= status < 300):
            raise InvalidRun("claim U was not acknowledged with a 2xx and an id")
        if stage_two_threads["receiver"] != "OFF":
            raise InvalidRun("stage two did not stop the receiver")
        if u_gtids == "" or report["events"]["stage_two"][
                "claim_u_unreceived_gtids"] != u_gtids:
            raise InvalidRun("stage two did not leave claim U entirely unreceived")
        if not report["events"]["stage_two"]["claim_u_on_primary"] \
                or report["events"]["stage_two"]["claim_u_on_replica"]:
            raise InvalidRun("claim U was not on the primary alone")
        report["checks"]["R2_window_opened_in_two_stages"] = {
            "ok": True, "stage_one": report["events"]["stage_one"],
            "stage_two": report["events"]["stage_two"]}

        all_ids = ids | {claim_r["id"], claim_u["id"]}
        surviving = ids | {claim_r["id"]}
        primary_at_kill = quiet.sql_snapshot(primary)
        primary_gtid_at_kill = executed(primary)
        report["gtid"]["primary_at_kill"] = primary_gtid_at_kill
        report["checks"]["primary_at_kill"] = validate_rows(primary_at_kill, all_ids,
                                                            final=False)
        if not report["checks"]["primary_at_kill"]["ok"]:
            raise InvalidRun("the primary snapshot at the kill was not exact")
        if base.free_bytes() <= DISK_FLOOR:
            raise InvalidRun("free disk reached the 8 GiB floor before the kill")

        killed_pid = primary.kill9()
        report["events"]["kill"] = {"signal": "SIGKILL", "pid": killed_pid,
                                    "primary_restarted": False}
        if not killed_pid:
            raise InvalidRun("the run's own primary mysqld process was already gone")
        api_down_seconds = dbcheck.until(lambda: not api.healthy(), 30)
        report["events"]["api_down_seconds"] = api_down_seconds
        report["checks"]["R3_trigger_removed_the_primary"] = {
            "ok": bool(killed_pid) and api_down_seconds is not None,
            "killed_pid": killed_pid, "api_down_seconds": api_down_seconds,
            "primary_restarted_in_scored_run": False}
        if not report["checks"]["R3_trigger_removed_the_primary"]["ok"]:
            raise RuntimeError("the trigger did not remove the primary from the API")

        # The applier is restarted with the source already dead: it can only apply
        # what the relay log already holds.
        replica.sql("START REPLICA SQL_THREAD", database="mysql")
        drained = dbcheck.until(
            lambda: validate_rows(quiet.sql_snapshot(replica), surviving,
                                  final=False)["ok"], 60)
        after_drain = quiet.sql_snapshot(replica)
        report["gtid"]["replica_after_relay_drain"] = executed(replica)
        report["events"]["relay_drain_seconds"] = drained
        report["checks"]["R4_backlog_applied"] = {
            "ok": drained is not None
                  and validate_rows(after_drain, surviving, final=False)["ok"]
                  and not claim_present(replica, claim_u["id"]),
            "drain_seconds": drained,
            "claim_r_present": claim_present(replica, claim_r["id"]),
            "claim_u_absent": not claim_present(replica, claim_u["id"]),
            "snapshot": validate_rows(after_drain, surviving, final=False)}
        if not report["checks"]["R4_backlog_applied"]["ok"]:
            raise RuntimeError("the promoted replica did not apply its received backlog")

        quiet.stop_api(api)
        api = None
        replica.sql("STOP REPLICA; RESET REPLICA ALL; "
                    "SET GLOBAL super_read_only = OFF; SET GLOBAL read_only = OFF;",
                    database="mysql")
        promoted_status = replica.sql("SHOW REPLICA STATUS", database="mysql").strip()
        promoted_gtid = executed(replica)
        divergence = subtract(replica, promoted_gtid, primary_gtid_at_kill)
        probe_error = sql_error(
            replica, "CREATE TABLE zz_failover_probe (id INT PRIMARY KEY); "
                     "INSERT INTO zz_failover_probe VALUES (1);")
        probe_rows = int(replica.rows(
            "SELECT COUNT(*) FROM zz_failover_probe")[0][0]) if not probe_error else 0
        if not probe_error:
            replica.sql("DROP TABLE zz_failover_probe", database="claimflow")
        report["gtid"]["promoted_replica"] = promoted_gtid
        report["checks"]["R5_promoted_independent_and_writable"] = {
            "ok": promoted_status == "" and divergence == "" and probe_error == ""
                  and probe_rows == 1
                  and replication_settings(replica)["read_only"] == 0
                  and replication_settings(replica)["super_read_only"] == 0,
            "show_replica_status_empty": promoted_status == "",
            "divergence_gtids": divergence,
            "write_probe_rows": probe_rows, "write_probe_error": probe_error[:200],
            "settings_after_promotion": replication_settings(replica)}
        if not report["checks"]["R5_promoted_independent_and_writable"]["ok"]:
            raise RuntimeError("promotion did not yield an independent writable server")

        lost = subtract(replica, primary_gtid_at_kill, promoted_gtid)
        promoted_snapshot = quiet.sql_snapshot(replica)
        decoded = decode_lost(PRIMARY_ROOT, lost) if lost else {
            "files": [], "exit_code": None, "stderr": "", "output": ""}
        names = lost_names_only(decoded["output"], claim_u["id"], surviving)
        report["gtid"]["lost_to_the_window"] = lost
        report["gtid"]["lost_transaction_count"] = gtid_count(lost)
        report["events"]["lost_binlog_extract"] = {
            "files": decoded["files"], "exit_code": decoded["exit_code"],
            "stderr": decoded["stderr"],
            "lines": len(decoded["output"].splitlines()),
            "claim_u_key_present": claim_u["key"] in decoded["output"],
            "row_image_lines": [line for line in decoded["output"].splitlines()
                                if line.startswith("###") and claim_u["id"] in line][:6],
        }
        report["checks"]["R6_loss_is_exact_and_from_the_window"] = {
            "ok": lost != "" and names["ok"]
                  and promoted_snapshot == strip_claim(primary_at_kill, claim_u["id"])
                  and validate_rows(promoted_snapshot, surviving, final=False)["ok"],
            "lost_gtids": lost, "lost_transaction_count": gtid_count(lost),
            "claim_u_absent_from_promoted": not claim_present(replica, claim_u["id"]),
            "promoted_equals_primary_minus_claim_u":
                promoted_snapshot == strip_claim(primary_at_kill, claim_u["id"]),
            "binlog_names_lost_claim_only": names,
            "snapshot": validate_rows(promoted_snapshot, surviving, final=False)}
        if not report["checks"]["R6_loss_is_exact_and_from_the_window"]["ok"]:
            raise RuntimeError("the loss was not exactly the window's one claim")

        api = base.ApiInstance("failover-promoted", API_PORT, jar,
                               base.java_binary(PROJECT), REPLICA_ROOT,
                               f"jdbc:mysql://127.0.0.1:{REPLICA_PORT}/claimflow",
                               extra_args=("--claimflow.extraction.enabled=true",))
        api.start()
        healthy, seconds = api.wait_healthy(60)
        report["events"]["promoted_api_health"] = {"up": healthy,
                                                   "seconds": round(seconds, 2)}
        if not healthy:
            raise RuntimeError("the API against the promoted replica did not start")
        token = dbcheck.login(api)
        extracted = dbcheck.until(
            lambda: validate_rows(quiet.sql_snapshot(replica), surviving,
                                  final=True)["ok"], 60)
        final = quiet.sql_snapshot(replica)
        kept = submitted[0]
        keep_status, keep_response = dbcheck.http(
            api.base, "/api/claims/async", method="POST", body=kept["body"],
            token=token, key=kept["key"])
        after_keep = quiet.sql_snapshot(replica)
        lost_status, lost_response = dbcheck.http(
            api.base, "/api/claims/async", method="POST", body=claim_u["body"],
            token=token, key=claim_u["key"])
        after_lost_replay = quiet.sql_snapshot(replica)
        report["events"]["jobs_drained_in_seconds"] = extracted
        report["events"]["replay_of_surviving_claim"] = {
            "status": keep_status, "same_id": keep_response.get("id") == kept["id"],
            "added_no_rows": after_keep == final}
        report["events"]["replay_of_lost_claim"] = {
            "status": lost_status, "original_id": claim_u["id"],
            "new_id": lost_response.get("id"),
            "different_id": bool(lost_response.get("id"))
                            and lost_response.get("id") != claim_u["id"],
            "claims_after_replay": len(after_lost_replay["claims"])}
        report["checks"]["R7_application_serves_promoted_replica"] = {
            "ok": extracted is not None
                  and validate_rows(final, surviving, final=True)["ok"]
                  and 200 <= keep_status < 300
                  and keep_response.get("id") == kept["id"] and after_keep == final
                  and 200 <= lost_status < 300
                  and report["events"]["replay_of_lost_claim"]["different_id"]
                  and len(after_lost_replay["claims"]) == len(surviving) + 1,
            "drained_seconds": extracted,
            "final_snapshot": validate_rows(final, surviving, final=True),
            "replay_of_surviving_claim": report["events"]["replay_of_surviving_claim"],
            "replay_of_lost_claim": report["events"]["replay_of_lost_claim"],
            "user_visible_consequence": "the acknowledged-then-lost claim's "
                                        "idempotency key no longer dedupes: the same "
                                        "key and payload created a new claim"}
        if not report["checks"]["R7_application_serves_promoted_replica"]["ok"]:
            raise RuntimeError("the application did not serve the promoted replica "
                               "with the declared loss")
        if base.free_bytes() <= DISK_FLOOR:
            raise InvalidRun("free disk reached the 8 GiB floor")
        report["verdict"] = "pass"
    except Exception as error:
        report["verdict"] = "invalid" if isinstance(error, InvalidRun) else "fail"
        report["problems"].append(f"{type(error).__name__}: {error}")
        for server in (primary, replica):
            if server.error_log.exists():
                report["events"][f"mysql_{server.port}_log_tail"] = \
                    server.error_log.read_text(errors="replace").splitlines()[-8:]
        if api and api.log.exists():
            report["events"]["api_log_tail"] = \
                api.log.read_text(errors="replace").splitlines()[-8:]
    finally:
        quiet.stop_api(api)
        replica.stop()
        primary.stop()
        primary.socket.unlink(missing_ok=True)
        replica.socket.unlink(missing_ok=True)
        report["events"]["disk_bytes_used_by_run"] = sum(
            sum(path.stat().st_size for path in root.rglob("*") if path.is_file())
            for root in (PRIMARY_ROOT, REPLICA_ROOT) if root.exists())
        for path in reversed(created):
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        ports_free = all(base.port_free(port) for port in
                         (PRIMARY_PORT, REPLICA_PORT, API_PORT))
        removed = all(not path.exists() for path in (PRIMARY_ROOT, REPLICA_ROOT))
        report["checks"]["R8_evidence_and_cleanup"] = {
            "ok": ports_free and removed, "ports_free": ports_free,
            "disposable_paths_removed": removed,
            "declared_budget_bytes": DISK_BUDGET,
            "within_declared_budget":
                report["events"]["disk_bytes_used_by_run"] <= DISK_BUDGET}
        report["free_bytes_after_cleanup"] = base.free_bytes()
        report["finished_at"] = dt.datetime.now().astimezone().isoformat()
        if report["verdict"] == "pass" and not report["checks"][
                "R8_evidence_and_cleanup"]["ok"]:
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
