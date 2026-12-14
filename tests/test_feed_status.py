"""Feed status: one helper for badge, notice bar, toggle and API."""
import pytest
from newskill import config


@pytest.fixture
def kim(login, db):
    c = login("kim", groups=[])
    user = db.User.query.filter_by(oidc_sub="kim").first()

    def feed(title, **kw):
        f = db.Feed(user_id=user.id, title=title, imap_host=kw.pop("imap_host", "imap.example.com"), **kw)
        db.db.session.add(f)
        db.db.session.commit()
        return f
    return c, feed


@pytest.mark.parametrize("kw,status", [
    ({}, "active"),
    ({"error_count": 2, "last_error": "x"}, "error"),
    ({"is_active": False, "error_count": 5, "last_error": "x"}, "paused_errors"),
    ({"is_active": False}, "paused"),
    ({"is_active": False, "error_count": 5, "imap_host": None}, "account_missing"),
])
def test_feed_status(kim, db, kw, status):
    _, feed = kim
    assert db.feed_status(feed("f", **kw)) == status


def test_plural(db):
    assert db.plural(1, "Feed", "Feeds") == "1 Feed"
    assert db.plural(0, "Feed", "Feeds") == "0 Feeds"
    assert db.plural(2, "Feed wurde", "Feeds wurden") == "2 Feeds wurden"


def test_banner_on_feeds_and_dashboard(kim):
    c, feed = kim
    feed("ok")
    feed("kaputt", is_active=False, error_count=5, last_error="x")
    for path in ("/feeds", "/dashboard"):
        html = c.get(path).get_data(as_text=True)
        assert "1 Feed wurde nach wiederholten Abruffehlern pausiert." in html
        assert 'data-status="paused_errors"' in html
        assert "Pausiert (Fehler)" in html


def test_no_banner_without_auto_paused(kim):
    c, feed = kim
    feed("manuell", is_active=False)
    for path in ("/feeds", "/dashboard"):
        assert "notice-bar" not in c.get(path).get_data(as_text=True)


