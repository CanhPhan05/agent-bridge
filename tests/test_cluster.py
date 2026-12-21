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


if __name__ == "__main__":
    unittest.main()
