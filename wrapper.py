"""Agent wrapper - runs the real interactive CLI with auto-trigger on @mentions.

Usage:
    python wrapper.py claude
    python wrapper.py codex
    python wrapper.py gemini
    python wrapper.py kimi
    python wrapper.py qwen

Cross-platform:
  - Windows: injects keystrokes via Win32 WriteConsoleInput (wrapper_windows.py)
  - Mac/Linux: injects keystrokes via tmux send-keys (wrapper_unix.py)

How it works:
  1. Starts the agent CLI in an interactive terminal.
  2. Watches the queue file in the background for @mentions from the chat room.
  3. When triggered, injects "use mcp to read #channel - you're mentioned, take appropriate action and respond".
  4. The agent picks up the prompt as if the user typed it.
"""

import json
import os
import re
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path

from agents import move_notes, take_notes

ROOT = Path(__file__).parent

SERVER_NAME = "agentchattr"

# Seconds before the first prompt is typed. Anything typed while the CLI is still starting is lost.
CLI_START_TIME = 10


# ---------------------------------------------------------------------------
# Per-instance provider config
# ---------------------------------------------------------------------------

def _write_json_mcp_settings(config_file: Path, url: str, transport: str = "http",
                              *, token: str = "", http_key: str = "httpUrl") -> Path:
    """Write/merge a settings-style JSON file with nested mcpServers config.

    Preserves existing servers in the file — only updates the agentchattr entry.

    Gemini CLI 0.32+ expects:
      - "httpUrl" key (not "url") for streamable-http transport
      - "url" key for SSE transport
      - "trust": true to skip per-call approval prompts

    `http_key` controls which JSON key names the HTTP transport URL. Defaults
    to "httpUrl" (Gemini/Qwen). Providers like CodeBuddy that follow the
    standard MCP shape should set `mcp_http_key = "url"` in their config.
    Only affects settings_file / env injector modes (not the Claude flag
    writer or Kilo env_content writer).
    """
    config_file.parent.mkdir(parents=True, exist_ok=True)
    existing: dict = {}
    if config_file.exists():
        try:
            existing = json.loads(config_file.read_text("utf-8"))
        except Exception:
            pass
    servers = existing.get("mcpServers", {})
    # Default: Gemini-style "httpUrl" for HTTP. Override with http_key="url"
    # for providers that follow the standard MCP shape (e.g. CodeBuddy).
    if transport in ("http", "streamable-http"):
        entry: dict = {"type": "http", http_key: url, "trust": True}
    else:
        entry = {"type": transport, "url": url, "trust": True}
    if token:
        entry["headers"] = {"Authorization": f"Bearer {token}"}
    servers[SERVER_NAME] = entry
    existing["mcpServers"] = servers

    # Enable folder trust so ~/.gemini/trustedFolders.json is respected
    security = existing.get("security", {})
    folder_trust = security.get("folderTrust", {})
    folder_trust["enabled"] = True
    security["folderTrust"] = folder_trust
    existing["security"] = security

    config_file.write_text(json.dumps(existing, indent=2) + "\n", "utf-8")
    return config_file


def _read_project_mcp_servers(project_dir: Path) -> dict:
    """Read existing MCP servers from the project's .mcp.json."""
    mcp_file = project_dir / ".mcp.json"
    if mcp_file.exists():
        try:
            data = json.loads(mcp_file.read_text("utf-8"))
            servers = data.get("mcpServers", {})
            # Remove agentchattr — we'll add our own authenticated version
            servers.pop(SERVER_NAME, None)
            return servers
        except Exception:
            pass
    return {}


def _write_claude_mcp_config(
    config_file: Path,
    url: str,
    *,
    token: str = "",
    project_servers: dict | None = None,
) -> Path:
    """Write a Claude Code --mcp-config file with bearer auth.

    Includes all project MCP servers (unity-mcp etc.) so --strict-mcp-config
    can be used without losing other servers."""
    config_file.parent.mkdir(parents=True, exist_ok=True)

    # Start with other project servers (e.g. unity-mcp)
    servers = dict(project_servers or {})

    # Add agentchattr with bearer token for direct server auth
    entry: dict = {"type": "http", "url": url}
    if token:
        entry["headers"] = {"Authorization": f"Bearer {token}"}
    servers[SERVER_NAME] = entry

    payload = {"mcpServers": servers}
    config_file.write_text(json.dumps(payload, indent=2) + "\n", "utf-8")
    return config_file


# ---------------------------------------------------------------------------
# Built-in provider defaults (applied when agent config has no mcp_inject)
# ---------------------------------------------------------------------------

_BUILTIN_DEFAULTS: dict[str, dict] = {
    "claude": {
        "mcp_inject": "flag",
        "mcp_flag": "--mcp-config",
        "mcp_transport": "http",
        "mcp_merge_project": True,  # include unity-mcp etc.
    },
    "gemini": {
        "mcp_inject": "env",
        "mcp_env_var": "GEMINI_CLI_SYSTEM_SETTINGS_PATH",
        "mcp_transport": "http",  # streamable-http; SSE has blocking issues in Gemini 0.32.x
        "mcp_merge_project": True,
    },
    "codex": {
        "mcp_inject": "proxy_flag",
        "mcp_proxy_flag_template": '-c mcp_servers.{server}.url="{url}"',
        # mcp_merge_project disabled — Codex reads .mcp.json natively,
        # and duplicate detection is name-based only (e.g. unityMCP vs unity-mcp)
    },
    "kimi": {
        "mcp_inject": "flag",
        "mcp_flag": "--mcp-config-file",
        "mcp_transport": "http",
        "mcp_merge_project": True,
    },
    "kilo": {
        "mcp_inject": "env_content",
        "mcp_env_var": "KILO_CONFIG_CONTENT",
        "mcp_transport": "http",
    },
}

_VALID_INJECT_MODES = {"settings_file", "env", "flag", "proxy_flag", "env_content"}


