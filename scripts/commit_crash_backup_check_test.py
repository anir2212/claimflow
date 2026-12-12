"""Scoring tests for the commit-in-flight crash backup check.

They cover the pre-registered dump gate, the atomicity scorer for the two
in-flight rows, the FIFO pause that keeps the dump alive at the kill, and a
guard that pins every number frozen in the protocol.
"""

import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import commit_crash_backup_check as check  # noqa: E402


class RestoreGate(unittest.TestCase):
    def gate(self, payload: bytes) -> dict:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "dump.sql"
            path.write_bytes(payload)
            return check.restore_gate(path)

    def test_complete_dump_is_restorable(self):
        gate = self.gate(b"CREATE TABLE a;\n" + check.MARKER + b" on 2026-12-10\n")
        self.assertEqual(gate["completion_markers"], 1)
        self.assertTrue(gate["restorable"])
        self.assertFalse(gate["refused"])

    def test_interrupted_dump_is_refused(self):
        gate = self.gate(b"CREATE TABLE a;\nINSERT INTO `claims` VALUES ('x')")
        self.assertEqual(gate["completion_markers"], 0)
        self.assertGreater(gate["bytes"], 0)
        self.assertFalse(gate["restorable"])
        self.assertTrue(gate["refused"])

    def test_empty_dump_is_refused(self):
        gate = self.gate(b"")
        self.assertEqual(gate["bytes"], 0)
        self.assertTrue(gate["refused"])

    def test_missing_file_counts_no_markers(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(check.completion_markers(Path(folder) / "absent.sql"), 0)
            self.assertTrue(check.restore_gate(Path(folder) / "absent.sql")["refused"])


class PhaseTwoAtomicity(unittest.TestCase):
    def setUp(self) -> None:
        self.original = {"amount_cents": str(check.BASE_AMOUNT),
                         "job_last_error": "NULL"}
        self.committed = {"amount_cents": str(check.INFLIGHT_AMOUNT),
                          "job_last_error": "in-flight-commit-abc"}

    def test_both_rows_land_together(self):
        result = check.phase_two_atomic(self.original, self.original, self.committed)
        self.assertTrue(result["ok"], result["problems"])

    def test_claim_row_only_fails(self):
        half = dict(self.committed, job_last_error="NULL")
        result = check.phase_two_atomic(self.original, self.original, half)
        self.assertFalse(result["ok"])
        self.assertIn("half-applied", " ".join(result["problems"]))

    def test_job_row_only_fails(self):
        half = dict(self.committed, amount_cents=str(check.BASE_AMOUNT))
        result = check.phase_two_atomic(self.original, self.original, half)
        self.assertFalse(result["ok"])
        self.assertIn("half-applied", " ".join(result["problems"]))

    def test_nothing_applied_fails(self):
        result = check.phase_two_atomic(self.original, self.original, self.original)
        self.assertFalse(result["ok"])
        self.assertIn("neither row", " ".join(result["problems"]))

    def test_visible_change_while_undecided_fails(self):
        leaked = dict(self.original, amount_cents=str(check.INFLIGHT_AMOUNT))
        result = check.phase_two_atomic(self.original, leaked, self.committed)
        self.assertFalse(result["ok"])
        self.assertIn("undecided", " ".join(result["problems"]))

    def test_wrong_starting_values_fail(self):
        result = check.phase_two_atomic({"amount_cents": "1", "job_last_error": "NULL"},
                                        self.original, self.committed)
        self.assertFalse(result["ok"])


class DumpBarrier(unittest.TestCase):
    def test_reader_pauses_at_claims_and_loses_no_bytes(self):
        with tempfile.TemporaryDirectory() as folder:
            old_fifo, old_dump = check.FIFO, check.PARTIAL_DUMP
            check.FIFO = Path(folder) / "dump.pipe"
            check.PARTIAL_DUMP = Path(folder) / "dump.sql"
            try:
                os.mkfifo(check.FIFO)
                paused, resume = threading.Event(), threading.Event()
                problems, bytes_read = [], [0]
                payload = b"header\n" + check.SENTINEL + b"\n" + b"y" * (1024 * 1024)
                reader = threading.Thread(target=check.read_dump,
                                          args=(paused, resume, problems, bytes_read))
                reader.start()

                def write() -> None:
                    with check.FIFO.open("wb", buffering=0) as pipe:
                        pipe.write(payload)

                writer = threading.Thread(target=write)
                writer.start()
                self.assertTrue(paused.wait(timeout=5))
                self.assertTrue(writer.is_alive())
                self.assertLess(bytes_read[0], len(payload))
                resume.set()
                writer.join(timeout=10)
                reader.join(timeout=10)
                self.assertEqual(problems, [])
                self.assertEqual(check.PARTIAL_DUMP.read_bytes(), payload)
            finally:
                check.FIFO, check.PARTIAL_DUMP = old_fifo, old_dump


class FrozenSettings(unittest.TestCase):
    """Fail if an edit changes a number the frozen protocol pre-registered."""

    def test_pinned_values(self):
        self.assertEqual(check.SOURCE_PORT, 13324)
        self.assertEqual(check.RESTORE_PORT, 13325)
        self.assertEqual(check.API_PORT, 18088)
        self.assertEqual(check.CLAIMS, 20)
        self.assertEqual(check.BASE_AMOUNT, 1850)
        self.assertEqual(check.INFLIGHT_AMOUNT, 1975)
        self.assertEqual(check.DISK_FLOOR, 8 * 1024**3)
        self.assertEqual(check.SENTINEL, b"INSERT INTO `claims`")
        self.assertEqual(check.MARKER, b"-- Dump completed")
        self.assertEqual(check.LOCK_ERROR, "3572")
        self.assertEqual(check.PROTOCOL.name, "COMMIT_CRASH_BACKUP_PROTOCOL.md")


if __name__ == "__main__":
    unittest.main()
