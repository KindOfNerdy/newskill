"""Detects whether a newsletter declares its own feed in the HTML (<link rel="alternate" type="…">).

Pure function without a database, used by the worker before sanitizing the HTML (sanitize removes <link>).
"""
from html.parser import HTMLParser

# Only the three common feed types; application/json alone also matches things that are not a feed
FEED_TYPES = {
    "application/rss+xml": "rss",
    "application/atom+xml": "atom",
    "application/feed+json": "json",
}
MAX_FEEDS = 5   # no newsletter sensibly declares more; guards against junk data
MAX_URL = 1024


class _LinkParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found = []

    def handle_starttag(self, tag, attrs):
        if tag != "link":
            return
        a = {k.lower(): (v or "").strip() for k, v in attrs}
        rels = a.get("rel", "").lower().split()
        kind = FEED_TYPES.get(a.get("type", "").lower().split(";")[0].strip())
        href = a.get("href", "")
        # Relative URLs have no base in a mail, so only complete http(s) URLs
        if "alternate" in rels and kind and href.lower().startswith(("http://", "https://")) and len(href) <= MAX_URL:
            self.found.append({"url": href, "type": kind})

    handle_startendtag = handle_starttag


def find_feed_links(html):
    """List of {"url", "type"} in order of appearance, without duplicate URLs."""
    if not html or "<link" not in html.lower():
        return []
    parser = _LinkParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return []
    seen, out = set(), []
    for f in parser.found:
        if f["url"] not in seen:
            seen.add(f["url"])
            out.append(f)
    return out[:MAX_FEEDS]
