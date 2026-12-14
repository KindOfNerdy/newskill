"""Feed output: RSS documents and OPML lists, with ETag/304 handling."""
from datetime import datetime, timezone

from flask import current_app, request
from flask_babel import gettext as _, force_locale

from newskill.config import APP_NAME
from newskill.i18n import default_language
from newskill.models import Article
from newskill.permissions import _visible_feeds_query
from newskill.settings import get_setting

def _feed_is_public(feed):
    """Private feeds of deactivated users are not served, group feeds depend on the group."""
    if not feed.is_active:
        return False
    return feed.group_id is not None or (feed.owner is not None and feed.owner.is_active)

def _conditional_response(body, mimetype, last_modified=None, **kw):
    """Response with ETag (hash of the content) and optionally Last-Modified. If a feed reader asks with
    If-None-Match/If-Modified-Since and nothing has changed, only a 304 without content goes out.
    The content must therefore not contain the time of the request."""
    resp = current_app.response_class(body, mimetype=mimetype, **kw)
    resp.add_etag()
    if last_modified:
        resp.last_modified = last_modified.replace(tzinfo=timezone.utc)
    return resp.make_conditional(request)

def _feed_changed_at(feed, articles):
    """State of the feed: when Newskill stored the newest of the delivered articles."""
    newest = max((a.created_at for a in articles if a.created_at), default=None)
    return newest or feed.created_at or datetime(1970, 1, 1)   # very old feeds without created_at

def _rss_response(feed):
    limit = int(get_setting("max_rss_articles", "50"))
    arts  = Article.query.filter_by(feed_id=feed.id).order_by(Article.received_at.desc()).limit(limit).all()
    # Only ETag, no Last-Modified: title, image or re-sanitized articles change the content
    # without a new article being added; the content hash notices that, a timestamp does not
    # Fallback texts in the instance language, never the fetcher's: the body must not vary per client (ETag)
    with force_locale(default_language()):
        body = _build_rss(feed, arts, _feed_changed_at(feed, arts))
    return _conditional_response(body, "application/rss+xml")

def _xml_attr(s):
    return s.replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;').replace('>', '&gt;')

def _opml_outline(f, indent):
    t = _xml_attr(f.title)
    return f'{indent}<outline type="rss" text="{t}" title="{t}" xmlUrl="{_xml_attr(f.public_url)}"/>'

def _opml_body_lines(feeds, flat=False):
    """Feeds grouped by category; flat=True without the category level (OPML of a single category)."""
    feeds = sorted(feeds, key=lambda x: x.title.lower())
    if flat:
        return [_opml_outline(f, '    ') for f in feeds]
    from collections import defaultdict
    grouped = defaultdict(list)
    for f in feeds:
        grouped[f.category or "Uncategorized"].append(f)
    lines = []
    for cat in sorted(grouped, key=str.lower):
        cat_esc = _xml_attr(cat)
        lines.append(f'    <outline text="{cat_esc}" title="{cat_esc}">')
        lines += [_opml_outline(f, '      ') for f in grouped[cat]]
        lines.append('    </outline>')
    return lines

def _opml(feeds, title=f"{APP_NAME} Feeds", flat=False, **kw):
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<opml version="2.0">',
             f'  <head><title>{_xml_attr(title)}</title></head>',
             '  <body>']
    lines += _opml_body_lines(feeds, flat)
    lines += ['  </body>', '</opml>']
    return _conditional_response('\n'.join(lines), "text/x-opml", **kw)

def _opml_feeds(user):
    """Personal OPML: own private feeds plus the feeds of all own groups."""
    return [f for f in _visible_feeds_query(user).filter_by(is_active=True).all() if _feed_is_public(f)]

# ---------------------------------------------------------------------------
# RSS builder
# ---------------------------------------------------------------------------

def _build_rss(feed, articles, changed_at):
    from feedgen.feed import FeedGenerator
    fg = FeedGenerator()
    if changed_at:
        # otherwise feedgen sets the current time, then every response would differ (no ETag/304)
        fg.lastBuildDate(changed_at.replace(tzinfo=timezone.utc))
    fg.id(feed.public_url)
    fg.title(feed.title)
    fg.link(href=feed.public_url, rel="self")
    fg.description(feed.description or feed.title)
    fg.language(default_language())
    if feed.image_url:
        fg.image(url=feed.image_url, title=feed.title, link=feed.public_url)
    for art in articles:
        fe = fg.add_entry()
        fe.id(art.public_url)
        fe.title(art.subject or _("(no subject)"))
        fe.link(href=art.public_url)
        fe.author({"name": art.sender or _("Unknown")})
        if art.received_at:
            fe.published(art.received_at.replace(tzinfo=timezone.utc))
        fe.content(art.body_html or "", type="html")
    return fg.rss_str(pretty=True)
