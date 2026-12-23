"""Sharing feeds and mailboxes via groups: roles, visibility, special cases, URLs, migration."""
from datetime import datetime
from unittest.mock import patch

import pytest
from sqlalchemy import text
from newskill import notifications, permissions, settings


def _user(db, sub):
    return db.User.query.filter_by(oidc_sub=sub).first()


def _refresh(db):
    db.db.session.expire_all()


def _account(db, owner, group=None, name="Postfach"):
    a = db.MailAccount(user_id=owner.id, group_id=group.id if group else None, name=name,
                       imap_host="imap.example.com", imap_user=f"{owner.oidc_sub}@example.com")
    a.imap_pass = "geheim"
    db.db.session.add(a)
    db.db.session.commit()
    return a


def _feed(db, account, group=None, title="Newsletter", articles=0):
    f = db.Feed(user_id=account.user_id, mail_account_id=account.id, title=title,
                group_id=group.id if group else account.group_id)
    db.db.session.add(f)
    db.db.session.commit()
    for i in range(articles):
        db.db.session.add(db.Article(feed_id=f.id, article_hash=f"{f.id}-{i}", subject=f"Mail {i}",
                                     received_at=datetime(2026, 10, 1 + i)))
    db.db.session.commit()
    return f


@pytest.fixture
def team(login, db):
    """Group 'familie' with owner kim (user), manager max, user sam; tom is in no group,
    alex is an admin without membership. kim shares a feed from her private mailbox,
    max has a group mailbox with one feed."""
    c = {
        "kim":  login("kim",  groups=["familie"]),
        "max":  login("max",  groups=["familie"]),
        "sam":  login("sam",  groups=["familie"]),
        "tom":  login("tom",  groups=[]),
        "alex": login("alex", groups=["admin"]),
    }
    grp = db.Group.query.filter_by(name="familie").first()
    db.GroupMember.query.filter_by(group_id=grp.id, user_id=_user(db, "max").id).first().is_manager = True
    db.db.session.commit()
    kim_acc = _account(db, _user(db, "kim"))
    shared  = _feed(db, kim_acc, group=grp, title="Geteilt", articles=2)
    private = _feed(db, kim_acc, title="Privat")
    grp_acc = _account(db, _user(db, "max"), group=grp, name="Familienpostfach")
    grp_feed = _feed(db, grp_acc, title="Gruppenfeed")
    return {"c": c, "grp": grp, "kim_acc": kim_acc, "grp_acc": grp_acc,
            "shared": shared.id, "private": private.id, "grp_feed": grp_feed.id}


def _titles(client, url="/feeds"):
    html = client.get(url).get_data(as_text=True)
    return {t for t in ("Geteilt", "Privat", "Gruppenfeed") if f'class="feed-card-name link-strong">{t}<' in html}


# --- Visibility -------------------------------------------------------------

def test_visibility_in_feed_list(team):
    c = team["c"]
    assert _titles(c["kim"]) == {"Geteilt", "Privat", "Gruppenfeed"}
    assert _titles(c["sam"]) == {"Geteilt", "Gruppenfeed"}
    assert _titles(c["max"]) == {"Geteilt", "Gruppenfeed"}
    assert _titles(c["tom"]) == set()


def test_group_filter(team):
    c = team["c"]
    assert _titles(c["kim"], "/feeds?group=private") == {"Privat"}
    assert _titles(c["kim"], f"/feeds?group={team['grp'].group_uuid}") == {"Geteilt", "Gruppenfeed"}
    assert c["tom"].get(f"/feeds?group={team['grp'].group_uuid}").status_code == 404


def test_dashboard_shows_group_feeds(team):
    html = team["c"]["sam"].get("/dashboard").get_data(as_text=True)
    assert "Geteilt" in html and "Gruppenfeed" in html and ">Privat<" not in html


def test_group_accounts_only_for_managers(team):
    c = team["c"]
    assert "Familienpostfach" in c["max"].get("/accounts").get_data(as_text=True)
    assert "Familienpostfach" not in c["sam"].get("/accounts").get_data(as_text=True)
    assert "Familienpostfach" not in c["kim"].get("/accounts").get_data(as_text=True)
    aid = team["grp_acc"].id
    assert c["sam"].get(f"/accounts/{aid}/edit").status_code == 404
    assert c["max"].get(f"/accounts/{aid}/edit").status_code == 200
    assert c["alex"].get(f"/accounts/{aid}/edit").status_code == 200


