"""Render Robert's operator instructions into a managed OpenClaw workspace block."""

import argparse
import os
import stat
import sys
import tempfile
from pathlib import Path

BEGIN = b"<!-- BEGIN ROBERT OPERATOR INSTRUCTIONS -->"
END = b"<!-- END ROBERT OPERATOR INSTRUCTIONS -->"


def render(source: Path, target: Path) -> tuple[bytes, bytes]:
    guide = source.read_bytes().strip(b"\r\n")
    guide.decode("utf-8")
    if not guide.strip() or BEGIN in guide or END in guide:
        raise ValueError("Robert AGENTS.md is empty or contains a managed-block marker")

    original = target.read_bytes()
    original.decode("utf-8-sig")
    block = b"\n".join((BEGIN, guide, END))
    starts, ends = original.count(BEGIN), original.count(END)
    if starts == ends == 0:
        # Keep the operator section near the top under OpenClaw's prompt limits.
        bom = b"\xef\xbb\xbf" if original.startswith(b"\xef\xbb\xbf") else b""
        return original, bom + block + b"\n\n" + original[len(bom) :]
    start = original.find(BEGIN)
    finish = original.find(END)
    if starts != 1 or ends != 1 or start >= finish:
        raise ValueError("OpenClaw AGENTS.md contains an ambiguous Robert block")
    return original, original[:start] + block + original[finish + len(END) :]


def synchronize(source: Path, workspace: Path, *, check: bool) -> int:
    target = workspace / "AGENTS.md"
    if source.resolve(strict=True) == target.resolve(strict=True):
        raise ValueError("Robert and OpenClaw AGENTS.md must be separate files")
    info = target.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("OpenClaw AGENTS.md must be a regular workspace file")
    original, desired = render(source, target)
    if original == desired:
        print("Robert instructions are synchronized.")
        return 0
    if check:
        print("OpenClaw AGENTS.md differs from Robert AGENTS.md.", file=sys.stderr)
        return 1
    fd, filename = tempfile.mkstemp(prefix=".robert-agents-", dir=workspace)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, "wb") as stream:
            created = os.fstat(stream.fileno())
            if (created.st_uid, created.st_gid) != (info.st_uid, info.st_gid):
                os.fchown(stream.fileno(), info.st_uid, info.st_gid)
            os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
            stream.write(desired)
        latest = target.lstat()
        if (latest.st_dev, latest.st_ino, latest.st_mtime_ns) != (info.st_dev, info.st_ino, info.st_mtime_ns):
            raise ValueError("OpenClaw AGENTS.md changed during synchronization")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    print("Updated the Robert instructions in OpenClaw AGENTS.md.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path, help="Configured OpenClaw workspace")
    parser.add_argument("--source", type=Path, default=Path(__file__).with_name("AGENTS.md"))
    parser.add_argument("--check", action="store_true", help="Report drift without modifying the workspace")
    args = parser.parse_args()
    try:
        return synchronize(args.source, args.workspace, check=args.check)
    except (OSError, ValueError) as exc:
        print(f"Robert instructions sync failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
