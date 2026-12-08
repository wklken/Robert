"""Read bounded, operator-configured public news feeds."""

from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request
from xml.etree import ElementTree

from robert_agent.security.text import safe_text


FEED_LIMIT = 2 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def read(url):
    request = Request(
        url, headers={"User-Agent": "Robert repository reflection", "Accept": "application/xml, text/xml"}
    )
    with build_opener(NoRedirect()).open(request, timeout=12) as response:
        body = response.read(FEED_LIMIT + 1)
    if len(body) > FEED_LIMIT or any(token in body.upper() for token in (b"<!DOCTYPE", b"<!ENTITY")):
        raise ValueError("unsupported reflection feed")
    try:
        document = ElementTree.fromstring(body.decode("utf-8"))
    except ElementTree.ParseError as exc:
        raise ValueError("invalid reflection feed") from exc
    result = []
    for item in [*document.findall("./channel/item"), *document.findall("{*}entry")][:5]:
        links = item.findall("{*}link")
        href = next(
            (link.get("href") or link.text for link in links if link.get("rel", "alternate") == "alternate"), None
        )
        parsed = urlsplit(href or "")
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            continue
        title = item.findtext("{*}title") or ""
        summary = item.findtext("{*}summary") or item.findtext("description") or ""
        result.append({"url": parsed.geturl(), "text": safe_text(f"{title}\n{summary}", 800)})
    return result
