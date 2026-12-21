#!/usr/bin/env python3
"""Zero-dependency streaming CLI for sharing large files between agent-bridge machines.

Streams uploads and downloads in 1 MB chunks directly to/from disk so multi-GB
datasets, checkpoints, logs, and binaries work cleanly over LAN / Tailscale
without buffering the whole file in memory. Verifies SHA-256 automatically.

When launched inside wrapper.py, AGENTCHATTR_HUB_URL and AGENTCHATTR_AGENT_TOKEN
are already set in the environment — agents can simply run:

    python artifact_cli.py push path/to/data.tar.gz --note "test data for gpu-2"
    python artifact_cli.py pull <artifact_id> --out ./data/
    python artifact_cli.py list
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import sys
import time
import urllib.parse
import uuid
from pathlib import Path

CHUNK_SIZE = 1024 * 1024  # 1 MB streaming chunks


def _fmt_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024
    return f"{num:.1f} TB"


def _auth_headers(token: str, *, is_session: bool = False) -> dict[str, str]:
    if not token:
        return {}
    if is_session:
        return {"X-Session-Token": token}
    return {"Authorization": f"Bearer {token}"}


def _open_connection(hub_url: str, timeout: float = 300.0) -> tuple[http.client.HTTPConnection, str]:
    parts = urllib.parse.urlsplit(hub_url.rstrip("/"))
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {hub_url!r}")
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    return cls(host, port, timeout=timeout), parts.path.rstrip("/")


def _multipart_preamble(boundary: str, fields: list[tuple[str, str]], filename: str) -> tuple[bytes, bytes]:
    safe_name = filename.replace('"', "_").replace("\r", "").replace("\n", "")
    parts: list[bytes] = []
    for key, val in fields:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
    )
    head = b"".join(parts)
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return head, tail


def push_file(
    hub_url: str,
    file_path: Path,
    *,
    token: str = "",
    is_session: bool = False,
    channel: str = "general",
    note: str = "",
    sender: str = "",
    machine: str = "",
    post_message: bool = True,
    quiet: bool = False,
) -> dict:
    if not file_path.is_file():
        raise FileNotFoundError(f"File not found: {file_path}")

    file_size = file_path.stat().st_size
    boundary = f"----agentbridge-{uuid.uuid4().hex}"
    fields = [
        ("display_name", file_path.name),
        ("channel", channel or "general"),
        ("note", note or ""),
        ("post_message", "true" if post_message else "false"),
    ]
    if sender:
        fields.append(("sender", sender))
    if machine:
        fields.append(("machine", machine))

    head, tail = _multipart_preamble(boundary, fields, file_path.name)
    content_length = len(head) + file_size + len(tail)

    conn, base_path = _open_connection(hub_url, timeout=600.0)
    try:
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(content_length),
            **_auth_headers(token, is_session=is_session),
        }
        conn.putrequest("POST", f"{base_path}/api/artifacts")
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders()

        conn.send(head)
        sent = 0
        start = time.time()
        last_print = 0.0
        hasher = hashlib.sha256()
        with file_path.open("rb") as src:
            while chunk := src.read(CHUNK_SIZE):
                hasher.update(chunk)
                conn.send(chunk)
                sent += len(chunk)
                now = time.time()
                if not quiet and (now - last_print >= 0.5 or sent == file_size):
                    elapsed = max(now - start, 0.001)
                    speed = sent / elapsed
                    pct = (sent / file_size * 100.0) if file_size else 100.0
                    print(
                        f"\rUploading {file_path.name}: {_fmt_size(sent)}/{_fmt_size(file_size)} "
                        f"({pct:.1f}%) @ {_fmt_size(speed)}/s",
                        end="",
                        file=sys.stderr,
                        flush=True,
                    )
                    last_print = now
        conn.send(tail)
        if not quiet:
            print(file=sys.stderr)

        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        if resp.status >= 400:
            raise RuntimeError(f"Upload failed (HTTP {resp.status}): {body}")
        data = json.loads(body)
        local_sha = hasher.hexdigest()
        remote_sha = data.get("artifact", {}).get("sha256", "")
        if remote_sha and remote_sha != local_sha:
            raise RuntimeError(f"SHA-256 mismatch! local={local_sha} remote={remote_sha}")
        return data
    finally:
        conn.close()


def pull_artifact(
    hub_url: str,
    artifact_id: str,
    out_path: Path,
    *,
    token: str = "",
    is_session: bool = False,
    quiet: bool = False,
) -> dict:
    conn, base_path = _open_connection(hub_url, timeout=600.0)
    try:
        headers = _auth_headers(token, is_session=is_session)
        conn.request("GET", f"{base_path}/api/artifacts/{urllib.parse.quote(artifact_id)}/download", headers=headers)
        resp = conn.getresponse()
        if resp.status >= 400:
            body = resp.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Download failed (HTTP {resp.status}): {body}")

        expected_sha = resp.getheader("X-Artifact-SHA256", "").strip().lower()
        total = int(resp.getheader("Content-Length", "0") or 0)
        disp = resp.getheader("Content-Disposition", "")
        suggested = artifact_id
        if "filename=" in disp:
            raw_fn = disp.split("filename=", 1)[1].strip().strip('"')
            if raw_fn:
                suggested = raw_fn.replace("\\", "/").rsplit("/", 1)[-1]

        dest = out_path / suggested if out_path.is_dir() or str(out_path).endswith(("/", "\\")) else out_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")

        hasher = hashlib.sha256()
        received = 0
        start = time.time()
        last_print = 0.0
        try:
            with tmp.open("wb") as dst:
                while chunk := resp.read(CHUNK_SIZE):
                    hasher.update(chunk)
                    dst.write(chunk)
                    received += len(chunk)
                    now = time.time()
                    if not quiet and (now - last_print >= 0.5 or (total and received >= total)):
                        elapsed = max(now - start, 0.001)
                        speed = received / elapsed
                        pct_s = f" ({received / total * 100.0:.1f}%)" if total else ""
                        total_s = f"/{_fmt_size(total)}" if total else ""
                        print(
                            f"\rDownloading {dest.name}: {_fmt_size(received)}{total_s}{pct_s} @ {_fmt_size(speed)}/s",
                            end="",
                            file=sys.stderr,
                            flush=True,
                        )
                        last_print = now
            if not quiet:
                print(file=sys.stderr)

            actual_sha = hasher.hexdigest()
            if expected_sha and actual_sha != expected_sha:
                tmp.unlink(missing_ok=True)
                raise RuntimeError(f"SHA-256 mismatch! expected={expected_sha} actual={actual_sha}")
            tmp.replace(dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

        return {
            "ok": True,
            "id": artifact_id,
            "path": str(dest),
            "size": received,
            "sha256": actual_sha,
            "verified": bool(expected_sha),
        }
    finally:
        conn.close()


def list_artifacts(
    hub_url: str,
    *,
    token: str = "",
    is_session: bool = False,
    limit: int = 30,
    channel: str = "",
) -> dict:
    conn, base_path = _open_connection(hub_url, timeout=30.0)
    try:
        query = urllib.parse.urlencode({"limit": limit, **({"channel": channel} if channel else {})})
        conn.request("GET", f"{base_path}/api/artifacts?{query}", headers=_auth_headers(token, is_session=is_session))
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        if resp.status >= 400:
            raise RuntimeError(f"List failed (HTTP {resp.status}): {body}")
        return json.loads(body)
    finally:
        conn.close()


def _resolve_token_and_mode(args) -> tuple[str, bool]:
    if args.session_token:
        return args.session_token, True
    if args.token:
        return args.token, False
    env_agent = os.environ.get("AGENTCHATTR_AGENT_TOKEN", "").strip()
    if env_agent:
        return env_agent, False
    env_sess = os.environ.get("AGENTCHATTR_SESSION_TOKEN", "").strip()
    if env_sess:
        return env_sess, True
    return "", False


def main():
    default_hub = os.environ.get("AGENTCHATTR_HUB_URL", "http://127.0.0.1:8300")
    parser = argparse.ArgumentParser(description="Stream large artifacts to/from an agent-bridge hub.")
    parser.add_argument("--hub", default=default_hub, help=f"Hub URL (default: {default_hub})")
    parser.add_argument("--token", default="", help="Agent Bearer token (env: AGENTCHATTR_AGENT_TOKEN)")
    parser.add_argument("--session-token", default="", help="Human browser session token (env: AGENTCHATTR_SESSION_TOKEN)")
    parser.add_argument("--quiet", action="store_true", help="Suppress progress output")

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_push = sub.add_parser("push", help="Stream a local file to the hub (verifies SHA-256)")
    p_push.add_argument("file", type=Path, help="Path to the file to upload")
    p_push.add_argument("--channel", default="general", help="Channel to announce in")
    p_push.add_argument("--note", default="", help="Short description / target machine")
    p_push.add_argument("--sender", default=os.environ.get("AGENTCHATTR_AGENT_NAME", ""), help="Sender name")
    p_push.add_argument("--machine", default=os.environ.get("AGENTCHATTR_MACHINE", ""), help="Machine name")
    p_push.add_argument("--no-post", action="store_true", help="Do not post a chat message")

    p_pull = sub.add_parser("pull", help="Stream an artifact from the hub and verify SHA-256")
    p_pull.add_argument("artifact_id", help="Artifact ID")
    p_pull.add_argument("--out", type=Path, default=Path("."), help="Destination directory or file path")

    p_list = sub.add_parser("list", help="List shared artifacts on the hub")
    p_list.add_argument("--limit", type=int, default=30)
    p_list.add_argument("--channel", default="")

    args = parser.parse_args()
    token, is_session = _resolve_token_and_mode(args)

    if args.cmd == "push":
        res = push_file(
            args.hub,
            args.file,
            token=token,
            is_session=is_session,
            channel=args.channel,
            note=args.note,
            sender=args.sender,
            machine=args.machine,
            post_message=not args.no_post,
            quiet=args.quiet,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    elif args.cmd == "pull":
        res = pull_artifact(
            args.hub,
            args.artifact_id,
            args.out,
            token=token,
            is_session=is_session,
            quiet=args.quiet,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    elif args.cmd == "list":
        res = list_artifacts(
            args.hub,
            token=token,
            is_session=is_session,
            limit=args.limit,
            channel=args.channel,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
