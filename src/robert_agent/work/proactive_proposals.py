"""Validate read-only repository findings and choose a publication destination."""

import re

from robert_agent.security.redaction import redact_text
from robert_agent.work import proposals

PROVIDER = "reflection"
JOBS = ("recent_reflection", "architecture_review")
KINDS = ("regression", "architecture", "performance", "dependency", "priority")
RISKS = ("ordinary", "security", "uncertain")


_SECURITY_TERMS = re.compile(
    r"auth(?:entication|orization|[_/-])|csrf|rbac|jwt|credentials?|secrets?|privilege|injection|"
    r"csrf|cross.site|token|plaintext|session fixation|security vulnerab|"
    r"鉴权|认证|越权|绕过|凭据|密钥|令牌|注入|泄露|漏洞",
    re.IGNORECASE,
)


def permits_disclosure_review(finding):
    if finding.get("risk") != "ordinary":
        return False
    text = " ".join(finding[key] for key in ("title", "summary", "scope", "verification"))
    paths = " ".join(item.get("path", "") for item in finding["evidence"])
    return not _SECURITY_TERMS.search(text + " " + paths)


def _text(value, maximum):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError("invalid reflection text")
    filtered = redact_text(value)
    if not filtered["ok"] or filtered["text"] != value:
        raise ValueError("reflection text requires redaction")
    return value.strip()


def validate_findings(output, evidence, tickets):
    if (
        not isinstance(output, dict)
        or set(output) != {"findings"}
        or not isinstance(output["findings"], list)
        or len(output["findings"]) > 4
    ):
        raise ValueError("invalid reflection findings")
    accepted = []
    for item in output["findings"]:
        if not isinstance(item, dict) or set(item) != {
            "kind",
            "risk",
            "priority",
            "title",
            "summary",
            "scope",
            "verification",
            "evidence",
            "ticket",
        }:
            raise ValueError("invalid reflection finding")
        kind = item["kind"]
        if kind not in KINDS or item["risk"] not in RISKS or item["priority"] not in ("high", "medium", "low"):
            raise ValueError("invalid reflection classification")
        refs = item["evidence"]
        if not isinstance(refs, list) or not 1 <= len(refs) <= 5:
            raise ValueError("reflection finding requires evidence")
        selected = []
        for ref in refs:
            if not isinstance(ref, dict) or set(ref) != {"id", "line"} or not isinstance(ref["id"], str):
                raise ValueError("invalid reflection evidence reference")
            entry = evidence.get(ref["id"])
            line = ref["line"]
            if not entry or type(line) is not int or not entry["start"] <= line <= entry["end"]:
                raise ValueError("reflection cited unobserved evidence")
            selected.append({key: entry[key] for key in ("path", "url", "origin", "symbol") if key in entry} | ref)
        has_code = any("path" in entry for entry in selected)
        if kind != "priority" and not has_code:
            raise ValueError("reflection finding requires repository evidence")
        ticket = item["ticket"]
        if ticket is not None and (not isinstance(ticket, str) or ticket not in tickets):
            raise ValueError("reflection cited an unobserved ticket")
        if kind == "priority" and not ticket:
            raise ValueError("priority finding requires an existing ticket")
        if kind in {"dependency", "priority"} and not any(entry["origin"] == "external" for entry in selected):
            raise ValueError("reflection finding requires an upstream signal")
        accepted.append(
            {
                **item,
                "title": _text(item["title"], 140),
                **{key: _text(item[key], 1100) for key in ("summary", "scope", "verification")},
                "evidence": selected,
            }
        )
    return accepted


def finding_identity(repository, finding):
    # A named code unit remains stable across line shifts, commits and review jobs.
    anchor = next(((item["path"], item.get("symbol", "")) for item in finding["evidence"] if "path" in item), ())
    external = sorted({item["url"] for item in finding["evidence"] if item["origin"] == "external"})
    identity = finding["ticket"] or (anchor, external if finding["kind"] == "dependency" else [])
    return f"reflection:{repository.casefold()}:{proposals.digest([finding['kind'], identity])}"


def public_copy(output):
    if not isinstance(output, dict) or set(output) != {"decision", "title", "body"} or output["decision"] != "publish":
        return None
    title, body = _text(output["title"], 140), _text(output["body"], 1800)
    # Publish text only. The publisher supplies the checked public reference.
    if _SECURITY_TERMS.search(title + body) or any(
        value in title + body for value in ("@", "<", ">", "`", "http:", "https:", "\\", "://")
    ):
        return None
    return {"title": title, "body": body}


def destination(finding, settings):
    if finding.get("risk") in {"security", "uncertain"}:
        return "tapd" if finding["risk"] == "security" and settings.get("security_tapd_project") else None
    if (
        finding.get("risk") == "ordinary"
        and finding.get("kind") == "regression"
        and not finding.get("ticket")
        and settings.get("auto_github")
        and finding.get("public_copy")
    ):
        return "github"
    return None