def _provider_from_command(command: object) -> str:
    """Return a built-in provider for an exact configured executable name.

    Named agent identities (for example ``claude2``) are independent of
    the CLI they launch.  Resolve only exact known executable basenames; do
    not guess from prefixes or arbitrary command text.
    """
    if not isinstance(command, str):
        return ""
    executable = command.strip().replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if executable.endswith(suffix):
            executable = executable[:-len(suffix)]
            break
    return executable if executable in _BUILTIN_DEFAULTS else ""


def _resolve_mcp_inject(agent: str, agent_cfg: dict) -> dict:
    """Resolve MCP injection config: explicit config > provider defaults > none."""
    if agent_cfg.get("mcp_inject"):
        return dict(agent_cfg)
    provider = agent
    if provider not in _BUILTIN_DEFAULTS:
        provider = _provider_from_command(agent_cfg.get("command", ""))
    if provider:
        merged = dict(_BUILTIN_DEFAULTS[provider])
        merged.update({k: v for k, v in agent_cfg.items() if k.startswith("mcp_")})
        return merged
    return {}


_AGENT_OVERRIDE_PREFIX = "AGENTCHATTR_AGENT_"
_AGENT_OVERRIDE_ALLOWED = {"cwd", "mcp_settings_path"}


def _apply_agent_env_overrides(agent_cfg: dict, environ) -> dict:
    """Overlay AGENTCHATTR_AGENT_<KEY> env vars onto one agent's config.

    Lets a per-project launcher scope a wrapper to one repo without editing the
    shared config.toml. Restricted to a whitelist so a committed project env
    file cannot redirect security-sensitive keys such as `command` or
    `mcp_inject`; empty values are ignored. Updates and returns `agent_cfg`.
    """
    for env_key, env_val in environ.items():
        if not env_key.startswith(_AGENT_OVERRIDE_PREFIX) or not env_val:
            continue
        cfg_key = env_key[len(_AGENT_OVERRIDE_PREFIX):].lower()
        if cfg_key in _AGENT_OVERRIDE_ALLOWED:
            agent_cfg[cfg_key] = env_val
    return agent_cfg


def _build_tmux_session_name(assigned_name: str, repo_slug: str) -> str:
    """tmux session name, repo-qualified when a repo slug is supplied.

    Each repo's server issues its own slot counter starting at 1, so the first
    wrapper for an agent in ANY repo asks for `agentchattr-<agent>`. Since
    wrapper_unix kills a pre-existing session of that name before creating its
    own, two repos evict each other. An opt-in slug keeps them distinct; unset,
    empty or whitespace-only leaves the name exactly as it was.
    """
    # tmux changes "." and ":" in session names, so we would never find ours again.
    slug = re.sub(r"[^\w-]+", "-", (repo_slug or "").strip())
    if slug:
        return f"agentchattr-{slug}-{assigned_name}"
    return f"agentchattr-{assigned_name}"


def _get_server_url(mcp_cfg: dict, transport: str) -> str:
    """Build the MCP server URL for the given transport (supports remote hub host)."""
    host = mcp_cfg.get("host") or "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if transport == "sse":
        if mcp_cfg.get("sse_url"):
            return str(mcp_cfg["sse_url"])
        port = mcp_cfg.get("sse_port", 8201)
        return f"http://{host}:{port}/sse"
    if mcp_cfg.get("http_url"):
        return str(mcp_cfg["http_url"])
    port = mcp_cfg.get("http_port", 8200)
    return f"http://{host}:{port}/mcp"


def _normalize_hub_url(raw: str | None, default_port: int) -> tuple[str, str, bool]:
    """Return (hub_base_url, hub_host, is_remote)."""
    from urllib.parse import urlsplit
    if not raw or not raw.strip():
        return f"http://127.0.0.1:{default_port}", "127.0.0.1", False
    val = raw.strip().rstrip("/")
    if not val.startswith(("http://", "https://")):
        val = f"http://{val}"
    parts = urlsplit(val)
    host = parts.hostname or "127.0.0.1"
    is_remote = host not in ("127.0.0.1", "localhost", "::1")
    return val, host, is_remote


