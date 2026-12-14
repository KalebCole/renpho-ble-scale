#!/usr/bin/env python3
"""Reject published hardware identifiers without printing matching text."""

import os
import re
import subprocess
import sys
from pathlib import Path

MAC = re.compile(rb"[0-9a-f]{2}(?:[:-][0-9a-f]{2}){5}", re.IGNORECASE)
UUID = re.compile(
    rb"(?<![0-9a-f])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-f])",
    re.IGNORECASE,
)
COMPACT_UUID = re.compile(rb"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", re.IGNORECASE)
BASE_SUFFIX = b"00001000800000805f9b34fb"


def contains_id(data: bytes) -> bool:
    # Bluetooth SIG base UUIDs describe services and characteristics, not devices.
    uuids = [*UUID.finditer(data), *COMPACT_UUID.finditer(data)]
    if any(
        not match[0].lower().replace(b"-", b"").endswith(BASE_SUFFIX) for match in uuids
    ):
        return True
    return MAC.search(UUID.sub(b"", data)) is not None


def git(*args: str, cwd: Path | None = None) -> bytes:
    return subprocess.check_output(["git", *args], cwd=cwd)


def main() -> int:
    if sys.argv[1:] == ["--stdin"]:
        if contains_id(sys.stdin.buffer.read()):
            print("Possible hardware identifier on stdin.", file=sys.stderr)
            return 1
        return 0
    if sys.argv[1:]:
        return 2
    root = Path(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n")))
    paths = git(
        "ls-files", "-z", "--cached", "--others", "--exclude-standard", cwd=root
    )
    violations = 0
    for name in dict.fromkeys(filter(None, paths.split(b"\0"))):
        path = root / os.fsdecode(name)
        try:
            worktree_data = (
                os.fsencode(os.readlink(path))
                if path.is_symlink()
                else path.read_bytes()
                if path.exists()
                else b""
            )
            staged = git(
                "ls-files", "-s", "--", os.fsdecode(name), cwd=root
            ).splitlines()
            blobs = {line.split()[1] for line in staged}
            staged_data = [
                git("cat-file", "blob", os.fsdecode(blob), cwd=root) for blob in blobs
            ]
        except (OSError, subprocess.CalledProcessError):
            print("Unable to scan a repository path.", file=sys.stderr)
            violations += 1
            continue
        if any(contains_id(data) for data in [name, worktree_data, *staged_data]):
            label = "[redacted path]" if contains_id(name) else ascii(os.fsdecode(name))
            print(f"{label}: possible hardware identifier", file=sys.stderr)
            violations += 1
    return int(violations != 0)


if __name__ == "__main__":
    raise SystemExit(main())
