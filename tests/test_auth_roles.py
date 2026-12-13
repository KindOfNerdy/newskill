"""Admin role: derived on every login from the OIDC group or ADMIN_EMAILS (conftest: boss@example.com)."""


def _is_admin(db, sub):
    return db.User.query.filter_by(oidc_sub=sub).first().is_admin


def test_admin_via_group(login, db):
    login("alex", groups=["admin"])
    assert _is_admin(db, "alex")


def test_no_group_no_admin(login, db):
    login("sam", groups=[])
    assert not _is_admin(db, "sam")


def test_admin_emails_without_verified_claim(login, db):
    login("boss", email="Boss@Example.com", groups=[])
    assert _is_admin(db, "boss")


def test_admin_emails_verified(login, db):
    login("boss", email="boss@example.com", email_verified=True)
    assert _is_admin(db, "boss")


def test_admin_emails_unverified_is_ignored(login, db):
    login("boss", email="boss@example.com", email_verified=False)
    assert not _is_admin(db, "boss")


def test_admin_role_removed_on_next_login(login, db):
    login("alex", groups=["admin"])
    login("alex", groups=[])
    assert not _is_admin(db, "alex")


def test_no_in_app_admin_toggle(login, db):
    c = login("alex", groups=["admin"])
    login("sam", groups=[])
    sam = db.User.query.filter_by(oidc_sub="sam").first()
    assert c.post(f"/admin/users/{sam.id}/toggle-admin").status_code == 404


def test_admin_area_requires_admin(login):
    c = login("sam", groups=[])
    for url in ["/admin", "/admin/users", "/admin/groups", "/admin/feeds", "/admin/settings/general"]:
        assert c.get(url).status_code == 403, url


def test_login_with_null_claims(app_module, db):
    """Some providers send groups/email as null instead of omitting them."""
    from unittest.mock import patch
    c = app_module.app.test_client()
    info = {"sub": "nulli", "email": None, "name": None, "groups": None}
    with patch.object(app_module.oidc, "authorize_access_token",
                      return_value={"userinfo": info, "expires_in": 3600}):
        assert c.get("/auth/callback").status_code == 302
    u = db.User.query.filter_by(oidc_sub="nulli").first()
    assert u is not None and u.email == "" and not u.is_admin
