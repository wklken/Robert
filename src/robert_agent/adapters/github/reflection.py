"""Read public GitHub release notes and the pull requests associated with a commit."""

import json
import re
from urllib.parse import urlsplit

from robert_agent.foundation.commands import run_command
from robert_agent.security.text import safe_text

REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def _read(repository, resource):
    if not REPOSITORY.fullmatch(repository):
        raise ValueError("invalid reflection repository")
    result = run_command(["gh", "api", f"repos/{repository}/{resource}"], capture_output=True, timeout=20, check=True)
    value = json.loads(result.stdout)
    if not isinstance(value, list):
        raise ValueError("invalid GitHub reflection result")
    return value


def pull_requests(repository, commit, base):
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise ValueError("invalid reflection commit")
    rows = _read(repository, f"commits/{commit}/pulls?per_page=10")
    return [
        {"number": row["number"], "title": safe_text(row.get("title") or "", 200)}
        for row in rows
        if type(row.get("number")) is int
        and row["number"] > 0
        and row.get("merged_at")
        and (row.get("base") or {}).get("ref") == base
        and ((row.get("base") or {}).get("repo") or {}).get("full_name", "").casefold() == repository.casefold()
    ]


def releases(repository):
    rows = _read(repository, "releases?per_page=3")
    result = []
    for row in rows:
        if row.get("draft") or row.get("prerelease") or not row.get("published_at") or not row.get("tag_name"):
            continue
        url = urlsplit(row.get("html_url") or "")
        if (
            url.scheme != "https"
            or url.netloc != "github.com"
            or not url.path.casefold().startswith(f"/{repository.casefold()}/releases/tag/")
        ):
            continue
        result.append(
            {
                "url": url.geturl(),
                "published": row["published_at"],
                "text": safe_text(f"{repository} {row['tag_name']}\n{row.get('body') or ''}", 1000),
            }
        )
    return result
