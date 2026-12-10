"""Exercise the FIFO barrier that proves the dump is active during the API write."""

import os
from pathlib import Path
import tempfile
import threading
import unittest

import committed_write_backup_check as check


class DumpBarrierTest(unittest.TestCase):
    def test_reader_pauses_at_claims_and_resumes_without_losing_bytes(self):
        with tempfile.TemporaryDirectory() as folder:
            old_fifo, old_dump = check.FIFO, check.DUMP
            check.FIFO = Path(folder) / "dump.pipe"
            check.DUMP = Path(folder) / "dump.sql"
            try:
                os.mkfifo(check.FIFO)
                paused, resume = threading.Event(), threading.Event()
                problems, bytes_read = [], [0]
                payload = b"header\n" + check.SENTINEL + b"\n" + b"x" * (1024 * 1024)
                reader = threading.Thread(target=check.read_dump,
                                          args=(paused, resume, problems, bytes_read))
                reader.start()

                def write():
                    with check.FIFO.open("wb", buffering=0) as pipe:
                        pipe.write(payload)

                writer = threading.Thread(target=write)
                writer.start()
                self.assertTrue(paused.wait(timeout=5))
                self.assertTrue(writer.is_alive())
                self.assertLess(bytes_read[0], len(payload))
                resume.set()
                writer.join(timeout=5)
                reader.join(timeout=5)
                self.assertFalse(writer.is_alive())
                self.assertFalse(reader.is_alive())
                self.assertEqual(problems, [])
                self.assertEqual(check.DUMP.read_bytes(), payload)
            finally:
                check.FIFO, check.DUMP = old_fifo, old_dump


if __name__ == "__main__":
    unittest.main()
