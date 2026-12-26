"""A disk that takes seconds for one write must not stop the server."""
import asyncio
import json
import logging
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run
import store as store_module
from store import MessageStore


class SlowDisk(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "log.jsonl"
        self.store = MessageStore(str(self.path))
        self.release = threading.Event()
        self.addCleanup(self.store._disk.shutdown)
        self.addCleanup(self.release.set)

    def texts(self):
        self.store._disk.submit(int).result(60)     # everything handed over so far is written
        return [json.loads(line)["text"] for line in self.path.read_text("utf-8").splitlines()]

    def stall(self, name, error=None):
        quick = mock.patch.object(store_module, "_WRITE_WAIT", 0.5)
        quick.start()
        self.addCleanup(quick.stop)
        real = getattr(self.store, name)
        first = [True]

        def slow(text):
            if first:
                first.clear()
                self.release.wait(20)
                if error:
                    raise error
            real(text)
        setattr(self.store, name, slow)

    def test_a_message_is_on_disk_when_the_call_returns(self):
        with mock.patch.object(store_module, "_WRITE_WAIT", 60):
            self.store.add("ann", "one")
        self.assertIn('"one"', self.path.read_text("utf-8"))

    def test_a_stalled_write_holds_a_call_only_briefly_and_keeps_the_order(self):
        self.stall("_append_line")
        start = time.monotonic()
        self.store.add("ann", "one")
        self.store.add("ann", "two")
        self.assertLess(time.monotonic() - start, 2 * store_module._WRITE_WAIT + 1)
        self.assertEqual([m["text"] for m in self.store.get_recent(9)], ["one", "two"])
        self.release.set()
        self.assertEqual(self.texts(), ["one", "two"])

    def test_a_delete_during_a_stall_is_written_after_the_message(self):
        self.stall("_append_line")
        gone = self.store.add("ann", "one")
        self.store.add("ann", "two")
        self.store.delete([gone["id"]])
        self.release.set()
        self.assertEqual(self.texts(), ["two"])

    def test_a_write_that_fails_late_is_made_good_by_the_next(self):
        self.stall("_append_line", OSError("disk"))
        self.store.add("ann", "one")
        self.release.set()
        with self.assertLogs("store", "ERROR"):
            self.store._disk.submit(time.sleep, 0.2).result(10)
        self.store.add("ann", "two")
        self.assertEqual(self.texts(), ["one", "two"])

    def test_an_error_in_time_reaches_the_caller(self):
        def refuse(text):
            raise OSError("disk full")
        self.store._append_line = refuse
        with mock.patch.object(store_module, "_WRITE_WAIT", 60), self.assertRaises(OSError):
            self.store.add("ann", "one")


class Logging(unittest.TestCase):
    def test_a_stalled_log_file_does_not_stop_the_caller(self):
        release, seen = threading.Event(), []

        class Slow(logging.Handler):
            def emit(self, record):
                release.wait(20)
                seen.append(record.getMessage())
        root = logging.getLogger()
        before = root.handlers[:]
        self.addCleanup(lambda: root.handlers.__setitem__(slice(None), before))
        self.addCleanup(release.set)
        root.handlers[:] = [Slow()]
        run._log_in_background()
        start = time.monotonic()
        root.error("line %d", 1)
        self.assertLess(time.monotonic() - start, 1)
        release.set()
        for _ in range(100):
            if seen:
                break
            time.sleep(0.05)
        self.assertEqual(seen, ["line 1"])

    def test_only_lost_connections_are_left_out(self):
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        run._ignore_lost_connections(loop)
        with self.assertNoLogs("asyncio", "ERROR"):
            loop.call_exception_handler({"message": "Exception in callback _ProactorBasePipeTransport._call_connection_lost()",
                                         "exception": ConnectionResetError(10054, "reset")})
        with self.assertLogs("asyncio", "ERROR"):
            loop.call_exception_handler({"message": "Exception in callback other()", "exception": ValueError("real")})


if __name__ == "__main__":
    unittest.main()
