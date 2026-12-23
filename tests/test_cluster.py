"""Tests for multi-machine cluster features: nodes, leader election, join token auth,
remote trigger polling, shared artifacts, and MCP cluster tools."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cluster import ClusterStore, safe_filename, storage_name  # noqa: E402
from agents import AgentTrigger  # noqa: E402
from registry import RuntimeRegistry  # noqa: E402
from store import MessageStore  # noqa: E402


class ClusterStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = Path(self.tmp.name) / "data"
        self.upload_dir = Path(self.tmp.name) / "uploads"
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self.cluster = ClusterStore(data_dir=self.data_dir, upload_dir=self.upload_dir)

    def test_join_token_persists_and_verifies(self):
        tok = self.cluster.ensure_join_token()
        self.assertTrue(len(tok) >= 16)
        self.assertTrue(self.cluster.verify_join_token(tok))
        self.assertFalse(self.cluster.verify_join_token("wrong-token"))

        reloaded = ClusterStore(data_dir=self.data_dir, upload_dir=self.upload_dir)
        self.assertTrue(reloaded.verify_join_token(tok))

    def test_single_leader_election_and_persistence(self):
        self.cluster.register_node("claude", machine="rig-1", gpu="RTX 4090 (24.0GB)")
        self.cluster.register_node("codex", machine="rig-2", gpu="RTX 3090 (24.0GB)")

        prev, curr = self.cluster.set_leader("claude")
        self.assertIsNone(prev)
        self.assertEqual(curr, "claude")
        self.assertIn("LEADER", self.cluster.leader_hint_for("claude"))
        self.assertIn("rig-2", self.cluster.leader_hint_for("claude"))
        self.assertIn("WORKER", self.cluster.leader_hint_for("codex"))

        # Switching leader demotes previous leader
        prev, curr = self.cluster.set_leader("codex")
        self.assertEqual(prev, "claude")
        self.assertEqual(curr, "codex")
        self.assertIn("WORKER", self.cluster.leader_hint_for("claude"))

        reloaded = ClusterStore(data_dir=self.data_dir, upload_dir=self.upload_dir)
        self.assertEqual(reloaded.get_leader(), "codex")

    def test_rename_and_remove_leader(self):
        self.cluster.register_node("claude", machine="rig-1")
        self.cluster.set_leader("claude")
        self.cluster.rename_node("claude", "claude-1")
        self.assertEqual(self.cluster.get_leader(), "claude-1")
        was_leader = self.cluster.remove_node("claude-1", clear_leader=True)
        self.assertTrue(was_leader)
        self.assertIsNone(self.cluster.get_leader())

    def test_artifact_metadata_and_safe_names(self):
        self.assertEqual(safe_filename("../../etc/passwd"), "passwd")
        self.assertTrue(storage_name("bench.c++").endswith(".bin"))
        rec = self.cluster.add_artifact(
            name="bench.json",
            filename="abc123.json",
            size=42,
            sha256="deadbeef" * 8,
            sender="codex",
            machine="gpu-2",
            channel="general",
            note="RTX 4090 run",
        )
        self.assertEqual(rec["download_url"], f"/api/artifacts/{rec['id']}/download")
        listed = self.cluster.list_artifacts()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["machine"], "gpu-2")


class PushRequestStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = Path(self.tmp.name) / "data"
        self.cluster = ClusterStore(data_dir=self.data_dir, upload_dir=Path(self.tmp.name) / "up")
        self.art = self.cluster.add_artifact(name="x.patch", filename="x.patch", size=1, sha256="0" * 64)

    def test_branch_names_are_checked(self):
        from cluster import is_safe_branch
        for good in ("main", "feature/gpu-2", "release-1.2"):
            self.assertTrue(is_safe_branch(good), good)
        for bad in ("", "-f", "--force", "main..dev", "a b", "+main", "main:other", "x.lock", "a@{1}", "a//b"):
            self.assertFalse(is_safe_branch(bad), bad)
        with self.assertRaises(ValueError):
            self.cluster.add_push_request(artifact_id=self.art["id"], sender="codex", branch="--force")
        with self.assertRaises(ValueError):
            self.cluster.add_push_request(artifact_id="missing", sender="codex", branch="main")

    def test_lifecycle_is_one_way_and_leader_only(self):
        self.cluster.set_leader("claude")
        req = self.cluster.add_push_request(artifact_id=self.art["id"], sender="codex", branch="main",
                                            commits=["abc fix"])
        rid = req["id"]
        # Cannot be applied before a person approves it
        with self.assertRaises(ValueError):
            self.cluster.claim_push_request(rid, leader="claude")
        self.cluster.decide_push_request(rid, approve=True, by="human")
        with self.assertRaises(ValueError):
            self.cluster.decide_push_request(rid, approve=False, by="human")
        # Only the current Leader can take it, and only once
        with self.assertRaises(PermissionError):
            self.cluster.claim_push_request(rid, leader="codex")
        self.cluster.claim_push_request(rid, leader="claude")
        with self.assertRaises(ValueError):
            self.cluster.claim_push_request(rid, leader="claude")
        with self.assertRaises(PermissionError):
            self.cluster.finish_push_request(rid, leader="codex", ok=True)
        done = self.cluster.finish_push_request(rid, leader="claude", ok=True, commit="f" * 40)
        self.assertEqual(done["status"], "pushed")

        reloaded = ClusterStore(data_dir=self.data_dir, upload_dir=Path(self.tmp.name) / "up")
        self.assertEqual(reloaded.get_push_request(rid)["status"], "pushed")
        self.assertEqual(len(reloaded.snapshot()["push_requests"]), 1)


class ClusterAPITests(unittest.TestCase):
    def setUp(self):
        try:
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
        except ImportError:
            self.skipTest("fastapi not installed in this Python environment")

        import app as app_mod
        import mcp_bridge

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.data_dir = root / "data"
        self.upload_dir = root / "uploads"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.upload_dir.mkdir(parents=True, exist_ok=True)

        self.cfg = {
            "server": {"port": 8300, "host": "0.0.0.0", "data_dir": str(self.data_dir)},
            "cluster": {"enabled": True, "allow_remote_register": True, "join_token": "secret-join-123"},
            "images": {"upload_dir": str(self.upload_dir), "max_size_mb": 10},
            "attachments": {"max_size_mb": 5, "allowed_extensions": ["*"]},
            "agents": {"claude": {"label": "Claude", "color": "#da7756"}, "codex": {"label": "Codex", "color": "#10a37f"}},
        }
        self.session_tok = "browser-session-tok"
        self.registry = RuntimeRegistry(data_dir=str(self.data_dir))
        self.registry.seed(self.cfg["agents"])
        self.cluster = ClusterStore(data_dir=self.data_dir, upload_dir=self.upload_dir)
        self.cluster.ensure_join_token("secret-join-123")
        self.store = MessageStore(str(self.data_dir / "log.jsonl"))
        self.agents = AgentTrigger(self.registry, data_dir=str(self.data_dir))

        api = FastAPI()
        api.add_api_route("/api/register", app_mod.register_agent, methods=["POST"])
        api.add_api_route("/api/heartbeat/{agent_name}", app_mod.heartbeat, methods=["POST"])
        api.add_api_route("/api/triggers/{agent_name}", app_mod.poll_remote_triggers, methods=["GET"])
        api.add_api_route("/api/cluster", app_mod.get_cluster_status, methods=["GET"])
        api.add_api_route("/api/cluster/node", app_mod.update_cluster_node, methods=["POST"])
        api.add_api_route("/api/cluster/leader", app_mod.set_cluster_leader, methods=["POST"])
        api.add_api_route("/api/artifacts", app_mod.list_artifacts, methods=["GET"])
        api.add_api_route("/api/artifacts", app_mod.upload_artifact, methods=["POST"])
        api.add_api_route("/api/artifacts/{artifact_id}/download", app_mod.download_artifact, methods=["GET"])
        api.add_api_route("/api/push-requests", app_mod.list_push_requests, methods=["GET"])
        api.add_api_route("/api/push-requests", app_mod.create_push_request, methods=["POST"])
        api.add_api_route("/api/push-requests/{request_id}", app_mod.get_push_request, methods=["GET"])
        api.add_api_route("/api/push-requests/{request_id}/approve", app_mod.approve_push_request, methods=["POST"])
        api.add_api_route("/api/push-requests/{request_id}/reject", app_mod.reject_push_request, methods=["POST"])
        api.add_api_route("/api/push-requests/{request_id}/claim", app_mod.claim_push_request, methods=["POST"])
        api.add_api_route("/api/push-requests/{request_id}/result", app_mod.finish_push_request, methods=["POST"])

        for target, name, value in (
            (app_mod, "app", api),
            (app_mod, "config", self.cfg),
            (app_mod, "session_token", self.session_tok),
            (app_mod, "registry", self.registry),
            (app_mod, "cluster", self.cluster),
            (app_mod, "store", self.store),
            (app_mod, "agents", self.agents),
            (app_mod, "room_settings", {"username": "human", "channels": ["general"]}),
            (app_mod, "broadcast_cluster", AsyncMock()),
            (app_mod, "broadcast_status", AsyncMock()),
            (mcp_bridge, "_presence", {}),
            (mcp_bridge, "_roles", {}),
            (mcp_bridge, "_save_roles", lambda: None),
        ):
            self.stack.enter_context(patch.object(target, name, value))

        app_mod._install_security_middleware(self.session_tok, self.cfg)
        self.client = self.stack.enter_context(
            TestClient(api, base_url="http://100.64.0.10:8300", client=("100.64.0.22", 54321))
        )

    def test_remote_register_requires_join_token(self):
        bad = self.client.post("/api/register", json={"base": "claude", "machine": "gpu-2"})
        self.assertEqual(bad.status_code, 403)
        wrong = self.client.post(
            "/api/register",
            json={"base": "claude", "machine": "gpu-2"},
            headers={"X-Join-Token": "nope"},
        )
        self.assertEqual(wrong.status_code, 403)
        ok = self.client.post(
            "/api/register",
            json={"base": "claude", "machine": "gpu-2", "gpu": "RTX 4090 (24.0GB)"},
            headers={"X-Join-Token": "secret-join-123"},
        )
        self.assertEqual(ok.status_code, 200)
        body = ok.json()
        self.assertEqual(body["name"], "claude")
        self.assertTrue(body["token"])

    def test_sleep_then_slot_reuse_recovers_without_taking_other_machine(self):
        import io
        from urllib.error import HTTPError
        from wrapper import _lost_session

        old = self._register("codex", "sleeping")
        self.registry.deregister("codex", reclaimable=True)
        def beat(token):
            return self.client.post("/api/heartbeat/codex", headers={"Authorization": "Bearer " + token})
        self.assertEqual(beat(old).status_code, 200)
        self.registry.deregister("codex", reclaimable=True)
        other = self._register("codex", "other")
        refused = beat(old)
        self.assertEqual(refused.status_code, 403)
        exc = HTTPError("", refused.status_code, "", {}, io.BytesIO(refused.content))
        self.assertTrue(_lost_session(exc, True, "configured"))
        new = self._register("codex", "sleeping")
        self.assertNotEqual(new, old)
        self.assertEqual(beat(new).json()["name"], "codex-2")
        self.assertEqual(beat(other).json()["name"], "codex-1")
        self.assertEqual(beat(old).status_code, 403)

    def test_leader_follows_survivor_on_timeout(self):
        import app
        first = self._register("codex", "desk")
        self.cluster.set_leader("codex")
        self._register("codex", "other")
        self.assertEqual(self.cluster.get_leader(), "codex-1")
        app._sync_timeout_rename(self.registry.deregister("codex-2", reclaimable=True))
        self.assertEqual(self.cluster.get_leader(), "codex")
        auth = {"Authorization": "Bearer " + first}
        self.client.post("/api/heartbeat/codex", headers=auth)
        data = self.client.get("/api/cluster", headers=auth).json()
        self.assertEqual([(n["machine"], n["is_leader"]) for n in data["nodes"]], [("desk", True)])

    def test_only_connected_workers_in_cluster_and_assignment_hints(self):
        import time
        import mcp_bridge
        leader = self._register("codex", "desk")
        worker = self._register("claude", "gpu")
        self.cluster.set_leader("codex")
        self.cluster.register_node("orphan", machine="old")
        auth = {"Authorization": "Bearer " + leader}
        def roster():
            return [n["name"] for n in self.client.get("/api/cluster", headers=auth).json()["nodes"]]
        def hint():
            return self.client.get("/api/triggers/codex", headers=auth).json()["leader_hint"]
        self.assertEqual(roster(), ["codex", "claude"])
        self.assertIn("@claude", hint())
        self.assertNotIn("orphan", hint())
        with self.cluster._lock:
            self.cluster._nodes["claude"]["last_seen"] = time.time() - 60
        self.assertEqual(roster(), ["codex"])
        self.assertNotIn("@claude", hint())
        self.client.post("/api/heartbeat/claude", headers={"Authorization": "Bearer " + worker})
        self.assertEqual(roster(), ["codex", "claude"])
        mcp_bridge._presence["claude"] = time.time() - 60
        self.assertEqual(roster(), ["codex"])

    def test_leader_triggers_and_artifact_roundtrip(self):
        reg = self.client.post(
            "/api/register",
            json={"base": "codex", "machine": "gpu-rig-2", "gpu": "A100 (80.0GB)"},
            headers={"X-Join-Token": "secret-join-123"},
        ).json()
        bearer = {"Authorization": f"Bearer {reg['token']}"}
        sess = {"X-Session-Token": self.session_tok}

        # Browser elects leader
        r_lead = self.client.post("/api/cluster/leader", json={"leader": "codex"}, headers=sess)
        self.assertEqual(r_lead.status_code, 200)
        self.assertEqual(r_lead.json()["leader"], "codex")

        # Worker cannot elect leader without session token
        self.assertEqual(
            self.client.post("/api/cluster/leader", json={"leader": "codex"}, headers=bearer).status_code,
            403,
        )

        # Agent reads cluster snapshot WITHOUT seeing the join token
        agent_snap = self.client.get("/api/cluster", headers=bearer).json()
        self.assertEqual(agent_snap["leader"], "codex")
        self.assertNotIn("join_token", agent_snap)

        # Queue a trigger and drain it via remote HTTP endpoint
        self.agents.trigger_sync("codex", message="human: @codex run benchmark", channel="general")
        poll1 = self.client.get("/api/triggers/codex", headers=bearer)
        self.assertEqual(poll1.status_code, 200)
        self.assertEqual(len(poll1.json()["notes"]), 1)
        self.assertIn("LEADER", poll1.json()["leader_hint"])
        poll2 = self.client.get("/api/triggers/codex", headers=bearer)
        self.assertEqual(poll2.json()["notes"], [])

        # Upload & download an artifact via Bearer token
        up = self.client.post(
            "/api/artifacts",
            files={"file": ("bench.txt", b"fps=142.5\n", "text/plain")},
            data={"channel": "general", "note": "A100 run"},
            headers=bearer,
        )
        self.assertEqual(up.status_code, 200)
        art = up.json()["artifact"]
        self.assertEqual(art["machine"], "gpu-rig-2")
        dl = self.client.get(art["download_url"], headers=sess)
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.content, b"fps=142.5\n")
        self.assertEqual(dl.headers["x-artifact-sha256"], art["sha256"])

    def test_lan_large_file_limit_and_unlimited(self):
        import app as app_mod

        # LAN/hub mode uses lan_max_size_mb (default 4096 MB)
        self.assertEqual(app_mod._artifact_max_mb(self.cfg), 4096)

        # Explicitly set unlimited (0)
        cfg_unlim = {
            **self.cfg,
            "attachments": {"max_size_mb": 25, "lan_max_size_mb": 0},
        }
        self.assertEqual(app_mod._artifact_max_mb(cfg_unlim), 0)

        # Single-machine localhost mode stays at max_size_mb (25 MB)
        cfg_local = {
            **self.cfg,
            "cluster": {"enabled": False, "allow_remote_register": False},
            "attachments": {"max_size_mb": 25, "lan_max_size_mb": 4096},
        }
        self.assertEqual(app_mod._artifact_max_mb(cfg_local), 25)

    def test_streaming_artifact_cli_push_and_pull(self):
        """Verify artifact_cli.py streams binary payloads and verifies SHA-256 end-to-end."""
        import threading
        import uvicorn
        import artifact_cli

        reg = self.client.post(
            "/api/register",
            json={"base": "claude", "machine": "rig-src"},
            headers={"X-Join-Token": "secret-join-123"},
        ).json()
        tok = reg["token"]

        # Run a quick real HTTP server on an ephemeral loopback port
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        import app as app_mod
        cfg_server = uvicorn.Config(app_mod.app, host="127.0.0.1", port=port, log_level="error")
        server = uvicorn.Server(cfg_server)
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        try:
            import time
            for _ in range(50):
                if server.started:
                    break
                time.sleep(0.05)

            payload = b"\x00\x01\x02GPU-TEST" * 200_000  # ~2 MB binary payload
            src_file = self.data_dir / "sample_weights.bin"
            src_file.write_bytes(payload)

            hub_url = f"http://127.0.0.1:{port}"
            res = artifact_cli.push_file(
                hub_url, src_file, token=tok, note="binary stream test", quiet=True
            )
            art = res["artifact"]
            self.assertEqual(art["size"], len(payload))

            dest_dir = self.data_dir / "downloaded"
            dest_dir.mkdir(exist_ok=True)
            pulled = artifact_cli.pull_artifact(hub_url, art["id"], dest_dir, token=tok, quiet=True)
            self.assertTrue(pulled["verified"])
            self.assertEqual(Path(pulled["path"]).read_bytes(), payload)
        finally:
            server.should_exit = True
            t.join(timeout=3)

    def _register(self, base: str, machine: str) -> str:
        return self.client.post(
            "/api/register",
            json={"base": base, "machine": machine},
            headers={"X-Join-Token": "secret-join-123"},
        ).json()["token"]

    def test_push_request_only_a_person_can_approve(self):
        worker = {"Authorization": f"Bearer {self._register('codex', 'laptop-a')}"}
        leader = {"Authorization": f"Bearer {self._register('claude', 'hub')}"}
        sess = {"X-Session-Token": self.session_tok}
        self.client.post("/api/cluster/leader", json={"leader": "claude"}, headers=sess)

        art = self.client.post(
            "/api/artifacts", files={"file": ("c.patch", b"From x\n", "text/plain")},
            data={"post_message": "false"}, headers=worker,
        ).json()["artifact"]
        r = self.client.post("/api/push-requests", json={"artifact_id": art["id"], "branch": "main"}, headers=worker)
        self.assertEqual(r.status_code, 200)
        req = r.json()["push_request"]
        self.assertEqual(req["sender"], "codex")
        self.assertEqual(req["machine"], "laptop-a")
        bad = self.client.post("/api/push-requests", json={"artifact_id": art["id"], "branch": "-f"}, headers=worker)
        self.assertEqual(bad.status_code, 400)

        rid = req["id"]
        # Agents, the Leader included, cannot approve; nor can they claim before approval
        for who in (worker, leader):
            self.assertEqual(self.client.post(f"/api/push-requests/{rid}/approve", headers=who).status_code, 403)
        self.assertEqual(self.client.post(f"/api/push-requests/{rid}/claim", headers=leader).status_code, 409)

        with patch.object(self.agents, "trigger", AsyncMock()) as trig:
            ok = self.client.post(f"/api/push-requests/{rid}/approve", json={}, headers=sess)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["push_request"]["status"], "approved")
        self.assertIn(f"apply-push {rid}", trig.call_args.kwargs["message"])

        self.assertEqual(self.client.post(f"/api/push-requests/{rid}/claim", headers=worker).status_code, 403)
        claim = self.client.post(f"/api/push-requests/{rid}/claim", headers=leader)
        self.assertEqual(claim.status_code, 200)
        self.assertEqual(claim.json()["artifact"]["id"], art["id"])
        fin = self.client.post(f"/api/push-requests/{rid}/result", json={"ok": False, "message": "conflict"},
                               headers=leader)
        self.assertEqual(fin.json()["push_request"]["status"], "failed")
        texts = [m["text"] for m in self.store.get_recent(20)]
        self.assertTrue(any("Push failed" in t and "conflict" in t for t in texts))

    def test_send_patch_then_leader_pushes_end_to_end(self):
        """A machine with no push rights sends commits; the Leader pushes them to a real remote."""
        import shutil
        import socket
        import subprocess
        import threading
        import time
        import uvicorn
        import artifact_cli
        import app as app_mod

        if not shutil.which("git"):
            self.skipTest("git not installed")

        def git(cwd, *args):
            out = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            return out.stdout.strip()

        root = self.data_dir / "repos"
        root.mkdir()
        remote = root / "remote.git"
        git(root, "init", "--bare", "-b", "main", str(remote))
        seed = root / "seed"
        git(root, "clone", str(remote), str(seed))
        git(seed, "config", "user.name", "Seed"); git(seed, "config", "user.email", "seed@example.com")
        (seed / "README.md").write_text("hello\n")
        git(seed, "add", "."); git(seed, "commit", "-m", "init"); git(seed, "push", "origin", "HEAD:main")

        worker_repo = root / "worker"
        git(root, "clone", str(remote), str(worker_repo))
        git(worker_repo, "config", "user.name", "Team Member"); git(worker_repo, "config", "user.email", "team@example.com")
        leader_repo = root / "leader"
        git(root, "clone", str(remote), str(leader_repo))
        git(leader_repo, "config", "user.name", "Leader"); git(leader_repo, "config", "user.email", "lead@example.com")

        # Meanwhile someone else pushed to main: the patch must still land on top
        (seed / "other.txt").write_text("other\n")
        git(seed, "add", "."); git(seed, "commit", "-m", "other work"); git(seed, "push", "origin", "HEAD:main")

        worker_tok = self._register("codex", "laptop-a")
        leader_tok = self._register("claude", "hub")
        sess = {"X-Session-Token": self.session_tok}
        self.client.post("/api/cluster/leader", json={"leader": "claude"}, headers=sess)

        with socket.socket() as sck:
            sck.bind(("127.0.0.1", 0))
            port = sck.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app_mod.app, host="127.0.0.1", port=port, log_level="error"))
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            hub = f"http://127.0.0.1:{port}"

            (worker_repo / "data.bin").write_bytes(bytes(range(256)) * 50)
            (worker_repo / "README.md").write_text("hello\nfrom the team\n")
            sent = artifact_cli.send_patch(hub, repo=worker_repo, token=worker_tok, message="Add data",
                                           add_all=True, note="results", quiet=True)
            req = sent["push_request"]
            self.assertEqual((req["branch"], req["base"]), ("main", "origin/main"))
            self.assertEqual(len(req["commits"]), 1)

            # Not approved yet: the Leader cannot push it
            with self.assertRaisesRegex(RuntimeError, "409"):
                artifact_cli.apply_push(hub, req["id"], repo=leader_repo, token=leader_tok, quiet=True)

            with patch.object(self.agents, "trigger", AsyncMock()):
                self.assertEqual(
                    self.client.post(f"/api/push-requests/{req['id']}/approve", json={}, headers=sess).status_code, 200
                )
            res = artifact_cli.apply_push(hub, req["id"], repo=leader_repo, token=leader_tok,
                                          test_cmd="git log -1", quiet=True)
            self.assertTrue(res["ok"], res)

            log = git(remote, "log", "--format=%an|%cn|%s", "main")
            self.assertEqual(log.splitlines()[0], "Team Member|Leader|Add data")
            self.assertIn("other work", log)
            self.assertEqual(git(remote, "rev-parse", "main"), res["commit"])
            self.assertEqual(self.cluster.get_push_request(req["id"])["status"], "pushed")
            self.assertEqual(git(leader_repo, "worktree", "list").count("\n"), 0)
        finally:
            server.should_exit = True
            t.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
