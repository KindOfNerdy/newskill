"""Interface language: profile setting, browser, instance default."""


from flask import has_app_context
from flask_babel import refresh
from newskill import notifications, settings


def _nav(client, **headers):
    # The `db` fixture keeps one app context open for the whole test, and Flask-Babel remembers the
    # locale per app context. Real requests each get a fresh one; here we have to forget it by hand.
    if has_app_context():
        refresh()
    return client.get("/dashboard", headers=headers).data.decode()


def test_browser_language_decides(login):
    c = login("anna")
    assert '<span class="nav-label">Mailboxes</span>' in _nav(c, **{"Accept-Language": "en-US,en;q=0.9"})
    assert '<html lang="en">' in _nav(c, **{"Accept-Language": "en"})
    german = _nav(c, **{"Accept-Language": "de-DE,de;q=0.9,en;q=0.5"})
    assert '<span class="nav-label">Postfächer</span>' in german and '<html lang="de">' in german


def test_unknown_browser_language_falls_back_to_instance_default(login, db):
    c = login("anna")
    assert "Postfächer" in _nav(c, **{"Accept-Language": "fr-FR"})          # suite default: de
    db.set_setting("default_language", "en")
    db.db.session.commit()
    settings._settings_cache_ts = 0.0
    assert "Mailboxes" in _nav(c, **{"Accept-Language": "fr-FR"})
    assert "Mailboxes" in _nav(c)                                            # no header at all


def test_profile_language_beats_browser(login, db):
    c = login("anna")
    r = c.post("/profile/language", data={"language": "en"})
    assert r.status_code == 302
    assert db.User.query.filter_by(oidc_sub="anna").first().language == "en"
    assert "Mailboxes" in _nav(c, **{"Accept-Language": "de"})
    c.post("/profile/language", data={"language": ""})                       # back to automatic
    assert "Postfächer" in _nav(c, **{"Accept-Language": "de"})


def test_profile_language_rejects_unknown_code(login):
    c = login("anna")
    assert c.post("/profile/language", data={"language": "xx"}).status_code == 400


def test_language_pickers(login, db):
    c = login("boss", email="boss@example.com")
    page = c.get("/profile/appearance", headers={"Accept-Language": "en"}).data.decode()
    assert "Automatic (browser language)" in page and ">Deutsch</option>" in page and ">English</option>" in page
    r = c.post("/admin/settings/general", data={"site_title": "Newskill", "footer_text": "", "default_language": "en"})
    assert r.status_code == 302
    settings._settings_cache_ts = 0.0
    assert db.get_setting("default_language") == "en"
    c.post("/admin/settings/general", data={"site_title": "Newskill", "footer_text": "", "default_language": "xx"})
    settings._settings_cache_ts = 0.0
    assert db.get_setting("default_language") == "en"                       # unknown code is ignored


# ── Texts from the Python code ──────────────────────────────

EN = {"Accept-Language": "en"}


def _mailbox(db, sub):
    u = db.User.query.filter_by(oidc_sub=sub).first()
    a = db.MailAccount(user_id=u.id, name="Box", imap_host="imap.example.com", imap_user=f"{sub}@example.com")
    a.imap_pass = "x"
    db.db.session.add(a)
    db.db.session.commit()
    return u, a


def test_flash_and_pages_in_english(login, db):
    c = login("anna")
    _mailbox(db, "anna")
    refresh()
    page = c.post("/feeds/create", data={"title": "T", "mail_account_id": "1", "imap_folder": "T"},
                  headers=EN, follow_redirects=True).data.decode()
    assert "Feed created! The first articles arrive with the next fetch." in page
    assert "Copy RSS link" in page and "No articles in this feed yet." in page
    assert "Feed erstellt" not in page


def test_api_errors_follow_the_token_owners_language(login, db, client):
    c = login("anna")
    token = c.post("/profile/api-token/generate", follow_redirects=True)
    u = db.User.query.filter_by(oidc_sub="anna").first()
    import hashlib
    u.api_token = hashlib.sha256(b"secret").hexdigest()
    db.db.session.commit()
    auth = {"Authorization": "Bearer secret"}
    refresh()
    assert client.get("/api/v1/feeds/does-not-exist", headers=auth).get_json()["error"] == "Feed nicht gefunden"
    u.language = "en"
    db.db.session.commit()
    refresh()
    assert client.get("/api/v1/feeds/does-not-exist", headers=auth).get_json()["error"] == "Feed not found"


def test_stored_imap_error_is_shown_in_the_readers_language(login, db):
    from newskill import imap_errors
    from imapclient.exceptions import LoginError
    assert imap_errors.stored(LoginError("[AUTHENTICATIONFAILED]")) == "@imap/login"
    assert imap_errors.stored(ValueError("anything else")) == "anything else"
    c = login("anna")
    u, a = _mailbox(db, "anna")
    f = db.Feed(user_id=u.id, mail_account_id=a.id, title="T", error_count=1, last_error="@imap/login")
    db.db.session.add(f)
    db.db.session.commit()
    refresh()
    assert "Anmeldung fehlgeschlagen" in c.get("/feeds", headers={"Accept-Language": "de"}).data.decode()
    refresh()
    english = c.get("/feeds", headers=EN).data.decode()
    assert "Login failed – check user name and password." in english and "@imap/login" not in english
    f.last_error = "some raw server message"                    # unknown causes stay verbatim
    db.db.session.commit()
    refresh()
    assert "some raw server message" in c.get("/feeds", headers=EN).data.decode()


