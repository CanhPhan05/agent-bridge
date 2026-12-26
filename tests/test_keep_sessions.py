"""A multi-machine hub keeps every worker's session until it is released, and a machine shows the join token once."""

import json
import random
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agents
import app
import mcp_bridge
from cluster import ClusterStore, is_tailscale_address
from config_loader import load_config
from registry import RuntimeRegistry
from starlette.testclient import TestClient
from wrapper import SessionFile

AGENTS = {"claude": {"label": "Claude", "color": "#ff6a00"}, "codex": {"label": "Codex", "color": "#00B67D"}}
ONE, TWO, LAN = "100.70.0.1", "100.91.0.2", "192.168.1.20"


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.reg = self.open()

    def tearDown(self):
        self.tmp.cleanup()

    def open(self, keep=True):
        reg = RuntimeRegistry(data_dir=self.tmp.name, keep_sessions=keep)
        reg.seed(AGENTS)
        return reg

    def join(self, host=ONE, base="codex", **more):
        return self.reg.register(base, host=host, **more)

    def test_names_and_tokens_survive_a_restart_before_anyone_is_back(self):
        tokens = {self.reg.resolve_token(t)["name"]: t for t in [self.join(h)["token"] for h in (ONE, TWO, LAN)]}
        self.reg = self.open()
        new = self.join("100.70.0.9")                                   # a new worker comes first
        self.assertEqual({n: self.reg.resolve_token(t)["name"] for n, t in tokens.items()}, {n: n for n in tokens})
        self.assertNotIn(new["name"], tokens)
        self.assertEqual(set(self.reg.get_active_names()), {*tokens, new["name"]})      # tags for the others are kept

    def test_a_release_renames_nobody(self):
        """codex-2 became "codex", then "codex-1" by the next worker: two workers were told they are codex-1."""
        one, two = self.join(ONE), self.join(TWO)
        self.assertEqual(self.reg.resolve_token(one["token"])["name"], "codex-1")
        self.assertTrue(self.reg.deregister("codex-1")["ok"])
        self.assertEqual(self.reg.resolve_token(two["token"])["name"], "codex-2")
        self.assertEqual(self.join(LAN)["name"], "codex-1")
        self.assertEqual(self.reg.resolve_token(two["token"])["name"], "codex-2")
        self.assertTrue(self.reg.is_released(one["token"]))
        self.assertTrue(self.open().is_released(one["token"]))
        self.assertFalse(self.reg.is_released(two["token"]))

    def test_a_worker_started_again_continues_its_session(self):
        self.join(ONE)
        two = self.join(TWO, machine="B")
        self.assertEqual(self.join(TWO, machine="B")["name"], "codex-3")            # silent or not: codex-2 is not handed over
        self.assertEqual(self.reg.resolve_token(two["token"])["name"], "codex-2")
        self.assertEqual(self.join(LAN, token=two["token"])["token"], two["token"])  # its own session, from wherever
        self.assertTrue(self.reg.mark_closed("codex-2"))
        self.reg = self.open()
        self.assertEqual(self.join(LAN, machine="C")["name"], "codex-4")            # another machine behind that address
        self.assertEqual(self.join(LAN, machine="B")["name"], "codex-2")
        self.assertIsNone(self.reg.resolve_token(two["token"]))
        self.assertEqual(self.join(LAN, machine="B")["name"], "codex-5")            # it is open again

    def test_a_repeated_registration_makes_no_second_session(self):
        """The answer of a busy hub came after the wrapper had given up and asked again."""
        first = self.join(ONE, launch="a")
        self.assertEqual(self.join(ONE, launch="a"), first)
        self.assertEqual(self.join(ONE, launch="b")["name"], "codex-2")
        self.assertEqual(self.join(ONE)["name"], "codex-3")

    def test_a_heartbeat_sent_before_the_goodbye(self):
        name = self.join(ONE)["name"]
        self.reg.mark_closed(name); self.reg.note_host(name, ONE)
        self.assertEqual(self.reg.get_open_names(), [])
        self.reg._instances[name].closed_at -= 11
        self.reg.note_host(name, ONE)
        self.assertEqual(self.reg.get_open_names(), [name])

    def test_two_closed_workers_keep_their_labels(self):
        for label in ("Tests", "Docs"):
            self.reg.mark_closed(self.join(label=label)["name"])
        names = {i["label"]: n for n, i in self.reg.get_all().items()}
        self.assertEqual(self.join(label="Docs")["name"], names["Docs"])
        self.assertNotIn(self.join()["name"], names.values())                       # started without a label: another worker
        self.assertEqual(self.join(label="Tests")["name"], names["Tests"])

    def test_a_family_tag_goes_to_the_one_that_is_open(self):
        self.join(ONE); self.join(TWO)
        self.assertEqual(self.reg.resolve_to_instances("codex"), [])
        self.reg.mark_closed("codex-1")
        self.assertEqual(self.reg.resolve_to_instances("codex"), ["codex-2"])
        self.assertEqual(self.reg.resolve_to_instances("codex-1"), ["codex-1"])
        self.assertEqual(self.reg.get_open_names(), ["codex-2"])

    def test_a_worker_renames_its_own_session(self):
        own = self.join(ONE)
        self.reg.claim(self.join(TWO)["name"], "codex-tests", exact=True)
        plain = self.reg.claim("codex-1", "codex", exact=True)["name"]
        self.reg.claim(plain, "codex-docs", exact=True)                             # "codex" is also the family: not codex-tests
        self.assertEqual(self.reg.resolve_token(own["token"])["name"], "codex-docs")
        self.assertTrue(self.reg.is_registered("codex-tests"))

    def test_file_of_a_hub_that_did_not_keep_sessions(self):
        old = self.open(keep=False)
        tokens = [old.register("codex")["token"] for _ in range(3)]
        old.deregister("codex-2", reclaimable=True)
        self.reg = self.open()
        found = [self.reg.resolve_token(t) for t in tokens]
        self.assertEqual(len({f["name"] for f in found}), 3)
        self.assertEqual(len({f["slot"] for f in found}), 3)

    def test_random_sequences(self):
        for seed in range(150):
            rng = random.Random(seed)
            (Path(self.tmp.name) / "registry.json").unlink(missing_ok=True)
            self.reg, live, dead = self.open(), {}, []
            for _ in range(40):
                step = rng.choice("jjjcrrlnt")
                name = rng.choice(sorted(live.values())) if live else None
                token = next((t for t, n in live.items() if n == name), None)
                if step == "j":
                    inst = self.join(rng.choice((ONE, TWO)), rng.choice(("codex", "claude")), token=rng.choice(["", token or ""]))
                    for t in [t for t in live if t != inst["token"] and self.reg.resolve_token(t) is None]:
                        dead.append(t); del live[t]                 # closed before and continued with a new token
                    live[inst["token"]] = inst["name"]
                elif step == "c" and name:
                    self.reg.mark_closed(name)
                elif step == "r":
                    self.reg = self.open()
                elif step == "l" and name:
                    self.reg.deregister(name); dead.append(token); del live[token]
                elif step == "n" and name:
                    self.reg.claim(name, f"{self.reg.get_instance(name)['base']}-{rng.choice(('x', 'y', 2, 3, 9))}", exact=True)
                elif step == "t" and name:
                    self.reg.rename(name, f"{self.reg.get_instance(name)['base']}-{rng.choice(('x', 1, 2, 5))}")
                now = {t: self.reg.resolve_token(t) for t in live}
                self.assertTrue(all(now.values()), seed)
                live = {t: i["name"] for t, i in now.items()}
                self.assertEqual(len(set(live.values())), len(live), seed)
                self.assertEqual(set(live.values()), set(self.reg.get_all_names()), seed)
                self.assertFalse(any(self.reg.resolve_token(t) for t in dead), seed)
                for n in live.values():
                    self.assertEqual(self.reg.resolve_name(n), n, seed)


class HubTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cfg = load_config(ROOT)
        cfg["server"].update(data_dir=cls.tmp.name, host="100.66.0.1")
        cfg["images"]["upload_dir"] = str(Path(cls.tmp.name) / "uploads")
        cfg["cluster"].update(enabled=True, allow_remote_register=True, join_token="join-secret")
        data = {n: dict(name=n, base="codex", slot=s, label=n, color="#fff", token=n * 8, state="active") for n, s in (("codex", 1), ("codex-2", 2))}
        (Path(cls.tmp.name) / "registry.json").write_text(json.dumps({"instances": data, "reclaimable": {}}), "utf-8")
        (Path(cls.tmp.name) / "cluster.json").write_text(json.dumps({"leader": "codex-9", "join_token": "join-secret", "nodes": {}}), "utf-8")
        cls.before = [(m, n, getattr(m, n)) for m, names in ((mcp_bridge, ("registry", "store", "config")), (app, ("registry", "store", "cluster")))
                      for n in names]
        app.configure(cfg, session_token="human")
        cls.after_start = (app.router.get_targets("someone", "@codex-2 build it"), app.cluster.get_leader(), app.registry.get_all_names())
        mcp_bridge.registry, mcp_bridge.store, mcp_bridge.config = app.registry, app.store, cfg

    @classmethod
    def tearDownClass(cls):
        for module, name, value in cls.before:
            setattr(module, name, value)
        try:
            cls.tmp.cleanup()
        except OSError:
            pass

    def tearDown(self):
        app.cluster.set_leader(None)
        for name in list(app.registry.get_all_names()):
            app.registry.deregister(name)

    def post(self, host, path, body=None, token="", hub="100.66.0.1", **headers):
        client = TestClient(app.app, base_url=f"http://{hub}:8300", client=(host, 5000))
        if token:
            headers["Authorization"] = "Bearer " + token
        return client.post(path, json=body or {}, headers={k.replace("_", "-"): v for k, v in headers.items()})

    def join(self, host, base="codex", machine=None, **headers):
        return self.post(host, "/api/register", {"base": base, "machine": machine or host}, **headers)

    def worker(self, host, base="codex"):
        answer = self.join(host, base, X_Join_Token="join-secret")
        self.assertEqual(answer.status_code, 200)
        return answer.json()

    def beat(self, host, worker):
        return self.post(host, "/api/heartbeat/" + worker["name"], token=worker["token"])

    def leader(self):
        leader = self.worker("100.70.2.3", "claude")
        app.cluster.set_leader(leader["name"])
        return leader

    def test_start_on_the_file_of_the_version_before(self):
        targets, leader, names = self.after_start
        self.assertEqual((targets, leader, sorted(names)), (["codex-2"], None, ["codex", "codex-2"]))

    def test_a_machine_shows_the_join_token_once(self):
        self.assertEqual(self.join("100.70.9.9").status_code, 403)
        self.assertEqual(self.join("100.70.9.9", X_Join_Token="wrong").status_code, 403)
        self.assertEqual(self.join("100.70.9.9", X_Join_Token="join-secret").status_code, 200)
        self.assertEqual(self.join("100.70.9.9").status_code, 200)
        self.assertEqual(self.join("100.70.9.8").status_code, 403)              # another machine
        self.assertEqual(self.join("100.70.9.8", X_Forwarded_For="100.70.9.9").status_code, 403)
        self.assertEqual(self.join("100.70.9.9", hub="localhost").status_code, 403)     # did not come in over Tailscale
        lan = self.worker("192.168.1.77")
        self.assertEqual(self.join("192.168.1.77").status_code, 403)            # an address of the local network proves nothing
        self.assertEqual(self.join("192.168.1.77", token="0" * 32).status_code, 403)
        self.assertEqual(self.join("192.168.1.77", token=lan["token"]).json()["name"], self.beat("192.168.1.77", lan).json()["name"])
        self.assertEqual(self.join("192.168.1.77", "claude", token=lan["token"]).status_code, 403)      # its own session only

    def test_a_silent_worker_is_not_removed(self):
        one = self.worker("100.70.1.1")
        with mcp_bridge._presence_lock:
            mcp_bridge._presence[one["name"]] = time.time() - 86400
        time.sleep(7)                                                           # two rounds of the background check
        self.assertEqual(self.beat("100.70.1.1", one).json()["name"], one["name"])

    def test_a_token_the_hub_does_not_know_makes_the_wrapper_register_again(self):
        for host in ("100.70.1.2", "127.0.0.1"):
            for route in ("heartbeat", "deregister"):
                self.assertEqual(self.post(host, f"/api/{route}/codex", token="0" * 32).status_code, 409)
        self.assertEqual(self.post("100.70.1.2", "/api/heartbeat/codex").status_code, 403)
        self.assertEqual(self.post("100.70.1.2", "/api/heartbeat/someone").status_code, 403)

    def test_closing_keeps_the_session(self):
        worker = self.worker("100.70.2.1")
        self.assertTrue(self.post("100.70.2.1", "/api/deregister/x", token=worker["token"]).json()["kept"])
        self.assertEqual(app.registry.get_open_names(), [])
        again = self.join("100.70.2.1").json()
        self.assertEqual((again["name"], app.registry.get_open_names()), (worker["name"], [worker["name"]]))

    def test_only_the_leader_or_a_person_ends_a_session(self):
        worker, other, local, leader = (*map(self.worker, ("100.70.2.1", "100.70.2.2", "127.0.0.1")), self.leader())
        name = lambda w: app.registry.resolve_token(w["token"])["name"]
        release = lambda who, target, **k: self.post("100.70.2.9", "/api/cluster/release", {"name": target}, token=who, **k).status_code
        self.assertEqual(release(other["token"], name(worker)), 403)
        ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(headers={"authorization": "Bearer " + other["token"]})))
        self.assertIn("Error", mcp_bridge.chat_cluster("set_leader", target=name(other), ctx=ctx))
        self.assertIn("Error", mcp_bridge.chat_cluster("set_leader", target=name(other)))
        self.assertIn("Error", mcp_bridge.chat_cluster("set_leader", sender=leader["name"], target=name(other)))
        self.assertEqual((app.cluster.get_leader(), release(other["token"], name(worker))), (leader["name"], 403))
        self.assertEqual(release(leader["token"], leader["name"]), 400)
        for host, target in (("100.70.2.1", worker), ("127.0.0.1", local)):
            self.assertEqual(release(leader["token"], name(target)), 200)
            self.assertEqual(self.beat(host, target).status_code, 410)          # 409 would make its wrapper join again
        self.assertEqual(self.beat("100.70.2.2", other).json()["name"], name(other))
        app.cluster.register_node("codex-old", machine="gone")
        self.assertEqual((release(leader["token"], "codex-old"), release(leader["token"], "codex-old")), (200, 404))
        self.assertEqual(release("", leader["name"], X_Session_Token="human"), 200)
        self.assertIsNone(app.cluster.get_leader())

    def test_the_leader_role_follows_a_new_name(self):
        leader = self.leader()
        ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(headers={"authorization": "Bearer " + leader["token"]})))
        self.assertIn("claude-boss", mcp_bridge.chat_claim(leader["name"], "claude-boss", ctx=ctx))
        self.assertEqual(app.cluster.get_leader(), "claude-boss")
        self.beat("100.70.2.3", leader)
        self.assertEqual([n for n in app.cluster._nodes if n.startswith("claude")], ["claude-boss"])

    def test_the_leader_hears_who_is_away(self):
        worker, leader = self.worker("100.70.3.1"), self.leader()
        self.assertNotIn("(offline)", app.cluster.leader_hint_for(leader["name"]))
        app.cluster._nodes[worker["name"]]["last_seen"] -= 3600
        self.assertIn("(offline)", app.cluster.leader_hint_for(leader["name"]))


