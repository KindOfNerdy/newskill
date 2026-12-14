"""Statistics: counting by local time, sparklines on the cards and the /stats page."""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from newskill import stats

BERLIN = ZoneInfo("Europe/Berlin")


# --- pure functions -------------------------------------------------------------

def test_unit_and_buckets():
    assert stats.unit_for(date(2026, 1, 1), date(2026, 1, 31)) == "day"
    assert stats.unit_for(date(2026, 1, 1), date(2026, 2, 1)) == "week"
    assert stats.unit_for(date(2020, 1, 1), date(2026, 1, 1)) == "month"
    weeks = stats.bucket_starts(date(2026, 12, 2), date(2026, 12, 14), "week")
    assert weeks == [date(2026, 11, 30), date(2026, 12, 7), date(2026, 12, 14)]
    months = stats.bucket_starts(date(2025, 11, 15), date(2026, 2, 1), "month")
    assert months == [date(2025, 11, 1), date(2025, 12, 1), date(2026, 1, 1), date(2026, 2, 1)]
    assert stats.bucket_label(date(2026, 12, 7), "week") == "KW 50"
    assert stats.bucket_label(date(2026, 3, 1), "month") == "Mär 26"


def test_bucket_titles_for_tooltips():
    s, e = date(2026, 11, 26), date(2026, 12, 9)
    assert stats.bucket_title(date(2026, 12, 6), "day", s, e) == "So, 6.12.2026"
    # Edge weeks only with the days inside the range, month and year changes kept short
    assert stats.bucket_title(date(2026, 11, 23), "week", s, e) == "KW 48 · 26.–29.11.2026"
    assert stats.bucket_title(date(2026, 11, 30), "week", s, e) == "KW 49 · 30.11.–6.12.2026"
    assert stats.bucket_title(date(2026, 12, 7), "week", s, e) == "KW 50 · 7.–9.12.2026"
    assert stats.bucket_title(date(2025, 12, 29), "week", date(2025, 1, 1), e) == "KW 1 · 29.12.2025–4.1.2026"
    assert stats.bucket_title(date(2026, 2, 1), "month", date(2020, 1, 1), e) == "Feb 26 · 1.–28.2.2026"
    pts = stats.chart_points([date(2026, 12, 6)], [3], "day", s, e)
    assert pts == [{"label": "6.12.", "title": "So, 6.12.2026", "count": 3}]


def test_series_counts_local_days():
    # Sunday 23:30 UTC is already Monday 00:30 in Berlin → counts towards the new week
    rows = [(1, datetime(2026, 12, 6, 23, 30)), (1, datetime(2026, 12, 1, 8, 0)), (2, datetime(2026, 12, 8, 9, 0)),
            (2, datetime(2026, 11, 1, 9, 0)), (3, None)]
    per_feed, total, starts = stats.series(rows, date(2026, 11, 30), date(2026, 12, 13), "week", BERLIN)
    assert starts == [date(2026, 11, 30), date(2026, 12, 7)]
    assert per_feed == {1: [1, 1], 2: [0, 1]}
    assert total == [1, 2]


def test_spark_range_has_twelve_weeks():
    start, end = stats.spark_range(date(2026, 12, 6))      # Sunday
    assert start.weekday() == 0 and end == date(2026, 12, 6)
    assert len(stats.bucket_starts(start, end, "week")) == stats.SPARK_WEEKS


def test_heatmap_uses_local_hour():
    grid = stats.heatmap([(1, datetime(2026, 12, 7, 6, 15, tzinfo=timezone.utc))],
                         date(2026, 12, 1), date(2026, 12, 31), BERLIN)
    assert grid[0][7] == 1 and sum(map(sum, grid)) == 1    # Monday 07:00 local time


def test_utc_bounds_cover_local_days():
    lo, hi = stats.utc_bounds(date(2026, 7, 1), date(2026, 7, 1), BERLIN)
    assert (lo, hi) == (datetime(2026, 6, 30, 22, 0), datetime(2026, 7, 1, 22, 0))


