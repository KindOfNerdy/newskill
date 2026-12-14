"""Evaluations for sparklines and the statistics page.

Pure functions over (feed_id, received_at) pairs, without a database. received_at is UTC (mostly without tzinfo);
counting always uses local time, so that days, weeks and times of day match what is displayed.
"""
from datetime import date, datetime, timedelta, timezone

SPARK_WEEKS = 12
# Short names per interface language; unknown languages fall back to English. German is the default of the
# functions below, so they stay pure and testable without an app context.
_MONTHS = {
    "de": ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"],
    "en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
}
_WEEKDAYS = {
    "de": ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"],
    "en": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
}
WEEKDAYS_SHORT = _WEEKDAYS["de"]


def _names(table, lang):
    return table.get(lang, table["en"])


def weekdays_short(lang="de"):
    return _names(_WEEKDAYS, lang)


def to_local(dt, tz):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz)


def utc_bounds(start, end, tz):
    """Local-time days start..end (both inclusive) as naive UTC bounds [from, to) for the DB query."""
    def utc(d):
        return datetime(d.year, d.month, d.day, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
    return utc(start), utc(end + timedelta(days=1))


def week_start(d):
    return d - timedelta(days=d.weekday())


def unit_for(start, end):
    """Up to 31 days daily, up to a good two years weekly, monthly beyond that."""
    days = (end - start).days + 1
    return "day" if days <= 31 else "week" if days <= 800 else "month"


def bucket_of(d, unit):
    if unit == "day":
        return d
    if unit == "week":
        return week_start(d)
    return d.replace(day=1)


def bucket_starts(start, end, unit):
    out, b = [], bucket_of(start, unit)
    while b <= end:
        out.append(b)
        b = _next_bucket(b, unit)
    return out


def bucket_label(b, unit, lang="de"):
    month = _names(_MONTHS, lang)[b.month - 1]
    if unit == "day":
        return f"{b.day}.{b.month}." if lang == "de" else f"{month} {b.day}"
    if unit == "week":
        return f"KW {b.isocalendar()[1]}" if lang == "de" else f"W{b.isocalendar()[1]}"
    return f"{month} {b.year % 100:02d}"


def _next_bucket(b, unit):
    if unit == "day":
        return b + timedelta(days=1)
    if unit == "week":
        return b + timedelta(days=7)
    return (b.replace(day=28) + timedelta(days=4)).replace(day=1)


def _span(lo, hi, lang="de"):
    """Short date range. German: 7.–13.12.2026, 30.11.–6.12.2026, 29.12.2025–4.1.2026.
    English: Dec 7–13, 2026 · Nov 30 – Dec 6, 2026 · Dec 29, 2025 – Jan 4, 2026."""
    if lang != "de":
        m = _names(_MONTHS, lang)
        if lo == hi:
            return f"{m[lo.month - 1]} {lo.day}, {lo.year}"
        if lo.year != hi.year:
            return f"{m[lo.month - 1]} {lo.day}, {lo.year} – {m[hi.month - 1]} {hi.day}, {hi.year}"
        if lo.month != hi.month:
            return f"{m[lo.month - 1]} {lo.day} – {m[hi.month - 1]} {hi.day}, {hi.year}"
        return f"{m[lo.month - 1]} {lo.day}–{hi.day}, {hi.year}"
    if lo == hi:
        return f"{lo.day}.{lo.month}.{lo.year}"
    if lo.year != hi.year:
        return f"{lo.day}.{lo.month}.{lo.year}–{hi.day}.{hi.month}.{hi.year}"
    if lo.month != hi.month:
        return f"{lo.day}.{lo.month}.–{hi.day}.{hi.month}.{hi.year}"
    return f"{lo.day}.–{hi.day}.{hi.month}.{hi.year}"


def bucket_title(b, unit, start, end, lang="de"):
    """Long text for the tooltip: day with weekday, otherwise the bucket with its days that lie within the range."""
    if unit == "day":
        return f"{weekdays_short(lang)[b.weekday()]}, {_span(b, b, lang)}"
    lo, hi = max(b, start), min(_next_bucket(b, unit) - timedelta(days=1), end)
    return f"{bucket_label(b, unit, lang)} · {_span(lo, hi, lang)}"


def chart_points(starts, totals, unit, start, end, lang="de"):
    """Data for lineChart() in static/charts.js: axis label, tooltip title, count."""
    return [{"label": bucket_label(b, unit, lang), "title": bucket_title(b, unit, start, end, lang), "count": n}
            for b, n in zip(starts, totals)]


def series(rows, start, end, unit, tz):
    """Counts articles per bucket: ({feed_id: [n, ...]}, [total, ...], [bucket start, ...]).
    Articles outside start..end (local time) do not count."""
    starts = bucket_starts(start, end, unit)
    index = {b: i for i, b in enumerate(starts)}
    per_feed, total = {}, [0] * len(starts)
    for feed_id, received in rows:
        if received is None:
            continue
        d = to_local(received, tz).date()
        if not start <= d <= end:
            continue
        i = index[bucket_of(d, unit)]
        per_feed.setdefault(feed_id, [0] * len(starts))[i] += 1
        total[i] += 1
    return per_feed, total, starts


def spark_range(today):
    """Range of the card sparklines: the last SPARK_WEEKS weeks, the current week being the last one."""
    return week_start(today) - timedelta(weeks=SPARK_WEEKS - 1), today


def heatmap(rows, start, end, tz):
    """Articles per weekday (Mon=0) and hour in local time: 7 rows of 24 values each."""
    grid = [[0] * 24 for _day in range(7)]
    for _fid, received in rows:
        if received is None:
            continue
        t = to_local(received, tz)
        if start <= t.date() <= end:
            grid[t.weekday()][t.hour] += 1
    return grid


def mean_gap_days(times):
    """Mean gap between consecutive articles in days; None for fewer than two."""
    times = sorted(t for t in times if t is not None)
    if len(times) < 2:
        return None
    return (times[-1] - times[0]).total_seconds() / 86400 / (len(times) - 1)


def sparkline(values, width=100, height=30):
    """SVG coordinates for a sparkline with preserveAspectRatio="none": line, area and last point.
    Headroom stays at the top so that constant values do not stick to the edge."""
    n = len(values)
    if n == 0:
        return None
    top = max(max(values), 1) * 1.35
    pad_t, pad_b = 2, 1.5

    def x(i):
        return width / 2 if n == 1 else i * width / (n - 1)

    def y(v):
        return pad_t + (height - pad_t - pad_b) * (1 - v / top)
    pts = [(round(x(i), 2), round(y(v), 2)) for i, v in enumerate(values)]
    line = " ".join(f"{px},{py}" for px, py in pts)
    area = f"{pts[0][0]},{height} {line} {pts[-1][0]},{height}"
    return {"line": line, "area": area, "last": pts[-1], "width": width, "height": height}
