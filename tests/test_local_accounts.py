"""Local accounts: login, invitation, one-time password, setup, switching login methods off, groups."""
import re
import sqlite3
import subprocess
import sys
import time
from datetime import timedelta
from unittest.mock import patch

import pytest

from newskill import config, localauth, settings

PW = "correct horse battery"


@pytest.fixture
def local_on(app_module):
    """Local accounts next to OIDC."""
    with app_module.app.app_context():
        app_module.set_setting("login_local", "1")
        app_module.db.session.commit()
    settings._settings_cache_ts = 0.0


@pytest.fixture
def no_oidc(app_module, monkeypatch):
    """Newskill without OIDC settings, no user yet. Returns the setup token from the log."""
    monkeypatch.setattr(config, "OIDC_CONFIGURED", False)
    with patch.object(localauth.log, "warning") as warning:
        app_module.run_migrations()
    lines = " ".join(c.args[0] for c in warning.call_args_list)
    return re.search(r"Setup token: (\S+)", lines).group(1)


@pytest.fixture
def make_user(app_module, local_on):
    def _make(username, admin=False, password=PW, **attrs):
        with app_module.app.app_context():
            u = localauth.new_local_user(username.title(), is_admin=admin)
            u.username = username
            localauth.set_password(u, password)
            for key, value in attrs.items():
                setattr(u, key, value)
            app_module.db.session.add(u)
            app_module.db.session.commit()
            return u.id
    return _make


def sign_in(app_module, username, password=PW, client=None):
    c = client or app_module.app.test_client()
    return c, c.post("/auth/login", data={"username": username, "password": password})


def user(m, uid):
    m.db.session.expire_all()
    return m.db.session.get(m.User, uid)


def invite(admin, **data):
    r = admin.post("/admin/users/invite", data={"name": "Kim", "days": "7", **data})
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    return re.search(r'value="http://localhost(/invite/[^"]+)"', r.text).group(1)


ACCOUNT = {"name": "Kim", "username": "Kim", "password": PW, "password_repeat": PW}


# ── Login ────────────────────────────────────────────────────────────────

def test_existing_installations_go_straight_to_oidc(app_module, client):
    with patch.object(app_module.oidc, "authorize_redirect", return_value=("sso", 302)) as redirect:
        client.get("/auth/login")
    redirect.assert_called_once()
    assert client.post("/auth/login", data={"username": "x", "password": "y"}).status_code == 404


def test_login_page_offers_both_methods(client, local_on):
    page = client.get("/auth/login")
    assert 'name="password"' in page.text and "/auth/oidc" in page.text
    assert page.headers["Cache-Control"] == "no-store"


def test_login_with_password(app_module, make_user):
    make_user("kim")
    c, r = sign_in(app_module, " KIM ")
    assert r.status_code == 302
    assert c.get("/profile").status_code == 200


@pytest.mark.parametrize("username,password", [("kim", "wrong password!"), ("nobody", PW), ("", ""), ("kim", "x" * 5000)])
def test_wrong_login_says_the_same_every_time(app_module, make_user, username, password):
    make_user("kim")
    c, r = sign_in(app_module, username, password)
    assert r.status_code == 401
    assert "Benutzername oder Passwort ist falsch." in r.text
    assert c.get("/profile").status_code == 302


def test_invited_user_cannot_sign_in_without_password(app_module, make_user):
    make_user("kim", password_hash=None)
    assert sign_in(app_module, "kim", "")[1].status_code == 401


def test_disabled_user_gets_no_access(app_module, make_user):
    make_user("kim", is_active=False)
    c, _r = sign_in(app_module, "kim")
    assert c.get("/profile").status_code == 403


def test_login_is_rate_limited(app_module, make_user):
    make_user("kim")
    app_module.limiter.enabled = True
    c = app_module.app.test_client()
    codes = [sign_in(app_module, "kim", "wrong password!", c)[1].status_code for _i in range(11)]
    assert codes == [401] * 10 + [429]


def test_oidc_subject_cannot_take_over_a_local_account(app_module, make_user, db):
    sub = user(db, make_user("kim")).oidc_sub
    c = app_module.app.test_client()
    with patch.object(app_module.oidc, "authorize_access_token",
                      return_value={"userinfo": {"sub": sub, "email": "x@example.com"}, "expires_in": 60}):
        assert c.get("/auth/callback").status_code == 403


