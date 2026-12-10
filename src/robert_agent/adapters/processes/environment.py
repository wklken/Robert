"""Per-stage output and CLI configuration for directly launched model processes."""

import os
from pathlib import Path


_GIT_IDENTITY_KEYS = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")
SIGN_COMMITS_ENV = "_ROBERT_SIGN_COMMITS"


def git_commit_environment(repo):
    """Supply the configured identity and signing policy to a repository worker."""
    environment = {}
    if repo and (email := repo.get("commit_email")):
        name = repo["github_account"]
        environment.update(zip(_GIT_IDENTITY_KEYS, (name, email, name, email)))
    if repo and repo.get("sign_commits"):
        environment[SIGN_COMMITS_ENV] = "1"
    return environment


def inherited_git_commit_environment():
    """Forward the coordinator's identity and signing policy to a writable stage."""
    identity = {key: value for key in _GIT_IDENTITY_KEYS if (value := os.environ.get(key))}
    environment = identity if len(identity) == len(_GIT_IDENTITY_KEYS) else {}
    if os.environ.get(SIGN_COMMITS_ENV) == "1":
        environment[SIGN_COMMITS_ENV] = "1"
    return environment


def configure_git_signing(environment):
    """Enable Git's automatic signing while preserving existing runtime config."""
    if environment.get(SIGN_COMMITS_ENV) != "1":
        return
    try:
        count = int(environment.get("GIT_CONFIG_COUNT") or "0")
        if count < 0:
            raise ValueError
    except ValueError:
        raise ValueError("GIT_CONFIG_COUNT must be a non-negative integer") from None
    environment[f"GIT_CONFIG_KEY_{count}"] = "commit.gpgsign"
    environment[f"GIT_CONFIG_VALUE_{count}"] = "true"
    environment["GIT_CONFIG_COUNT"] = str(count + 1)


def stage_environment(manifest, output_dir, data_dir, *, workflow_name):
    output = Path(output_dir).resolve()
    scratch = output / ".tmp"
    scratch.mkdir(exist_ok=True)
    environment = {
        f"ROBERT_{workflow_name.upper()}_OUTPUT_DIR": str(output),
        "TMPDIR": str(scratch),
        "TMP": str(scratch),
        "TEMP": str(scratch),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if os.environ.get("CODEX_HOME"):
        environment["CODEX_HOME"] = str(Path(os.environ["CODEX_HOME"]).resolve())
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        config = Path(os.environ["CLAUDE_CONFIG_DIR"]).expanduser().resolve()
        protected = [
            Path(data_dir).resolve(),
            Path(manifest["worktree_path"]).resolve(),
            Path(manifest["context_dir"]).resolve(),
        ]
        if any(config == path or config in path.parents or path in config.parents for path in protected):
            raise RuntimeError("CLAUDE_CONFIG_DIR must not overlap review inputs or Robert data")
        if not config.is_dir():
            raise RuntimeError("CLAUDE_CONFIG_DIR must be an existing, authenticated Claude configuration directory")
        environment["CLAUDE_CONFIG_DIR"] = str(config)
    return environment
