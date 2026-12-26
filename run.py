"""Entry point — starts MCP server (port 8200) + web UI (port 8300)."""

import argparse
import asyncio
import re
import secrets
import sys
import threading
import time
import logging
import os
from pathlib import Path

# Ensure the project directory is on the import path
ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))


def _parse_args():
    parser = argparse.ArgumentParser(
        description="Start agent-bridge (web UI + MCP server).",
        epilog="Flags override config.toml for this invocation. The same flags "
               "are also accepted by wrapper.py and wrapper_api.py so a launcher "
               "can isolate per-project instances by passing matching values to "
               "each process.",
    )
    parser.add_argument("--data-dir",      default=None, help="Override server.data_dir (path)")
    parser.add_argument("--host",          default=None, help="Override server.host (e.g. 0.0.0.0 or Tailscale IP)")
    parser.add_argument("--port",          default=None, help="Override server.port (int)")
    parser.add_argument("--mcp-http-port", default=None, help="Override mcp.http_port (int)")
    parser.add_argument("--mcp-sse-port",  default=None, help="Override mcp.sse_port (int)")
    parser.add_argument("--upload-dir",    default=None, help="Override images.upload_dir (path)")
    parser.add_argument("--max-upload-mb", default=None, help="Override attachments.lan_max_size_mb (int, 0 = unlimited)")
    parser.add_argument("--join-token",    default=None, help="Shared secret for remote worker registration")
    parser.add_argument("--allow-network", action="store_true",
                        help="Allow binding to non-localhost hosts (enables multi-machine cluster mode).")
    parser.add_argument("--no-confirm", action="store_true",
                        help="Skip interactive YES prompt when starting with --allow-network on a trusted LAN/Tailscale.")
    return parser.parse_args()


def _log_level() -> str:
    """How much the server console shows. Quiet unless AGENTCHATTR_LOG_LEVEL says otherwise."""
    name = os.environ.get("AGENTCHATTR_LOG_LEVEL", "").strip().lower()
    return name if name in ("debug", "info", "warning", "error", "critical") else "warning"


def _log_in_background():
    """Write log lines in a thread of their own: a log file on a busy disk would stop the server at every line."""
    import atexit
    import queue
    from logging.handlers import QueueHandler, QueueListener
    root = logging.getLogger()
    lines = queue.SimpleQueue()
    listener = QueueListener(lines, *root.handlers)
    root.handlers[:] = [QueueHandler(lines)]
    listener.start()
    atexit.register(listener.stop)


def _ignore_lost_connections(loop):
    """A client that went away is nothing to report. On Windows asyncio logs a traceback for each one."""
    def handle(loop, context):
        if not (isinstance(context.get("exception"), ConnectionResetError) and "_call_connection_lost" in context.get("message", "")):
            loop.default_exception_handler(context)
    loop.set_exception_handler(handle)