def test_same_email_stays_two_accounts(app_module, make_user, login, db):
    uid = make_user("kim", email="kim@example.com")
    login("kim-sso", email="kim@example.com")
    assert db.User.query.filter_by(email="kim@example.com").count() == 2
    assert user(db, uid).is_local


def test_forms_carry_a_csrf_token(app_module, client, local_on):
    app_module.app.config["WTF_CSRF_ENABLED"] = True
    r = client.post("/auth/login", data={"username": "kim", "password": PW})
    assert r.status_code == 302 and r.location.endswith("/auth/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/auth/login").text).group(1)
    r = client.post("/auth/login", data={"username": "kim", "password": PW, "csrf_token": token},
                    headers={"Referer": "http://localhost/auth/login"})
    assert r.status_code == 401


# ── Invitation ───────────────────────────────────────────────────────────

def test_invitation_works_once(app_module, login, local_on, db):
    link = invite(login("boss"), email="kim@example.com", is_admin="1")
    c = app_module.app.test_client()
    assert 'value="Kim"' in c.get(link).text
    assert c.post(link, data=ACCOUNT).status_code == 302
    assert c.get("/admin").status_code == 200
    kim = db.User.query.filter_by(username="kim").one()
    assert (kim.email, kim.is_admin, kim.is_invited) == ("kim@example.com", True, False)
    assert kim.invite_token is None and PW not in kim.password_hash
    assert app_module.app.test_client().get(link).status_code == 404


def test_link_is_only_stored_as_hash(login, local_on, db):
    token = invite(login("boss")).rsplit("/", 1)[1]
    assert db.User.query.filter_by(is_local=True).one().invite_token == localauth.hash_token(token)


def test_expired_or_replaced_link(app_module, login, local_on, db):
    boss = login("boss")
    link = invite(boss)
    kim = db.User.query.filter_by(is_local=True).one()
    kim.invite_expires_at = localauth.utcnow() - timedelta(minutes=1)
    db.db.session.commit()
    assert "Einladung nicht gültig" in app_module.app.test_client().get(link).text
    assert "Einladung abgelaufen" in boss.get("/admin/users").text
    r = boss.post(f"/admin/users/{kim.id}/invite-link")
    new = re.search(r"(/invite/[^\"]+)\"", r.text).group(1)
    assert app_module.app.test_client().get(link).status_code == 404
    assert app_module.app.test_client().get(new).status_code == 200


@pytest.mark.parametrize("change,message", [
    ({"password": "short", "password_repeat": "short"}, "mindestens 12 Zeichen"),
    ({"password_repeat": PW + "!"}, "stimmen nicht überein"),
    ({"username": "a b"}, "2 bis 32 Zeichen"),
    ({"username": "taken"}, "bereits vergeben"),
    ({"name": " "}, "Namen"),
    ({"username": "kim.the.first", "password": "Kim.The.First", "password_repeat": "Kim.The.First"}, "nicht der Benutzername"),
])
def test_invitation_checks_the_input(app_module, login, make_user, change, message):
    make_user("taken")
    link = invite(login("boss"))
    r = app_module.app.test_client().post(link, data={**ACCOUNT, **change})
    assert r.status_code == 200 and message in r.text


def test_only_admins_invite(app_module, login, make_user):
    make_user("kim")
    c, _r = sign_in(app_module, "kim")
    assert c.post("/admin/users/invite", data={"name": "X"}).status_code == 403
    assert login("anna").get("/admin/users/invite").status_code == 403


def test_no_invitation_without_local_accounts(login):
    boss = login("boss")
    assert boss.get("/admin/users/invite").status_code == 302
    assert "/admin/users/invite" not in boss.get("/admin/users").text


# ── One-time password ────────────────────────────────────────────────────

def one_time_password(boss, uid):
    r = boss.post(f"/admin/users/{uid}/one-time-password")
    return re.search(r'id="secret"[^>]*value="([^"]+)"', r.text).group(1)


def test_one_time_password_forces_a_change_and_ends_sessions(app_module, login, make_user):
    uid = make_user("kim")
    old, _r = sign_in(app_module, "kim")
    code = one_time_password(login("boss"), uid)
    assert old.get("/profile").status_code == 302
    assert sign_in(app_module, "kim")[1].status_code == 401
    c, r = sign_in(app_module, "kim", code)
    assert r.status_code == 302
    for path in ("/dashboard", "/profile", "/feeds"):
        assert c.get(path).location.endswith("/auth/password"), path
    r = c.post("/auth/password", data={"password": code, "password_repeat": code})
    assert "anderes" in r.text or "anderen" in r.text
    new = "another long password"
    assert c.post("/auth/password", data={"password": new, "password_repeat": new}).status_code == 302
    assert c.get("/profile").status_code == 200
    assert sign_in(app_module, "kim", code)[1].status_code == 401