class FileTests(unittest.TestCase):
    def test_known_machines(self):
        with tempfile.TemporaryDirectory() as folder:
            nodes = {n: {"name": n, "host": h, "remote": True, "machine": m, "last_seen": 1}
                     for n, h, m in (("codex", ONE, "one"), ("codex-2", TWO, "two"), ("codex-3", LAN, "lan"))}
            (Path(folder) / "cluster.json").write_text(json.dumps({"join_token": "a", "nodes": nodes}), "utf-8")
            store = ClusterStore(folder)                                        # file of the version before
            self.assertEqual([store.is_known_host(h) for h in (ONE, TWO, LAN, "100.70.0.9", "")], [True, True, False, False, False])
            store.follow_host("codex", TWO)                                     # the name is used from the other machine now
            self.assertEqual(store.get_node("codex")["machine"], "two")
            store.ensure_join_token("b")
            self.assertFalse(ClusterStore(folder).is_known_host(ONE))           # a new join token: shown again

    def test_tailscale_addresses(self):
        yes, no = ("100.64.0.1", "100.127.255.254", "::ffff:100.70.0.1", "fd7a:115c:a1e0::5"), \
            ("100.63.0.1", "100.128.0.1", "192.168.0.1", "::1", "fd00::1", "", "testclient", None)
        self.assertEqual([is_tailscale_address(a) for a in yes + no], [True] * len(yes) + [False] * len(no))

    def test_what_a_worker_was_told_while_it_was_away(self):
        with tempfile.TemporaryDirectory() as folder:
            import asyncio
            hours = lambda n: time.time() - n * 3600
            for keep, left in ((True, 1), (False, 0)):
                trigger = agents.AgentTrigger(SimpleNamespace(keep_sessions=keep), folder)
                asyncio.run(trigger.trigger("codex", "boss: build it"))
                asyncio.run(trigger.trigger("codex", idle=True, prompt="ask for work"))
                queue = Path(folder) / "codex_queue.jsonl"
                notes = [{**json.loads(line), "at": hours(20)} for line in queue.read_text("utf-8").splitlines()]
                queue.write_text("".join(json.dumps(n) + "\n" for n in notes), "utf-8")
                self.assertEqual(len(trigger.take_notes_for("codex")), left)

    def test_a_worker_that_was_killed_finds_its_session(self):
        with tempfile.TemporaryDirectory() as folder:
            code = ("import sys; from pathlib import Path; from wrapper import SessionFile\n"
                    "f = SessionFile(Path(sys.argv[1]), 'codex', 'hub', sys.argv[2]); print(repr(f.token)); f.save(sys.argv[3]); print('ready', flush=True)\n"
                    "import time; time.sleep(60)")
            def start(label, token):
                process = subprocess.Popen([sys.executable, "-c", code, folder, label, token], cwd=ROOT, stdout=subprocess.PIPE, text=True)
                found = process.stdout.readline().strip(); process.stdout.readline()
                return process, found
            def kill(process):
                process.kill(); process.wait(); process.stdout.close()
            one, found = start("A", "token-a"); self.assertEqual(found, "''")
            two, found = start("A", "token-b"); self.assertEqual(found, "''")       # the first one runs: not its session
            kill(one)
            three, found = start("B", "token-c"); self.assertEqual(found, "''")     # another label
            four, found = start("A", "token-a"); self.assertEqual(found, "'token-a'")
            for process in (two, three, four): kill(process)
            files = [SessionFile(Path(folder), "codex", "hub 3", None) for _ in range(3)]
            self.assertEqual(len({f._file.name for f in files}), 3)
            for f in files: f.save("t"); f._file.close()
            self.assertEqual(SessionFile(Path(folder), "codex_x", "hub 3", None).token, "")
            (Path(folder) / "worker_session_claude_1.json").mkdir()                 # not readable
            (Path(folder) / "worker_session_claude_2.json").write_bytes(b"\xff\x00{")
            odd = SessionFile(Path(folder), "claude", "hub", None)
            self.assertEqual((odd.token, odd._file is not None), ("", True))
            odd._file.close()
            other_hub = SessionFile(Path(folder), "codex", "hub 2", "A"); self.assertEqual(other_hub.token, "")
            other_hub._file.close()


if __name__ == "__main__":
    unittest.main()