def test_reactivate_returns_to_origin(kim, db):
    c, feed = kim
    f = feed("kaputt", is_active=False, error_count=5, last_error="x")
    r = c.post("/feeds/reactivate-all", data={"back": "dashboard"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/dashboard")
    f = db.db.session.get(db.Feed, f.id)
    assert f.is_active and f.error_count == 0 and f.last_attempt is None
    assert c.post("/feeds/reactivate-all").headers["Location"].endswith("/feeds")
    assert c.post("/feeds/reactivate-all", data={"back": "https://evil"}).headers["Location"].endswith("/feeds")


def test_reactivate_skips_feeds_without_account(kim, db):
    c, feed = kim
    f = feed("ohne konto", is_active=False, error_count=5, imap_host=None)
    c.post("/feeds/reactivate-all")
    assert not db.db.session.get(db.Feed, f.id).is_active


def test_toggle_auto_paused_feed_acts_like_reactivate(kim, db):
    c, feed = kim
    f = feed("kaputt", is_active=False, error_count=5, last_error="x")
    d = c.post(f"/feeds/{f.id}/toggle").get_json()
    assert d["active"] and d["status"] == "active"
    assert 'data-status="active"' in d["badge"]
    f = db.db.session.get(db.Feed, f.id)
    assert f.error_count == 0 and f.last_error is None and f.last_attempt is None


def test_toggle_keeps_error_of_running_feed_until_paused(kim, db):
    c, feed = kim
    f = feed("wackelt", error_count=2, last_error="x")
    d = c.post(f"/feeds/{f.id}/toggle").get_json()
    assert d["status"] == "paused"          # pausing manually clears the errors
    d = c.post(f"/feeds/{f.id}/toggle").get_json()
    assert d["status"] == "active"


def test_banner_counts_all_groups_regardless_of_filter(login, db):
    c = login("kim", groups=["familie"])
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    grp = db.Group.query.filter_by(name="familie").first()
    for title, gid in (("privat", None), ("geteilt", grp.id)):
        db.db.session.add(db.Feed(user_id=kim.id, title=title, imap_host="imap.example.com", group_id=gid,
                                  is_active=False, error_count=5))
    db.db.session.commit()
    html = c.get("/feeds?group=private").get_data(as_text=True)
    assert "2 Feeds wurden nach wiederholten Abruffehlern pausiert." in html


def test_admin_pause_all_clears_errors_and_skips_missing_accounts(login, db):
    admin = login("boss", email="boss@example.com")
    login("kim", groups=[])
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    wackelt = db.Feed(user_id=kim.id, title="wackelt", imap_host="imap.example.com", error_count=2, last_error="x")
    ohne = db.Feed(user_id=kim.id, title="ohne konto", is_active=False)
    db.db.session.add_all([wackelt, ohne])
    db.db.session.commit()
    assert admin.post(f"/admin/users/{kim.id}/toggle-feeds").get_json() == {"active": False}
    assert db.feed_status(db.db.session.get(db.Feed, wackelt.id)) == "paused"
    assert admin.post(f"/admin/users/{kim.id}/toggle-feeds").get_json() == {"active": True}
    assert db.db.session.get(db.Feed, wackelt.id).is_active
    assert not db.db.session.get(db.Feed, ohne.id).is_active


def test_api_me_counts_like_feed_status(login, db):
    login("kim", groups=[])
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    kim.api_token = db._hash_api_token("T" * 40)
    db.db.session.add_all([
        db.Feed(user_id=kim.id, title="kaputt", imap_host="imap.example.com", is_active=False, error_count=5),
        db.Feed(user_id=kim.id, title="ohne konto", is_active=False, error_count=5),
    ])
    db.db.session.commit()
    me = db.app.test_client().get("/api/v1/me", headers={"Authorization": "Bearer " + "T" * 40}).get_json()
    assert me["feeds"]["paused_errors"] == 1


@pytest.fixture
def berlin(db, monkeypatch):
    """Time tests independent of the TZ environment variable."""
    from zoneinfo import ZoneInfo
    monkeypatch.setattr(config, "TZ", ZoneInfo("Europe/Berlin"))


def test_local_time_converts_utc(db, berlin):
    from datetime import datetime
    assert db.local_time(datetime(2026, 12, 4, 10, 0), "%H:%M") == "11:00"   # Berlin winter time
    assert db.local_time(datetime(2026, 7, 4, 10, 0), "%H:%M") == "12:00"    # summer time
    assert db.local_time(None) == ""


def test_feed_card_shows_last_fetch(kim, berlin):
    from datetime import datetime
    c, feed = kim
    feed("geholt", last_fetched=datetime(2026, 12, 4, 10, 5), last_attempt=datetime(2026, 12, 4, 10, 5))
    feed("wackelt", last_fetched=datetime(2026, 12, 4, 9, 0), last_attempt=datetime(2026, 12, 4, 10, 0), error_count=2)
    feed("nie", last_attempt=datetime(2026, 12, 4, 10, 0), error_count=1)
    feed("wartet")
    feed("pausiert", is_active=False)
    for path in ("/feeds", "/dashboard"):
        html = c.get(path).get_data(as_text=True)
        assert "Abgerufen 04.12. 11:05" in html
        assert "Zuletzt erfolgreich 04.12. 10:00" in html
        assert "Noch nie erfolgreich" in html
        assert "Abruf ausstehend" in html and "Nicht abgerufen" in html



def test_failed_fetch_waits_for_interval(kim, db):
    """After an error, retry only after the fetch interval, not in every worker cycle."""
    from datetime import datetime, timezone, timedelta
    from unittest.mock import patch
    import worker
    _, feed = kim
    f = feed("kaputt", imap_user="u", imap_pass_enc=db.fer.encrypt(b"pw").decode())
    assert worker._is_due(f)
    with patch.object(worker, "IMAPClient", side_effect=OSError("Temporary authentication failure")):
        worker.fetch_feed(f)
    f = db.db.session.get(db.Feed, f.id)
    assert f.error_count == 1 and f.last_attempt is not None and f.last_fetched is None
    assert not worker._is_due(f)
    f.last_attempt = datetime.now(timezone.utc) - timedelta(seconds=worker._feed_interval(f))
    assert worker._is_due(f)


def test_queue_fetch_keeps_last_success(kim, db):
    from datetime import datetime
    c, feed = kim
    f = feed("kaputt", is_active=False, error_count=5, last_fetched=datetime(2026, 12, 4, 9, 0),
             last_attempt=datetime(2026, 12, 4, 10, 0))
    c.post("/feeds/reactivate-all")
    f = db.db.session.get(db.Feed, f.id)
    assert f.last_attempt is None and f.last_fetched == datetime(2026, 12, 4, 9, 0)


def test_feed_without_credentials_not_due_every_cycle(kim, db):
    import worker
    _, feed = kim
    f = feed("ohne zugang")          # imap_host set, but no user/password
    worker.fetch_feed(f)
    assert db.db.session.get(db.Feed, f.id).last_attempt is not None
    assert not worker._is_due(db.db.session.get(db.Feed, f.id))


def test_admin_activate_all_resets_auto_paused(login, db):
    admin = login("boss", email="boss@example.com")
    login("kim", groups=[])
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    kaputt = db.Feed(user_id=kim.id, title="kaputt", imap_host="imap.example.com", is_active=False,
                     error_count=5, last_error="x")
    db.db.session.add(kaputt)
    db.db.session.commit()
    assert admin.post(f"/admin/users/{kim.id}/toggle-feeds").get_json() == {"active": True}
    f = db.db.session.get(db.Feed, kaputt.id)
    assert f.is_active and f.error_count == 0 and f.last_error is None and f.last_attempt is None
    assert db.feed_status(f) == "active"


def test_fetch_now_is_queued_not_synchronous(kim, db):
    from datetime import datetime
    from unittest.mock import patch
    import worker
    c, feed = kim
    f = feed("aktiv", last_attempt=datetime(2026, 12, 4, 10, 0))
    with patch.object(worker, "fetch_feed") as fetch:
        r = c.post(f"/feeds/{f.id}/fetch-now")
    assert r.status_code == 302 and not fetch.called
    assert db.db.session.get(db.Feed, f.id).last_attempt is None


def test_fetch_now_refuses_paused_feed(kim, db):
    from datetime import datetime
    c, feed = kim
    f = feed("pausiert", is_active=False, last_attempt=datetime(2026, 12, 4, 10, 0))
    c.post(f"/feeds/{f.id}/fetch-now")
    assert db.db.session.get(db.Feed, f.id).last_attempt is not None
    assert "erst aktivieren" in c.get("/feeds").get_data(as_text=True)


def test_fetch_now_button_only_for_active_feeds(kim):
    c, feed = kim
    a = feed("aktiv")
    p = feed("pausiert", is_active=False)
    html = c.get("/feeds").get_data(as_text=True)
    assert f"/feeds/{a.id}/fetch-now" in html and f"/feeds/{p.id}/fetch-now" not in html