def test_one_time_password_expires(app_module, login, make_user, db):
    uid = make_user("kim")
    code = one_time_password(login("boss"), uid)
    user(db, uid).password_expires_at = localauth.utcnow() - timedelta(minutes=1)
    db.db.session.commit()
    c, r = sign_in(app_module, "kim", code)
    assert r.status_code == 401 and "abgelaufen" in r.text
    assert c.get("/profile").status_code == 302


def test_no_one_time_password_for_oneself_or_sso(app_module, login, make_user, db):
    uid = make_user("root", admin=True)
    c, _r = sign_in(app_module, "root")
    assert c.post(f"/admin/users/{uid}/one-time-password").status_code == 302
    assert not user(db, uid).must_change_password
    login("anna")
    anna = db.User.query.filter_by(oidc_sub="anna").one().id
    for action in ("one-time-password", "invite-link", "account"):
        assert c.post(f"/admin/users/{anna}/{action}").status_code == 404, action


def test_command_line_reset(app_module, make_user):
    make_user("root", admin=True)
    run = app_module.app.test_cli_runner().invoke
    r = run(args=["reset-password", "Root"])
    code = r.output.strip().rsplit(" ", 1)[1]
    assert r.exit_code == 0 and sign_in(app_module, "root", code)[1].status_code == 302
    r = run(args=["reset-password", "nobody"])
    assert r.exit_code == 1 and "root" in r.output


# ── Profile ──────────────────────────────────────────────────────────────

def test_change_password_in_the_profile(app_module, make_user):
    make_user("kim")
    here, _r = sign_in(app_module, "kim")
    other, _r = sign_in(app_module, "kim")
    new = "another long password"
    data = {"current_password": "wrong password!", "password": new, "password_repeat": new}
    assert "aktuelle Passwort ist falsch" in here.post("/profile/password", data=data, follow_redirects=True).text
    here.post("/profile/password", data={**data, "current_password": PW})
    assert here.get("/profile").status_code == 200
    assert other.get("/profile").status_code == 302
    assert sign_in(app_module, "kim", new)[1].status_code == 302


def test_sso_users_have_no_password(login):
    anna = login("anna")
    assert "current_password" not in anna.get("/profile").text
    assert anna.post("/profile/password").status_code == 404


# ── First setup ──────────────────────────────────────────────────────────

def test_setup_creates_the_first_admin(app_module, client, no_oidc):
    assert client.get("/auth/login").location.endswith("/setup")
    r = client.post("/setup", data={**ACCOUNT, "setup_token": "wrong"})
    assert "Setup-Token ist falsch" in r.text
    assert client.post("/setup", data={**ACCOUNT, "setup_token": no_oidc}).status_code == 302
    assert client.get("/admin").status_code == 200
    other = app_module.app.test_client()
    assert other.post("/setup", data={**ACCOUNT, "username": "eve", "setup_token": no_oidc}).location.endswith("/auth/login")
    assert 'name="password"' in other.get("/auth/login").text and "/auth/oidc" not in other.get("/auth/login").text
    assert other.get("/auth/oidc").status_code == 404
    assert other.get("/auth/callback").status_code == 404


def test_every_start_replaces_the_setup_token(app_module, client, no_oidc):
    app_module.run_migrations()
    assert "Setup-Token ist falsch" in client.post("/setup", data={**ACCOUNT, "setup_token": no_oidc}).text


def test_no_setup_page_with_sso_only(client):
    assert client.get("/setup").location.endswith("/auth/login")
    assert client.post("/setup", data={**ACCOUNT, "setup_token": ""}).location.endswith("/auth/login")


def test_local_login_stays_on_when_oidc_is_added(app_module, client, no_oidc, monkeypatch):
    client.post("/setup", data={**ACCOUNT, "setup_token": no_oidc})
    monkeypatch.setattr(config, "OIDC_CONFIGURED", True)
    assert client.get("/admin").status_code == 200


# ── Switching login methods ──────────────────────────────────────────────

