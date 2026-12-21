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

Machines without git credentials can still get their commits pushed: commit
locally, send the commits to the hub, and the Leader (the one machine logged in
to the git host) pushes them once a person approves in the Cluster panel:

    python artifact_cli.py send-patch --note "fix flaky test"      # team machine
    python artifact_cli.py send-patch -m "update data" --all       # commit + send
    python artifact_cli.py apply-push <request_id>                 # Leader machine
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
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


def _api_json(hub_url: str, method: str, path: str, *, token: str = "", is_session: bool = False,
              body: dict | None = None, timeout: float = 60.0) -> dict:
    conn, base_path = _open_connection(hub_url, timeout=timeout)
    try:
        headers = _auth_headers(token, is_session=is_session)
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, f"{base_path}{path}", body=payload, headers=headers)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(text) if text else {}
        except json.JSONDecodeError:
            data = {"error": text}
        if resp.status >= 400:
            raise RuntimeError(f"{method} {path} failed (HTTP {resp.status}): {data.get('error', text)}")
        return data
    finally:
        conn.close()


# --- git helpers -------------------------------------------------------------

_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")


def _safe_branch(name: str) -> bool:
    if not name or not _BRANCH_RE.match(name):
        return False
    return not (".." in name or "//" in name or name.endswith((".lock", "/", ".")) or "@{" in name)


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return proc


def _git_out(repo: Path, *args: str) -> str:
    return _git(repo, *args).stdout.strip()


def _default_base_and_branch(repo: Path) -> tuple[str, str]:
    """Upstream of the current branch, e.g. ('origin/main', 'main')."""
    current = _git_out(repo, "rev-parse", "--abbrev-ref", "HEAD")
    up = _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False)
    if up.returncode == 0 and up.stdout.strip():
        upstream = up.stdout.strip()
        remote_branch = upstream.split("/", 1)[1] if "/" in upstream else upstream
        return upstream, remote_branch
    for cand in (f"origin/{current}", "origin/main", "origin/master"):
        if _git(repo, "rev-parse", "--verify", "--quiet", cand, check=False).returncode == 0:
            return cand, current if current != "HEAD" else cand.split("/", 1)[1]
    raise RuntimeError("cannot tell which commits are new: pass --base (e.g. --base origin/main)")


