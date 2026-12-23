"""Article queries shared by several pages and the API: counts per feed and rows for the charts."""
from datetime import datetime

from sqlalchemy import func

from newskill import config, stats
from newskill.extensions import db
from newskill.models import Article
from newskill.permissions import _visible_feeds_query

def _categories_for(user):
    """Categories in use, as suggestions for the category fields."""
    return sorted({f.category for f in _visible_feeds_query(user).all() if f.category})

def _bulk_feed_stats(feed_ids):
    """Return (counts, last_dates) dicts keyed by feed_id — single query each."""
    if not feed_ids:
        return {}, {}
    counts = dict(
        db.session.query(Article.feed_id, func.count(Article.id))
        .filter(Article.feed_id.in_(feed_ids))
        .group_by(Article.feed_id).all()
    )
    last_dates = dict(
        db.session.query(Article.feed_id, func.max(Article.received_at))
        .filter(Article.feed_id.in_(feed_ids))
        .group_by(Article.feed_id).all()
    )
    return counts, last_dates

def _article_rows(feed_ids, start, end):
    """(feed_id, received_at) of all articles of the feeds on the local-time days start..end."""
    if not feed_ids:
        return []
    lo, hi = stats.utc_bounds(start, end, config.TZ)
    return (db.session.query(Article.feed_id, Article.received_at)
            .filter(Article.feed_id.in_(feed_ids), Article.received_at >= lo, Article.received_at < hi).all())

def _attach_sparklines(feeds):
    """Articles per week of the last 12 weeks for the feed cards (feed._weekly)."""
    start, end = stats.spark_range(datetime.now(config.TZ).date())
    per_feed = stats.series(_article_rows([f.id for f in feeds], start, end), start, end, "week", config.TZ)[0]
    for f in feeds:
        f._weekly = per_feed.get(f.id, [0] * stats.SPARK_WEEKS)