def test_notifications_use_the_recipients_language(login, db):
    from unittest.mock import patch
    import worker
    login("anna"); login("ben")
    db.set_setting("notify_apprise_url", "http://apprise.example/notify/x")
    feeds = []
    for sub, lang in (("anna", "en"), ("ben", "de")):
        u, a = _mailbox(db, sub)
        u.language, u.apprise_tag = lang, sub
        f = db.Feed(user_id=u.id, mail_account_id=a.id, title=f"Feed {sub}", is_active=False, error_count=5)
        db.db.session.add(f)
        feeds.append(f)
    db.db.session.commit()
    settings._settings_cache_ts = 0.0
    with patch.object(notifications.requests, "post") as post:
        worker._notify_feeds_disabled(feeds)
    sent = {call.kwargs["json"]["tag"]: call.kwargs["json"] for call in post.call_args_list}
    assert sent["anna"]["title"] == "1 feed paused automatically"
    assert sent["anna"]["body"] == "These feeds were paused automatically after too many errors: Feed anna"
    assert sent["ben"]["title"] == "1 Feed automatisch pausiert"


def test_rss_fallback_texts_use_the_instance_language_not_the_fetchers(login, db, client):
    login("anna")
    u, a = _mailbox(db, "anna")
    f = db.Feed(user_id=u.id, mail_account_id=a.id, title="T")
    db.db.session.add(f)
    db.db.session.flush()
    db.db.session.add(db.Article(feed_id=f.id, article_hash="h", subject="", sender="", body_html="<p>x</p>", is_sanitized=True))
    db.db.session.commit()
    url = f.public_url.replace("http://localhost", "")
    refresh()
    xml = client.get(url, headers=EN).data.decode()
    assert "(kein Betreff)" in xml and "<language>de</language>" in xml        # suite default: de
    db.set_setting("default_language", "en")
    db.db.session.commit()
    settings._settings_cache_ts = 0.0
    refresh()
    xml = client.get(url, headers={"Accept-Language": "de"}).data.decode()
    assert "(no subject)" in xml and "<language>en</language>" in xml


def test_existing_instances_stay_german_after_the_update(login, db):
    login("anna")                                     # an instance with users, from before v14.0 …
    u, a = _mailbox(db, "anna")
    f = db.Feed(user_id=u.id, mail_account_id=a.id, title="T", error_count=1,
                last_error="Server nicht gefunden – Adresse prüfen.")
    db.db.session.add(f)
    db.db.session.delete(db.db.session.get(db.Setting, "i18n_initialized"))    # … that has never run v14
    db.db.session.commit()
    db.run_migrations()
    assert db.db.session.get(db.Setting, "default_language").value == "de"
    assert db.db.session.get(db.Feed, f.id).last_error == "@imap/host"         # old German sentence → code


def test_new_instances_stay_english_after_a_restart(login, db):
    assert db.db.session.get(db.Setting, "i18n_initialized") is not None       # set by the very first start
    login("anna")
    db.run_migrations()                                                         # container restart
    assert db.db.session.get(db.Setting, "default_language") is None


def test_regional_and_wildcard_language_tags(login):
    c = login("anna")
    assert "Postfächer" in _nav(c, **{"Accept-Language": "de-AT,en;q=0.5"})    # region counts as its language
    assert "Mailboxes" in _nav(c, **{"Accept-Language": "en-GB,de;q=0.8"})
    assert "Postfächer" in _nav(c, **{"Accept-Language": "*"})                 # decides nothing → suite default de


def test_dates_and_stats_labels_follow_the_language(db):
    from datetime import date, datetime, timezone
    from newskill import stats
    assert stats.bucket_label(date(2026, 12, 7), "week", "en") == "W50"
    assert stats.bucket_label(date(2026, 12, 7), "day", "en") == "Dec 7"
    assert stats.bucket_title(date(2026, 12, 6), "day", date(2026, 11, 1), date(2026, 12, 9), "en") == "Sun, Dec 6, 2026"
    assert stats.bucket_title(date(2026, 11, 30), "week", date(2026, 11, 1), date(2026, 12, 9), "en") == "W49 · Nov 30 – Dec 6, 2026"
    assert stats.weekdays_short("en")[0] == "Mon" and stats.weekdays_short("fr")[0] == "Mon"
    dt = datetime(2026, 12, 6, 14, 5, tzinfo=timezone.utc)
    with db.app.test_request_context(headers={"Accept-Language": "en"}):
        assert db.local_time(dt, "%d.%m.%Y") == "Dec 6, 2026"
        assert db.long_date(dt) == "Sunday, December 6, 2026"
    with db.app.test_request_context(headers={"Accept-Language": "de"}):
        refresh()
        assert db.local_time(dt, "%d.%m.%Y") == "06.12.2026"
        assert db.long_date(dt) == "Sonntag, 6. Dezember 2026"
