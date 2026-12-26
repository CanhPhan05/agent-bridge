"""Idle workers ask the Leader for work, and workers wait for a hub that is down."""

import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import wrapper  # noqa: E402
from agents import AgentTrigger, take_notes  # noqa: E402
from idle_checkin import IdleCheckin, checkin_prompt  # noqa: E402

IDLE, BUSY, OFF = (True, False), (True, True), (False, False)


class IdleTimingTests(unittest.TestCase):
    def setUp(self):
        self.idle = IdleCheckin(300, 1200)

    def due(self, now, codex=IDLE, claude=IDLE, leader="claude"):
        return self.idle.due(now, leader, {"claude": claude, "codex": codex})

    def test_worker_asks_after_the_interval_and_the_leader_never_does(self):
        self.assertEqual(self.due(0), [])
        self.assertEqual(self.due(299), [])
        self.assertEqual(self.due(300), ["codex"])

    def test_the_wait_doubles_up_to_the_cap_until_work_arrives(self):
        asked, now = [], 0
        for now in range(0, 6001, 10):
            if self.due(now):
                asked.append(now)
        self.assertEqual(asked, [300, 900, 2100, 3300, 4500, 5700])
        self.idle.work_sent("codex", 6000)
        self.assertEqual(self.due(6299), [])
        self.assertEqual(self.due(6300), ["codex"])

    def test_no_checkin_while_busy_offline_or_without_a_reachable_leader(self):
        self.due(0)
        self.assertEqual(self.due(400, codex=BUSY), [])
        self.assertEqual(self.due(699), [])
        self.assertEqual(self.due(800, codex=OFF), [])
        self.assertEqual(self.due(1099), [])
        self.assertEqual(self.due(1100, leader=None), [])
        self.assertEqual(self.due(1101, claude=OFF), [])
        self.assertEqual(self.due(1102), ["codex"])

    def test_zero_turns_it_off(self):
        self.idle = IdleCheckin(0, 0)
        self.due(0)
        self.assertEqual(self.due(10**6), [])


class ServerCheckinTests(unittest.TestCase):
    def run_checkins(self, *, paused=False, leader="claude"):
        import app
        import mcp_bridge
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        insts = {n: {"base": n, "state": "active"} for n in ("claude", "codex", "minimax")}
        insts["gemini-2"] = {"base": "gemini", "state": "pending"}
        trigger = AgentTrigger(None, data_dir=tmp.name)
        checkin = IdleCheckin(300, 3600)
        trigger.on_work = lambda name: checkin.work_sent(name, 0)
        with patch.multiple(
            app, cluster=SimpleNamespace(get_leader=lambda: leader), idle_checkin=checkin, agents=trigger,
            registry=SimpleNamespace(get_all=lambda: insts), config={"agents": {"minimax": {"type": "api"}}},
            router=SimpleNamespace(is_paused=lambda ch: paused),
        ), patch.object(mcp_bridge, "is_online", lambda n: True), patch.object(mcp_bridge, "is_active", lambda n: False):
            app._run_idle_checkins(0)
            names = app._run_idle_checkins(300)
        return names, take_notes(Path(tmp.name) / "codex_queue.jsonl")

    def test_only_terminal_workers_are_woken_with_the_prompt(self):
        names, notes = self.run_checkins()
        self.assertEqual(names, ["codex"])  # not the Leader, an API model or an unnamed agent
        self.assertTrue(notes[0]["idle"])
        self.assertEqual(notes[0]["prompt"], checkin_prompt("claude"))

    def test_no_leader_means_no_checkin_and_a_paused_channel_changes_nothing(self):
        self.assertEqual(self.run_checkins(paused=True)[0], self.run_checkins()[0])
        self.assertEqual(self.run_checkins(leader=None)[0], [])


class WrapperCheckinTests(unittest.TestCase):
    def typed(self, screen, *, with_work=False):
        """What the watcher types for a queued check-in, given what the terminal shows."""
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        trigger = AgentTrigger(None, data_dir=tmp.name)
        trigger.trigger_sync("codex", prompt="ask for work", idle=True)
        if with_work:
            trigger.trigger_sync("codex", message="user: @codex run it")
        sent = []

        class Stop(BaseException):
            pass

        def sleep(seconds):
            if seconds == 1:
                raise Stop

        with patch.object(wrapper.time, "sleep", sleep), patch.object(wrapper, "_fetch_role", return_value=""), \
                patch.object(wrapper, "_fetch_cluster_leader_hint", return_value=""), \
                patch.object(wrapper, "_fetch_active_rules", return_value=None):
            with self.assertRaises(Stop):
                wrapper._queue_watcher(lambda: ("codex", Path(tmp.name) / "codex_queue.jsonl"), sent.append,
                                       read_screen_fn=lambda: screen)
        return sent

    def test_an_idle_terminal_gets_the_checkin(self):
        self.assertEqual(self.typed("Done.\n\n> \n  bypass permissions on"), ["ask for work"])

    def test_nothing_is_typed_into_an_open_question(self):
        for screen in ("Do you want to proceed?\n❯ 1. Yes\n  2. No", "Continue? [y/N]", "Allow command?\n› 1. Yes",
                       "Overwrite (y/n)", "Press Enter to confirm or Esc to cancel", "", None):
            self.assertEqual(self.typed(screen), [], screen)

    def test_real_work_replaces_the_checkin(self):
        sent = self.typed("> ", with_work=True)
        self.assertEqual(len(sent), 1)
        self.assertIn("use mcp to read #general", sent[0])


class WaitForHubTests(unittest.TestCase):
    def test_keeps_trying_until_the_hub_answers(self):
        replies = [urllib.error.URLError("refused"), TimeoutError(), urllib.error.HTTPError("u", 503, "x", {}, None),
                   {"name": "codex"}]

        def register():
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        waits = []
        with patch("builtins.print"):
            got = wrapper._register_when_hub_is_up(register, wait=True, sleep=waits.append)
        self.assertEqual((got["name"], waits), ("codex", [2, 4, 8]))

    def test_a_wrong_token_or_a_local_hub_fails_at_once(self):
        def refuse():
            raise urllib.error.HTTPError("u", 403, "x", {}, None)

        def down():
            raise urllib.error.URLError("refused")

        with self.assertRaises(urllib.error.HTTPError):
            wrapper._register_when_hub_is_up(refuse, wait=True, sleep=self.fail)
        with self.assertRaises(urllib.error.URLError):
            wrapper._register_when_hub_is_up(down, wait=False, sleep=self.fail)


if __name__ == "__main__":
    unittest.main()
