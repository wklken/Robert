"""Keep recognizable frontend literals inert in worker-authored GitHub comments."""

import re


_COMMENT_MARKDOWN = re.compile(
    r"""
    # Leave verbatim Markdown and link targets alone.
    ^[ ]{0,3}(?P<fence>(?P<fence_char>(?P<backtick>`)|~)(?P=fence_char){2,})
        (?(backtick)[^`\r\n]*|[^\r\n]*)\r?\n
        (?s:.*?)(?:^[ ]{0,3}(?P=fence)(?P=fence_char)*[ \t]*(?=\r?$)|\Z)
    | ^[ ]{0,3}>[^\r\n]*
    | ^(?:[ ]{4}|\t)[^\r\n]*
    | (?<![\\`])(?P<ticks>`+)(?!`)(?:[^\r\n]|\r?\n(?![ \t]*\r?\n))*?(?<!`)(?P=ticks)(?!`)
    | <!--(?s:.*?)(?:-->|\Z)
    | <(?P<code_tag>code|pre)\b[^>]*>(?s:.*?)</(?P=code_tag)\s*>
    | <[^<>\r\n]+>
    | ^[ ]{0,3}\[[^\]\r\n]+\]:[^\r\n]*
    | \[[^\]\r\n]*\](?:\((?:[^()\r\n]|\([^()\r\n]*\))*\)|\[[^\]\r\n]*\])
    | https?://[^\s<>()`]+
    # At-rules with recognizable Sass/CSS syntax.
    | (?<![A-Za-z0-9_@/\\])(?P<directive>
        @(?:(?:use|forward|import)(?=[ \t]+['"])
        | (?:include|mixin|function)(?=[ \t]+[A-Za-z_][A-Za-z0-9_]*(?:-[A-Za-z0-9_-]+|[ \t]*[;(\{]))
        | (?:media|supports|container)(?=[ \t]+\()
        | extend(?=[ \t]+[.%]))
        )(?![A-Za-z0-9_/-])
    # Chinese prose can quote a directive without spaces around it.
    | (?<![A-Za-z0-9_@/\\])(?P<prose_directive>@(?:use|forward|include|mixin|extend))(?=[\u3400-\u9fff])
    # A decimal-only hex value is ambiguous without a color label or declaration.
    | (?<![A-Za-z0-9_-])(?P<color_context>
        (?:(?i:color|background(?:-color)?|border-color|fill|stroke|hover|active|thumb|track)|颜色|色值|背景)
        (?:[ \t]*[:=：][ \t]*|[ \t]+)
        | (?:--|\$)[A-Za-z_][A-Za-z0-9_-]*[ \t]*[:=][ \t]*)
        (?P<color>\x23(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8}))(?![A-Za-z0-9_-])
    """,
    re.MULTILINE | re.VERBOSE,
)


def quote_frontend_literals(body: str, *, decision_login: str = "") -> str:
    """Quote code with recognizable context before the comment is audited and saved."""
    recipient = f"@{decision_login}".casefold()

    def quote(match: re.Match[str]) -> str:
        if directive := match["directive"]:
            return f"`{directive}`"
        if (directive := match["prose_directive"]) and directive.casefold() != recipient:
            return f"`{directive}`"
        if color := match["color"]:
            return f"{match['color_context']}`{color}`"
        return match[0]

    return _COMMENT_MARKDOWN.sub(quote, body)