def test_private_account_only_for_owner(team):
    aid = team["kim_acc"].id
    assert team["c"]["max"].get(f"/accounts/{aid}/edit").status_code == 404
    assert team["c"]["kim"].get(f"/accounts/{aid}/edit").status_code == 200


# --- Role table: group feeds ------------------------------------------------

@pytest.mark.parametrize("who,status", [("sam", 200), ("max", 200), ("alex", 200), ("tom", 404)])
def test_view_group_feed(team, who, status):
    assert team["c"][who].get(f"/feeds/{team['grp_feed']}/preview").status_code == status


@pytest.mark.parametrize("who,status", [("sam", 403), ("max", 200), ("alex", 200), ("tom", 404)])
def test_edit_group_feed(team, who, status):
    assert team["c"][who].get(f"/feeds/{team['grp_feed']}/edit").status_code == status


@pytest.mark.parametrize("who,status", [("sam", 403), ("max", 200), ("alex", 200)])
def test_pause_group_feed(team, who, status):
    assert team["c"][who].post(f"/feeds/{team['grp_feed']}/toggle").status_code == status


@pytest.mark.parametrize("who,status", [("sam", 403), ("max", 302), ("alex", 302)])
def test_delete_group_feed(team, db, who, status):
    assert team["c"][who].post(f"/feeds/{team['grp_feed']}/delete").status_code == status
    _refresh(db)
    assert (db.db.session.get(db.Feed, team["grp_feed"]) is None) == (status == 302)


def test_user_cannot_create_feed_on_group_account(team):
    r = team["c"]["sam"].post("/feeds/create", data={"mail_account_id": team["grp_acc"].id, "title": "x"})
    assert r.status_code == 403


def test_manager_creates_feed_on_group_account(team, db):
    r = team["c"]["max"].post("/feeds/create", data={
        "mail_account_id": team["grp_acc"].id, "imap_folder": "INBOX", "title": "Neu", "group_id": ""})
    assert r.status_code == 302
    assert db.Feed.query.filter_by(title="Neu").first().group_id == team["grp"].id


def test_only_managers_create_group_accounts(team, db):
    form = {"name": "X", "imap_host": "h", "imap_user": "u", "imap_pass": "p", "group_id": team["grp"].id}
    assert team["c"]["sam"].post("/accounts/create", data=form).status_code == 403
    assert team["c"]["max"].post("/accounts/create", data=form).status_code == 302
    assert db.MailAccount.query.filter_by(name="X").first().group_id == team["grp"].id


# --- Role table: shared feed on a private mailbox -----------------------------

@pytest.mark.parametrize("who,status", [("kim", 200), ("max", 200), ("sam", 200), ("alex", 200), ("tom", 404)])
def test_shared_view(team, who, status):
    assert team["c"][who].get(f"/feeds/{team['shared']}/preview").status_code == status


@pytest.mark.parametrize("who,status", [("kim", 200), ("max", 200), ("sam", 403), ("alex", 200)])
def test_shared_toggle(team, who, status):
    assert team["c"][who].post(f"/feeds/{team['shared']}/toggle").status_code == status


def test_shared_manager_edits_title_but_not_source(team, db):
    other = _account(db, _user(db, "max"), name="Max privat")
    r = team["c"]["max"].post(f"/feeds/{team['shared']}/edit", data={
        "title": "Neuer Titel", "mail_account_id": other.id, "imap_folder": "Spam", "group_id": ""})
    assert r.status_code == 302
    _refresh(db)
    f = db.db.session.get(db.Feed, team["shared"])
    assert f.title == "Neuer Titel"
    assert f.mail_account_id == team["kim_acc"].id and f.imap_folder == "INBOX"
    assert f.group_id == team["grp"].id          # group_id in the form ignored (not the owner)


