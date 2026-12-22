"""Decides when an idle worker should ask the elected Leader for its next task.

Pure timing logic: the server feeds it presence once per tick and wakes the agents
it returns. Every wake-up costs tokens on two agents, so a worker that keeps finding
nothing to do asks less and less often (the wait doubles up to a cap) until real work
reaches it again.
"""

from __future__ import annotations

import threading


class IdleCheckin:
    def __init__(self, interval_s: float = 300, max_interval_s: float = 3600):
        self.interval_s = max(0.0, float(interval_s))  # 0 = off
        self.max_interval_s = max(self.interval_s, float(max_interval_s))
        self._lock = threading.Lock()
        self._idle_since: dict[str, float] = {}
        self._unanswered: dict[str, int] = {}

    def work_sent(self, name: str, now: float) -> None:
        """Something other than a check-in woke this agent: start over."""
        with self._lock:
            self._idle_since[name] = now
            self._unanswered.pop(name, None)

    def due(self, now: float, leader: str | None, agents: dict[str, tuple[bool, bool]]) -> list[str]:
        """Names to wake now. `agents` maps name -> (online, active)."""
        if not self.interval_s:
            return []
        with self._lock:
            for gone in set(self._idle_since) - set(agents):
                self._idle_since.pop(gone, None)
                self._unanswered.pop(gone, None)
            leader_online = bool(leader) and agents.get(leader, (False, False))[0]
            names = []
            for name, (online, active) in agents.items():
                if not online or active or name not in self._idle_since:
                    self._idle_since[name] = now
                    continue
                if name == leader or not leader_online:
                    continue
                asked = self._unanswered.get(name, 0)
                wait = min(self.interval_s * 2 ** min(asked, 20), self.max_interval_s)
                if now - self._idle_since[name] >= wait:
                    names.append(name)
                    self._idle_since[name] = now
                    self._unanswered[name] = asked + 1
            return names


def checkin_prompt(leader: str, channel: str = "general") -> str:
    return (
        "You have been idle for a while. First finish anything you still have open: requests you "
        "accepted, or jobs assigned to you. If nothing is open, use chat_send in "
        f"#{channel} to ask @{leader} for your next task, in one short message that says what you "
        "finished last and what this machine is good for. Then stop and wait: do not start work "
        f"nobody asked for. If @{leader} has nothing for you, there will be no reply."
    )
