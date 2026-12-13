"""REST API v1: auth, endpoints, errors, rate limits, token migration."""
from datetime import datetime

import pytest
from sqlalchemy import text

PLAIN = "PLAINTOKEN_abcdefghijklmnopqrstuvwxyz0123456"


@pytest.fixture
def api(login, db, client):
    """User 'kim' with a token, one active feed and one feed paused because of errors (with articles)."""
    login("kim", groups=[])
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    kim.api_token = db._hash_api_token(PLAIN)
    kim.api_token_hint = PLAIN[-8:]
    # imap_host: feeds with a mailbox – without one a feed counts as "account missing" and is not reactivated
    active = db.Feed(user_id=kim.id, title="Beta", imap_host="imap.example.com")
    paused = db.Feed(user_id=kim.id, title="alpha", is_active=False, error_count=5, last_error="x",
                     imap_host="imap.example.com")
    db.db.session.add_all([active, paused])
    db.db.session.commit()
    for i in range(3):
        db.db.session.add(db.Article(feed_id=active.id, article_hash=f"h{i}", subject=f"Mail {i}",
                                     sender="x@y", body_html=f"<p>{i}</p>",
                                     received_at=datetime(2026, 10, 10 + i, 12, 0)))
    db.db.session.commit()
    return {"c": client, "h": {"Authorization": f"Bearer {PLAIN}"},
            "active": active.feed_uuid, "paused": paused.feed_uuid}


@pytest.mark.parametrize("header,status", [
    (f"Bearer {PLAIN}", 200), (f"bearer {PLAIN}", 200), (f"BEARER {PLAIN}", 200),
    (f"Bearer   {PLAIN}  ", 200), (PLAIN, 401), (f"Basic {PLAIN}", 401),
    ("Bearer ", 401), ("Bearer falsch", 401), ("", 401),
])
def test_auth_header_variants(api, header, status):
    assert api["c"].get("/api/v1/me", headers={"Authorization": header}).status_code == status


def test_list_feeds_status_filter(api):
    c, h = api["c"], api["h"]
    assert [f["title"] for f in c.get("/api/v1/feeds", headers=h).get_json()] == ["alpha", "Beta"]
    assert [f["title"] for f in c.get("/api/v1/feeds?status=active", headers=h).get_json()] == ["Beta"]
    paused = c.get("/api/v1/feeds?status=paused", headers=h).get_json()
    assert paused[0]["paused_reason"] == "errors"
    assert c.get("/api/v1/feeds?status=xyz", headers=h).status_code == 400


def test_pause_resume_fetch(api):
    c, h = api["c"], api["h"]
    assert c.post(f"/api/v1/feeds/{api['paused']}/fetch", headers=h).status_code == 409
    r = c.post(f"/api/v1/feeds/{api['paused']}/resume", headers=h).get_json()
    assert r["paused"] is False and r["error_count"] == 0
    r = c.post(f"/api/v1/feeds/{api['active']}/pause", headers=h).get_json()
    assert r["paused_reason"] == "manual"
    assert c.post(f"/api/v1/feeds/{api['paused']}/fetch", headers=h).status_code == 202


def test_articles(api):
    c, h, fid = api["c"], api["h"], api["active"]
    arts = c.get(f"/api/v1/feeds/{fid}/articles?limit=2", headers=h).get_json()
    assert [a["id"] for a in arts] == ["h2", "h1"] and "body_html" not in arts[0]
    arts = c.get(f"/api/v1/feeds/{fid}/articles?since=2026-10-11T00:00:00Z&body=true", headers=h).get_json()
    assert [a["id"] for a in arts] == ["h2", "h1"] and arts[0]["body_html"] == "<p>2</p>"
    assert c.get(f"/api/v1/feeds/{fid}/articles?limit=0", headers=h).status_code == 400
    assert c.get(f"/api/v1/feeds/{fid}/articles?since=gestern", headers=h).status_code == 400


def test_bulk_fetch_and_reactivate(api):
    c, h = api["c"], api["h"]
    assert c.post("/api/v1/feeds/reactivate", headers=h).get_json()["reactivated"] == 1
    assert c.post("/api/v1/feeds/reactivate", headers=h).get_json()["reactivated"] == 0
    r = c.post("/api/v1/feeds/fetch", headers=h)
    assert r.status_code == 202 and r.get_json()["queued"] == 2


def test_me(api):
    me = api["c"].get("/api/v1/me", headers=api["h"]).get_json()
    assert me["feeds"] == {"total": 2, "active": 1, "paused": 1, "paused_errors": 1}
    assert me["article_count"] == 3


def test_other_users_feed_is_404(api, login, db):
    login("sam", groups=[])
    sam = db.User.query.filter_by(oidc_sub="sam").first()
    f = db.Feed(user_id=sam.id, title="fremd")
    db.db.session.add(f)
    db.db.session.commit()
    assert api["c"].get(f"/api/v1/feeds/{f.feed_uuid}", headers=api["h"]).status_code == 404


def test_json_errors(api):
    c, h = api["c"], api["h"]
    assert c.get("/api/v1/gibtsnicht", headers=h).get_json() == {"error": "Not Found"}
    assert c.get(f"/api/v1/feeds/{api['active']}/fetch", headers=h).get_json() == {"error": "Method Not Allowed"}


def test_rate_limit_on_fetch(api, app_module):
    app_module.limiter.enabled = True
    c, h = api["c"], api["h"]
    codes = [c.post(f"/api/v1/feeds/{api['active']}/fetch", headers=h).status_code for _ in range(11)]
    assert codes[:10] == [202] * 10 and codes[10] == 429
    assert c.post(f"/api/v1/feeds/{api['active']}/fetch", headers=h).get_json() == {"error": "Too Many Requests"}


def test_plaintext_token_migration(app_module, login, db):
    login("kim", groups=[])
    db.db.session.execute(text("UPDATE users SET api_token = :t, api_token_hint = NULL"), {"t": PLAIN})
    db.db.session.commit()
    app_module.run_migrations()
    db.db.session.expire_all()
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    assert len(kim.api_token) == 64 and kim.api_token_hint == PLAIN[-8:]
    r = app_module.app.test_client().get("/api/v1/me", headers={"Authorization": f"Bearer {PLAIN}"})
    assert r.status_code == 200


def test_docs_and_spec(client):
    assert client.get("/api/docs").status_code == 200
    assert client.get("/static/openapi.yaml").status_code == 200
