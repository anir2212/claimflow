"""Scoring tests for the replica failover check.

They cover the GTID-set arithmetic the loss measurement depends on, the snapshot
subtraction that states what the promoted replica should contain, the exact-row
validation for a claim-id set of any size, the binary-log extract scorer, and a
guard that pins every number frozen in the protocol.
"""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import replica_failover_check as check  # noqa: E402


UUID_A = "04b123a0-f4c6-11f1-9cbb-6bbe771a1b3c"
UUID_B = "061f590a-f4c6-11f1-9faa-893777b00e34"


class GtidText(unittest.TestCase):
    def test_wrapped_set_becomes_one_line(self):
        self.assertEqual(check.clean_gtid(f"{UUID_A}:1-6,\n{UUID_B}:1"),
                         f"{UUID_A}:1-6,{UUID_B}:1")

    def test_blank_text_is_empty(self):
        self.assertEqual(check.clean_gtid("\n  \n"), "")


class GtidCount(unittest.TestCase):
    def test_single_transaction(self):
        self.assertEqual(check.gtid_count(f"{UUID_A}:7"), 1)

    def test_interval(self):
        self.assertEqual(check.gtid_count(f"{UUID_A}:1-6"), 6)

    def test_several_intervals_and_uuids(self):
        self.assertEqual(
            check.gtid_count(f"{UUID_A}:1-6:9,\n{UUID_B}:1-2"), 9)

    def test_empty_set_counts_zero(self):
        self.assertEqual(check.gtid_count(""), 0)
        self.assertEqual(check.gtid_count("NULL"), 0)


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


class StripClaim(unittest.TestCase):
    def test_removes_every_row_of_one_claim_only(self):
        full = snapshot("a", "b", "c")
        stripped = check.strip_claim(full, "b")
        self.assertEqual([row["id"] for row in stripped["claims"]], ["a", "c"])
        self.assertEqual([row["claim_id"] for row in stripped["jobs"]], ["a", "c"])
        self.assertEqual([row["claim_id"] for row in stripped["audit"]], ["a", "c"])
        self.assertEqual(stripped["flyway_history"], full["flyway_history"])

    def test_promoted_equals_primary_minus_the_lost_claim(self):
        self.assertEqual(check.strip_claim(snapshot("a", "b", "c"), "c"),
                         snapshot("a", "b"))

    def test_unknown_claim_changes_nothing(self):
        self.assertEqual(check.strip_claim(snapshot("a"), "zz"), snapshot("a"))


class ValidateRows(unittest.TestCase):
    def test_exact_set_of_any_size_passes(self):
        result = check.validate_rows(snapshot("a", "b", "c"), {"a", "b", "c"},
                                     final=False)
        self.assertTrue(result["ok"], result["problems"])
        self.assertEqual(result["claims"], 3)
        self.assertEqual(result["expected_claims"], 3)

    def test_a_missing_claim_fails(self):
        result = check.validate_rows(snapshot("a", "b"), {"a", "b", "c"}, final=False)
        self.assertFalse(result["ok"])

    def test_an_extra_claim_fails(self):
        result = check.validate_rows(snapshot("a", "b", "c"), {"a", "b"}, final=False)
        self.assertFalse(result["ok"])

    def test_wrong_state_fails(self):
        data = snapshot("a")
        data["claims"][0]["state"] = "IN_REVIEW"
        self.assertFalse(check.validate_rows(data, {"a"}, final=False)["ok"])

    def test_final_requires_both_audit_actions(self):
        data = snapshot("a")
        data["claims"][0]["state"] = "IN_REVIEW"
        data["jobs"][0]["status"] = "DONE"
        self.assertFalse(check.validate_rows(data, {"a"}, final=True)["ok"])
        data["audit"].append({"claim_id": "a", "action": "EXTRACTED"})
        self.assertTrue(check.validate_rows(data, {"a"}, final=True)["ok"])

    def test_duplicate_audit_action_fails(self):
        data = snapshot("a")
        data["audit"].append({"claim_id": "a", "action": "SUBMITTED"})
        self.assertFalse(check.validate_rows(data, {"a"}, final=False)["ok"])

    def test_unsuccessful_flyway_row_fails(self):
        data = snapshot("a")
        data["flyway_unsuccessful"] = 1
        self.assertFalse(check.validate_rows(data, {"a"}, final=False)["ok"])


class LostBinlogExtract(unittest.TestCase):
    def test_extract_naming_only_the_lost_claim_passes(self):
        decoded = "### INSERT INTO `claimflow`.`claims`\n###   @1='claim-u'\n"
        result = check.lost_names_only(decoded, "claim-u", {"claim-a", "claim-b"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["surviving_claim_ids_present"], [])

    def test_extract_without_the_lost_claim_fails(self):
        result = check.lost_names_only("### nothing here\n", "claim-u", {"claim-a"})
        self.assertFalse(result["ok"])
        self.assertFalse(result["lost_claim_present"])

    def test_extract_naming_a_surviving_claim_fails(self):
        decoded = "###   @1='claim-u'\n###   @1='claim-b'\n"
        result = check.lost_names_only(decoded, "claim-u", {"claim-a", "claim-b"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["surviving_claim_ids_present"], ["claim-b"])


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
        self.assertEqual(check.PRIMARY_PORT, 13324)
        self.assertEqual(check.REPLICA_PORT, 13325)
        self.assertEqual(check.API_PORT, 18088)
        self.assertEqual(check.CLAIMS, 20)
        self.assertEqual(check.AMOUNT, 1850)
        self.assertEqual(check.DISK_FLOOR, 8 * 1024**3)
        self.assertEqual(check.DISK_BUDGET, int(1.5 * 1024**3))
        self.assertEqual(check.READ_ONLY_ERROR, "1290")
        self.assertEqual(check.PROTOCOL.name, "REPLICA_FAILOVER_PROTOCOL.md")

    def test_pinned_server_options(self):
        for option in ("--server-id=1", "--log-bin=binlog", "--gtid-mode=ON",
                       "--enforce-gtid-consistency=ON", "--log-replica-updates"):
            self.assertIn(option, check.PRIMARY_OPTIONS)
        for option in ("--server-id=2", "--gtid-mode=ON", "--read-only=ON",
                       "--super-read-only=ON", "--skip-replica-start"):
            self.assertIn(option, check.REPLICA_OPTIONS)

    def test_server_extra_options_reach_the_command_line(self):
        server = check.base.MysqlServer(Path("/tmp/does-not-exist"), port=13324,
                                        extra_options=check.PRIMARY_OPTIONS)
        self.assertEqual(server.extra_options, list(check.PRIMARY_OPTIONS))


if __name__ == "__main__":
    unittest.main()
