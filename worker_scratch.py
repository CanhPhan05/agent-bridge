"""Disposable per-user workspaces. Only an explicit finish starts retention."""
import argparse
import logging
import re
import stat
import time
import uuid
from pathlib import Path

ROOT = Path.home() / ".agent-bridge-scratch"
DAY = 86400
ID = re.compile(r"[0-9a-f]{32}")


def _plain(path, kind):
    st = path.lstat()
    return kind(st.st_mode) and not (getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _root():
    ROOT.mkdir(mode=0o700, exist_ok=True)
    if not _plain(ROOT, stat.S_ISDIR):
        raise ValueError("scratch root must be a real directory")
    return ROOT


def create():
    path = _root() / uuid.uuid4().hex
    path.mkdir(mode=0o700)
    (path / ".bridge-owner").write_text(path.name, encoding="ascii")
    return path


def _owned(path, key):
    marker = path / ".bridge-owner"
    return (_plain(path, stat.S_ISDIR) and _plain(marker, stat.S_ISREG)
            and marker.stat().st_size == 32 and marker.read_bytes() == key.encode("ascii"))


def finish(key):
    if not ID.fullmatch(key):
        raise ValueError("expected the ID printed by create")
    path = _root() / key
    if not _owned(path, key):
        raise ValueError("not a managed workspace")
    path.rename(ROOT / f"done-{int(time.time())}-{key}")


def _clear(path, root=False):
    # Never descend into links, junctions or special files. Keep the ownership
    # marker until all children are gone so locked files can be retried later.
    for child in path.iterdir():
        if root and child.name == ".bridge-owner":
            continue
        if _plain(child, stat.S_ISDIR) and not child.is_mount():
            _clear(child)
        elif _plain(child, stat.S_ISREG):
            child.unlink()
        else:
            raise ValueError("unexpected link or special file")
    if root:
        (path / ".bridge-owner").unlink()
    path.rmdir()


def sweep():
    count = 0
    for path in _root().iterdir():
        match = re.fullmatch(r"done-([0-9]{10})-([0-9a-f]{32})", path.name)
        if not match or time.time() - int(match[1]) < DAY:
            continue
        try:
            if _owned(path, match[2]) and not path.is_mount():
                _clear(path, root=True)
                count += 1
        except (OSError, ValueError, RecursionError):
            logging.warning("Skipped unavailable scratch workspace %s", match[2])
    return count


def maintain():
    while True:
        try:
            sweep()
        except (OSError, ValueError):
            logging.warning("Worker scratch unavailable; retrying later")
        time.sleep(3600)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("create")
    commands.add_parser("finish").add_argument("id")
    commands.add_parser("sweep")
    args = parser.parse_args()
    if args.action == "create":
        print(create())
    elif args.action == "finish":
        finish(args.id)
    else:
        print(sweep())