def test_mean_gap_and_sparkline():
    assert stats.mean_gap_days([datetime(2026, 1, 1)]) is None
    assert stats.mean_gap_days([datetime(2026, 1, 7), datetime(2026, 1, 1), datetime(2026, 1, 4)]) == 3
    sp = stats.sparkline([0, 2, 1])
    assert sp["last"][0] == 100 and sp["line"].startswith("0.0,")
    assert stats.sparkline([]) is None
    assert stats.sparkline([5])["last"][0] == 50


# --- Pages --------------------------------------------------------------------

@pytest.fixture
def kim(login, db):
    c = login("kim", groups=[])
    user = db.User.query.filter_by(oidc_sub="kim").first()

    def feed(title, ages_days=(), **kw):
        f = db.Feed(user_id=user.id, title=title, imap_host="imap.example.com", **kw)
        db.db.session.add(f)
        db.db.session.flush()
        now = datetime.now(timezone.utc)
        for i, age in enumerate(ages_days):
            db.db.session.add(db.Article(feed_id=f.id, article_hash=f"{title}-{i}", subject=f"Nr. {i}",
                                         received_at=now - timedelta(days=age)))
        db.db.session.commit()
        return f
    return c, feed


def test_cards_show_weekly_sparkline(kim):
    c, feed = kim
    feed("Golem", ages_days=(0, 1, 8, 200))
    for path in ("/feeds", "/dashboard"):
        html = c.get(path).get_data(as_text=True)
        assert "3 in 12 Wochen" in html and 'class="sparkline' in html, path


def test_stats_page_counts_and_ranks(kim):
    c, feed = kim
    feed("Selten", ages_days=(2,))
    feed("Oft", ages_days=(1, 3, 5, 7))
    feed("Schläft", ages_days=(90,))
    html = c.get("/stats").get_data(as_text=True)
    assert 'nav-item active" title="Statistik"' in html
    assert html.index(">Oft<") < html.index(">Selten<") < html.index(">Schläft<")
    assert "seit 12 Wochen nichts" in html
    assert '<span class="val">5</span><span class="lbl">Artikel im Zeitraum' in html
    assert '<span class="val">1</span><span class="lbl">eingeschlafen' in html
    assert "2 Tage" in html                                  # mean gap of „Oft“


def test_stats_custom_range_and_invalid_dates(kim):
    c, feed = kim
    feed("Alt", ages_days=(100, 101))
    today = datetime.now(ZoneInfo("Europe/Berlin")).date()
    s, e = today - timedelta(days=110), today - timedelta(days=90)
    html = c.get(f"/stats?start={e}&end={s}").get_data(as_text=True)          # reversed → gets swapped
    assert f'value="{s.isoformat()}"' in html and "Artikel pro Tag" in html
    assert '<span class="val">2</span><span class="lbl">Artikel im Zeitraum' in html
    assert "Ungültiges Datum" in c.get("/stats?start=0001-01-01&end=0001-01-05").get_data(as_text=True)
    html = c.get("/stats?start=kaputt").get_data(as_text=True)
    assert "Ungültiges Datum" in html and 'filter-btn active">12 Wochen' in html
    future = today + timedelta(days=30)
    assert f'value="{today.isoformat()}"' in c.get(f"/stats?start={today}&end={future}").get_data(as_text=True)


def test_stats_only_visible_feeds(kim, login, db):
    c, feed = kim
    feed("Meins", ages_days=(1,))
    other = login("tom", groups=[])
    assert ">Meins<" not in other.get("/stats").get_data(as_text=True)
    assert other.get("/stats?group=gibts-nicht").status_code == 404


def test_stats_empty(kim):
    c, _ = kim
    html = c.get("/stats").get_data(as_text=True)
    assert "Noch keine Feeds angelegt." in html and 'id="statsChart"' not in html


def test_stats_chart_and_heatmap_carry_tooltip_data(kim):
    c, feed = kim
    feed("Golem", ages_days=(1,))
    html = c.get("/stats").get_data(as_text=True)
    assert '"title": "KW ' in html                            # chart data with long text
    assert 'data-count="1"' in html and "heatmapTips(" in html
