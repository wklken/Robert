"""Read selected blobs at a verified default-branch commit."""

from collections import Counter
from pathlib import PurePosixPath
import re

from robert_agent.adapters.git.remotes import github_repository
from robert_agent.foundation.commands import run_command
from robert_agent.security.text import safe_text


_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,31}|[\u4e00-\u9fff]{2,12}")
_COMMON = frozenset(("the", "for", "and", "this", "that", "with", "from", "when", "have", "should", "bug", "fix"))
_SOURCE_SUFFIXES = frozenset(
    (
        ".py",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".vue",
        ".rb",
        ".c",
        ".cpp",
        ".h",
        ".cs",
        ".swift",
        ".sh",
        ".sql",
    )
)
_REMOTE = "upstream"
_REF = "refs/robert/proposer/default"


def _git(root, *args, accepted=(0,)):
    result = run_command(
        ["git", "--no-replace-objects", "-C", root, *args],
        capture_output=True,
        timeout=30,
        check=False,
    )
    if result.returncode not in accepted:
        raise ValueError("proposal Git evidence is unavailable")
    return result.stdout


def pinned_commit(repo):
    root, base = repo["repo_root"], repo["default_base_branch"]
    if not base or base.startswith("-"):
        raise ValueError("invalid proposal base branch")
    remote = _git(root, "remote", "get-url", _REMOTE).decode("utf-8").strip()
    remote_repository = github_repository(remote)
    if remote_repository and remote_repository != repo["full_name"].casefold():
        raise ValueError("proposal upstream does not match the configured repository")
    source = f"refs/heads/{base}"
    _git(root, "check-ref-format", source)
    # Use a dedicated ref. A concurrent worktree preparation may update FETCH_HEAD.
    _git(root, "fetch", "--no-write-fetch-head", "--no-tags", _REMOTE, f"+{source}:{_REF}")
    commit = _git(root, "rev-parse", "--verify", f"{_REF}^{{commit}}").decode("ascii").strip()
    if not _OID.fullmatch(commit):
        raise ValueError("invalid proposal commit")
    return commit


def excerpts(repo, commit, ticket, limit=8):
    if not _OID.fullmatch(commit):
        raise ValueError("invalid proposal commit")
    root = repo["repo_root"]
    terms = Counter(term.casefold() for term in _WORD.findall(ticket) if term.casefold() not in _COMMON)
    words = [term for term, _ in terms.most_common(16)]
    if not words:
        return []
    files = []
    tree = _git(root, "ls-tree", "-r", "-l", "-z", commit).split(b"\0")
    for entry in tree:
        if not entry:
            continue
        header, raw_path = entry.split(b"\t", 1)
        mode, kind, oid, size = header.split()
        path = raw_path.decode("utf-8", errors="replace")
        if (
            mode not in (b"100644", b"100755")
            or kind != b"blob"
            or not size.isdigit()
            or int(size) > 131072
            or "\ufffd" in path
            or PurePosixPath(path).suffix not in _SOURCE_SUFFIXES
        ):
            continue
        score = sum(term in path.casefold() for term in words)
        files.append((score, path, oid.decode("ascii")))
    # Match body text across tracked files without writing a worktree. The
    # approved list below excludes symlinks, large blobs and non-code assets.
    hits = _git(
        root,
        "grep",
        "--name-only",
        "-z",
        "--no-color",
        "-I",
        "-i",
        "-F",
        *(argument for word in words[:8] for argument in ("-e", word)),
        commit,
        "--",
        accepted=(0, 1),
    ).split(b"\0")
    prefix = (commit + ":").encode()
    matched = {hit.removeprefix(prefix).decode("utf-8", errors="replace") for hit in hits if hit.startswith(prefix)}
    files = sorted(files, key=lambda row: (-row[0], row[1] not in matched, row[1]))
    result = []
    for score, path, oid in files:
        if len(result) >= limit or (score == 0 and path not in matched):
            break
        blob = _git(root, "cat-file", "blob", oid).decode("utf-8", errors="replace")
        lines = blob.splitlines()
        if not lines:
            continue
        scores = [sum(word in line.casefold() for word in words) for line in lines]
        center = max(range(len(scores)), key=scores.__getitem__)
        start, end = max(0, center - 8), min(len(lines), center + 10)
        result.append(
            {
                "id": f"code-{len(result) + 1}",
                "path": path,
                "start": start + 1,
                "end": end,
                "text": "\n".join(safe_text(line, 160) for line in lines[start:end]),
            }
        )
    return result


_REFLECTION_FILES = {
    "AGENTS.md",
    "README.md",
    "go.mod",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "requirements.txt",
    "Chart.yaml",
    "architecture.md",
    "ARCHITECTURE.md",
}
_SYMBOL = re.compile(r"^\s*(?:async\s+)?(?:class|def|func|function|type|interface|struct)\s+(\w+)")


def recent_changes(repo, head, previous, limit):
    root = repo["repo_root"]
    if previous and _OID.fullmatch(previous):
        result = run_command(
            ["git", "--no-replace-objects", "-C", root, "merge-base", "--is-ancestor", previous, head],
            capture_output=True,
            check=False,
            timeout=15,
        )
        if result.returncode == 0:
            revision = f"{previous}..{head}"
            count = int(_git(root, "rev-list", "--count", "--first-parent", revision))
            selected = _git(
                root,
                "log",
                "--first-parent",
                "--format=%H%x09%s",
                "--reverse",
                f"--skip={max(0, count - limit)}",
                f"--max-count={limit}",
                revision,
            )
            return _log_rows(selected)
    selected = _git(
        root,
        "log",
        "--first-parent",
        "--since=7 days ago",
        "--format=%H%x09%s",
        "--reverse",
        f"--max-count={limit}",
        head,
    )
    return _log_rows(selected)