def send_patch(
    hub_url: str,
    *,
    repo: Path,
    token: str = "",
    is_session: bool = False,
    base: str = "",
    branch: str = "",
    note: str = "",
    message: str = "",
    add_all: bool = False,
    channel: str = "general",
    sender: str = "",
    machine: str = "",
    quiet: bool = False,
) -> dict:
    """Package local commits as a patch and ask the Leader to push them."""
    repo = Path(_git_out(repo, "rev-parse", "--show-toplevel"))
    if message:
        if add_all:
            _git(repo, "add", "-A")
        if _git(repo, "diff", "--cached", "--quiet", check=False).returncode != 0:
            _git(repo, "commit", "-m", message)
        elif not quiet:
            print("Nothing staged to commit; sending existing commits.", file=sys.stderr)
    default_base, default_branch = ("", "")
    if not base or not branch:
        default_base, default_branch = _default_base_and_branch(repo)
    base = base or default_base
    branch = branch or default_branch
    if not _safe_branch(branch):
        raise ValueError(f"invalid target branch: {branch!r}")
    _git(repo, "rev-parse", "--verify", base)

    rng = f"{base}..HEAD"
    commits = [line for line in _git_out(repo, "log", "--reverse", "--format=%h %s", rng).splitlines() if line]
    if not commits:
        raise RuntimeError(f"no commits to send: HEAD has nothing new compared with {base}")
    if _git_out(repo, "rev-list", "--merges", rng):
        raise RuntimeError("merge commits cannot be sent as a patch: rebase onto the base first (git rebase " + base + ")")
    dirty = _git_out(repo, "status", "--porcelain")
    if dirty and not quiet:
        print("Note: uncommitted changes are NOT included (commit them, or use -m \"...\" --all).", file=sys.stderr)

    repo_name = repo.name
    head = _git_out(repo, "rev-parse", "--short", "HEAD")
    tmpdir = Path(tempfile.mkdtemp(prefix="agentbridge-patch-"))
    try:
        patch = tmpdir / f"{repo_name}-{head}.patch"
        with patch.open("wb") as fh:
            proc = subprocess.run(
                ["git", "format-patch", "--stdout", "--binary", rng],
                cwd=str(repo), stdout=fh, stderr=subprocess.PIPE,
            )
        if proc.returncode != 0:
            raise RuntimeError("git format-patch failed: " + proc.stderr.decode("utf-8", "replace").strip())
        up = push_file(
            hub_url, patch, token=token, is_session=is_session, channel=channel,
            note=note or f"{len(commits)} commit(s) for {branch}", sender=sender, machine=machine,
            post_message=False, quiet=quiet,
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    artifact_id = up["artifact"]["id"]
    body = {
        "artifact_id": artifact_id,
        "branch": branch,
        "base": base,
        "repo": repo_name,
        "note": note,
        "commits": commits,
        "channel": channel,
    }
    if sender:
        body["sender"] = sender
    if machine:
        body["machine"] = machine
    return _api_json(hub_url, "POST", "/api/push-requests", token=token, is_session=is_session, body=body)


def apply_push(
    hub_url: str,
    request_id: str,
    *,
    repo: Path,
    token: str = "",
    is_session: bool = False,
    remote: str = "origin",
    test_cmd: str = "",
    dry_run: bool = False,
    quiet: bool = False,
) -> dict:
    """Leader side: apply an approved patch on top of the remote branch and push it."""
    repo = Path(_git_out(repo, "rev-parse", "--show-toplevel"))
    qid = urllib.parse.quote(request_id)
    if dry_run:
        info = _api_json(hub_url, "GET", f"/api/push-requests/{qid}", token=token, is_session=is_session)
    else:
        info = _api_json(hub_url, "POST", f"/api/push-requests/{qid}/claim", token=token, is_session=is_session, body={})
    req = info["push_request"]
    branch = req["branch"]

    def report(ok: bool, msg: str, commit: str = "") -> dict:
        result = {"ok": ok, "message": msg, "commit": commit, "request": request_id, "branch": branch}
        if dry_run:
            result["dry_run"] = True
            return result
        try:
            _api_json(hub_url, "POST", f"/api/push-requests/{qid}/result", token=token,
                      is_session=is_session, body={"ok": ok, "message": msg, "commit": commit})
        except Exception as exc:  # the push itself already happened or failed; say so locally
            result["report_error"] = str(exc)
        return result

    if not _safe_branch(branch):
        return report(False, f"invalid target branch {branch!r}")

    tmpdir = Path(tempfile.mkdtemp(prefix="agentbridge-apply-"))
    worktree = tmpdir / "wt"
    added = False
    try:
        pulled = pull_artifact(hub_url, req["artifact_id"], tmpdir / "change.patch",
                               token=token, is_session=is_session, quiet=quiet)
        patch = Path(pulled["path"])

        exists = _git(repo, "ls-remote", "--exit-code", "--heads", remote, branch, check=False).returncode == 0
        if exists:
            _git(repo, "fetch", remote, f"refs/heads/{branch}")
            start = _git_out(repo, "rev-parse", "FETCH_HEAD")
        else:
            _git(repo, "fetch", remote)
            base = req.get("base") or f"{remote}/HEAD"
            start = _git_out(repo, "rev-parse", "--verify", base)

        _git(repo, "worktree", "add", "--detach", str(worktree), start)
        added = True
        am = _git(worktree, "am", "--3way", str(patch), check=False)
        if am.returncode != 0:
            _git(worktree, "am", "--abort", check=False)
            detail = (am.stdout + "\n" + am.stderr).strip().splitlines()[-6:]
            return report(False, "patch does not apply on the latest " + branch + ": " + " | ".join(detail))

        if test_cmd:
            if not quiet:
                print(f"Running tests: {test_cmd}", file=sys.stderr)
            test = subprocess.run(test_cmd, cwd=str(worktree), shell=True, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace")
            if test.returncode != 0:
                tail = (test.stdout + "\n" + test.stderr).strip().splitlines()[-8:]
                return report(False, f"tests failed (exit {test.returncode}): " + " | ".join(tail))

        commit = _git_out(worktree, "rev-parse", "HEAD")
        if dry_run:
            return report(True, f"applies cleanly on {branch}; not pushed (dry run)", commit)
        push = _git(worktree, "push", remote, f"HEAD:refs/heads/{branch}", check=False)
        if push.returncode != 0:
            lines = (push.stderr or push.stdout).strip().splitlines()
            return report(False, "git push failed" + (f": {lines[-1]}" if lines else ""))
        return report(True, f"pushed to {remote}/{branch}", commit)
    except Exception as exc:
        return report(False, str(exc))
    finally:
        if added:
            _git(repo, "worktree", "remove", "--force", str(worktree), check=False)
        shutil.rmtree(tmpdir, ignore_errors=True)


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

    p_send = sub.add_parser("send-patch", help="Send local commits to the Leader to push (no git login needed)")
    p_send.add_argument("--repo", type=Path, default=Path("."), help="Repository folder (default: current)")
    p_send.add_argument("--base", default="", help="Commits after this ref are sent (default: upstream, e.g. origin/main)")
    p_send.add_argument("--branch", default="", help="Branch the Leader pushes to (default: upstream branch)")
    p_send.add_argument("-m", "--message", default="", help="Commit staged changes with this message first")
    p_send.add_argument("--all", action="store_true", help="With -m: stage every change (git add -A) first")
    p_send.add_argument("--note", default="", help="Short description shown to the approver")
    p_send.add_argument("--channel", default="general")
    p_send.add_argument("--sender", default=os.environ.get("AGENTCHATTR_AGENT_NAME", ""))
    p_send.add_argument("--machine", default=os.environ.get("AGENTCHATTR_MACHINE", ""))

    p_apply = sub.add_parser("apply-push", help="Leader: apply an approved push request and push it")
    p_apply.add_argument("request_id")
    p_apply.add_argument("--repo", type=Path, default=Path("."), help="Repository folder (default: current)")
    p_apply.add_argument("--remote", default="origin")
    p_apply.add_argument("--test-cmd", default="", help="Command that must pass before pushing")
    p_apply.add_argument("--dry-run", action="store_true", help="Check that it applies (and tests pass) without pushing")

    p_reqs = sub.add_parser("push-requests", help="List push requests on the hub")
    p_reqs.add_argument("--status", default="", help="pending, approved, applying, pushed, failed or rejected")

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
    elif args.cmd == "send-patch":
        res = send_patch(
            args.hub, repo=args.repo, token=token, is_session=is_session, base=args.base,
            branch=args.branch, note=args.note, message=args.message, add_all=args.all,
            channel=args.channel, sender=args.sender, machine=args.machine, quiet=args.quiet,
        )
        req = res.get("push_request", {})
        print(json.dumps(res, indent=2, ensure_ascii=False))
        print(f"Push request {req.get('id')} is waiting for approval in the Cluster panel.", file=sys.stderr)
    elif args.cmd == "apply-push":
        res = apply_push(
            args.hub, args.request_id, repo=args.repo, token=token, is_session=is_session,
            remote=args.remote, test_cmd=args.test_cmd, dry_run=args.dry_run, quiet=args.quiet,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        if not res.get("ok"):
            sys.exit(1)
    elif args.cmd == "push-requests":
        query = f"?status={urllib.parse.quote(args.status)}" if args.status else ""
        res = _api_json(args.hub, "GET", f"/api/push-requests{query}", token=token, is_session=is_session)
        print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