def test_shared_owner_and_admin_change_source(team, db):
    for who in ("kim", "alex"):
        r = team["c"][who].post(f"/feeds/{team['shared']}/edit", data={
            "title": "Geteilt", "mail_account_id": team["kim_acc"].id, "imap_folder": f"Ordner-{who}",
            "group_id": team["grp"].id})
        assert r.status_code == 302
        _refresh(db)
        assert db.db.session.get(db.Feed, team["shared"]).imap_folder == f"Ordner-{who}"


@pytest.mark.parametrize("who,status", [("kim", 302), ("max", 302), ("sam", 403), ("alex", 302)])
def test_shared_unshare(team, db, who, status):
    assert team["c"][who].post(f"/feeds/{team['shared']}/unshare").status_code == status
    _refresh(db)
    assert (db.db.session.get(db.Feed, team["shared"]).group_id is None) == (status == 302)


@pytest.mark.parametrize("who,status", [("kim", 302), ("max", 403), ("sam", 403), ("alex", 302)])
def test_shared_delete(team, db, who, status):
    assert team["c"][who].post(f"/feeds/{team['shared']}/delete").status_code == status


def test_group_feed_cannot_be_unshared(team):
    assert team["c"]["max"].post(f"/feeds/{team['grp_feed']}/unshare").status_code == 403


# --- Sharing ------------------------------------------------------------------

def test_member_shares_own_feed(team, db):
    r = team["c"]["kim"].post(f"/feeds/{team['private']}/edit", data={
        "title": "Privat", "mail_account_id": team["kim_acc"].id, "imap_folder": "INBOX",
        "group_id": team["grp"].id})
    assert r.status_code == 302
    _refresh(db)
    assert db.db.session.get(db.Feed, team["private"]).group_id == team["grp"].id
    assert "Privat" in _titles(team["c"]["sam"])


def test_cannot_share_with_foreign_group(team, login, db):
    login("eve", groups=["andere"])
    other = db.Group.query.filter_by(name="andere").first()
    r = team["c"]["kim"].post(f"/feeds/{team['private']}/edit", data={
        "title": "Privat", "mail_account_id": team["kim_acc"].id, "imap_folder": "INBOX", "group_id": other.id})
    assert r.status_code == 403


def test_hidden_group_not_offered(team, db):
    team["grp"].hidden = True
    db.db.session.commit()
    r = team["c"]["kim"].post("/feeds/create", data={
        "mail_account_id": team["kim_acc"].id, "imap_folder": "INBOX", "title": "x", "group_id": team["grp"].id})
    assert r.status_code == 403
    # feeds that are already shared keep their group when saving
    r = team["c"]["kim"].post(f"/feeds/{team['shared']}/edit", data={
        "title": "Geteilt", "mail_account_id": team["kim_acc"].id, "imap_folder": "INBOX", "group_id": team["grp"].id})
    assert r.status_code == 302


def test_handing_account_to_group_moves_feeds(team, login, db):
    team["c"]["kim"] = login("kim", groups=["familie"])
    db.GroupMember.query.filter_by(user_id=_user(db, "kim").id).first().is_manager = True
    db.db.session.commit()
    r = team["c"]["kim"].post(f"/accounts/{team['kim_acc'].id}/edit", data={
        "name": "Postfach", "imap_host": "imap.example.com", "imap_user": "kim@example.com",
        "group_id": team["grp"].id})
    assert r.status_code == 302
    _refresh(db)
    assert {f.group_id for f in db.db.session.get(db.MailAccount, team["kim_acc"].id).feeds} == {team["grp"].id}


# --- Stored password stays with its server ----------------------------------

def _test_imap(client, acc, host="imap.example.com", user="max@example.com", pw=""):
    with patch("imaplib.IMAP4_SSL") as imap:
        r = client.post("/accounts/test-imap", data={
            "account_id": acc.id, "imap_host": host, "imap_port": "993", "imap_user": user, "imap_pass": pw})
    return r.get_json(), imap


def test_connection_test_uses_stored_password_for_same_server(team):
    data, imap = _test_imap(team["c"]["alex"], team["grp_acc"])
    assert data["ok"] is True
    imap.return_value.login.assert_called_once_with("max@example.com", "geheim")


