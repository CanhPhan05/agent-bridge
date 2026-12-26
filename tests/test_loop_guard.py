import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from router import Router


class LoopGuardTests(unittest.TestCase):
    def bounce(self, router, times):
        pairs = [("claude", "@codex hi", "codex"), ("codex", "@claude hi", "claude")]
        return sum(router.get_targets(s, t) == [to] for s, t, to in (pairs[i % 2] for i in range(times)))

    def test_pauses_after_the_limit(self):
        router = Router(["claude", "codex"], "none", 4)
        self.assertEqual(self.bounce(router, 10), 4)
        self.assertTrue(router.is_paused())

    def test_zero_never_pauses(self):
        router = Router(["claude", "codex"], "none", 0)
        self.assertEqual(self.bounce(router, 200), 200)
        self.assertFalse(router.is_paused())

    def test_setting_zero_frees_a_paused_channel(self):
        router = Router(["claude", "codex"], "none", 1)
        self.bounce(router, 3)
        self.assertTrue(router.is_paused())
        router.max_hops = 0
        self.assertFalse(router.is_paused())
        self.assertEqual(self.bounce(router, 5), 5)

    def test_turning_it_back_on_starts_counting_afresh(self):
        router = Router(["claude", "codex"], "none", 0)
        self.bounce(router, 20)
        router.set_max_hops(4)
        self.assertEqual(self.bounce(router, 10), 4)


class LeaderTests(unittest.TestCase):
    """The Leader stands in for the owner: only workers talking among themselves are held back."""

    def setUp(self):
        self.leader = "lead"
        self.router = Router(["lead", "gpu", "cp"], "none", 2, leader=lambda: self.leader)

    def pause(self):
        return [self.router.get_targets("gpu", "@cp hi") for _ in range(4)]

    def test_leader_and_worker_are_never_held_back(self):
        for _ in range(50):
            self.assertEqual(self.router.get_targets("lead", "@gpu next"), ["gpu"])
            self.assertEqual(self.router.get_targets("gpu", "@lead done"), ["lead"])
        self.assertFalse(self.router.is_paused())

    def test_the_held_message_goes_to_the_leader_once(self):
        self.assertEqual(self.pause(), [["cp"], ["cp"], ["lead"], []])
        self.assertTrue(self.router.is_paused())

    def test_only_the_leader_is_reached_while_paused(self):
        self.pause()
        self.assertEqual(self.router.get_targets("gpu", "@lead @cp stuck"), ["lead"])
        self.assertTrue(self.router.is_paused())

    def test_any_message_of_the_leader_resumes(self):
        self.pause()
        self.assertEqual(self.router.get_targets("lead", "carry on"), [])
        self.assertEqual(self.router.get_targets("gpu", "@cp hi"), ["cp"])

    def test_a_former_leader_counts_like_any_worker(self):
        self.leader = None
        self.assertEqual([self.router.get_targets("lead", "@cp hi") for _ in range(3)], [["cp"], ["cp"], []])


if __name__ == "__main__":
    unittest.main()