def save_methods(admin, **on):
    return admin.post("/admin/settings/security", data={"session_lifetime": "480", **on}, follow_redirects=True)


def test_last_way_in_cannot_be_switched_off(login, db):
    boss = login("boss")
    for on in ({}, {"login_local": "1"}):
        page = save_methods(boss, **on).text
        assert "kein Admin mehr anmelden" in page and "Einstellungen gespeichert" not in page
        assert localauth.login_methods() == (False, True)


def test_switching_a_method_off_signs_its_users_out(app_module, login, make_user, db):
    make_user("root", admin=True)
    boss = login("boss")
    c, _r = sign_in(app_module, "root")
    save_methods(c, login_local="1")
    assert localauth.login_methods() == (True, False)
    assert boss.get("/profile").status_code == 302
    assert c.get("/profile").status_code == 200


def test_environment_locks_the_switch(app_module, login, make_user, db, monkeypatch):
    make_user("root", admin=True)
    monkeypatch.setattr(config, "LOCAL_LOGIN", False)
    boss = login("boss")
    assert "LOCAL_LOGIN" in boss.get("/admin/settings/security").text
    save_methods(boss, login_local="1", login_oidc="1")
    assert localauth.login_methods() == (False, True)
    assert app_module.app.test_client().post("/auth/login", data={"username": "root", "password": PW}).status_code == 404


# ── Groups and account data ──────────────────────────────────────────────

def test_admin_creates_groups_and_assigns_local_accounts(app_module, login, make_user, db):
    boss, uid = login("boss"), make_user("kim")
    assert "Familie" in boss.post("/admin/groups/create", data={"name": "Familie"}, follow_redirects=True).text
    assert "gibt es schon" in boss.post("/admin/groups/create", data={"name": "familie"}, follow_redirects=True).text
    grp = db.Group.query.one()
    assert "Verwaist" not in boss.get("/admin/groups").text
    boss.post(f"/admin/users/{uid}/account", data={"name": "Kim L.", "groups": [str(grp.id)]})
    kim = user(db, uid)
    assert kim.name == "Kim L." and [m.group_id for m in kim.memberships] == [grp.id]
    kim.memberships[0].is_manager = True
    db.db.session.commit()
    boss.post(f"/admin/users/{uid}/account", data={"name": "Kim L.", "groups": [str(grp.id)]})
    assert user(db, uid).memberships[0].is_manager
    assert "Familie" in sign_in(app_module, "kim")[0].get("/profile/groups").text
    boss.post(f"/admin/groups/{grp.id}/delete")
    assert db.Group.query.count() == 1
    boss.post(f"/admin/users/{uid}/account", data={"name": "Kim L."})
    assert user(db, uid).memberships == []
    boss.post(f"/admin/groups/{grp.id}/delete")
    assert db.Group.query.count() == 0


def test_groups_from_the_provider_cannot_be_deleted(login, db):
    boss = login("boss", groups=["team"])
    login("boss", groups=[])
    boss.post(f"/admin/groups/{db.Group.query.one().id}/delete")
    assert db.Group.query.count() == 1


def test_admin_keeps_own_rights(app_module, make_user, db):
    uid = make_user("root", admin=True)
    c, _r = sign_in(app_module, "root")
    c.post(f"/admin/users/{uid}/account", data={"name": "Root"})
    assert user(db, uid).is_admin


def test_admin_pages_render_for_every_kind_of_account(app_module, login, make_user, db):
    boss = login("boss")
    invite(boss)
    make_user("kim")
    login("anna")
    page = boss.get("/admin/users").text
    assert "Eingeladen" in page and "Benutzername: kim" in page
    for u in db.User.query.all():
        assert boss.get(f"/admin/users/{u.id}").status_code == 200
    for path in ("/admin", "/admin/groups", "/admin/feeds", "/admin/settings/security", "/admin/users/invite"):
        assert boss.get(path).status_code == 200, path


# ── Update of an existing database, start without OIDC ───────────────────