@pytest.mark.parametrize("change", [{"host": "evil.example"}, {"user": "other@example.com"}])
def test_connection_test_needs_password_for_other_server(team, change):
    data, imap = _test_imap(team["c"]["alex"], team["grp_acc"], **change)
    assert data["ok"] is False
    imap.assert_not_called()


def test_connection_test_with_typed_password_may_use_any_server(team):
    data, imap = _test_imap(team["c"]["alex"], team["grp_acc"], host="new.example", pw="typed")
    assert data["ok"] is True
    imap.return_value.login.assert_called_once_with("max@example.com", "typed")


def _edit(client, acc, **form):
    data = {"name": acc.name, "imap_host": "imap.example.com", "imap_port": "993",
            "imap_user": "max@example.com", **form}
    return client.post(f"/accounts/{acc.id}/edit", data=data)


def test_edit_new_server_without_password_is_refused(team, db):
    r = _edit(team["c"]["alex"], team["grp_acc"], imap_host="evil.example")
    assert r.status_code == 302 and r.headers["Location"].endswith(f"/accounts/{team['grp_acc'].id}/edit")
    _refresh(db)
    acc = db.db.session.get(db.MailAccount, team["grp_acc"].id)
    assert acc.imap_host == "imap.example.com" and acc.imap_pass == "geheim"


def test_edit_new_server_with_password(team, db):
    r = _edit(team["c"]["alex"], team["grp_acc"], imap_host="new.example", imap_pass="neu")
    assert r.headers["Location"].endswith("/accounts")
    _refresh(db)
    acc = db.db.session.get(db.MailAccount, team["grp_acc"].id)
    assert acc.imap_host == "new.example" and acc.imap_pass == "neu"


def test_edit_same_server_keeps_password(team, db):
    _edit(team["c"]["alex"], team["grp_acc"], name="Umbenannt")
    _refresh(db)
    acc = db.db.session.get(db.MailAccount, team["grp_acc"].id)
    assert acc.name == "Umbenannt" and acc.imap_pass == "geheim"


# --- Special cases ------------------------------------------------------------

def test_owner_leaves_group_unshares_feeds(team, login, db):
    with patch.object(permissions, "send_notification") as notify:
        login("kim", groups=[])
    _refresh(db)
    assert db.db.session.get(db.Feed, team["shared"]).group_id is None
    assert db.db.session.get(db.Feed, team["grp_feed"]).group_id == team["grp"].id
    notified = {call.kwargs["user"].oidc_sub for call in notify.call_args_list}
    assert notified == {"max"}


def test_owner_deleted_keeps_shared_feeds_paused(team, db):
    kim = _user(db, "kim")
    with patch.object(permissions, "send_notification") as notify:
        assert team["c"]["alex"].post(f"/admin/users/{kim.id}/delete").status_code == 302
    _refresh(db)
    f = db.db.session.get(db.Feed, team["shared"])
    assert f is not None and not f.is_active and f.account_missing and f.user_id is None
    assert db.Article.query.filter_by(feed_id=f.id).count() == 2
    assert db.db.session.get(db.Feed, team["private"]) is None
    assert db.db.session.get(db.MailAccount, team["kim_acc"].id) is None
    assert notify.called
    # Manager moves the feed to the group mailbox: articles stay, feed runs again
    r = team["c"]["max"].post(f"/feeds/{f.id}/edit", data={
        "title": "Geteilt", "mail_account_id": team["grp_acc"].id, "imap_folder": "INBOX"})
    assert r.status_code == 302
    _refresh(db)
    f = db.db.session.get(db.Feed, team["shared"])
    assert f.is_active and f.mail_account_id == team["grp_acc"].id and f.group_id == team["grp"].id
    assert db.Article.query.filter_by(feed_id=f.id).count() == 2


def test_orphaned_feed_cannot_be_resumed(team, db):
    team["c"]["alex"].post(f"/admin/users/{_user(db, 'kim').id}/delete")
    assert team["c"]["max"].post(f"/feeds/{team['shared']}/toggle").status_code == 409


