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
        return [json.loads(line)["text"] for line in self.path.read_text("utf-8").splitlines() if line]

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
        self.stall("_append_text")
        start = time.monotonic()
        self.store.add("ann", "one")
        self.store.add("ann", "two")
        self.assertLess(time.monotonic() - start, 2 * store_module._WRITE_WAIT + 1)
        self.assertEqual([m["text"] for m in self.store.get_recent(9)], ["one", "two"])
        self.release.set()
        self.assertEqual(self.texts(), ["one", "two"])

    def test_a_delete_during_a_stall_is_written_after_the_message(self):
        self.stall("_append_text")
        gone = self.store.add("ann", "one")
        self.store.add("ann", "two")
        self.store.delete([gone["id"]])
        self.release.set()
        self.assertEqual(self.texts(), ["two"])

    def test_a_write_that_fails_late_is_made_good_by_the_next(self):
        self.stall("_append_text", OSError("disk"))
        self.store.add("ann", "one")
        self.release.set()
        with self.assertLogs("store", "ERROR"):
            self.store._disk.submit(time.sleep, 0.2).result(10)
        self.store.add("ann", "two")
        self.assertEqual(self.texts(), ["one", "two"])

    def test_an_error_in_time_reaches_the_caller(self):
        def refuse(text):
            raise OSError("disk full")
        self.store._append_text = refuse
        with mock.patch.object(store_module, "_WRITE_WAIT", 60), self.assertRaises(OSError):
            self.store.add("ann", "one")


class FailingDisk(unittest.TestCase):
    """Memory and disk agree again after any mix of refused writes."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "log.jsonl"
        self.store = MessageStore(str(self.path))
        self.addCleanup(self.store._disk.shutdown)
        self.append, self.place = self.store._append_text, self.store._place
        errors = mock.patch.object(store_module.log, "error")
        self.logged = errors.start()
        self.addCleanup(errors.stop)

    def refuse(self, text):
        raise OSError("disk full")

    def add(self, text, refused=False):
        if refused:
            with self.assertRaises(OSError):
                self.store.add("ann", text)
        else:
            self.store.add("ann", text)

    def reloaded(self):
        return [m["text"] for m in MessageStore(str(self.path)).get_recent(99)]

    def test_a_refused_message_is_written_with_the_next(self):
        self.add("one")
        self.store._append_text = self.refuse
        self.add("two", refused=True)
        self.add("three", refused=True)
        self.store._append_text = self.append
        self.add("four")
        self.assertEqual(self.reloaded(), ["one", "two", "three", "four"])

    def test_half_a_line_does_not_spoil_the_next(self):
        def half(text):
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(text[:20])
            raise OSError("disk full")
        self.store._append_text = half
        self.add("one", refused=True)
        self.store._append_text = self.append
        self.add("two")
        self.assertEqual(self.reloaded(), ["one", "two"])

    def test_new_messages_reach_the_disk_while_a_delete_cannot(self):
        gone = self.store.add("ann", "one")
        self.store._place = self.refuse
        with self.assertRaises(OSError):
            self.store.delete([gone["id"]])
        self.add("two")
        self.assertEqual(self.reloaded(), ["one", "two"])
        self.store._place = self.place
        self.add("three")
        self.assertEqual(self.reloaded(), ["one", "two", "three"], "tried again only after a while")
        self.store._disk.submit(setattr, self.store, "_place_after", 0.0).result()
        self.add("four")
        self.assertEqual(self.reloaded(), ["two", "three", "four"])

    def test_a_deleted_message_that_was_never_written_stays_away(self):
        self.store._append_text = self.store._place = self.refuse
        self.add("one", refused=True)
        with self.assertRaises(OSError):
            self.store.delete([0])
        self.store._append_text, self.store._place = self.append, self.place
        self.add("two")
        self.store.close()
        self.assertEqual(self.reloaded(), ["two"])

    def test_closing_finishes_what_is_open(self):
        self.store._append_text = self.refuse
        self.add("one", refused=True)
        self.store._append_text = self.append
        self.store.close()
        self.assertEqual(self.reloaded(), ["one"])
        self.add("two")
        self.assertEqual(self.reloaded(), ["one", "two"])

    def test_messages_reach_the_disk_while_another_program_reads_the_log(self):
        gone = self.store.add("ann", "one")
        with open(self.path, encoding="utf-8"):
            try:
                self.store.delete([gone["id"]])
            except OSError:
                pass    # Windows refuses to replace an open file
            self.add("two")
            self.assertIn('"two"', self.path.read_text("utf-8"))
        self.store.close()
        self.assertEqual(self.reloaded(), ["two"])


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