def test_migration_keeps_users_and_sessions(tmp_path):
    """A v14.1 database gets the new columns and its users stay SSO accounts."""
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, user_uuid VARCHAR(36), oidc_sub VARCHAR(256) NOT NULL UNIQUE,"
                " email VARCHAR(256) NOT NULL, name VARCHAR(256), is_admin BOOLEAN, is_active BOOLEAN, created_at DATETIME)")
    con.execute("CREATE TABLE groups (id INTEGER PRIMARY KEY, group_uuid VARCHAR(36), name VARCHAR(256), "
                "display_name VARCHAR(256), hidden BOOLEAN NOT NULL DEFAULT 0, created_at DATETIME)")
    con.execute("INSERT INTO users VALUES (1, 'u', 'anna', 'a@example.com', 'Anna', 1, 1, NULL)")
    con.commit()
    con.close()
    out = run_app(tmp_path, f"sqlite:///{path}", "u = User.query.one(); print(u.is_local, u.session_version, u.must_change_password, u.username)")
    assert out.stdout.split()[-4:] == ["False", "0", "False", "None"], out.stderr
    assert "Setup token" not in out.stderr


def test_starts_without_oidc(tmp_path):
    out = run_app(tmp_path, f"sqlite:///{tmp_path}/new.db", "print(entry.app.test_client().get('/auth/login').location)",
                  OIDC_CLIENT_ID="", OIDC_CLIENT_SECRET="", OIDC_DISCOVERY_URL="")
    assert out.stdout.split()[-1] == "/setup", out.stderr
    assert "Setup token: " in out.stderr + out.stdout


def run_app(tmp_path, database, code, **env):
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = ("import app as entry\nfrom newskill.models import User\nentry.run_migrations()\n"
              f"with entry.app.app_context():\n    {code}\n")
    return subprocess.run([sys.executable, "-c", script], cwd=root, capture_output=True, text=True, check=False,
                          env={**os.environ, "DATABASE_URL": database, "BRANDING_DIR": f"{tmp_path}/b",
                               "UPLOADS_DIR": f"{tmp_path}/u", **env})


def test_no_actions_that_could_not_work(app_module, login, make_user, db):
    """No invitation link for a disabled account, no one-time password for someone who is still invited."""
    boss = login("boss")
    invite(boss)
    kim = db.User.query.filter_by(is_local=True).one()
    boss.post(f"/admin/users/{kim.id}/one-time-password")
    assert user(db, kim.id).password_hash is None
    boss.post(f"/admin/users/{kim.id}/toggle-active")
    before = user(db, kim.id).invite_token
    assert "/invite-link" not in boss.get(f"/admin/users/{kim.id}").text
    assert boss.post(f"/admin/users/{kim.id}/invite-link").status_code == 302
    assert user(db, kim.id).invite_token == before


def test_both_methods_fixed_to_off_keeps_local_login(app_module, db, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LOGIN", False)
    monkeypatch.setattr(config, "OIDC_LOGIN", False)
    assert localauth.login_methods() == (True, False)


def test_switch_works_on_both_web_workers_at_once(app_module, make_user, db):
    """The other worker still has the old settings in its cache."""
    make_user("kim")
    settings._settings_cache, settings._settings_cache_ts = {"login_local": "0"}, time.time()
    c, r = sign_in(app_module, "kim")
    assert r.status_code == 302 and c.get("/profile").status_code == 200


def test_public_oidc_client_without_a_secret(tmp_path):
    out = run_app(tmp_path, f"sqlite:///{tmp_path}/new.db", "from newskill import config; print(config.OIDC_CONFIGURED)",
                  OIDC_CLIENT_SECRET="")
    assert out.stdout.split()[-1] == "True", out.stderr


def test_api_token_needs_an_enabled_login_method(app_module, make_user, db, monkeypatch):
    make_user("kim", api_token=app_module.hash_token("T" * 40))
    get = lambda: app_module.app.test_client().get("/api/v1/me", headers={"Authorization": "Bearer " + "T" * 40})
    assert get().status_code == 200
    monkeypatch.setattr(config, "LOCAL_LOGIN", False)
    assert get().status_code == 401


def test_setup_token_is_void_once_an_admin_signed_in(app_module, login, db, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LOGIN", True)
    app_module.run_migrations()
    assert localauth.setup_open()
    login("boss")
    db.User.query.update({"is_admin": False})
    db.db.session.commit()
    assert localauth.setup_needed() and not localauth.setup_open()


def test_claim_with_the_same_name_joins_the_group_created_here(login, db):
    """Intended: local and SSO accounts share a group this way."""
    login("boss").post("/admin/groups/create", data={"name": "Familie"})
    login("anna", groups=["Familie"])
    grp = db.Group.query.one()
    assert [m.user.oidc_sub for m in grp.members] == ["anna"]
