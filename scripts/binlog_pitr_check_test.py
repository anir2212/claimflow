"""Scoring tests for the binary-log point-in-time recovery check.

They cover the dump's embedded binlog-coordinate parser, the strictly-between
boundary test the declared recovery point must pass, the claim-id-set helper the
point-in-time and catch-up criteria both use, the synthetic payload builder, and a
guard that pins every number frozen in the protocol.
"""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import binlog_pitr_check as check  # noqa: E402


class ParseBackupPosition(unittest.TestCase):
    def test_one_embedded_coordinate(self):
        dump = (
            "-- MySQL dump\n"
            "-- CHANGE REPLICATION SOURCE TO SOURCE_LOG_FILE='binlog.000001', "
            "SOURCE_LOG_POS=825;\n"
            "CREATE TABLE claims (...);\n")
        result = check.parse_backup_position(dump)
        self.assertEqual(result, {"count": 1, "file": "binlog.000001", "position": 825})

    def test_no_coordinate(self):
        result = check.parse_backup_position("-- MySQL dump\nCREATE TABLE t (id INT);\n")
        self.assertEqual(result["count"], 0)
        self.assertIsNone(result["file"])
        self.assertIsNone(result["position"])

    def test_two_coordinates_is_detectable(self):
        dump = (
            "-- CHANGE REPLICATION SOURCE TO SOURCE_LOG_FILE='binlog.000001', "
            "SOURCE_LOG_POS=100;\n"
            "-- CHANGE REPLICATION SOURCE TO SOURCE_LOG_FILE='binlog.000001', "
            "SOURCE_LOG_POS=200;\n")
        self.assertEqual(check.parse_backup_position(dump)["count"], 2)


class PointIsBetween(unittest.TestCase):
    def backup(self, position):
        return {"file": "binlog.000001", "position": position}

    def test_strictly_between_passes(self):
        point = self.backup(900)
        self.assertTrue(check.point_is_between(point, self.backup(825), self.backup(1101)))

    def test_equal_to_backup_fails(self):
        point = self.backup(825)
        self.assertFalse(check.point_is_between(point, self.backup(825), self.backup(1101)))

    def test_equal_to_post_b_fails(self):
        point = self.backup(1101)
        self.assertFalse(check.point_is_between(point, self.backup(825), self.backup(1101)))

    def test_before_backup_fails(self):
        point = self.backup(10)
        self.assertFalse(check.point_is_between(point, self.backup(825), self.backup(1101)))

    def test_different_binlog_file_fails(self):
        point = {"file": "binlog.000002", "position": 900}
        self.assertFalse(check.point_is_between(point, self.backup(825), self.backup(1101)))

    def test_missing_position_fails_closed(self):
        point = {"file": "binlog.000001", "position": None}
        self.assertFalse(check.point_is_between(point, self.backup(825), self.backup(1101)))


def snapshot(*claim_ids: str) -> dict:
    return {
        "claims": [{"id": claim_id, "state": "SUBMITTED", "key": f"k-{claim_id}"}
                   for claim_id in claim_ids],
        "jobs": [{"claim_id": claim_id, "status": "PENDING", "attempts": "0"}
                 for claim_id in claim_ids],
        "audit": [{"claim_id": claim_id, "action": "SUBMITTED"}
                  for claim_id in claim_ids],
        "flyway_unsuccessful": 0,
        "flyway_history": [["1", "1", "core", "123", "1"]],
    }


class ClaimIdsIn(unittest.TestCase):
    def test_returns_the_exact_id_set(self):
        self.assertEqual(check.claim_ids_in(snapshot("a", "b", "c")), {"a", "b", "c"})

    def test_empty_snapshot(self):
        self.assertEqual(check.claim_ids_in(snapshot()), set())


class ValidateRowsReused(unittest.TestCase):
    """binlog_pitr_check reuses replica_failover_check's generalised row validator."""

    def test_exact_set_of_any_size_passes(self):
        result = check.validate_rows(snapshot("a", "b"), {"a", "b"}, final=False)
        self.assertTrue(result["ok"], result["problems"])

    def test_missing_claim_fails(self):
        result = check.validate_rows(snapshot("a"), {"a", "b"}, final=False)
        self.assertFalse(result["ok"])


class Payload(unittest.TestCase):
    def test_receipt_total_matches_the_acknowledged_amount(self):
        payload = check.body("nonce", 3)
        self.assertEqual(payload["amountCents"], 1850)
        self.assertIn("Total: SGD 18.50", payload["receiptText"])

    def test_receipt_text_is_distinct_per_claim(self):
        texts = {check.body("nonce", index)["receiptText"] for index in range(22)}
        self.assertEqual(len(texts), 22)


class FrozenSettings(unittest.TestCase):
    """Fail if an edit changes a number the frozen protocol pre-registered."""

    def test_pinned_values(self):
        self.assertEqual(check.SOURCE_PORT, 13324)
        self.assertEqual(check.TARGET_PORT, 13325)
        self.assertEqual(check.CLONE_PORT, 13326)
        self.assertEqual(check.API_PORT, 18088)
        self.assertEqual(check.CLAIMS, 20)
        self.assertEqual(check.AMOUNT, 1850)
        self.assertEqual(check.DISK_FLOOR, 8 * 1024**3)
        self.assertEqual(check.DISK_BUDGET, 1 * 1024**3)
        self.assertEqual(check.PROTOCOL.name, "BINLOG_PITR_PROTOCOL.md")

    def test_pinned_source_options(self):
        for option in ("--server-id=1", "--log-bin=binlog"):
            self.assertIn(option, check.SOURCE_OPTIONS)

    def test_server_extra_options_reach_the_command_line(self):
        server = check.base.MysqlServer(Path("/tmp/does-not-exist"), port=13324,
                                        extra_options=check.SOURCE_OPTIONS)
        self.assertEqual(server.extra_options, list(check.SOURCE_OPTIONS))


if __name__ == "__main__":
    unittest.main()
