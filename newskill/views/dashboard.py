"""Dashboard and statistics page."""
from datetime import date, datetime, timezone, timedelta

from babel import numbers as babel_numbers
from flask import Blueprint, flash, g, render_template, request
from flask_babel import gettext as _, ngettext, lazy_gettext as _l, get_locale

from newskill import config, stats
from newskill.extensions import db
from newskill.i18n import format_local
from newskill.models import Article, Feed
from newskill.permissions import (login_required, _auto_paused, _group_filtered_feeds, _usable_accounts,
                                  _visible_feeds_query)
from newskill.queries import _article_rows, _attach_sparklines, _bulk_feed_stats

bp = Blueprint("dashboard", __name__)

# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@bp.route("/dashboard")
@login_required
def dashboard():
    feeds = _visible_feeds_query(g.user).order_by(db.func.lower(Feed.title)).all()
    counts, last_dates = _bulk_feed_stats([f.id for f in feeds])
    for f in feeds:
        f._article_count = counts.get(f.id, 0)
        f._last_article_at = last_dates.get(f.id)
    total_articles = sum(counts.values())
    feed_ids = [f.id for f in feeds]
    _attach_sparklines(feeds)

    today = datetime.now(config.TZ).date()
    since = today - timedelta(days=10)
    activity = []
    if feed_ids:
        # count by local-time day, matching the axis and the article list
        totals, days = stats.series(_article_rows(feed_ids, since, today), since, today, "day", config.TZ)[1:]
        activity = stats.chart_points(days, totals, "day", since, today, lang=str(get_locale()))

    recent_articles = []
    if feed_ids:
        recent_articles = (
            Article.query.filter(Article.feed_id.in_(feed_ids))
            .order_by(Article.received_at.desc()).limit(15).all()
        )

    # "Getting started" stays until a reader is set as well (or the user hides the card)
    setup = None if feeds and g.user.reader_url else {
        "has_account": bool(feeds) or bool(_usable_accounts(g.user)),
        "has_feed": bool(feeds), "has_reader": bool(g.user.reader_url)}
    return render_template("dashboard.html", feeds=feeds, total_articles=total_articles, setup=setup,
                           activity=activity, recent_articles=recent_articles,
                           feeds_auto_paused=len(_auto_paused(g.user)))

# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------

STATS_QUIET_DAYS = 28        # active feeds without articles for this many days count as dormant
STATS_MAX_DAYS   = 10 * 366  # longest selectable period
_UNIT_LABELS = {"day": _l("day"), "week": _l("week"), "month": _l("month")}     # "Articles per …"

def _stats_presets(today):
    """Quick selection in the filter: name → (start, end). "12 weeks" matches the card sparklines."""
    return {
        _("4 weeks"):  (today - timedelta(days=27), today),
        _("12 weeks"): _default_stats_range(today),
        _("1 year"):   (today - timedelta(days=364), today),
    }

def _default_stats_range(today):
    return stats.spark_range(today)

STATS_MIN_DATE = date(2000, 1, 1)  # earlier dates count as invalid (and would break the date arithmetic)

def _parse_day(value):
    try:
        d = date.fromisoformat(value) if value else None
    except ValueError:
        return None
    return d if d and d >= STATS_MIN_DATE else None

def _days_label(days):
    if days is None:
        return "–"
    if days < 1:
        return _("< 1 day")
    return ngettext("%(num)d day", "%(num)d days", round(days))

@bp.route("/stats")
@login_required
def stats_page():
    today = datetime.now(config.TZ).date()
    presets = _stats_presets(today)
    raw_start, raw_end = request.args.get("start", ""), request.args.get("end", "")
    start, end = _parse_day(raw_start), _parse_day(raw_end)
    if (raw_start and not start) or (raw_end and not end):
        flash(_("Invalid date – showing the last 12 weeks."), "error")
        start = end = None
    default_start, default_end = _default_stats_range(today)
    start, end = start or default_start, end or default_end
    if start > end:
        start, end = end, start
    end = min(end, today)                      # there are no articles in the future
    start = max(min(start, end), end - timedelta(days=STATS_MAX_DAYS))

    group_filter = request.args.get("group", "")
    q, my_groups = _group_filtered_feeds(g.user, group_filter)
    feeds = q.all()
    ids = [f.id for f in feeds]
    counts, last_dates = _bulk_feed_stats(ids)
    rows = _article_rows(ids, start, end)
    unit = stats.unit_for(start, end)
    per_feed, total, starts = stats.series(rows, start, end, unit, config.TZ)
    times = {}
    for fid, received in rows:
        times.setdefault(fid, []).append(received)

    now_utc = datetime.now(timezone.utc)
    table = []
    for f in feeds:
        f._article_count = counts.get(f.id, 0)
        f._last_article_at = last_dates.get(f.id)
        values = per_feed.get(f.id, [0] * len(starts))
        last = last_dates.get(f.id)
        idle_days = (now_utc - stats.to_local(last, timezone.utc)).days if last else None
        table.append({
            "feed": f, "count": sum(values), "series": values, "last": last,
            "gap": _days_label(stats.mean_gap_days(times.get(f.id, []))),
            "quiet": f.is_active and idle_days is not None and idle_days >= STATS_QUIET_DAYS,
            "idle_weeks": idle_days // 7 if idle_days is not None else None,
        })
    table.sort(key=lambda r: (-r["count"], (r["feed"].title or "").lower()))

    n_total, days = sum(total), (end - start).days + 1
    heat = stats.heatmap(rows, start, end, config.TZ)
    return render_template(
        "stats.html",
        start=start, end=end, today=today, range_label=_("%(start)s to %(end)s", start=format_local(start, "%d.%m.%Y"), end=format_local(end, "%d.%m.%Y")), group_filter=group_filter, my_groups=my_groups,
        presets=[(name, s, e, (s, e) == (start, end)) for name, (s, e) in presets.items()],
        n_total=n_total, per_week=babel_numbers.format_decimal(round(n_total / days * 7, 1), format="0.0", locale=str(get_locale())),
        n_with_articles=sum(1 for r in table if r["count"]), n_quiet=sum(1 for r in table if r["quiet"]),
        unit_label=_UNIT_LABELS[unit],
        chart=stats.chart_points(starts, total, unit, start, end, lang=str(get_locale())),
        table=table, heat=heat, heat_max=max(max(r) for r in heat), weekdays=stats.weekdays_short(str(get_locale())),
    )
