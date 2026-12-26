"""The loop guard holds back workers talking to each other, and hands the decision to the Leader instead of a person."""
import unittest
from unittest.mock import AsyncMock, patch

import app
from tests.test_unclear_tags import RoomTestCase


class LeaderGuardTests(RoomTestCase):
    def setUp(self):
        super().setUp()
        self.start("claude", "claude", "codex", "codex")
        self.leader = "claude-1"
        app.router._leader = lambda: self.leader
        cluster = patch.object(app, "cluster")
        cluster.start().get_leader.side_effect = lambda: self.leader
        self.addCleanup(cluster.stop)
        app.router.max_hops = 2
        self.swap(app, "broadcast_status", AsyncMock())

    def test_the_leader_is_told_and_its_answer_resumes(self):
        for _ in range(2):
            self.assertEqual(self.woken_by("@codex-2 look", "codex-1"), ["codex-2"])
        self.assertEqual(self.woken_by("@codex-2 look", "codex-1"), ["claude-1"])
        self.assertEqual(self.woken_by("@codex-2 look", "codex-1"), [])
        self.assertEqual(self.woken_by("@claude-1 stuck", "codex-1"), ["claude-1"])
        self.assertEqual(self.woken_by("@codex-1 go on", "claude-1"), ["codex-1"])
        self.assertEqual(self.woken_by("@codex-2 look", "codex-1"), ["codex-2"])

    def test_only_the_leader_may_continue(self):
        app.router._get_ch("dev")["paused"] = True
        self.woken_by("/continue", "codex-1")
        self.assertTrue(app.router.is_paused("dev"))
        self.woken_by("/continue", "claude-1")
        self.assertFalse(app.router.is_paused("dev"))


if __name__ == "__main__":
    unittest.main()
