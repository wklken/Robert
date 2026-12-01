"""Git observations and local workspace operations for pre-publication review."""

from functools import partial
import re
import subprocess

from robert_agent.foundation.commands import ControlDeadlineExceeded, run_command, wait_for_command_retry

_TRANSIENT_FETCH = re.compile(
    r"connection (?:reset|refused|timed out)|i/o timeout|temporarily unavailable|"
    r"TLS handshake timeout|unexpected EOF|remote end hung up unexpectedly|"
    r"could not resolve host|returned error:\s*(?:429|50[0234])\b",
    re.I,
)


def _run_git(command, path, runner, timeout):
    result = runner(command, cwd=path, check=True, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, command, result.stdout, getattr(result, "stderr", None))
    return result.stdout.strip()


def _fetch_upstream(command, path, runner):
    bounded_runner = partial(run_command, runner=runner)

    for delay in (1, 2, None):
        try:
            return _run_git(command, path, bounded_runner, timeout=120)
        except ControlDeadlineExceeded:
            raise
        except subprocess.CalledProcessError as exc:
            if delay is None or not _TRANSIENT_FETCH.search(str(exc.stderr or "")):
                raise
        except subprocess.TimeoutExpired:
            if delay is None:
                raise
        wait_for_command_retry(command, delay)


def git(path, *args, runner=subprocess.run):
    command = ["git", *args]
    if args[:2] == ("fetch", "upstream"):
        return _fetch_upstream(command, path, runner)
    return _run_git(command, path, runner, timeout=60)


def remote_branch_sha(path, remote, branch, *, runner=subprocess.run):
    ref = "refs/heads/" + branch
    fields = git(path, "ls-remote", "--exit-code", remote, ref, runner=runner).split()
    if len(fields) != 2 or fields[1] != ref or len(fields[0]) not in {40, 64}:
        raise ValueError("cannot verify remote branch revision")
    try:
        int(fields[0], 16)
    except ValueError:
        raise ValueError("invalid remote branch object id") from None
    return fields[0]


def worktree_state(path, *, read_git=git):
    """Read the current commit and dirtiness from the same Git observation."""
    status = read_git(
        path,
        "status",
        "--porcelain=v2",
        "--branch",
        "--no-ahead-behind",
        "--untracked-files=all",
        "--ignore-submodules=none",
    )
    heads = []
    dirty = False
    for line in status.splitlines():
        if line.startswith("# branch.oid "):
            heads.append(line.removeprefix("# branch.oid "))
        elif line and not line.startswith("# "):
            dirty = True
    if len(heads) != 1 or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", heads[0]):
        raise ValueError("Git status did not report a committed HEAD")
    return heads[0], dirty


def clean_head(path, branch=None):
    if branch is not None and git(path, "symbolic-ref", "--short", "HEAD") != branch:
        raise ValueError("assigned branch changed")
    head, dirty = worktree_state(path)
    if dirty:
        raise ValueError("review delivery requires a clean worktree")
    return head
