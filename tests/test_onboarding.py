"""First start (dashboard steps, redirects), group elements only with groups, article HTML."""
import pytest

from newskill.sanitize import sanitize_html
from newskill import config, settings


def _user(db, sub):
    return db.User.query.filter_by(oidc_sub=sub).first()


def _account(db, owner):
    a = db.MailAccount(user_id=owner.id, name="Postfach", imap_host="imap.example.com",
                       imap_user=f"{owner.oidc_sub}@example.com")
    a.imap_pass = "geheim"
    db.db.session.add(a)
    db.db.session.commit()
    return a


def _feed(db, account, title="Newsletter"):
    f = db.Feed(user_id=account.user_id, mail_account_id=account.id, title=title)
    db.db.session.add(f)
    db.db.session.commit()
    return f


# ── First start ─────────────────────────────────────────────

def test_dashboard_without_anything_shows_setup_steps(login):
    c = login("neu")
    html = c.get("/dashboard").data.decode()
    assert "Los geht's" in html
    assert "Postfach verbinden" in html
    assert "Feed anlegen</a>" not in html          # step 2 only with a mailbox
    assert "Reader eintragen" in html
    assert "Schnellzugriff" not in html            # on first start only the card guides
    assert "Ausblenden" not in html


def test_dashboard_with_account_marks_step_one_done(login, db):
    c = login("neu")
    _account(db, _user(db, "neu"))
    html = c.get("/dashboard").data.decode()
    assert '<li class="done">' in html
    assert "Feed anlegen</a>" in html


def test_dashboard_with_feed_keeps_setup_until_reader(login, db):
    c = login("neu")
    _feed(db, _account(db, _user(db, "neu")))
    html = c.get("/dashboard").data.decode()
    assert "Los geht's" in html and "Ausblenden" in html
    assert html.count('<li class="done">') == 2       # mailbox and feed done, reader open
    assert "Schnellzugriff" in html


def test_dashboard_with_feed_and_reader_hides_setup(login, db):
    c = login("neu")
    u = _user(db, "neu")
    _feed(db, _account(db, u))
    u.reader_url = "https://reader.example.com/add?url={url}"
    db.db.session.commit()
    assert "Los geht's" not in c.get("/dashboard").data.decode()


def test_feed_create_without_account_goes_to_account_create(login):
    c = login("neu")
    r = c.get("/feeds/create")
    assert r.status_code == 302 and r.headers["Location"].endswith("/accounts/create")