def test_creator_deleted_keeps_group_account(team, db):
    team["c"]["alex"].post(f"/admin/users/{_user(db, 'max').id}/delete")
    _refresh(db)
    acc = db.db.session.get(db.MailAccount, team["grp_acc"].id)
    assert acc is not None and acc.user_id is None
    f = db.db.session.get(db.Feed, team["grp_feed"])
    assert f is not None and f.is_active and f.user_id is None


# --- URLs and OPML ------------------------------------------------------------

def test_group_feed_url_and_redirects(team, db, client):
    kim = _user(db, "kim")
    f = db.db.session.get(db.Feed, team["shared"])
    group_url = f"/feeds/g/{team['grp'].group_uuid}/{f.feed_uuid}.xml"
    assert f.public_url.endswith(group_url)
    assert client.get(group_url).status_code == 200
    r = client.get(f"/feeds/{kim.user_uuid}/{f.feed_uuid}.xml")
    assert r.status_code == 301 and r.headers["Location"].endswith(group_url)

    # private again: the group URL does not redirect, former members no longer read along
    f.group_id = None
    db.db.session.commit()
    assert client.get(group_url).status_code == 410
    assert client.get(f"/feeds/{kim.user_uuid}/{f.feed_uuid}.xml").status_code == 200
    assert client.get(f"/feeds/{_user(db, 'sam').user_uuid}/{f.feed_uuid}.xml").status_code == 404


def test_group_url_redirects_to_new_group(team, db, login, client):
    login("eve", groups=["andere"])
    other = db.Group.query.filter_by(name="andere").first()
    f = db.db.session.get(db.Feed, team["grp_feed"])
    old_url = f"/feeds/g/{team['grp'].group_uuid}/{f.feed_uuid}.xml"
    f.group_id = other.id
    db.db.session.commit()
    r = client.get(old_url)
    assert r.status_code == 301 and r.headers["Location"].endswith(f"/feeds/g/{other.group_uuid}/{f.feed_uuid}.xml")


def test_paused_group_feed_is_404(team, db, client):
    f = db.db.session.get(db.Feed, team["grp_feed"])
    f.is_active = False
    db.db.session.commit()
    assert client.get(f"/feeds/g/{team['grp'].group_uuid}/{f.feed_uuid}.xml").status_code == 404


def test_personal_opml_includes_group_feeds(team, db, client):
    body = client.get(f"/feeds/{_user(db, 'sam').user_uuid}/feeds.opml").get_data(as_text=True)
    assert 'title="Geteilt"' in body and 'title="Gruppenfeed"' in body and 'title="Privat"' not in body
    assert f"/feeds/g/{team['grp'].group_uuid}/" in body
    body = client.get(f"/feeds/{_user(db, 'kim').user_uuid}/feeds.opml").get_data(as_text=True)
    assert 'title="Privat"' in body and 'title="Geteilt"' in body


def test_group_opml(team, client):
    body = client.get(f"/feeds/g/{team['grp'].group_uuid}/feeds.opml").get_data(as_text=True)
    assert 'title="Geteilt"' in body and 'title="Gruppenfeed"' in body and 'title="Privat"' not in body


def test_article_of_group_feed_is_public(team, db, client):
    f = db.db.session.get(db.Feed, team["shared"])
    art = db.Article.query.filter_by(feed_id=f.id).first()
    assert client.get(f"/{f.feed_uuid}/{art.article_hash}.html").status_code == 200


# --- Migration ----------------------------------------------------------------