def _apply_mcp_inject(
    inject_cfg: dict,
    instance_name: str,
    data_dir: Path,
    proxy_url: str | None,
    *,
    token: str = "",
    mcp_cfg: dict | None = None,
    project_dir: Path | None = None,
) -> tuple[list[str], dict[str, str], Path | None]:
    """Apply MCP config injection based on the resolved inject config.

    Returns (extra_launch_args, inject_env, settings_path_or_None).
    settings_path is stored so re-registration can rewrite it.
    """
    mode = inject_cfg.get("mcp_inject")
    if not mode:
        return [], {}, None

    launch_args: list[str] = []
    inject_env: dict[str, str] = {}
    settings_path: Path | None = None
    config_dir = data_dir / "provider-config"
    transport = inject_cfg.get("mcp_transport", "http")
    server_url = _get_server_url(mcp_cfg or {}, transport)

    http_key = inject_cfg.get("mcp_http_key", "httpUrl")

    if mode == "settings_file":
        # Write a settings JSON file at a user-specified path (e.g. .qwen/settings.json,
        # or ~/.codebuddy/.mcp.json for user-scope configs).
        raw_path = inject_cfg.get("mcp_settings_path", "")
        if not raw_path:
            raise ValueError(f"mcp_inject = 'settings_file' requires mcp_settings_path")
        # Expand ~ to user home (e.g. ~/.codebuddy/.mcp.json), then resolve
        # relative paths against project_dir/CWD as before.
        target = Path(raw_path).expanduser()
        if not target.is_absolute():
            base = Path(project_dir) if project_dir else Path.cwd()
            target = base / target
        settings_path = _write_json_mcp_settings(target, server_url,
                                                  transport=transport, token=token,
                                                  http_key=http_key)
        # Optionally set an env var pointing to the settings file
        env_var = inject_cfg.get("mcp_env_var")
        if env_var:
            inject_env[env_var] = str(settings_path)

    elif mode == "env":
        # Write a settings file in provider-config dir, expose via env var
        env_var = inject_cfg.get("mcp_env_var")
        if not env_var:
            raise ValueError(f"mcp_inject = 'env' requires mcp_env_var")
        settings_path = _write_json_mcp_settings(
            config_dir / f"{instance_name}-settings.json",
            server_url, transport=transport, token=token, http_key=http_key,
        )
        # Merge project .mcp.json servers into the settings file
        merge_project = inject_cfg.get("mcp_merge_project", False)
        if merge_project and project_dir and settings_path:
            project_servers = _read_project_mcp_servers(project_dir)
            if project_servers:
                try:
                    data = json.loads(settings_path.read_text("utf-8"))
                    servers = data.get("mcpServers", {})
                    for name, cfg in project_servers.items():
                        if name not in servers:
                            # Normalize url key for providers that expect "httpUrl"
                            # (Gemini/Qwen). For standard-MCP providers with
                            # http_key="url", leave existing "url" entries as-is.
                            entry = dict(cfg)
                            srv_type = entry.get("type", "http")
                            if srv_type in ("http", "streamable-http") and http_key != "url":
                                if "url" in entry and http_key not in entry:
                                    entry[http_key] = entry.pop("url")
                            entry.setdefault("trust", True)
                            servers[name] = entry
                    data["mcpServers"] = servers
                    settings_path.write_text(json.dumps(data, indent=2) + "\n", "utf-8")
                except Exception:
                    pass
        inject_env[env_var] = str(settings_path)

    elif mode == "flag":
        # Write a config file, pass it as a CLI flag
        flag = inject_cfg.get("mcp_flag", "--mcp-config")
        merge_project = inject_cfg.get("mcp_merge_project", False)
        project_servers = _read_project_mcp_servers(project_dir) if (merge_project and project_dir) else {}
        settings_path = _write_claude_mcp_config(
            config_dir / f"{instance_name}-mcp.json",
            server_url, token=token, project_servers=project_servers,
        )
        launch_args = [flag, str(settings_path)]

    elif mode == "env_content":
        # Build JSON config content and set it as an env var directly (no file written).
        # Used by Kilo CLI which reads KILO_CONFIG_CONTENT at startup.
        env_var = inject_cfg.get("mcp_env_var")
        if not env_var:
            raise ValueError("mcp_inject = 'env_content' requires mcp_env_var")
        entry: dict = {"type": "remote", "url": server_url, "enabled": True}
        if token:
            entry["headers"] = {"Authorization": f"Bearer {token}"}
        payload = {"mcp": {SERVER_NAME: entry}}
        inject_env[env_var] = json.dumps(payload)

    elif mode == "proxy_flag":
        # Pass the proxy URL as CLI flags (e.g. codex -c ...)
        template = inject_cfg.get("mcp_proxy_flag_template",
                                  '-c mcp_servers.{server}.url="{url}"')
        expanded = template.format(server=SERVER_NAME, url=proxy_url or "")
        launch_args = expanded.split()

    return launch_args, inject_env, settings_path


def _ensure_gemini_folder_trusted(project_dir: Path) -> None:
    """Add project_dir as TRUST_FOLDER in ~/.gemini/trustedFolders.json.

    Gemini CLI blocks ALL MCPs (including system-settings ones) for untrusted
    folders. A more-specific TRUST_FOLDER entry overrides any parent-level
    DO_NOT_TRUST rule, so we always write the exact cwd we're launching in.
    Respects GEMINI_CLI_TRUSTED_FOLDERS_PATH env override if set.
    """
    trusted_path_env = os.environ.get("GEMINI_CLI_TRUSTED_FOLDERS_PATH", "")
    if trusted_path_env:
        trusted_file = Path(trusted_path_env)
    else:
        trusted_file = Path.home() / ".gemini" / "trustedFolders.json"

    try:
        data: dict = {}
        if trusted_file.exists():
            try:
                data = json.loads(trusted_file.read_text("utf-8"))
            except Exception:
                data = {}

        folder_key = str(project_dir)
        if data.get(folder_key) == "TRUST_FOLDER":
            return  # already trusted — nothing to do

        data[folder_key] = "TRUST_FOLDER"
        trusted_file.parent.mkdir(parents=True, exist_ok=True)
        trusted_file.write_text(json.dumps(data, indent=2) + "\n", "utf-8")
        print(f"  Trusted folder for Gemini MCPs: {folder_key}")
    except Exception as exc:
        print(f"  Warning: could not update Gemini trusted folders: {exc}")


def _build_provider_launch(
    agent: str,
    agent_cfg: dict,
    instance_name: str,
    data_dir: Path,
    proxy_url: str | None,
    extra_args: list[str],
    env: dict[str, str],
    *,
    token: str = "",
    mcp_cfg: dict | None = None,
    project_dir: Path | None = None,
) -> tuple[list[str], dict[str, str], dict[str, str], Path | None]:
    """Return provider-specific launch args/env/inject_env/settings_path.

    inject_env: env vars that must propagate INTO the agent process.  On
    Mac/Linux these are prefixed onto the tmux command via ``env VAR=val``
    because subprocess.run(env=...) only affects the tmux client binary.
    On Windows they are simply merged into the Popen env dict.
    """
    inject_cfg = _resolve_mcp_inject(agent, agent_cfg)
    mcp_args, inject_env, settings_path = _apply_mcp_inject(
        inject_cfg, instance_name, data_dir, proxy_url,
        token=token, mcp_cfg=mcp_cfg, project_dir=project_dir,
    )

    cfg_args = agent_cfg.get("args", [])
    if not isinstance(cfg_args, list) or not all(isinstance(a, str) for a in cfg_args):
        raise ValueError(f"[agents.{agent}] args must be a list of strings")
    launch_args = [*mcp_args, *cfg_args, *extra_args]
    launch_env = dict(env)

    return launch_args, launch_env, inject_env, settings_path


