"""v13.5: conditional GET, the newsletters' own feeds, feed reader in the profile, new notifications."""
import email
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from newskill.feedlinks import find_feed_links
from newskill import notifications


def _kim(login, db):
    c = login("kim", groups=[])
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    f = db.Feed(user_id=kim.id, title="Golem", imap_host="imap.example.com", imap_user="u",
                imap_pass_enc=db.fer.encrypt(b"pw").decode())
    db.db.session.add(f)
    db.db.session.commit()
    return c, kim, f


# ── feedlinks ─────────────────────────────────────────────────────────────

def test_find_feed_links_types_and_filters():
    html = """<html><head>
      <link rel="alternate" type="application/rss+xml" href="https://ex.org/rss.xml">
      <LINK REL="Alternate Home" TYPE="application/atom+xml; charset=utf-8" HREF="https://ex.org/atom"/>
      <link rel="alternate" type="application/feed+json" href="http://ex.org/feed.json">
      <link rel="alternate" type="application/rss+xml" href="https://ex.org/rss.xml">
      <link rel="alternate" type="application/json" href="https://ex.org/api">
      <link rel="stylesheet" type="application/rss+xml" href="https://ex.org/x">
      <link rel="alternate" type="application/rss+xml" href="/relativ.xml">
      <link rel="alternate" type="application/rss+xml" href="javascript:alert(1)">
    </head></html>"""
    assert find_feed_links(html) == [
        {"url": "https://ex.org/rss.xml", "type": "rss"},
        {"url": "https://ex.org/atom", "type": "atom"},
        {"url": "http://ex.org/feed.json", "type": "json"},
    ]


@pytest.mark.parametrize("html", [None, "", "<p>kein Link</p>", "<link rel=alternate"])
def test_find_feed_links_nothing(html):
    assert find_feed_links(html) == []


def test_find_feed_links_limit():
    html = "".join(f'<link rel="alternate" type="application/rss+xml" href="https://ex.org/{i}">' for i in range(9))
    assert len(find_feed_links(html)) == 5


# ── Feed model ────────────────────────────────────────────────────────────

def test_set_native_feeds_new_url_shows_banner_again(login, db):
    _, _, f = _kim(login, db)
    rss = {"url": "https://ex.org/rss", "type": "rss"}
    assert f.set_native_feeds("a@ex.org", [rss]) is True and f.show_native_feeds
    f.native_feed_dismissed = True
    assert f.set_native_feeds("a@ex.org", [rss]) is False and not f.show_native_feeds
    # Second sender with the same address: nothing new, list without duplicates
    assert f.set_native_feeds("b@ex.org", [rss]) is False and f.native_feed_list == [rss]
    atom = {"url": "https://ex.org/atom", "type": "atom"}
    assert f.set_native_feeds("a@ex.org", [atom]) is True and f.show_native_feeds
    assert f.native_feed_list == [rss, atom]


@pytest.mark.parametrize("raw", ["{kaputt", "[]", '"text"'])
def test_native_feeds_broken_json(login, db, raw):
    _, _, f = _kim(login, db)
    f.native_feeds = raw
    assert f.native_feed_list == [] and not f.show_native_feeds
    assert f.set_native_feeds("a@ex.org", [{"url": "https://ex.org/rss", "type": "rss"}]) is True


# ── Worker ────────────────────────────────────────────────────────────────

def _imap_with(mails):
    """IMAP mock: mails = {uid: raw mail}; every mail counts as unknown."""
    import worker
    client = MagicMock()
    client.__enter__.return_value = client
    client.search.return_value = list(mails)

    def _fetch(uids, items):
        if items == [worker._HEADER_FETCH]:
            return {u: {} for u in uids}
        return {u: {b"RFC822": mails[u], b"INTERNALDATE": datetime(2026, 12, 1, u, tzinfo=timezone.utc)}
                for u in uids}
    client.fetch.side_effect = _fetch
    return client


def _mail(mid, sender, href):
    link = f'<link rel="alternate" type="application/rss+xml" href="{href}">' if href else ""
    return (f"Message-ID: <{mid}@x>\r\nSubject: {mid}\r\nFrom: News <{sender}>\r\n"
            f"Content-Type: text/html; charset=utf-8\r\n\r\n<html><head>{link}</head><body>x</body></html>").encode()