def main():
    logging.basicConfig(
        level=_log_level().upper(),
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    _log_in_background()

    # Parse flags for --help support; the actual env propagation happens via
    # the shared config_loader.apply_cli_overrides helper so run.py and the
    # wrappers use identical extraction logic.
    args = _parse_args()

    from config_loader import apply_cli_overrides, load_config
    apply_cli_overrides()

    config_path = ROOT / "config.toml"
    if not config_path.exists():
        print(f"Error: {config_path} not found")
        sys.exit(1)

    config = load_config(ROOT)

    # Multi-machine hub mode: --allow-network automatically enables remote worker registration
    # guarded by a shared join token (unless disabled explicitly).
    host = config.get("server", {}).get("host", "127.0.0.1")
    is_network_host = host not in ("127.0.0.1", "localhost", "::1")
    if is_network_host and not args.allow_network:
        print(f"\n  !! SECURITY WARNING — binding to {host} !!")
        print("  Pass --allow-network to start in multi-machine mode (use on trusted LAN/Tailscale only).\n")
        sys.exit(1)
    if args.allow_network or is_network_host:
        config.setdefault("cluster", {})["enabled"] = True
        config.setdefault("cluster", {})["allow_remote_register"] = True

    if is_network_host and not args.no_confirm:
        print(f"\n  !! SECURITY WARNING — binding to {host} !!")
        print("  This exposes the hub to your LAN / Tailscale network.")
        print("  - Use Tailscale (WireGuard encrypted) rather than public WiFi/internet.")
        print("  - Remote workers must authenticate with the cluster Join Token.")
        print("  - Tip: pass --no-confirm to skip this prompt in launcher scripts.\n")
        try:
            confirm = input("  Type YES to accept these risks and start: ").strip()
        except (EOFError, KeyboardInterrupt):
            confirm = ""
        if confirm != "YES":
            print("  Aborted.\n")
            sys.exit(1)

    # --- Security: generate a random session token (in-memory only) ---
    session_token = secrets.token_hex(32)

    # Configure the FastAPI app (creates shared store)
    from app import app, configure, set_event_loop, store as _store_ref
    configure(config, session_token=session_token)

    # Share stores with the MCP bridge
    from app import store, rules, summaries, jobs, room_settings, registry, cluster, router as app_router, agents as app_agents, session_engine, session_store
    import mcp_bridge
    mcp_bridge.store = store
    mcp_bridge.rules = rules
    mcp_bridge.summaries = summaries
    mcp_bridge.jobs = jobs
    mcp_bridge.room_settings = room_settings
    mcp_bridge.registry = registry
    mcp_bridge.config = config
    mcp_bridge.router = app_router
    mcp_bridge.agents = app_agents

    # Enable cursor and role persistence across restarts
    data_dir = ROOT / config.get("server", {}).get("data_dir", "./data")
    mcp_bridge._CURSORS_FILE = data_dir / "mcp_cursors.json"
    mcp_bridge._load_cursors()
    mcp_bridge._ROLES_FILE = data_dir / "roles.json"
    mcp_bridge._load_roles()

    # Start MCP servers in background threads
    http_port = config.get("mcp", {}).get("http_port", 8200)
    sse_port = config.get("mcp", {}).get("sse_port", 8201)
    mcp_bridge.mcp_http.settings.port = http_port
    mcp_bridge.mcp_sse.settings.port = sse_port
    mcp_bridge.configure_network_security(host, config.get("server", {}).get("allowed_hosts", []))

    threading.Thread(target=mcp_bridge.run_http_server, daemon=True).start()
    threading.Thread(target=mcp_bridge.run_sse_server, daemon=True).start()
    time.sleep(0.5)
    logging.getLogger(__name__).info("MCP streamable-http on port %d, SSE on port %d", http_port, sse_port)

    # Mount static files
    from fastapi.staticfiles import StaticFiles
    from fastapi.responses import HTMLResponse

    static_dir = ROOT / "static"

    def _stamp_version(m):
        f = static_dir / m.group(1)
        return f"/static/{m.group(1)}?v={int(f.stat().st_mtime)}" if f.is_file() else m.group(0)

    @app.get("/")
    async def index():
        # Read index.html fresh each request so changes take effect without restart.
        # Inject the session token into the HTML so the browser client can use it.
        # This is safe: same-origin policy prevents cross-origin pages from reading
        # the response body, and the Host check stops a website posing as this origin.
        html = (static_dir / "index.html").read_text("utf-8")
        # Version each script and stylesheet by its modified time, so a changed file
        # is never served from the browser's cache.
        html = re.sub(r"/static/([\w./-]+)\?v=\d+", _stamp_version, html)
        injected = html.replace(
            "</head>",
            f'<script>window.__SESSION_TOKEN__="{session_token}";</script>\n</head>',
        )
        return HTMLResponse(injected, headers={
            "Cache-Control": "no-store",
            # Stop other sites framing the page and tricking clicks onto its buttons.
            "X-Frame-Options": "SAMEORIGIN",
        })

    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # Capture the event loop for the store→WebSocket bridge
    @app.on_event("startup")
    async def on_startup():
        set_event_loop(asyncio.get_running_loop())
        _ignore_lost_connections(asyncio.get_running_loop())
        # Resume any sessions that were active before restart
        if session_engine:
            session_engine.resume_active_sessions()

    @app.on_event("shutdown")
    async def on_shutdown():
        store.close()

    # Run web server
    import uvicorn
    port = config.get("server", {}).get("port", 8300)

    from cluster import detect_local_ips
    lan_ips = detect_local_ips()
    display_host = lan_ips[0] if (host in ("0.0.0.0", "::") and lan_ips) else host
    join_token = cluster.get_join_token() if cluster else ""

    print(f"\n  agent-bridge (Multi-Machine GPU Hub)")
    print(f"  Web UI (local):  http://127.0.0.1:{port}")
    if is_network_host:
        for ip in lan_ips:
            print(f"  Web UI (remote): http://{ip}:{port}")
    print(f"  MCP HTTP:        http://{display_host}:{http_port}/mcp  (Claude, Codex, Antigravity)")
    print(f"  MCP SSE:         http://{display_host}:{sse_port}/sse   (Gemini)")
    print(f"  Data:            {data_dir}")
    print(f"  Agents auto-trigger on @mention")
    print(f"\n  Session token:   {session_token}")
    if is_network_host and join_token:
        print(f"  Join token:      {join_token}")
        print(f"\n  Worker join example (run on any GPU/hardware machine):")
        print(f"    python wrapper.py claude --hub http://{display_host}:{port} --join-token {join_token} --machine gpu-2")
        print(f"    python wrapper.py codex  --hub http://{display_host}:{port} --join-token {join_token} --machine gpu-2")
        print(f"    python wrapper.py antigravity --hub http://{display_host}:{port} --join-token {join_token} --machine hw-bench\n")
    else:
        print()

    # websockets-sansio, where this uvicorn has it: the older "websockets"
    # implementation fails an internal check when it waits on a slow page from two
    # places at once, and stops sending to it.
    import uvicorn.config as _uvicorn_config
    ws_impl = "websockets-sansio" if "websockets-sansio" in getattr(_uvicorn_config, "WS_PROTOCOLS", {}) else "auto"
    uvicorn.run(app, host=host, port=port, log_level=_log_level(), ws=ws_impl)


if __name__ == "__main__":
    main()