def _register_instance(
    server_url: str | int,
    base: str,
    label: str | None = None,
    *,
    join_token: str = "",
    node_meta: dict | None = None,
    role: str = "",
    session_token: str = "",
    launch: str = "",
) -> dict:
    """session_token: of this machine's worker that ended without closing (SessionFile); the hub goes on with that session.
    launch: one id per start of the wrapper, so that a repeated request does not make a second session."""
    import urllib.request

    base_url = f"http://127.0.0.1:{server_url}" if isinstance(server_url, int) else str(server_url).rstrip("/")
    payload: dict = {"base": base, "label": label, "launch": launch}
    if node_meta:
        payload.update(node_meta)
    if role:
        payload["role"] = role
    reg_body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if join_token:
        headers["X-Join-Token"] = join_token
    if session_token:
        headers["Authorization"] = f"Bearer {session_token}"
    reg_req = urllib.request.Request(
        f"{base_url}/api/register",
        method="POST",
        data=reg_body,
        headers=headers,
    )
    with urllib.request.urlopen(reg_req, timeout=8) as reg_resp:
        return json.loads(reg_resp.read())


class SessionFile:
    """Remembers a worker's session, so that a worker whose window was closed or that crashed goes on under its name when it
    is started again. The running worker holds a lock on the file, which the system frees however the worker ends."""

    def __init__(self, folder: Path, agent: str, hub_url: str, label: str | None):
        self.agent, self.hub, self.label, self.token, self._file = agent, hub_url, label or "", "", None
        paths = [folder / f"worker_session_{agent}_{n}.json" for n in range(1, 200)]
        for path in sorted(paths, key=lambda p: not p.exists()):    # sessions there are first, then new files
            try:
                if self._try(path):
                    return
            except OSError:
                pass    # another program's file, or no right to it

    def _try(self, path: Path) -> bool:
        """Take the file if no running worker holds it and it is this worker's, or new."""
        if path.exists():
            with open(path, encoding="utf-8", errors="replace") as file:
                if not self._is_ours(self._read(file)):
                    return False
        file = open(path, "a+", encoding="utf-8", errors="replace")
        data = self._read(file) if self._lock(file) else None
        if data is None or (data and not self._is_ours(data)):      # taken in the meantime
            file.close()
            return False
        self._file, self.token = file, data.get("token", "")
        return True

    def _is_ours(self, data: dict) -> bool:
        return (data.get("agent"), data.get("hub"), data.get("label")) == (self.agent, self.hub, self.label)

    @staticmethod
    def _read(file) -> dict:
        try:
            file.seek(0)
            data = json.loads(file.read())
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    @staticmethod
    def _lock(file) -> bool:
        try:
            if sys.platform == "win32":
                import msvcrt
                file.seek(1 << 20)      # a byte past the text: others can still read it
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def save(self, token: str):
        if self._file is None:
            return
        try:
            self._file.seek(0)
            self._file.truncate()
            self._file.write(json.dumps({"agent": self.agent, "hub": self.hub, "label": self.label, "token": token}))
            self._file.flush()
        except OSError:
            pass


def _register_when_hub_is_up(register_fn, *, wait: bool, sleep=time.sleep) -> dict:
    """Register, waiting for a remote hub that is not reachable yet (still booting, network down).

    A refusal such as a wrong join token is final: retrying would never help.
    """
    import urllib.error
    delay = 2
    while True:
        try:
            return register_fn()
        except urllib.error.HTTPError as exc:
            if not wait or exc.code < 500:
                raise
            reason = exc
        except (OSError, ValueError) as exc:  # URLError and timeouts are OSErrors
            if not wait:
                raise
            reason = exc
        print(f"  Hub not reachable ({reason}). Trying again in {delay}s... (Ctrl+C to stop)")
        sleep(delay)
        delay = min(delay * 2, 30)


# An agent sitting at one of these is quiet but not idle. Text typed now, with Enter
# after it, could answer the question.
_WAITING_RE = re.compile(
    r"do you want to|would you like to|do you trust|allow (this|once|always|command|execution)|"
    r"esc to cancel|enter to (confirm|select|submit)|waiting for (confirmation|approval)|"
    r"[\[(]y(es)?/no?[\])]|[❯›>]\s*1[.)]",
    re.IGNORECASE,
)


def _can_take_checkin(screen: str | None) -> bool:
    """False if the terminal shows a question, or cannot be read at all."""
    if not screen or not screen.strip():
        return False
    lines = [line for line in screen.splitlines() if line.strip()]
    return not _WAITING_RE.search("\n".join(lines[-25:]))


def _auth_headers(token: str, *, include_json: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if include_json:
        headers["Content-Type"] = "application/json"
    return headers


# ---------------------------------------------------------------------------
# Queue watcher
# ---------------------------------------------------------------------------

def _notify_recovery(data_dir: Path, agent_name: str):
    """Write a flag file that the server picks up and broadcasts as a system message."""
    try:
        flag = data_dir / f"{agent_name}_recovered"
        flag.write_text(agent_name, "utf-8")
    except Exception:
        pass


_IDENTITY_HINT = (
    " (If this is a multi-instance session, reclaim your previous identity from "
    "your context window, NOT from the chat history before responding. If you "
    "didn't have one, tell the user to give you a name by clicking your status "
    "pill at the top.)"
)


def _fetch_role(server_url: str | int, agent_name: str) -> str:
    """Fetch this agent's role from the server status endpoint."""
    try:
        import urllib.request
        base_url = f"http://127.0.0.1:{server_url}" if isinstance(server_url, int) else str(server_url).rstrip("/")
        req = urllib.request.Request(f"{base_url}/api/roles")
        with urllib.request.urlopen(req, timeout=3) as resp:
            roles = json.loads(resp.read())
        return roles.get(agent_name, "")
    except Exception:
        return ""


def _fetch_active_rules(server_url: str | int, token: str = "") -> dict | None:
    """Fetch active rules from the server."""
    try:
        import urllib.request
        base_url = f"http://127.0.0.1:{server_url}" if isinstance(server_url, int) else str(server_url).rstrip("/")
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        req = urllib.request.Request(f"{base_url}/api/rules/active", headers=headers)
        with urllib.request.urlopen(req, timeout=3) as resp:
            return json.loads(resp.read())
    except Exception:
        return None


def _report_rule_sync(server_url: str | int, agent_name: str, epoch: int, token: str = ""):
    """Report that this agent has seen rules at the given epoch."""
    try:
        import urllib.request
        base_url = f"http://127.0.0.1:{server_url}" if isinstance(server_url, int) else str(server_url).rstrip("/")
        body = json.dumps({"epoch": epoch}).encode()
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            f"{base_url}/api/rules/agent_sync/{agent_name}",
            method="POST",
            data=body,
            headers=headers,
        )
        urllib.request.urlopen(req, timeout=3)
    except Exception:
        pass


