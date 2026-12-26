"""Cluster coordination — multi-machine nodes, single leader election, and shared artifacts.

Extends agentchattr so AI coding agents running on separate GPU / hardware machines
(Claude Code, Codex, Antigravity, Gemini, etc.) can:
  1. Register their machine name and hardware/GPU capabilities.
  2. Elect exactly one Leader at a time (persisted across restarts).
  3. Authenticate remote workers via a shared join token over LAN / Tailscale.
  4. Share test logs, patches, and result files with SHA-256 checksums.

Thread-safe: a single threading.Lock guards all state mutations.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import mimetypes
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any


def detect_local_ips() -> list[str]:
    """Return usable non-loopback IPv4 addresses (LAN / Tailscale) for display."""
    ips: list[str] = []
    seen: set[str] = set()

    def _add(ip: str):
        ip = ip.strip()
        if not ip or ip in seen or ip.startswith("127.") or ip.startswith("169.254."):
            return
        try:
            addr = ipaddress.ip_address(ip)
            if addr.version == 4 and not addr.is_loopback:
                seen.add(ip)
                ips.append(ip)
        except ValueError:
            pass

    # Primary outbound interface IP
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            _add(s.getsockname()[0])
    except OSError:
        pass

    # Hostname addresses (catches Tailscale / secondary NICs)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(info[4][0])
    except OSError:
        pass

    # Prefer Tailscale CGNAT (100.64.0.0/10) first so it's highlighted for remote rigs
    tailscale = ipaddress.ip_network("100.64.0.0/10")
    ips.sort(key=lambda ip: (0 if ipaddress.ip_address(ip) in tailscale else 1, ip))
    return ips


def detect_local_hardware() -> dict[str, Any]:
    """Best-effort stdlib hardware probe (CPU, OS, GPU via nvidia-smi if available)."""
    info: dict[str, Any] = {
        "machine": socket.gethostname(),
        "os": f"{platform.system()} {platform.release()}",
        "cpu_count": os.cpu_count() or 1,
        "gpu": "",
        "hardware": "",
    }
    gpus: list[str] = []
    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            )
            for line in out.splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 2 and parts[0]:
                    try:
                        vram_gb = round(int(parts[1]) / 1024, 1)
                        gpus.append(f"{parts[0]} ({vram_gb}GB)")
                    except ValueError:
                        gpus.append(parts[0])
                elif parts and parts[0]:
                    gpus.append(parts[0])
        except Exception:
            pass

    if gpus:
        info["gpu"] = ", ".join(gpus)
        info["hardware"] = f"{info['gpu']} | {info['cpu_count']}c | {info['os']}"
    else:
        info["hardware"] = f"CPU {info['cpu_count']}c | {info['os']}"
    return info


def safe_filename(raw_name: str) -> str:
    """Strip path separators and control characters from a display filename."""
    cleaned = (raw_name or "artifact").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "_", cleaned).strip()
    return cleaned or "artifact"


def storage_name(raw_name: str) -> str:
    """Generate an opaque safe filename preserving simple extensions."""
    ext = Path(safe_filename(raw_name)).suffix.lower()
    if ext and not re.fullmatch(r"\.[a-z0-9_-]{1,24}", ext):
        ext = ".bin"
    return f"{uuid.uuid4().hex}{ext}"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")


def is_safe_branch(name: str) -> bool:
    """A plain git branch name: no options, refspecs, ranges or lock suffixes."""
    if not name or not _BRANCH_RE.match(name):
        return False
    return not (".." in name or "//" in name or name.endswith((".lock", "/", ".")) or "@{" in name)


def is_tailscale_address(host: Any) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address in ipaddress.ip_network("100.64.0.0/10" if address.version == 4 else "fd7a:115c:a1e0::/48")


class ClusterStore:
    """Tracks multi-machine node metadata, elected leader, join token, and artifacts."""

    def __init__(self, data_dir: str | Path = "./data", upload_dir: str | Path = "./uploads"):
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._data_dir = Path(data_dir)
        self._upload_dir = Path(upload_dir)
        self._cluster_file = self._data_dir / "cluster.json"
        self._artifacts_file = self._data_dir / "artifacts.json"
        self._push_file = self._data_dir / "push_requests.json"
        self._nodes: dict[str, dict[str, Any]] = {}
        self._leader: str | None = None
        self._join_token: str = ""
        self._known_hosts: set[str] = set()   # Tailscale addresses that joined with the token once
        self._artifacts: list[dict[str, Any]] = []
        self._push_requests: list[dict[str, Any]] = []
        self._on_change_cbs: list = []
        self._load()

    def set_upload_dir(self, upload_dir: str | Path):
        with self._lock:
            self._upload_dir = Path(upload_dir)

    def on_change(self, cb):
        """Register a callback invoked with no args after cluster state changes."""
        self._on_change_cbs.append(cb)

    def _notify(self):
        for cb in self._on_change_cbs:
            try:
                cb()
            except Exception:
                pass

    # --- Persistence ---

    def _load(self):
        if self._cluster_file.exists():
            try:
                data = json.loads(self._cluster_file.read_text("utf-8"))
                self._nodes = data.get("nodes", {}) if isinstance(data.get("nodes"), dict) else {}
                leader = data.get("leader")
                self._leader = leader if isinstance(leader, str) and leader else None
                jt = data.get("join_token", "")
                self._join_token = jt if isinstance(jt, str) else ""
                known = data.get("known_hosts")
                if not isinstance(known, list):     # first start with this version: the machines that are in already
                    known = [n.get("host") for n in self._nodes.values() if isinstance(n, dict) and n.get("remote")]
                self._known_hosts = {h for h in known if is_tailscale_address(h)}
            except Exception:
                pass
        if self._artifacts_file.exists():
            try:
                data = json.loads(self._artifacts_file.read_text("utf-8"))
                if isinstance(data, list):
                    self._artifacts = data
            except Exception:
                pass
        if self._push_file.exists():
            try:
                data = json.loads(self._push_file.read_text("utf-8"))
                if isinstance(data, list):
                    self._push_requests = [r for r in data if isinstance(r, dict)]
            except Exception:
                pass

    def _save_cluster(self):
        with self._save_lock:
            self._write_cluster()

    def _write_cluster(self):
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            with self._lock:
                payload = {
                    "leader": self._leader,
                    "join_token": self._join_token,
                    "known_hosts": sorted(self._known_hosts),
                    "nodes": self._nodes,
                }
            tmp = self._cluster_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), "utf-8")
            tmp.replace(self._cluster_file)
        except Exception:
            pass

    def _save_artifacts(self):
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            with self._lock:
                payload = list(self._artifacts)
            tmp = self._artifacts_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), "utf-8")
            tmp.replace(self._artifacts_file)
        except Exception:
            pass

    def _save_push_requests(self):
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            with self._lock:
                payload = list(self._push_requests)
            tmp = self._push_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), "utf-8")
            tmp.replace(self._push_file)
        except Exception:
            pass

    # --- Join token ---

    def ensure_join_token(self, configured_token: str = "") -> str:
        """Use configured token if provided, else keep existing or generate one."""
        with self._lock:
            if configured_token and configured_token.strip():
                if self._join_token and self._join_token != configured_token.strip():
                    self._known_hosts.clear()       # a new token: every machine shows it once more
                self._join_token = configured_token.strip()
                changed = True
            elif not self._join_token:
                self._join_token = secrets.token_urlsafe(18)
                changed = True
            else:
                changed = False
            token = self._join_token
        if changed:
            self._save_cluster()
        return token

    def get_join_token(self) -> str:
        with self._lock:
            return self._join_token

    def verify_join_token(self, candidate: str) -> bool:
        with self._lock:
            expected = self._join_token
        if not expected or not candidate:
            return False
        return secrets.compare_digest(candidate.strip(), expected)

    def remember_host(self, host: str):
        """A machine that showed the join token does not have to show it again (is_known_host)."""
        if not is_tailscale_address(host):
            return
        with self._lock:
            if host in self._known_hosts:
                return
            self._known_hosts.add(host)
        self._save_cluster()

    def is_known_host(self, host: str) -> bool:
        """True for a Tailscale address that joined before. Tailscale ties an address to one machine's key; an address of
        the local network can pass to another machine, so those always need the join token."""
        with self._lock:
            return is_tailscale_address(host) and host in self._known_hosts

    # --- Nodes ---

    def register_node(
        self,
        agent_name: str,
        *,
        machine: str = "",
        hardware: str = "",
        gpu: str = "",
        host: str = "",
        tags: list[str] | None = None,
        remote: bool = False,
        notes: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        clean_tags = [str(t).strip()[:32] for t in (tags or []) if str(t).strip()][:12]
        with self._lock:
            existing = self._nodes.get(agent_name, {})
            node = {
                "name": agent_name,
                "machine": (machine or existing.get("machine") or "").strip()[:64],
                "hardware": (hardware or existing.get("hardware") or "").strip()[:160],
                "gpu": (gpu or existing.get("gpu") or "").strip()[:120],
                "host": (host or existing.get("host") or "").strip()[:64],
                "tags": clean_tags if tags is not None else existing.get("tags", []),
                "remote": bool(remote),
                "notes": (notes if notes else existing.get("notes", "")).strip()[:200],
                "joined_at": existing.get("joined_at", now),
                "last_seen": now,
            }
            self._nodes[agent_name] = node
            # Auto-elect first node if no leader yet? No — let user explicitly choose,
            # or clear leader only if invalid. Keep explicit selection clean.
        self._save_cluster()
        self._notify()
        return dict(node)

    def touch_node(self, agent_name: str, host: str = ""):
        changed = False
        with self._lock:
            node = self._nodes.get(agent_name)
            if node:
                node["last_seen"] = time.time()
                if host and not node.get("host"):
                    node["host"] = host[:64]
                    changed = True
        if changed:
            self._save_cluster()

    def follow_host(self, agent_name: str, host: str):
        """Keep the machine shown for a session true: when a name comes to be used from another address, it takes the
        description of that machine from the last session that connected from there."""
        with self._lock:
            node = self._nodes.get(agent_name)
            if not host or (node and node.get("host") == host):
                return
            same = [n for k, n in self._nodes.items() if k != agent_name and n.get("host") == host]
            if not same:
                return
            source = max(same, key=lambda n: n.get("last_seen", 0))
            self._nodes[agent_name] = {**source, "name": agent_name, "last_seen": time.time()}
        self._save_cluster()
        self._notify()

    def rename_node(self, old_name: str, new_name: str):
        changed = False
        with self._lock:
            if old_name in self._nodes:
                node = self._nodes.pop(old_name)
                node["name"] = new_name
                self._nodes[new_name] = node
                changed = True
            if self._leader == old_name:
                self._leader = new_name
                changed = True
        if changed:
            self._save_cluster()
            self._notify()

    def remove_node(self, agent_name: str, *, clear_leader: bool = False):
        changed = False
        was_leader = False
        with self._lock:
            if agent_name in self._nodes:
                del self._nodes[agent_name]
                changed = True
            if self._leader == agent_name:
                was_leader = True
                if clear_leader:
                    self._leader = None
                    changed = True
        if changed:
            self._save_cluster()
            self._notify()
        return was_leader

    def get_node(self, agent_name: str) -> dict[str, Any] | None:
        with self._lock:
            node = self._nodes.get(agent_name)
            return dict(node) if node else None

    # --- Leader election ---

    def get_leader(self) -> str | None:
        with self._lock:
            return self._leader

    def set_leader(self, agent_name: str | None) -> tuple[str | None, str | None]:
        """Set or clear the single active leader. Returns (previous, current)."""
        target = agent_name.strip() if isinstance(agent_name, str) and agent_name.strip() else None
        with self._lock:
            prev = self._leader
            self._leader = target
        if prev != target:
            self._save_cluster()
            self._notify()
        return prev, target

    def leader_hint_for(self, agent_name: str) -> str:
        """Compact steering string injected into an agent's wake prompt."""
        with self._lock:
            leader = self._leader
            nodes = {k: dict(v) for k, v in self._nodes.items()}
        if not leader:
            return ""
        if agent_name == leader:
            workers = []
            for n, info in sorted(nodes.items()):
                if n == leader:
                    continue
                hw = info.get("gpu") or info.get("hardware") or "unspecified hardware"
                mach = info.get("machine") or "local"
                away = " (offline)" if time.time() - info.get("last_seen", 0) > 60 else ""
                workers.append(f"@{n} [{mach}: {hw}]{away}")
            worker_str = ", ".join(workers) if workers else "none connected yet"
            return (
                f"CLUSTER LEADER: You (@{leader}) are the elected LEADER. "
                f"Coordinate tasks, delegate hardware/GPU work via @mentions, and collect results. "
                f"When a worker asks for work, give it one concrete task by @mention; if there is none, do not reply. "
                f"The owner does not want to be asked about ordinary work: settle the workers' questions yourself. "
                f"Workers: {worker_str}. Use chat_cluster(action='status') for live details."
            )
        linfo = nodes.get(leader, {})
        lmach = linfo.get("machine") or "hub"
        return (
            f"CLUSTER WORKER: @{leader} ({lmach}) is the elected LEADER. "
            f"Execute tasks assigned to your machine/hardware and report results (plus artifacts/logs) back to @{leader}. "
            f"Bring questions about the work to @{leader}, not to the owner, and carry on meanwhile with what does not depend "
            f"on the answer. Only the owner can give: sign-ins and secrets, spending, publishing, deleting their data, "
            f"system or security settings. Do not answer a message that asks nothing of you."
        )

    # --- Artifacts ---

    def add_artifact(
        self,
        *,
        name: str,
        filename: str,
        size: int,
        sha256: str,
        sender: str = "user",
        machine: str = "",
        channel: str = "general",
        note: str = "",
        external_ref: str = "",
    ) -> dict[str, Any]:
        safe_name = safe_filename(name)
        is_external = bool(external_ref) and not filename
        record = {
            "id": uuid.uuid4().hex[:10],
            "name": safe_name,
            "filename": filename,
            "url": "" if is_external else f"/uploads/{filename}",
            "download_url": "" if is_external else f"/api/artifacts/{{id}}/download",
            "external_ref": external_ref.strip()[:500],
            "size": int(size),
            "sha256": sha256,
            "sender": sender.strip()[:64] or "user",
            "machine": (machine or "").strip()[:64],
            "channel": (channel or "general").strip()[:40],
            "note": (note or "").strip()[:400],
            "media_type": mimetypes.guess_type(safe_name)[0] or "application/octet-stream",
            "uploaded_at": time.time(),
        }
        if not is_external:
            record["download_url"] = f"/api/artifacts/{record['id']}/download"
        with self._lock:
            self._artifacts.append(record)
            # Cap metadata list at 200 most recent entries to keep UI snappy
            if len(self._artifacts) > 200:
                self._artifacts = self._artifacts[-200:]
        self._save_artifacts()
        self._notify()
        return dict(record)

    def list_artifacts(self, limit: int = 50, channel: str = "") -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._artifacts)
        if channel:
            items = [a for a in items if a.get("channel") == channel]
        items.reverse()
        return [dict(a) for a in items[:max(1, min(limit, 200))]]

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        with self._lock:
            for a in self._artifacts:
                if a.get("id") == artifact_id:
                    return dict(a)
        return None

    # --- Push requests (patch relay: workers commit locally, the Leader pushes) ---

    def add_push_request(
        self,
        *,
        artifact_id: str,
        sender: str,
        branch: str,
        machine: str = "",
        repo: str = "",
        base: str = "",
        note: str = "",
        commits: list[str] | None = None,
        channel: str = "general",
    ) -> dict[str, Any]:
        branch = (branch or "").strip()
        if not is_safe_branch(branch):
            raise ValueError(f"invalid branch name: {branch!r}")
        if not self.get_artifact(artifact_id):
            raise ValueError(f"unknown artifact: {artifact_id}")
        clean_commits = [str(c).strip()[:200] for c in (commits or []) if str(c).strip()][:50]
        record = {
            "id": uuid.uuid4().hex[:10],
            "artifact_id": artifact_id,
            "sender": (sender or "user").strip()[:64],
            "machine": (machine or "").strip()[:64],
            "repo": (repo or "").strip()[:80],
            "branch": branch,
            "base": (base or "").strip()[:80],
            "note": (note or "").strip()[:400],
            "commits": clean_commits,
            "channel": (channel or "general").strip()[:40] or "general",
            "status": "pending",
            "created_at": time.time(),
            "decided_by": "",
            "decided_at": 0,
            "applied_by": "",
            "result": "",
            "pushed_commit": "",
            "finished_at": 0,
        }
        with self._lock:
            self._push_requests.append(record)
            if len(self._push_requests) > 200:
                self._push_requests = self._push_requests[-200:]
        self._save_push_requests()
        self._notify()
        return dict(record)

    def get_push_request(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            for r in self._push_requests:
                if r.get("id") == request_id:
                    return dict(r)
        return None

    def list_push_requests(self, limit: int = 50, status: str = "") -> list[dict[str, Any]]:
        with self._lock:
            items = [dict(r) for r in self._push_requests]
        if status:
            items = [r for r in items if r.get("status") == status]
        items.reverse()
        return items[:max(1, min(limit, 200))]

    def _transition(self, request_id: str, allowed_from: tuple[str, ...], **updates) -> dict[str, Any]:
        """Atomically move a push request between states. Raises ValueError on a bad move."""
        with self._lock:
            for r in self._push_requests:
                if r.get("id") == request_id:
                    if r.get("status") not in allowed_from:
                        raise ValueError(
                            f"push request {request_id} is {r.get('status')}, expected {' or '.join(allowed_from)}"
                        )
                    r.update(updates)
                    result = dict(r)
                    break
            else:
                raise KeyError(request_id)
        self._save_push_requests()
        self._notify()
        return result

    def decide_push_request(self, request_id: str, *, approve: bool, by: str, reason: str = "") -> dict[str, Any]:
        return self._transition(
            request_id,
            ("pending",),
            status="approved" if approve else "rejected",
            decided_by=(by or "user").strip()[:64],
            decided_at=time.time(),
            result="" if approve else (reason or "").strip()[:400],
        )

    def claim_push_request(self, request_id: str, *, leader: str) -> dict[str, Any]:
        """Only the current Leader may take an approved request; it can be taken once."""
        if not leader or leader != self.get_leader():
            raise PermissionError("only the current Leader can apply push requests")
        return self._transition(request_id, ("approved",), status="applying", applied_by=leader)

    def finish_push_request(
        self, request_id: str, *, leader: str, ok: bool, message: str = "", commit: str = ""
    ) -> dict[str, Any]:
        current = self.get_push_request(request_id)
        if not current:
            raise KeyError(request_id)
        if current.get("applied_by") != leader:
            raise PermissionError("only the agent that claimed this request can report its result")
        return self._transition(
            request_id,
            ("applying",),
            status="pushed" if ok else "failed",
            result=(message or "").strip()[:1000],
            pushed_commit=(commit or "").strip()[:64],
            finished_at=time.time(),
        )

    def snapshot(
        self,
        *,
        registry=None,
        online_checker=None,
        active_checker=None,
        roles_getter=None,
        include_join_token: bool = False,
        server_port: int = 8300,
    ) -> dict[str, Any]:
        """Build JSON-serializable cluster snapshot for REST API and WebSocket."""
        with self._lock:
            leader = self._leader
            nodes_copy = {k: dict(v) for k, v in self._nodes.items()}
            artifacts = [dict(a) for a in reversed(self._artifacts[-30:])]
            push_requests = [dict(r) for r in reversed(self._push_requests[-30:])]
            join_token = self._join_token

        all_instances = registry.get_all() if registry else {}
        names = sorted(set(nodes_copy.keys()) | set(all_instances.keys()))
        nodes_list: list[dict[str, Any]] = []
        for name in names:
            inst = all_instances.get(name, {})
            meta = nodes_copy.get(name, {})
            nodes_list.append({
                "name": name,
                "label": inst.get("label", name),
                "color": inst.get("color", "#888"),
                "base": inst.get("base", name.split("-")[0]),
                "online": bool(online_checker(name)) if online_checker else False,
                "busy": bool(active_checker(name)) if active_checker else False,
                "role": roles_getter(name) if roles_getter else "",
                "is_leader": name == leader,
                "machine": meta.get("machine", ""),
                "gpu": meta.get("gpu", ""),
                "hardware": meta.get("hardware", ""),
                "host": meta.get("host", ""),
                "tags": meta.get("tags", []),
                "remote": bool(meta.get("remote", False)),
                "notes": meta.get("notes", ""),
                "last_seen": meta.get("last_seen", 0),
                "registered": name in all_instances,
            })

        # Leader first, then online, then alphabetical
        nodes_list.sort(key=lambda n: (0 if n["is_leader"] else 1, 0 if n["online"] else 1, n["name"]))

        ips = detect_local_ips()
        data: dict[str, Any] = {
            "leader": leader,
            "nodes": nodes_list,
            "artifacts": artifacts,
            "push_requests": push_requests,
            "lan_urls": [f"http://{ip}:{server_port}" for ip in ips],
            "local_url": f"http://127.0.0.1:{server_port}",
        }
        if include_join_token:
            data["join_token"] = join_token
        return data