def _log_rows(output):
    return [
        tuple(row.split("\t", 1))
        for row in output.decode("utf-8", errors="replace").splitlines()
        if "\t" in row and _OID.fullmatch(row.split("\t", 1)[0])
    ]


def changed_paths(repo, commit):
    output = _git(
        repo["repo_root"],
        "diff-tree",
        "--root",
        "-m",
        "--first-parent",
        "--no-commit-id",
        "--name-only",
        "--diff-filter=ACMR",
        "-r",
        "-z",
        commit,
    )
    return tuple(dict.fromkeys(path.decode("utf-8", errors="replace") for path in output.split(b"\0") if path))


def _changed_line(root, commit, path):
    output = _git(
        root,
        "show",
        "--format=",
        "--first-parent",
        "--diff-merges=first-parent",
        "--no-ext-diff",
        "--no-textconv",
        "--unified=0",
        commit,
        "--",
        path,
    )
    match = re.search(rb"^@@ -[0-9,]+ \+([0-9]+)", output, re.MULTILINE)
    return int(match[1]) if match else 1


def reflection_excerpts(repo, head, *, scope=None, paths=(), change=None, offset=0, limit=10):
    """Sample approved text blobs at an immutable revision without running repository code."""
    root = repo["repo_root"]
    candidates = {}
    wanted = frozenset(paths)
    prefix = scope.rstrip("/") + "/" if scope else None
    for entry in _git(root, "ls-tree", "-r", "-l", "-z", head).split(b"\0"):
        if not entry:
            continue
        header, raw_path = entry.split(b"\t", 1)
        mode, kind, oid, size = header.split()
        path = raw_path.decode("utf-8", errors="replace")
        name = PurePosixPath(path)
        if (
            mode not in (b"100644", b"100755")
            or kind != b"blob"
            or not size.isdigit()
            or int(size) > 131072
            or "\ufffd" in path
            or path.startswith(".")
            or "/." in path
            or (name.name not in _REFLECTION_FILES and name.suffix not in _SOURCE_SUFFIXES)
        ):
            continue
        candidates[path] = (oid.decode("ascii"), name)
    context = [
        path
        for path, (_, name) in candidates.items()
        if name.name in _REFLECTION_FILES
        and (
            len(name.parts) == 1
            or path in wanted
            or prefix
            and (path.startswith(prefix) or path.casefold() == "docs/architecture.md")
        )
    ]
    if prefix:
        context.sort(key=lambda path: (path not in {prefix + "AGENTS.md", "AGENTS.md", "docs/architecture.md"}, path))
    code = [
        path
        for path, (_, name) in candidates.items()
        if name.suffix in _SOURCE_SUFFIXES and (path in wanted or prefix and path.startswith(prefix))
    ]
    if offset and prefix and code:
        shift = offset % len(code)
        code = code[shift:] + code[:shift]
    neighbors = [
        path
        for path, (_, name) in candidates.items()
        if prefix and not path.startswith(prefix) and name.name in {"AGENTS.md", "go.mod", "pyproject.toml"}
    ]
    selected = list(
        dict.fromkeys([*code[: limit - 2], *context[: limit if wanted and not code else 3], *neighbors[:2]])
    )[:limit]
    expected = set(_git(root, "diff", "--name-only", "-z", change, head).split(b"\0")) if change else set()
    result = []
    for path in selected:
        oid, name = candidates[path]
        lines = _git(root, "cat-file", "blob", oid).decode("utf-8", errors="replace").splitlines()
        if not lines:
            continue
        center = _changed_line(root, change, path) if change and path in wanted else 1
        if prefix and offset and name.suffix in _SOURCE_SUFFIXES:
            declarations = [index + 1 for index, line in enumerate(lines) if _SYMBOL.match(line)]
            if declarations:
                center = declarations[(offset // 7) % len(declarations)]
        center = min(len(lines), max(1, center))
        start = max(0, center - 9)
        end = min(len(lines), start + 24)
        symbol = next((match[1] for line in reversed(lines[:center]) if (match := _SYMBOL.match(line))), "")
        result.append(
            {
                "id": f"code-{len(result) + 1}",
                "origin": "code",
                "path": path,
                "symbol": symbol,
                "start": start + 1,
                "end": end,
                "manifest": name.name in _REFLECTION_FILES,
                "unchanged_since_change": bool(change and path in wanted and path.encode() not in expected),
                "text": "\n".join(safe_text(line, 160) for line in lines[start:end]),
            }
        )
    return result


def dependency_excerpts(repo, head):
    root = repo["repo_root"]
    paths = [
        path.decode("utf-8", errors="replace")
        for path in _git(root, "ls-tree", "-r", "--name-only", "-z", head).split(b"\0")
        if path
        and PurePosixPath(path.decode("utf-8", errors="replace")).name
        in {"go.mod", "pyproject.toml", "package.json", "Cargo.toml", "requirements.txt", "Chart.yaml"}
    ]
    return reflection_excerpts(repo, head, paths=paths, limit=12)