def test_migration_keeps_existing_data_private(app_module):
    """Old schema (user_id NOT NULL, no group_id): after the migration everything is private and reachable."""
    newskill = app_module
    with newskill.app.app_context():
        newskill.db.drop_all()
        with newskill.db.engine.connect() as conn:
            conn.execute(text("""CREATE TABLE users (id INTEGER PRIMARY KEY, user_uuid VARCHAR(36) NOT NULL UNIQUE,
                oidc_sub VARCHAR(256) NOT NULL UNIQUE, email VARCHAR(256) NOT NULL, name VARCHAR(256),
                is_admin BOOLEAN, is_active BOOLEAN, created_at DATETIME)"""))
            conn.execute(text("""CREATE TABLE mail_accounts (id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id), name VARCHAR(256) NOT NULL,
                imap_host VARCHAR(256) NOT NULL, imap_port INTEGER, imap_user VARCHAR(256) NOT NULL,
                imap_pass_enc TEXT NOT NULL, created_at DATETIME)"""))
            conn.execute(text("""CREATE TABLE feeds (id INTEGER PRIMARY KEY, feed_uuid VARCHAR(36) NOT NULL UNIQUE,
                user_id INTEGER NOT NULL REFERENCES users(id), mail_account_id INTEGER REFERENCES mail_accounts(id),
                title VARCHAR(256) NOT NULL, imap_host VARCHAR(256), imap_port INTEGER, imap_user VARCHAR(256),
                imap_pass_enc TEXT, is_active BOOLEAN, last_fetched DATETIME, created_at DATETIME)"""))
            conn.execute(text("""CREATE TABLE articles (id INTEGER PRIMARY KEY,
                feed_id INTEGER NOT NULL REFERENCES feeds(id), article_hash VARCHAR(64) NOT NULL,
                subject VARCHAR(512), sender VARCHAR(256), body_html TEXT, received_at DATETIME,
                created_at DATETIME, UNIQUE (feed_id, article_hash))"""))
            conn.execute(text("INSERT INTO users VALUES (1, 'u-1', 'kim', 'kim@example.com', 'Kim', 0, 1, NULL)"))
            pw = newskill.fer.encrypt(b"geheim").decode()
            conn.execute(text("INSERT INTO mail_accounts VALUES (1, 1, 'Postfach', 'h', 993, 'u', :pw, NULL)"), {"pw": pw})
            conn.execute(text("INSERT INTO feeds VALUES (1, 'f-1', 1, 1, 'Alt', NULL, NULL, NULL, NULL, 1, NULL, NULL)"))
            conn.execute(text("INSERT INTO articles VALUES (1, 1, 'h1', 'Mail', 'x', '<p>x</p>', '2026-10-01', NULL)"))
            conn.commit()
    newskill.run_migrations()
    newskill.run_migrations()          # a second run changes nothing
    with newskill.app.app_context():
        with newskill.db.engine.connect() as conn:
            for table in ("feeds", "mail_accounts"):
                cols = {c[1]: c for c in conn.execute(text(f"PRAGMA table_info({table})"))}
                assert cols["user_id"][3] == 0 and "group_id" in cols, table
            assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []
            fk_targets = {r[2] for r in conn.execute(text("PRAGMA foreign_key_list(articles)"))}
            assert fk_targets == {"feeds"}
        f = newskill.Feed.query.get(1)
        assert f.group_id is None and f.account.group_id is None and f.account.imap_pass == "geheim"
        assert f.public_url.endswith("/feeds/u-1/f-1.xml")
    r = newskill.app.test_client().get("/feeds/u-1/f-1.xml")
    assert r.status_code == 200 and b"Mail" in r.data


@pytest.mark.parametrize("who", ["kim", "max", "sam", "tom", "alex"])
def test_pages_render_for_every_role(team, db, who):
    c = team["c"][who]
    for url in ["/dashboard", "/feeds", "/accounts", "/feeds/create", "/accounts/create", "/profile",
                "/profile/groups", f"/feeds?group={team['grp'].group_uuid}"]:
        if url.endswith(team["grp"].group_uuid) and who in ("tom", "alex"):   # filter only for members
            continue
        r = c.get(url)
        # Without a usable mailbox „Feed anlegen“ leads to the mailbox first (first start)
        assert r.status_code == 200 or (url == "/feeds/create" and r.headers["Location"].endswith("/accounts/create")), url
    for fid in (team["shared"], team["private"], team["grp_feed"]):
        f = db.db.session.get(db.Feed, fid)
        perms = db._feed_perms(_user(db, who), f)
        if perms["edit"]:
            assert c.get(f"/feeds/{fid}/edit").status_code == 200, (who, f.title)
    if who == "alex":
        assert c.get("/admin/feeds").status_code == 200


# --- API ----------------------------------------------------------------------

def _token(db, sub):
    u = _user(db, sub)
    u.api_token = db.hash_token(f"token-{sub}")
    db.db.session.commit()
    return {"Authorization": f"Bearer token-{sub}"}