def test_worker_finds_native_feed_newest_mail_wins(login, db):
    import worker
    _, _, f = _kim(login, db)
    mails = {1: _mail("alt", "News@Ex.org", "https://ex.org/alt.xml"),
             2: _mail("neu", "news@ex.org", "https://ex.org/neu.xml"),
             3: _mail("ohne", "other@ex.org", None)}
    with patch.object(worker, "IMAPClient", return_value=_imap_with(mails)):
        assert worker.fetch_feed(f) is True
    assert f.native_feed_list == [{"url": "https://ex.org/neu.xml", "type": "rss"}]
    # <link> is still removed when storing
    assert all("<link" not in a.body_html for a in db.Article.query.filter_by(feed_id=f.id))
    # Same address again: nothing new
    with patch.object(worker, "IMAPClient",
                      return_value=_imap_with({4: _mail("neu2", "news@ex.org", "https://ex.org/neu.xml")})):
        assert worker.fetch_feed(f) is False


def test_worker_cycle_notifications(login, db):
    """The first error and a new own feed each trigger one message, the second error does not."""
    import worker
    _, kim, f = _kim(login, db)
    calls = []

    def _fake_fetch(feed):
        feed.error_count = (feed.error_count or 0) + 1
        feed.last_error = "Login failed"
        feed.last_attempt = None                    # due again right away
        db.db.session.commit()                      # like the real one
        return feed.error_count == 1                # on the first run also an own feed

    with patch.object(worker, "fetch_feed", side_effect=_fake_fetch), \
         patch.object(worker, "send_notification", side_effect=lambda *a, **k: calls.append((a, k))):
        worker.run_cycle()
        worker.run_cycle()
    events = [a[0] for a, _ in calls]
    assert events == ["feed_first_error", "native_feed_found"]
    assert "Login failed" in calls[0][1]["body"] and f"/feeds/{f.id}/preview" in calls[1][1]["body"]
    assert calls[0][1]["user"].oidc_sub == "kim"


def test_first_error_not_repeated_when_count_stays(login, db):
    """If the counter stays at 1 (e.g. fetch skipped without a mailbox), no further message."""
    import worker
    _, _, f = _kim(login, db)
    f.error_count, f.last_attempt = 1, None
    db.db.session.commit()
    with patch.object(worker, "fetch_feed", return_value=False), \
         patch.object(worker, "send_notification") as notify:
        worker.run_cycle()
    assert not notify.called


def test_events_allowed_by_default_user_defaults(login, db):
    login("kim", groups=[])
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    assert all(db.notify_event_enabled(e) for e in db._NOTIFY_EVENTS)
    assert db.user_wants_notification(kim, "feed_disabled") is True
    assert db.user_wants_notification(kim, "feed_first_error") is False
    assert db.user_wants_notification(kim, "native_feed_found") is False
    assert db.user_wants_notification(kim, "mass_feed_disable") is True       # admin message, no choice


def test_send_notification_admin_and_user_choice(login, db):
    login("kim", groups=[])
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    kim.apprise_tag = "kim"
    db.set_setting("notify_apprise_url", "http://apprise/notify")
    db.db.session.commit()
    with patch.object(notifications.requests, "post") as post:
        db.send_notification("feed_first_error", "t", "b", user=kim)
        assert not post.called                                   # user default off
        kim.notify_prefs = '{"feed_first_error": true}'
        db.send_notification("feed_first_error", "t", "b", user=kim)
        assert post.call_count == 1
        db.set_setting("notify_event_feed_first_error", "0")     # admin blocks it
        db.db.session.commit()
        db.send_notification("feed_first_error", "t", "b", user=kim)
        assert post.call_count == 1


def test_profile_notify_choices(login, db):
    c = login("kim", groups=[])
    html = c.get("/profile/notifications").data.decode()
    assert "notify_feed_first_error" in html and "notify_group_feed_unshared" not in html   # not a manager
    db.set_setting("notify_event_native_feed_found", "0")
    db.db.session.commit()
    assert "notify_native_feed_found" not in c.get("/profile/notifications").data.decode()
    r = c.post("/profile/notify-events", data={"notify_feed_first_error": "on"})
    assert r.status_code == 302
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    db.db.session.refresh(kim)
    assert db.user_wants_notification(kim, "feed_first_error") is True
    assert db.user_wants_notification(kim, "feed_disabled") is False      # was offered, not ticked
    assert db.user_wants_notification(kim, "native_feed_found") is False  # not offered, default stays


# ── Feed page, dismiss, API ───────────────────────────────────────────────