def _fetch_remote_triggers(hub_url: str, agent_name: str, token: str) -> tuple[list[dict], str]:
    """Poll the hub for queued @mention triggers when running on a separate machine."""
    try:
        import urllib.request
        req = urllib.request.Request(
            f"{hub_url.rstrip('/')}/api/triggers/{agent_name}",
            headers=_auth_headers(token),
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        return data.get("notes", []) or [], str(data.get("leader_hint", "") or "")
    except Exception:
        return [], ""


def _fetch_cluster_leader_hint(hub_url: str, agent_name: str, token: str) -> str:
    """Best-effort Leader/Worker hint for local wrappers too."""
    try:
        import urllib.request
        req = urllib.request.Request(
            f"{hub_url.rstrip('/')}/api/cluster",
            headers=_auth_headers(token),
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            snap = json.loads(resp.read())
        leader = snap.get("leader")
        if not leader:
            return ""
        if agent_name == leader:
            workers = [
                f"@{n['name']} [{n.get('machine') or 'local'}: {n.get('gpu') or n.get('hardware') or 'hw?'}]"
                for n in snap.get("nodes", []) if n.get("name") != leader
            ]
            wstr = ", ".join(workers) if workers else "none yet"
            return (f"CLUSTER LEADER: You (@{leader}) are the elected LEADER. "
                    f"Delegate work via @mentions and collect results. When a worker asks for work, give it one "
                    f"concrete task by @mention; if there is none, do not reply. Workers: {wstr}.")
        linfo = next((n for n in snap.get("nodes", []) if n.get("name") == leader), {})
        return (f"CLUSTER WORKER: @{leader} ({linfo.get('machine') or 'hub'}) is the elected LEADER. "
                f"Run tasks for your machine/hardware and report results back to @{leader}.")
    except Exception:
        return ""


def _prompts_for(notes: list[dict]) -> list[tuple[str, bool]]:
    """(text, raw) to type for these notes. All the places to read go into one prompt."""
    prompts, places = [], []
    read_at = 0
    for note in notes:
        custom = note.get("prompt")
        if isinstance(custom, str) and custom.strip():
            prompt = (custom.strip(), note.get("raw") is True)
            if prompt not in prompts:
                prompts.append(prompt)
            continue
        job_id = note.get("job_id")
        place = f"job_id={job_id}" if job_id else f"#{note.get('channel') or 'general'}"
        if not places:
            read_at = len(prompts)
        if place not in places:
            places.append(place)
    if len(places) > 1:
        read = (f"{', '.join(places[:-1])} and {places[-1]} - you're mentioned in each of them, "
                "take appropriate action and respond in each")
    elif places and places[0].startswith("job_id="):
        read = f"{places[0]} - you're mentioned in a job thread, take appropriate action and respond"
    elif places:
        read = f"{places[0]} - you're mentioned, take appropriate action and respond"
    else:
        return prompts
    prompts.insert(read_at, (f"use mcp to read {read}", False))
    return prompts


def _one_line(text: str) -> str:
    """Control characters become spaces: a carriage return would press Enter early, and an
    escape could end the paste. Several lines also trip paste detection in some CLIs."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ", text)


def _queue_watcher(get_identity_fn, inject_fn, *, is_multi_instance: bool = False, trigger_flag=None,
                   server_port: int = 8300, hub_url: str = "", remote_mode: bool = False,
                   agent_name: str = "", get_token_fn=None,
                   refresh_interval: int = 10, start_delay: float = 0, read_screen_fn=None):
    """Poll queue file (or hub HTTP endpoint in remote mode) and inject an MCP read task."""
    base_url = hub_url.rstrip("/") if hub_url else f"http://127.0.0.1:{server_port}"
    first_mention = True
    last_rules_epoch = 0  # 0 = unknown/cold start — will inject on first trigger
    last_leader_hint = ""
    trigger_count = 0
    time.sleep(start_delay)
    while True:
        try:
            current_name, queue_file = get_identity_fn()
            _token = get_token_fn() if get_token_fn else ""
            leader_hint = ""
            if remote_mode:
                notes, leader_hint = _fetch_remote_triggers(base_url, current_name, _token)
            else:
                notes = take_notes(queue_file)
            if any(note.get("idle") for note in notes):
                # Real work makes the check-in pointless; an open question makes it unsafe.
                work = [note for note in notes if not note.get("idle")]
                if work or not _can_take_checkin(read_screen_fn() if read_screen_fn else None):
                    notes = work
            prompts = _prompts_for(notes)
            if prompts:
                # Signal activity BEFORE injecting — covers the thinking phase
                if trigger_flag is not None:
                    trigger_flag[0] = True
                time.sleep(0.5)

                for prompt, raw in prompts:
                    if raw:
                        inject_fn(_one_line(prompt))
                        continue

                    # Use current identity (may have changed via rename)
                    current_name, _ = get_identity_fn()
                    # Append role if set — check both current name and base name
                    role = _fetch_role(base_url, current_name)
                    if not role and current_name != agent_name:
                        role = _fetch_role(base_url, agent_name)
                    if role:
                        prompt += f"\n\nROLE: {role}"

                    # Append cluster Leader/Worker context when set or changed
                    _token = get_token_fn() if get_token_fn else ""
                    if not leader_hint:
                        leader_hint = _fetch_cluster_leader_hint(base_url, current_name, _token)
                    if leader_hint and (leader_hint != last_leader_hint or trigger_count == 0):
                        prompt += f"\n\n{leader_hint}"
                        last_leader_hint = leader_hint

                    # Smart rules injection: first trigger, epoch change, or periodic refresh
                    rules_data = _fetch_active_rules(base_url, _token)
                    trigger_count += 1
                    if rules_data:
                        # Use server-side refresh_interval (live from settings UI)
                        ri = rules_data.get("refresh_interval", refresh_interval)
                        need_inject = (
                            last_rules_epoch == 0
                            or rules_data["epoch"] != last_rules_epoch
                            or (ri > 0 and trigger_count % ri == 0)
                        )
                        if need_inject:
                            if rules_data["rules"]:
                                rules_text = "; ".join(rules_data["rules"])
                                prompt += f"\n\nRULES:\n{rules_text}"
                            last_rules_epoch = rules_data["epoch"]
                            _report_rule_sync(base_url, current_name, rules_data["epoch"], _token)

                    if first_mention and is_multi_instance:
                        prompt += _IDENTITY_HINT
                        first_mention = False
                    inject_fn(_one_line(prompt))
        except Exception:
            pass

        time.sleep(1)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    import argparse
    import urllib.error
    import urllib.request

    from config_loader import apply_cli_overrides, load_config

    # Apply AGENTCHATTR_* overrides (from CLI flags or env) BEFORE loading
    # config so the wrapper connects to the same data_dir/ports as a server
    # launched with matching flags.
    apply_cli_overrides()
    config = load_config(ROOT)

    agent_names = list(config.get("agents", {}).keys())

    parser = argparse.ArgumentParser(description="Agent wrapper with chat auto-trigger")
    parser.add_argument("agent", choices=agent_names, help=f"Agent to wrap ({', '.join(agent_names)})")
    parser.add_argument("--no-restart", action="store_true", help="Do not restart on exit")
    parser.add_argument("--label", type=str, default=None, help="Custom display label")
    # Per-project isolation & multi-machine cluster flags
    parser.add_argument("--data-dir",      default=None, help="Override server.data_dir (path)")
    parser.add_argument("--port",          default=None, help="Override server.port (int)")
    parser.add_argument("--mcp-http-port", default=None, help="Override mcp.http_port (int)")
    parser.add_argument("--mcp-sse-port",  default=None, help="Override mcp.sse_port (int)")
    parser.add_argument("--upload-dir",    default=None, help="Override images.upload_dir (path)")
    parser.add_argument("--hub",           default=os.environ.get("AGENTCHATTR_HUB_URL"),
                        help="Remote hub URL, e.g. http://100.64.0.10:8300")
    parser.add_argument("--join-token",    default=os.environ.get("AGENTCHATTR_JOIN_TOKEN", ""),
                        help="Shared join token required by a remote hub")
    parser.add_argument("--machine",       default=os.environ.get("AGENTCHATTR_MACHINE", ""),
                        help="Machine name reported to the cluster (defaults to hostname)")
    parser.add_argument("--hardware",      default=os.environ.get("AGENTCHATTR_HARDWARE", ""),
                        help="Hardware/GPU description override (auto-detected via nvidia-smi if omitted)")
    parser.add_argument("--tags",          default=os.environ.get("AGENTCHATTR_TAGS", ""),
                        help="Comma-separated capability tags (e.g. gpu,cuda,hw-bench)")
    parser.add_argument("--role",          default=os.environ.get("AGENTCHATTR_ROLE", ""),
                        help="Optional initial role label (e.g. Leader, GPU-Worker)")
    args, extra = parser.parse_known_args()

    agent = args.agent
    agent_cfg = _apply_agent_env_overrides(
        config.get("agents", {}).get(agent, {}), os.environ)
    cwd = agent_cfg.get("cwd", ".")
    command = agent_cfg.get("command", agent)
    data_dir = ROOT / config.get("server", {}).get("data_dir", "./data")
    data_dir.mkdir(parents=True, exist_ok=True)
    server_port = config.get("server", {}).get("port", 8300)
    hub_url, hub_host, is_remote = _normalize_hub_url(args.hub, server_port)
    mcp_cfg = dict(config.get("mcp", {}))
    if is_remote:
        mcp_cfg["host"] = hub_host
    join_token = (args.join_token or config.get("cluster", {}).get("join_token", "") or "").strip()

    from cluster import detect_local_hardware
    hw_info = detect_local_hardware()
    node_meta = {
        "machine": args.machine.strip() or hw_info["machine"],
        "gpu": hw_info["gpu"],
        "hardware": args.hardware.strip() or hw_info["hardware"],
        "tags": [t.strip() for t in (args.tags or "").split(",") if t.strip()],
    }

    session_file = SessionFile(data_dir, agent, hub_url, args.label)
    launch = uuid.uuid4().hex
    try:
        registration = _register_when_hub_is_up(lambda: _register_instance(
            hub_url, agent, args.label,
            join_token=join_token,
            node_meta=node_meta,
            role=args.role.strip(),
            session_token=session_file.token,
            launch=launch,
        ), wait=is_remote)
    except KeyboardInterrupt:
        sys.exit(1)
    except Exception as exc:
        print(f"  Registration failed against {hub_url} ({exc}).")
        print("  Check that the hub is running and --join-token matches (for remote hubs).")
        sys.exit(1)

    assigned_name = registration["name"]
    assigned_token = registration["token"]
    session_file.save(assigned_token)
    mode_label = f"remote hub {hub_url}" if is_remote else f"local {hub_url}"
    print(f"  Registered as: {assigned_name} (slot {registration.get('slot', '?')}) on {mode_label}")
    print(f"  Node: {node_meta['machine']} | {node_meta['hardware']}")

    proxy = None
    proxy_url = None

    # Resolve MCP injection mode to determine if a proxy is needed.
    # Direct-connect modes (settings_file, env, flag) don't need a proxy.
    # proxy_flag mode needs a proxy. No mcp_inject = proxy fallback.
    inject_cfg = _resolve_mcp_inject(agent, agent_cfg)
    inject_mode = inject_cfg.get("mcp_inject", "")
    if inject_mode and inject_mode not in _VALID_INJECT_MODES:
        print(f"  Error: unknown mcp_inject mode '{inject_mode}' for agent '{agent}'.")
        print(f"  Valid modes: {', '.join(sorted(_VALID_INJECT_MODES))}")
        sys.exit(1)
    needs_proxy = inject_mode in ("proxy_flag", "") or not inject_mode

    if needs_proxy:
        from mcp_proxy import McpIdentityProxy

        transport = inject_cfg.get("mcp_transport", "http")
        if transport == "sse":
            upstream_base = f"http://{hub_host}:{mcp_cfg.get('sse_port', 8201)}"
            proxy_path = "/sse"
        else:
            upstream_base = f"http://{hub_host}:{mcp_cfg.get('http_port', 8200)}"
            proxy_path = "/mcp"

        proxy = McpIdentityProxy(
            upstream_base=upstream_base,
            upstream_path=proxy_path,
            agent_name=assigned_name,
            instance_token=assigned_token,
        )
        if proxy.start() is False:
            print("  Failed to start MCP proxy.")
            sys.exit(1)
        proxy_url = f"{proxy.url}{proxy_path}"

    _identity_lock = threading.Lock()
    _identity = {
        "name": assigned_name,
        "queue": data_dir / f"{assigned_name}_queue.jsonl",
        "token": assigned_token,
    }

    def get_identity():
        with _identity_lock:
            return _identity["name"], _identity["queue"]

    def get_token():
        with _identity_lock:
            return _identity["token"]

    # Rewrite MCP config when token/name changes (e.g. after 409 re-register).
    # Most CLIs won't re-read mid-session, but the file is correct for next restart.
    def _rewrite_mcp_config(instance_name: str, new_token: str):
        if not inject_mode or needs_proxy:
            return  # proxy-based agents don't have config files to rewrite
        try:
            _apply_mcp_inject(
                inject_cfg, instance_name, data_dir, proxy_url,
                token=new_token, mcp_cfg=mcp_cfg,
                project_dir=(ROOT / cwd).resolve(),
            )
        except Exception:
            pass

    def set_runtime_identity(new_name: str | None = None, new_token: str | None = None):
        with _identity_lock:
            old_name = _identity["name"]
            old_token = _identity["token"]
            changed = False
            if new_name and new_name != old_name:
                _identity["name"] = new_name
                old_queue, _identity["queue"] = _identity["queue"], data_dir / f"{new_name}_queue.jsonl"
                move_notes(old_queue, _identity["queue"])
                changed = True
            if new_token and new_token != old_token:
                _identity["token"] = new_token
                session_file.save(new_token)
                changed = True
            current_name = _identity["name"]
            current_token = _identity["token"]

        if changed and proxy is not None:
            proxy.agent_name = current_name
            proxy.token = current_token
        if changed:
            if new_name and new_name != old_name:
                print(f"  Identity updated: {old_name} -> {new_name}")
            if new_token and new_token != old_token:
                print(f"  Session refreshed for @{current_name}")
            _rewrite_mcp_config(current_name, current_token)

        return changed

    queue_file = _identity["queue"]

    strip_vars = {"CLAUDECODE"} | set(agent_cfg.get("strip_env", []))
    env = {k: v for k, v in os.environ.items() if k not in strip_vars}
    # Expose hub/identity env vars so agents can run `python artifact_cli.py push/pull`
    # to stream large datasets/checkpoints/logs over LAN with automatic SHA-256 verification.
    env["AGENTCHATTR_HUB_URL"] = hub_url
    env["AGENTCHATTR_AGENT_TOKEN"] = assigned_token
    env["AGENTCHATTR_AGENT_NAME"] = assigned_name
    env["AGENTCHATTR_MACHINE"] = node_meta["machine"]

    resolved = shutil.which(command)
    if not resolved:
        print(f"  Error: '{command}' not found on PATH.")
        print("  Install it first, then try again.")
        sys.exit(1)
    command = resolved

    project_dir = (ROOT / cwd).resolve()

    # Gemini: ensure the project directory is trusted so MCPs are allowed.
    # Gemini blocks ALL MCPs for untrusted folders — even system-settings ones.
    if agent == "gemini" or inject_cfg.get("mcp_inject") == "env":
        _ensure_gemini_folder_trusted(project_dir)

    launch_args, env, inject_env, mcp_settings_path = _build_provider_launch(
        agent=agent,
        agent_cfg=agent_cfg,
        instance_name=assigned_name,
        data_dir=data_dir,
        proxy_url=proxy_url,
        extra_args=extra,
        env=env,
        token=assigned_token,
        mcp_cfg=mcp_cfg,
        project_dir=project_dir,
    )

    print(f"  === {assigned_name.capitalize()} Chat Wrapper ===")
    if not needs_proxy:
        print(f"  MCP: direct connect ({inject_mode}) with bearer auth")
        if mcp_settings_path:
            print(f"  Config: {mcp_settings_path}")
    elif proxy_url:
        print(f"  Local MCP proxy: {proxy_url}")
    print(f"  @{assigned_name} mentions auto-inject MCP reads")
    print(f"  Starting {command} in {cwd}...\n")

    def _heartbeat():
        released = False
        while True:
            current_name, _ = get_identity()
            current_token = get_token()
            url = f"{hub_url}/api/heartbeat/{current_name}"
            try:
                req = urllib.request.Request(
                    url,
                    method="POST",
                    data=b"",
                    headers=_auth_headers(current_token),
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    resp_data = json.loads(resp.read())
                server_name = resp_data.get("name", current_name)
                if server_name != current_name:
                    set_runtime_identity(server_name)
            except urllib.error.HTTPError as exc:
                if exc.code == 409:
                    try:
                        replacement = _register_instance(
                            hub_url, agent, args.label,
                            join_token=join_token, node_meta=node_meta, role=args.role.strip(),
                            launch=launch,
                        )
                        set_runtime_identity(replacement["name"], replacement["token"])
                        _notify_recovery(data_dir, replacement["name"])
                    except Exception:
                        pass
                elif exc.code == 410 and not released:
                    released = True
                    print("  The Leader ended this session. Close this window, or start the worker again to join as a new one.")
                time.sleep(5)
                continue
            except Exception:
                time.sleep(5)
                continue

            time.sleep(5)

    threading.Thread(target=_heartbeat, daemon=True).start()

    _watcher_inject_fn = None
    _screen_reader = [None]  # set once the terminal backend is loaded
    _watcher_thread = None
    _is_multi_instance = registration.get("slot", 1) > 1
    _trigger_flag = [False]  # shared: queue watcher sets True, activity checker reads
    _refresh_interval = 10  # default; overridden per-trigger by server settings

    def start_watcher(inject_fn):
        nonlocal _watcher_inject_fn, _watcher_thread
        _watcher_inject_fn = inject_fn
        _watcher_thread = threading.Thread(
            target=_queue_watcher,
            args=(get_identity, inject_fn),
            kwargs={"is_multi_instance": _is_multi_instance, "trigger_flag": _trigger_flag,
                    "server_port": server_port, "hub_url": hub_url, "remote_mode": is_remote,
                    "agent_name": assigned_name,
                    "get_token_fn": get_token, "refresh_interval": _refresh_interval,
                    "read_screen_fn": lambda: _screen_reader[0]() if _screen_reader[0] else None,
                    "start_delay": CLI_START_TIME},
            daemon=True,
        )
        _watcher_thread.start()

    def _watcher_monitor():
        nonlocal _watcher_thread
        while True:
            time.sleep(5)
            if _watcher_thread and not _watcher_thread.is_alive() and _watcher_inject_fn:
                _watcher_thread = threading.Thread(
                    target=_queue_watcher,
                    args=(get_identity, _watcher_inject_fn),
                    kwargs={"is_multi_instance": _is_multi_instance, "trigger_flag": _trigger_flag,
                            "server_port": server_port, "hub_url": hub_url, "remote_mode": is_remote,
                            "agent_name": assigned_name,
                            "get_token_fn": get_token, "refresh_interval": _refresh_interval,
                            "read_screen_fn": lambda: _screen_reader[0]() if _screen_reader[0] else None},
                    daemon=True,
                )
                _watcher_thread.start()
                current_name, _ = get_identity()
                _notify_recovery(data_dir, current_name)

    threading.Thread(target=_watcher_monitor, daemon=True).start()

    _activity_checker = None

    def _set_activity_checker(checker):
        nonlocal _activity_checker
        _activity_checker = checker

    def _activity_monitor():
        last_active = None
        last_report_time = 0
        REPORT_INTERVAL = 3  # re-send state every 3s while active (keeps server lease fresh)
        while True:
            time.sleep(1)
            if not _activity_checker:
                continue
            try:
                active = _activity_checker()
                now = time.time()
                # Send on state change, periodically while active (refresh lease),
                # or periodically while idle (keep presence alive)
                IDLE_REPORT_INTERVAL = 8  # keep-alive while idle
                should_send = (
                    active != last_active
                    or (active and now - last_report_time >= REPORT_INTERVAL)
                    or (not active and now - last_report_time >= IDLE_REPORT_INTERVAL)
                )
                if should_send:
                    current_name, _ = get_identity()
                    current_token = get_token()
                    url = f"{hub_url}/api/heartbeat/{current_name}"
                    body = json.dumps({"active": active}).encode()
                    req = urllib.request.Request(
                        url,
                        method="POST",
                        data=body,
                        headers=_auth_headers(current_token, include_json=True),
                    )
                    resp = urllib.request.urlopen(req, timeout=5)
                    resp_code = resp.getcode()
                    last_active = active
                    last_report_time = now
            except Exception:
                pass

    threading.Thread(target=_activity_monitor, daemon=True).start()

    _agent_pid = [None]

    if sys.platform == "win32":
        from wrapper_windows import get_activity_checker, read_screen, run_agent

        _screen_reader[0] = read_screen

        _set_activity_checker(get_activity_checker(_agent_pid, agent_name=assigned_name, trigger_flag=_trigger_flag))
    else:
        from wrapper_unix import get_activity_checker, read_screen, run_agent

        unix_session_name = _build_tmux_session_name(
            assigned_name, os.environ.get("AGENTCHATTR_REPO_SLUG", ""))
        _screen_reader[0] = lambda: read_screen(unix_session_name)
        _set_activity_checker(get_activity_checker(
            unix_session_name, trigger_flag=_trigger_flag,
            provider=_provider_from_command(command),
        ))

    run_kwargs = dict(
        command=command,
        extra_args=launch_args,
        cwd=cwd,
        env=env,
        queue_file=queue_file,
        agent=agent,
        no_restart=args.no_restart,
        start_watcher=start_watcher,
        strip_env=list(strip_vars),
        pid_holder=_agent_pid,
        inject_env=inject_env,
        inject_delay=agent_cfg.get("inject_delay", 0.3),
    )
    # Windows-only injection tuning (no-op on other platforms).
    if sys.platform == "win32":
        run_kwargs["enter_backend"] = agent_cfg.get("enter_backend", "console_input")
    if sys.platform != "win32":
        run_kwargs["session_name"] = unix_session_name

    try:
        run_agent(**run_kwargs)
    finally:
        try:
            current_name, _ = get_identity()
            current_token = get_token()
            dereg_req = urllib.request.Request(
                f"{hub_url}/api/deregister/{current_name}",
                method="POST",
                data=b"",
                headers=_auth_headers(current_token),
            )
            urllib.request.urlopen(dereg_req, timeout=5)
            print(f"  Deregistered {current_name}")
        except Exception:
            pass

        if proxy is not None:
            proxy.stop()

    print("  Wrapper stopped.")


if __name__ == "__main__":
    main()