def test_api_lists_visible_feeds(team, db, client):
    titles = {f["title"] for f in client.get("/api/v1/feeds", headers=_token(db, "sam")).get_json()}
    assert titles == {"Geteilt", "Gruppenfeed"}
    assert client.get("/api/v1/feeds", headers=_token(db, "tom")).get_json() == []


@pytest.mark.parametrize("who,status", [("sam", 403), ("max", 200), ("tom", 404)])
def test_api_pause_group_feed(team, db, client, who, status):
    uuid = db.db.session.get(db.Feed, team["grp_feed"]).feed_uuid
    r = client.post(f"/api/v1/feeds/{uuid}/pause", headers=_token(db, who))
    assert r.status_code == status
    if status != 200:
        assert "error" in r.get_json()


def test_api_creator_loses_access_after_leaving(team, db, client, login):
    login("max", groups=[])
    uuid = db.db.session.get(db.Feed, team["grp_feed"]).feed_uuid
    assert client.get(f"/api/v1/feeds/{uuid}", headers=_token(db, "max")).status_code == 404


def test_api_group_field_and_filter(team, db, client):
    h = _token(db, "kim")
    feeds = {f["title"]: f for f in client.get("/api/v1/feeds", headers=h).get_json()}
    assert feeds["Privat"]["group"] is None
    assert feeds["Geteilt"]["group"] == {"id": team["grp"].group_uuid, "name": "familie"}
    only = client.get("/api/v1/feeds?group=private", headers=h).get_json()
    assert [f["title"] for f in only] == ["Privat"]
    grp = client.get(f"/api/v1/feeds?group={team['grp'].group_uuid}", headers=h).get_json()
    assert {f["title"] for f in grp} == {"Geteilt", "Gruppenfeed"}
    assert client.get(f"/api/v1/feeds?group={team['grp'].group_uuid}", headers=_token(db, "tom")).status_code == 404


# --- Notifications ------------------------------------------------------------

def test_auto_paused_group_feed_notifies_managers_and_owner(team, db):
    import worker
    feeds = [db.db.session.get(db.Feed, team["shared"]), db.db.session.get(db.Feed, team["grp_feed"]),
             db.db.session.get(db.Feed, team["private"])]
    with patch.object(worker, "send_notification") as notify:
        worker._notify_feeds_disabled(feeds)
    got = {c.kwargs["user"].oidc_sub: c.kwargs["title"] for c in notify.call_args_list
           if c.kwargs.get("audience") == "user"}
    # max is a manager (shared + group feed), kim owns the mailbox (shared + private), sam nothing
    assert got == {"max": "2 Feeds automatisch pausiert", "kim": "2 Feeds automatisch pausiert"}


def test_group_event_toggles(team, db, login):
    c = team["c"]["alex"]
    r = c.post("/admin/settings/notifications", data={"notify_apprise_url": "http://apprise/notify",
                                                      "notify_event_feed_disabled": "on"})
    assert r.status_code == 302
    settings._settings_cache_ts = 0.0
    assert db.get_setting("notify_event_group_feed_unshared") == "0"
    assert db.get_setting("notify_event_feed_disabled") == "1"
    with patch.object(notifications.requests, "post") as post:
        login("kim", groups=[])            # would otherwise notify the managers
    assert not post.called


# --- Reassign orphaned group --------------------------------------------------

def test_reassign_orphaned_group(team, db, login):
    login("kim", groups=["familie-neu"])
    login("max", groups=["familie-neu"])
    login("sam", groups=["familie-neu"])
    _refresh(db)
    old = db.db.session.get(db.Group, team["grp"].id)
    new = db.Group.query.filter_by(name="familie-neu").first()
    assert not old.members
    # kim's shared feed became private when she left; a feed without a mailbox is still attached to the old group
    orphan = db.Feed(title="Ohne Konto", group_id=old.id, is_active=False)
    db.db.session.add(orphan)
    db.db.session.commit()
    c = team["c"]["alex"]
    assert c.get(f"/admin/groups/{old.id}").status_code == 200
    r = c.post(f"/admin/groups/{old.id}/reassign", data={"target_id": new.id})
    assert r.status_code == 302
    _refresh(db)
    assert db.db.session.get(db.MailAccount, team["grp_acc"].id).group_id == new.id
    assert db.db.session.get(db.Feed, team["grp_feed"]).group_id == new.id
    assert db.db.session.get(db.Feed, orphan.id).group_id == new.id
    assert "Gruppenfeed" in _titles(team["c"]["sam"])


