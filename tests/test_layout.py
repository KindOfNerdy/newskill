"""Sidebar in the admin area and in the profile, split settings."""
import re

import pytest
from newskill import settings


def _active_items(html):
    """Texts of the sidebar entries with aria-current."""
    return [re.sub(r"<[^>]+>", "", m).strip()
            for m in re.findall(r'<a class="sidebar-item active"[^>]*aria-current="page">(.*?)</a>', html, re.S)]


@pytest.fixture
def admin(login):
    return login("alex", groups=["admin"])


@pytest.mark.parametrize("url,active", [
    ("/admin", "Übersicht"),
    ("/admin/users", "Nutzer"),
    ("/admin/groups", "Gruppen"),
    ("/admin/feeds", "Alle Feeds"),
    ("/admin/settings/general", "Allgemein"),
    ("/admin/settings/feeds", "Feeds & RSS"),
    ("/admin/settings/security", "Sicherheit"),
    ("/admin/settings/notifications", "Benachrichtigungen"),
])
def test_admin_sidebar_marks_current_page(admin, url, active):
    r = admin.get(url)
    assert r.status_code == 200
    html = r.data.decode()
    assert 'aria-label="Administration"' in html
    assert _active_items(html) == [active.replace("&", "&amp;")]


def test_user_detail_keeps_users_active(admin, db):
    uid = db.User.query.filter_by(oidc_sub="alex").first().id
    assert _active_items(admin.get(f"/admin/users/{uid}").data.decode()) == ["Nutzer"]


def test_settings_index_redirects_to_general(admin):
    r = admin.get("/admin/settings")
    assert r.status_code == 302 and r.headers["Location"].endswith("/admin/settings/general")
    assert admin.get("/admin/settings/unbekannt").status_code == 404


def test_settings_sections_only_save_own_fields(admin, db):
    # Notifications: both checkboxes off
    admin.post("/admin/settings/notifications", data={"notify_apprise_url": "http://apprise/notify/x",
                                                      "notify_admin_tag": "ops",
                                                      "notify_mass_disable_threshold": "4"})
    # Another section must not touch the checkboxes again
    admin.post("/admin/settings/security", data={"session_lifetime": "60", "login_oidc": "1"})
    admin.post("/admin/settings/feeds", data={"max_rss_articles": "25", "max_articles_per_feed": "100",
                                              "max_feed_errors": "3"})
    settings._settings_cache_ts = 0.0
    assert db.get_setting("notify_event_feed_disabled") == "0"
    assert db.get_setting("notify_admin_tag") == "ops"
    assert db.get_setting("session_lifetime") == "60"
    assert db.get_setting("max_rss_articles") == "25"
    assert db.get_setting("site_title", db.APP_NAME) == db.APP_NAME   # general untouched


def test_settings_general_saves_branding(admin, db):
    admin.post("/admin/settings/general", data={"site_title": "Mein Newskill", "footer_text": "Fuß",
                                                "default_theme": "theme-nord"})
    settings._settings_cache_ts = 0.0
    assert db.get_setting("site_title") == "Mein Newskill"
    assert db.get_setting("default_theme") == "theme-nord"


def test_test_notification_redirects_to_notifications(admin):
    r = admin.post("/admin/settings/test-notification", data={"notify_apprise_url": ""})
    assert r.headers["Location"].endswith("/admin/settings/notifications")


@pytest.mark.parametrize("url,active", [
    ("/profile", "Übersicht"),
    ("/profile/groups", "Gruppen"),
    ("/profile/appearance", "Erscheinungsbild"),
    ("/profile/api", "API-Zugang"),
    ("/profile/notifications", "Benachrichtigungen"),
])
def test_profile_sidebar(login, url, active):
    c = login("kim", groups=["family"])         # „Gruppen“ is in the sidebar only for members
    r = c.get(url)
    assert r.status_code == 200
    html = r.data.decode()
    assert 'aria-label="Profil"' in html
    assert _active_items(html) == [active]


def test_profile_apprise_tag_redirects_to_notifications(login):
    c = login("kim", groups=[])
    r = c.post("/profile/apprise-tag", data={"apprise_tag": "kim"})
    assert r.headers["Location"].endswith("/profile/notifications")


def test_profile_requires_login(client):
    for url in ["/profile", "/profile/api", "/profile/groups"]:
        assert client.get(url).status_code == 302
