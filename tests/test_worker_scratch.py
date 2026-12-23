import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import worker_scratch as scratch
from wrapper import _lost_session


class RecoveryTests(unittest.TestCase):
    def test_remote_recovery_requires_join_and_specific_error(self):
        def error():
            return HTTPError("http://localhost", 403, "", {}, io.BytesIO(
                b'{"error":"forbidden: valid agent Bearer token required for remote access"}'))
        self.assertTrue(_lost_session(error(), True, "configured"))
        self.assertFalse(_lost_session(error(), True, ""))
        self.assertFalse(_lost_session(error(), False, "configured"))
        for body in (b'{"error":"forbidden"}', b'not JSON', b'[]'):
            self.assertFalse(_lost_session(HTTPError("", 403, "", {}, io.BytesIO(body)), True, "configured"))

    def test_stale_session(self):
        stale = HTTPError("", 409, "", {}, None)
        self.assertTrue(_lost_session(stale, False, ""))
        self.assertTrue(_lost_session(stale, True, "configured"))
        self.assertFalse(_lost_session(stale, True, ""))


class ScratchTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.home / "scratch"
        self.enterContext(patch.object(scratch, "ROOT", self.root))
        self.clock = self.enterContext(patch.object(scratch.time, "time", return_value=1800000000))

    def test_only_finished_after_grace(self):
        active = scratch.create()
        work = scratch.create()
        (work / "cache").mkdir()
        (work / "cache" / "data").write_bytes(b"test")
        scratch.finish(work.name)
        foreign = self.root / ("done-1700000000-" + "a" * 32)
        foreign.mkdir()
        (foreign / ".bridge-owner").write_bytes(b"wrong")
        self.clock.return_value += scratch.DAY - 1
        self.assertEqual(scratch.sweep(), 0)
        self.clock.return_value += 2
        self.assertEqual(scratch.sweep(), 1)
        self.assertEqual(set(self.root.iterdir()), {active, foreign})
        self.assertEqual(scratch.sweep(), 0)

    def test_no_paths(self):
        for key in ("..", str(self.home), "../" + "a" * 32):
            with self.assertRaises(ValueError):
                scratch.finish(key)

    def test_locked_files_retry(self):
        work = scratch.create()
        (work / "locked").touch()
        scratch.finish(work.name)
        self.clock.return_value += scratch.DAY + 1
        with patch.object(Path, "unlink", side_effect=PermissionError):
            self.assertEqual(scratch.sweep(), 0)
        self.assertEqual(scratch.sweep(), 1)

    def test_junction_or_symlink(self):
        work = scratch.create()
        target = self.home / "outside"
        target.mkdir()
        (target / "keep").touch()
        link = work / "linked"
        import os
        if os.name == "nt":
            import subprocess
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True)
        else:
            link.symlink_to(target, target_is_directory=True)
        scratch.finish(work.name)
        self.clock.return_value += scratch.DAY + 1
        self.assertEqual(scratch.sweep(), 0)
        self.assertTrue((target / "keep").exists())