def test_first_account_leads_to_feed_create(login, db):
    c = login("neu")
    r = c.post("/accounts/create", data={"name": "Postfach", "imap_host": "imap.example.com", "imap_port": "993",
                                      "imap_user": "neu@example.com", "imap_pass": "x", "fetch_interval": "900"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/feeds/create")
    # With an existing feed it goes to the mailbox list as before
    _feed(db, db.MailAccount.query.first())
    r = c.post("/accounts/create", data={"name": "Zweites", "imap_host": "imap.example.com", "imap_port": "993",
                                      "imap_user": "neu2@example.com", "imap_pass": "x", "fetch_interval": "900"})
    assert r.headers["Location"].endswith("/accounts")


def test_new_feed_opens_its_page(login, db):
    c = login("neu")
    acc = _account(db, _user(db, "neu"))
    r = c.post("/feeds/create", data={"title": "Heise", "mail_account_id": str(acc.id), "imap_folder": "Heise"})
    f = db.Feed.query.filter_by(title="Heise").first()
    assert r.status_code == 302 and r.headers["Location"].endswith(f"/feeds/{f.id}/preview")


# ── Groups only if there are any ───────────────────────────

def test_no_group_elements_without_groups(login, db):
    c = login("solo")
    f = _feed(db, _account(db, _user(db, "solo")))
    assert "Sichtbarkeit" not in c.get("/feeds/create").data.decode()
    assert "Sichtbarkeit" not in c.get(f"/feeds/{f.id}/edit").data.decode()
    assert "/profile/groups" not in c.get("/profile").data.decode()


def test_group_elements_with_groups(login, db):
    c = login("team", groups=["family"])
    f = _feed(db, _account(db, _user(db, "team")))
    assert "Sichtbarkeit" in c.get("/feeds/create").data.decode()
    assert "Sichtbarkeit" in c.get(f"/feeds/{f.id}/edit").data.decode()
    assert "/profile/groups" in c.get("/profile").data.decode()


# ── Article HTML ────────────────────────────────────────────

@pytest.mark.parametrize("html,expected", [
    ('<img data-src="https://cdn.example.com/a.png">', 'src="https://cdn.example.com/a.png"'),
    ('<img src="data:image/gif;base64,R0lGOD" data-src="https://cdn.example.com/a.png">',
     'src="https://cdn.example.com/a.png"'),
    ('<img data-lazy-src="//cdn.example.com/b.png">', 'src="https://cdn.example.com/b.png"'),
    ('<img src=data:image/gif;base64,R0lGOD data-src=https://cdn.example.com/c.png>', 'src="https://cdn.example.com/c.png"'),
])
def test_lazy_images_get_real_source(html, expected):
    assert expected in sanitize_html(html)


def test_lazy_does_not_replace_real_source():
    out = sanitize_html('<img src="https://example.com/real.png" data-src="https://example.com/other.png">')
    assert 'src="https://example.com/real.png"' in out and "other.png" not in out


def test_relative_lazy_image_with_base():
    out = sanitize_html('<head><base href="https://news.example.com/"></head><img data-src="img/a.png">')
    assert 'src="https://news.example.com/img/a.png"' in out


def test_relative_urls_use_base_href():
    html = ('<html><head><base href="https://news.example.com/issue/"></head><body>'
            '<a href="/archiv">Archiv</a><a href="next.html">Weiter</a><img src="img/x.png"></body></html>')
    out = sanitize_html(html)
    assert 'href="https://news.example.com/archiv"' in out
    assert 'href="https://news.example.com/issue/next.html"' in out
    assert 'src="https://news.example.com/issue/img/x.png"' in out


def test_relative_urls_without_base_are_dropped():
    out = sanitize_html('<a href="/archiv">Archiv</a><img src="/x.png"><a href="//cdn.example.com/y">Y</a>')
    assert 'href="/archiv"' not in out and 'src="/x.png"' not in out
    assert ">Archiv</a>" in out                      # text stays, only the link is dropped
    assert 'href="https://cdn.example.com/y"' in out


def test_absolute_and_mailto_untouched():
    out = sanitize_html('<a href="https://example.com/a?x=1&amp;y=2">A</a><a href="mailto:a@example.com">M</a>')
    assert 'href="https://example.com/a?x=1&amp;y=2"' in out and 'href="mailto:a@example.com"' in out


# ── Feed page after creation ────────────────────────────────

def test_preview_shows_rss_link_and_first_fetch_hint(login, db):
    c = login("neu")
    f = _feed(db, _account(db, _user(db, "neu")))
    html = c.get(f"/feeds/{f.id}/preview").data.decode()
    assert "RSS-Link kopieren" in html and f.public_url in html
    assert "erste Abruf" in html


def test_preview_empty_after_fetch_offers_fetch_now(login, db):
    from datetime import datetime, timezone
    c = login("neu")
    f = _feed(db, _account(db, _user(db, "neu")))
    f.last_fetched = datetime.now(timezone.utc)
    db.db.session.commit()
    html = c.get(f"/feeds/{f.id}/preview").data.decode()
    assert "Jetzt abrufen" in html
    r = c.post(f"/feeds/{f.id}/fetch-now", data={"back": "preview"})
    assert r.headers["Location"].endswith(f"/feeds/{f.id}/preview")
    assert c.post(f"/feeds/{f.id}/fetch-now").headers["Location"].endswith("/feeds")


# ── Tracking pixels ─────────────────────────────────────────

@pytest.mark.parametrize("tag", [
    '<img src="https://t.example.com/d.gif" width="1" height="1">',
    '<img src="https://t.example.com/x.gif" width="0" height="0" alt="">',
    '<img src="https://t.example.com/x.gif" style="width:1px;height:1px">',
    '<img src="https://t.example.com/x.gif" style="display: none">',
    '<img src="https://t.example.com/x.gif" style="visibility:hidden">',
    '<img src="https://mail.example.com/track/open/abc123">',
    '<img src="https://github.com/notifications/beacon/ABC.gif">',
    '<img src="https://x.example.com/wf/open?upn=abc">',
    '<img src=https://t.example.com/o.gif width=1 height=1>',
    '<img src="https://t.example.com/x.gif" style="height:1px !important">',
])
def test_tracking_pixels_are_removed(tag):
    out = sanitize_html(f"<p>Text</p>{tag}")
    assert "<img" not in out and "Text" in out


@pytest.mark.parametrize("tag", [
    '<img src="https://cdn.example.com/hero.png" width="600" height="300">',
    '<img src="https://cdn.example.com/hero.png" style="width:100%;height:auto">',
    '<img src="https://cdn.example.com/logo.png" style="max-width:120px;line-height:1px">',
    '<img src="https://cdn.example.com/open-source.png">',
    '<img src="https://cdn.example.com/pixelart/cat.png">',
    '<img src="https://cdn.example.com/img/pixel.png">',
    '<img src=https://cdn.example.com/hero.png width=600>',
])
def test_real_images_stay(tag):
    assert "<img" in sanitize_html(tag)


@pytest.mark.parametrize("hidden", [
    '<span style="color:transparent;display:none;height:0">Preview text</span>',
    '<div style="display: none !important"><p>Preview <b>text</b></p></div>',
    '<div hidden>Preview text</div>',
    '<table><tr><td style="display:none">Preview text</td><td>Cell</td></tr></table>',
])
def test_hidden_elements_are_removed(hidden):
    # feed readers drop inline styles and would show hidden text such as the inbox preview
    out = sanitize_html(f"<p>Before</p>{hidden}<p>After</p>")
    assert "Preview" not in out and "Before" in out and "After" in out


def test_hidden_element_with_nested_same_tag_is_removed_completely():
    out = sanitize_html('<div style="display:none"><div>a</div><div>b</div></div><div>Visible</div>')
    assert "a</div>" not in out and ">b<" not in out and "Visible" in out


@pytest.mark.parametrize("visible", [
    '<div style="max-height:200px;overflow:hidden">Teaser</div>',
    '<div style="font-size:0"><span style="font-size:16px">Teaser</span></div>',
    '<div style="display:block">Teaser</div>',
    '<a href="https://example.com/" style="mso-hide:all">Teaser</a>',
    '<div style="visibility:hidden"><p style="visibility:visible">Teaser</p></div>',
    '<div style="max-height:0;overflow:hidden">Teaser</div>',
    '<a href="https://example.com/" title="The hidden costs">Teaser</a>',
    '<div class="mobile hidden">Teaser</div>',
    '<div data-x=hidden>Teaser</div>',
    '<img alt=Don\'t src="https://cdn.example.com/a.png"><p>Teaser</p><span style="display:none">pre</span>',
])
def test_visible_elements_stay(visible):
    assert "Teaser" in sanitize_html(visible)


def test_filler_runs_are_removed_but_soft_hyphens_in_words_stay():
    out = sanitize_html("<p>Intro&#x2007;&#x34f; &#x2007;&#x34f; &#x2007;&#x34f; &#x2007;&#x34f;Text "
                        "Silben&shy;trennung</p>")
    assert "&#x34f;" not in out and "\u034f" not in out and "Text" in out
    assert "Silben&shy;trennung" in out or "Silben\u00adtrennung" in out


def test_feed_image_skips_tracking_pixel(db):
    import worker
    owner = db.User(oidc_sub="pix", email="pix@example.com")
    db.db.session.add(owner)
    db.db.session.commit()
    f = _feed(db, _account(db, owner))
    db.db.session.add(db.Article(feed_id=f.id, article_hash="h1", subject="s", is_sanitized=False,
                                 body_html='<img src="https://t.example.com/d.gif" width="1" height="1">'
                                           '<img src="https://cdn.example.com/logo.png">'))
    db.db.session.commit()
    worker._detect_feed_image(f)
    assert f.image_auto_url == "https://cdn.example.com/logo.png"


# ── Data migration ──────────────────────────────────────────

def test_migration_renames_default_title_and_resanitizes(db):
    from newskill.sanitize import SANITIZE_VERSION
    owner = db.User(oidc_sub="mig", email="mig@example.com")
    db.db.session.add(owner)
    db.db.session.commit()
    f = _feed(db, _account(db, owner))
    f.image_auto_url = "https://t.example.com/d.gif"
    db.db.session.add(db.Article(feed_id=f.id, article_hash="h1", subject="s", is_sanitized=True,
                                 body_html='<p>x</p><img src="https://t.example.com/d.gif" width="1" height="1">'))
    db.set_setting("site_title", "Newskill Pro")
    db.set_setting("footer_text", "Meine Instanz")
    db.set_setting("sanitize_version", "1")
    db.db.session.commit()
    db.run_migrations()
    settings._settings_cache_ts = 0.0
    assert db.get_setting("site_title") == "Newskill"
    assert db.get_setting("footer_text") == "Meine Instanz"          # custom text stays
    assert db.get_setting("sanitize_version") == str(SANITIZE_VERSION)
    art = db.Article.query.first()
    assert art.is_sanitized is False and db.db.session.get(db.Feed, f.id).image_auto_url is None
    db.resanitize_pending()
    db.db.session.expire_all()                        # resanitize_pending works in its own session
    assert "<img" not in db.Article.query.first().body_html
    # a second run touches nothing anymore
    db.run_migrations()
    assert db.Article.query.first().is_sanitized is True


# ── IMAP errors in plain text ───────────────────────────────

def test_imap_errors_friendly():
    import socket, ssl
    from newskill import imap_errors as ie
    from imapclient.exceptions import LoginError, IMAPClientError
    assert ie.friendly(socket.gaierror(8, "nodename nor servname provided, or not known")) == ie.HOST
    assert ie.friendly(ConnectionRefusedError(61, "Connection refused")) == ie.REFUSED
    assert ie.friendly(TimeoutError("timed out")) == ie.TIMEOUT
    assert ie.friendly(ssl.SSLError(1, "[SSL: WRONG_VERSION_NUMBER] wrong version number")) == ie.NO_TLS
    assert ie.friendly(LoginError("b'[AUTHENTICATIONFAILED] Invalid credentials'")) == ie.LOGIN
    assert ie.friendly(IMAPClientError("select failed: Mailbox doesn't exist: Foo")) == ie.FOLDER
    assert ie.friendly(OSError("[Errno 8] nodename nor servname provided")) == ie.HOST
    assert ie.friendly(ValueError("etwas anderes")) == "etwas anderes"
    assert ie.friendly(RuntimeError("relation feeds does not exist")) == "relation feeds does not exist"
    assert ie.friendly(ValueError("etwas anderes"), fallback="Verbindung fehlgeschlagen") == "Verbindung fehlgeschlagen"


def test_folder_list_error_is_friendly(login, db):
    import socket
    from unittest.mock import patch
    from newskill import imap_errors as ie
    c = login("neu")
    acc = _account(db, _user(db, "neu"))
    with patch("imapclient.IMAPClient", side_effect=socket.gaierror(8, "nodename nor servname provided")):
        r = c.get(f"/accounts/{acc.id}/folders")
    assert r.status_code == 500 and r.get_json()["error"] == ie.HOST


# ── Custom logo and favicon ─────────────────────────────────

def test_custom_logo_replaces_symbol_and_can_be_removed(login, db):
    import os
    c = login("boss", email="boss@example.com")
    os.makedirs(db.BRANDING_DIR, exist_ok=True)
    paths = [os.path.join(db.BRANDING_DIR, n) for n in ("Logo.png", "favicon.png")]
    try:
        html = c.get("/dashboard").data.decode()
        assert "brand-symbol" in html and "header-logo-text" in html
        assert "/static/icons/favicon-32.png" in html
        for p in paths:
            open(p, "wb").write(b"x")
        html = c.get("/dashboard").data.decode()
        assert "header-logo-img" in html and "brand-symbol" not in html     # logo replaces symbol and name
        assert "/static/branding/favicon.png" in html
        assert 'name="remove_logo"' in c.get("/admin/settings/general").data.decode()
        # each trash button submits the form with its own field
        r = c.post("/admin/settings/general", data={"site_title": "Newskill", "footer_text": "Newskill", "remove_logo": "1"})
        assert r.status_code == 302 and not os.path.exists(paths[0]) and os.path.exists(paths[1])
        c.post("/admin/settings/general", data={"site_title": "Newskill", "footer_text": "Newskill", "remove_favicon": "1"})
        assert not any(os.path.exists(p) for p in paths)
        assert 'name="remove_logo"' not in c.get("/admin/settings/general").data.decode()
        assert "brand-symbol" in c.get("/dashboard").data.decode()
    finally:
        for p in paths:
            if os.path.exists(p):
                os.remove(p)


def test_footer_version_link_and_empty_text(login, db, monkeypatch):
    c = login("neu")
    html = c.get("/dashboard").data.decode()
    assert '<span class="footer-version">dev</span>' in html           # no link without a repo
    monkeypatch.setattr(config, "REPO_URL", "https://example.com/o/r")
    monkeypatch.setattr(config, "APP_VERSION", "v13.6")
    assert 'href="https://example.com/o/r/releases/tag/v13.6"' in c.get("/dashboard").data.decode()
    monkeypatch.setattr(config, "APP_VERSION", "edge-c1bbfb9")
    assert 'href="https://example.com/o/r/commit/c1bbfb9"' in c.get("/dashboard").data.decode()
    db.set_setting("footer_text", "")
    db.db.session.commit()
    footer = c.get("/dashboard").data.decode().split("<footer>")[1].split("</footer>")[0]
    assert "&mdash;" not in footer and "edge-c1bbfb9" in footer        # empty text: only the version


def test_feed_cards_link_to_feed_page(login, db):
    c = login("neu")
    f = _feed(db, _account(db, _user(db, "neu")))
    acc = db.MailAccount.query.first()
    html = c.get("/accounts").data.decode()
    assert f'data-href="/accounts/{acc.id}/edit"' in html                         # mailbox card
    assert f'<a href="/accounts/{acc.id}/edit" class="acc-card-name link-strong">' in html
    for url in ("/feeds", "/dashboard"):
        html = c.get(url).data.decode()
        assert f'data-href="/feeds/{f.id}/preview"' in html                      # whole card
        assert f'<a href="/feeds/{f.id}/preview" class="feed-card-name link-strong">' in html   # title


def test_classes_are_stripped():
    """Classes from newsletters (header, container …) would collide with the app's CSS."""
    out = sanitize_html('<table class="header"><tr><td class="container" style="color:red">x</td></tr></table>'
                        '<a class="btn" href="https://example.com/">Link</a>')
    assert "class=" not in out
    assert 'style="color:red;"' in out and 'href="https://example.com/"' in out


def test_resanitize_from_v2_keeps_feed_images(db):
    owner = db.User(oidc_sub="v2", email="v2@example.com")
    db.db.session.add(owner)
    db.db.session.commit()
    f = _feed(db, _account(db, owner))
    f.image_auto_url = "https://cdn.example.com/logo.png"
    db.db.session.add(db.Article(feed_id=f.id, article_hash="h1", subject="s", is_sanitized=True,
                                 body_html='<div class="header">x</div>'))
    db.set_setting("sanitize_version", "2")
    db.db.session.commit()
    db.run_migrations()
    db.resanitize_pending()
    db.db.session.expire_all()
    assert "class=" not in db.Article.query.first().body_html
    assert db.db.session.get(db.Feed, f.id).image_auto_url == "https://cdn.example.com/logo.png"