def test_preview_banner_and_dismiss(login, db):
    c, kim, f = _kim(login, db)
    assert b"eigenen Feed" not in c.get(f"/feeds/{f.id}/preview").data
    f.set_native_feeds("a@ex.org", [{"url": "https://ex.org/rss", "type": "rss"}])
    db.db.session.commit()
    html = c.get(f"/feeds/{f.id}/preview").data.decode()
    assert "eigenen Feed" in html and "https://ex.org/rss" in html
    assert "Öffnen" in html and "In Reader abonnieren" not in html   # no reader configured
    assert "btn btn-delete" in html and "abbestellen nicht vergessen" in html
    r = c.post(f"/feeds/{f.id}/native-feed/dismiss")
    assert r.status_code == 302
    assert "eigenen Feed" not in c.get(f"/feeds/{f.id}/preview").data.decode()


def test_dismiss_needs_edit_right(login, db):
    _, _, f = _kim(login, db)
    other = login("sam", groups=[])
    assert other.post(f"/feeds/{f.id}/native-feed/dismiss").status_code == 404


def test_api_lists_native_feeds(login, db):
    c, kim, f = _kim(login, db)
    f.set_native_feeds("a@ex.org", [{"url": "https://ex.org/rss", "type": "rss"}])
    kim.api_token = db.hash_token("T" * 40)
    db.db.session.commit()
    r = c.get(f"/api/v1/feeds/{f.feed_uuid}", headers={"Authorization": "Bearer " + "T" * 40})
    assert r.json["native_feeds"] == [{"url": "https://ex.org/rss", "type": "rss"}]


# ── Profile › feed reader ─────────────────────────────────────────────────

@pytest.mark.parametrize("url,ok", [
    ("", True),
    ("https://reader.example.org/i/?c=feed&a=add&url_rss={url}", True),
    ("javascript:window.open('https://reader.example.org/?url='+location.href)", False),
    ("https://reader.example.org/add?url=", False),           # placeholder missing
    ("ftp://reader.example.org/{url}", False),
    ("https://reader.example.org/ {url}", False),
])
def test_reader_url_validation(login, db, url, ok):
    c = login("kim", groups=[])
    r = c.post("/profile/reader", data={"reader_name": "FreshRSS", "reader_url": url})
    assert (r.status_code == 302) is ok
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    db.db.session.refresh(kim)
    assert (kim.reader_url or "") == (url if ok else "")


def test_reader_button_on_preview(login, db):
    c, kim, f = _kim(login, db)
    c.post("/profile/reader", data={"reader_name": "FreshRSS",
                                    "reader_url": "https://reader.example.org/add?u={url}"})
    f.set_native_feeds("a@ex.org", [{"url": "https://ex.org/rss?a=1&b=2", "type": "rss"}])
    db.db.session.commit()
    html = c.get(f"/feeds/{f.id}/preview").data.decode()
    assert html.count("In FreshRSS abonnieren") == 2           # header row (own feed) + hint
    assert "https://reader.example.org/add?u=https%3A%2F%2Fex.org%2Frss%3Fa%3D1%26b%3D2" in html
    assert c.get("/profile/reader").status_code == 200


# ── Conditional GET ───────────────────────────────────────────────────────

def test_rss_etag_304_and_stable_build_date(login, db, client):
    _, kim, f = _kim(login, db)
    db.db.session.add(db.Article(feed_id=f.id, article_hash="h1", subject="Mail", body_html="<p>x</p>",
                                 received_at=datetime(2026, 12, 1, 8, 0),
                                 created_at=datetime(2026, 12, 1, 8, 5)))
    db.db.session.commit()
    url = f"/feeds/{kim.user_uuid}/{f.feed_uuid}.xml"
    r1 = client.get(url)
    r2 = client.get(url)
    assert r1.status_code == 200 and r1.headers["ETag"] and r1.headers["ETag"] == r2.headers["ETag"]
    assert "Last-Modified" not in r1.headers
    assert b"<lastBuildDate>Tue, 01 Dec 2026 08:05:00 +0000</lastBuildDate>" in r1.data
    r3 = client.get(url, headers={"If-None-Match": r1.headers["ETag"]})
    assert r3.status_code == 304 and r3.data == b""
    # New article → new response
    db.db.session.add(db.Article(feed_id=f.id, article_hash="h2", subject="Neu", body_html="<p>y</p>",
                                 received_at=datetime(2026, 12, 2, 8, 0)))
    db.db.session.commit()
    assert client.get(url, headers={"If-None-Match": r1.headers["ETag"]}).status_code == 200


def test_opml_etag_304(login, db, client):
    _, kim, _ = _kim(login, db)
    url = f"/feeds/{kim.user_uuid}/feeds.opml"
    r1 = client.get(url)
    assert r1.status_code == 200 and r1.headers["ETag"]
    assert client.get(url, headers={"If-None-Match": r1.headers["ETag"]}).status_code == 304