def test_reassign_keeps_feed_private_if_owner_not_in_target(team, db, login):
    login("eve", groups=["andere"])
    target = db.Group.query.filter_by(name="andere").first()
    for sub in ("max", "sam"):
        login(sub, groups=[])
    db.GroupMember.query.filter_by(group_id=team["grp"].id).delete()    # kim removed without a login
    db.db.session.commit()
    r = team["c"]["alex"].post(f"/admin/groups/{team['grp'].id}/reassign", data={"target_id": target.id})
    assert r.status_code == 302
    _refresh(db)
    assert db.db.session.get(db.Feed, team["shared"]).group_id is None
    assert db.db.session.get(db.Feed, team["grp_feed"]).group_id == target.id


def test_reassign_only_orphaned(team, db, login):
    login("eve", groups=["andere"])
    target = db.Group.query.filter_by(name="andere").first()
    team["c"]["alex"].post(f"/admin/groups/{team['grp'].id}/reassign", data={"target_id": target.id})
    _refresh(db)
    assert db.db.session.get(db.Feed, team["grp_feed"]).group_id == team["grp"].id
    assert team["c"]["max"].post(f"/admin/groups/{team['grp'].id}/reassign",
                                 data={"target_id": target.id}).status_code == 403


def test_orphaned_feed_cannot_be_unshared(team, db):
    """Without a mailbox owner the feed would have nobody left after „Aus Gruppe nehmen“."""
    team["c"]["alex"].post(f"/admin/users/{_user(db, 'kim').id}/delete")
    for who in ("max", "alex"):
        assert team["c"][who].post(f"/feeds/{team['shared']}/unshare").status_code == 403
    _refresh(db)
    assert db.db.session.get(db.Feed, team["shared"]).group_id == team["grp"].id
    assert team["c"]["alex"].get("/admin/feeds").status_code == 200


def test_unshared_feed_belongs_to_mailbox_owner(team, db):
    assert team["c"]["max"].post(f"/feeds/{team['shared']}/unshare").status_code == 302
    _refresh(db)
    f = db.db.session.get(db.Feed, team["shared"])
    assert f.group_id is None and f.user_id == _user(db, "kim").id


def test_orphaned_feed_cannot_be_resumed_via_api(team, db):
    token = "MAXTOKEN_abcdefghijklmnopqrstuvwxyz0123456789"
    max_ = _user(db, "max")
    max_.api_token = db.hash_token(token)
    db.db.session.commit()
    team["c"]["alex"].post(f"/admin/users/{_user(db, 'kim').id}/delete")
    _refresh(db)
    uuid = db.db.session.get(db.Feed, team["shared"]).feed_uuid
    r = team["c"]["max"].post(f"/api/v1/feeds/{uuid}/resume", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 409 and "error" in r.get_json()
    _refresh(db)
    assert not db.db.session.get(db.Feed, team["shared"]).is_active


def test_category_opml_is_flat(team, db, client):
    f = db.db.session.get(db.Feed, team["shared"])
    f.category = 'Tech & "Co"'
    db.db.session.commit()
    body = client.get(f"/feeds/{_user(db, 'kim').user_uuid}/feeds.opml",
                      query_string={"category": 'Tech & "Co"'}).get_data(as_text=True)
    assert "<title>Tech &amp; &quot;Co&quot; – Newskill</title>" in body
    assert body.count("<outline") == 1 and 'text="Geteilt"' in body


def test_edit_keeps_current_folder_selectable(team):
    """The folder picker on the edit page always offers the current folder (otherwise saving switches it silently)."""
    html = team["c"]["kim"].get(f"/feeds/{team['private']}/edit").get_data(as_text=True)
    assert f'currentFolder = "INBOX", currentAccount = "{team["kim_acc"].id}";' in html
    assert "fillFolders(folderSel, folders, aid === currentAccount ? currentFolder : ''" in html
