"""Groups from the OIDC groups claim: sync on login, manager role, admin management."""
import pytest
from newskill import config


def _user(db, sub):
    return db.User.query.filter_by(oidc_sub=sub).first()


def _groups_of(db, sub):
    return {m.group.name: m.is_manager for m in _user(db, sub).memberships}


def test_login_creates_groups_and_memberships(login, db):
    login("kim", groups=["familie", "freunde"])
    assert _groups_of(db, "kim") == {"familie": False, "freunde": False}
    assert {g.name for g in db.Group.query.all()} == {"familie", "freunde"}


def test_existing_group_is_reused(login, db):
    login("kim", groups=["familie"])
    login("sam", groups=["familie"])
    assert db.Group.query.count() == 1
    assert len(db.Group.query.first().members) == 2


def test_leaving_group_removes_membership_and_manager_role(login, db):
    login("kim", groups=["familie"])
    m = _user(db, "kim").memberships[0]
    m.is_manager = True
    db.db.session.commit()

    login("kim", groups=[])
    assert _groups_of(db, "kim") == {}
    assert db.Group.query.filter_by(name="familie").first() is not None   # group stays (orphaned)

    login("kim", groups=["familie"])
    assert _groups_of(db, "kim") == {"familie": False}                   # back again, but as a user


def test_manager_role_survives_relogin(login, db):
    login("kim", groups=["familie"])
    _user(db, "kim").memberships[0].is_manager = True
    db.db.session.commit()
    login("kim", groups=["familie"])
    assert _groups_of(db, "kim") == {"familie": True}


def test_missing_groups_claim_keeps_memberships(login, db):
    login("kim", groups=["familie"])
    login("kim")                       # no groups claim
    assert _groups_of(db, "kim") == {"familie": False}


def test_empty_groups_claim_removes_memberships(login, db):
    login("kim", groups=["familie"])
    login("kim", groups=[])
    assert _groups_of(db, "kim") == {}


def test_prefix_filters_and_strips(login, db, monkeypatch):
    monkeypatch.setattr(config, "OIDC_GROUP_PREFIX", "newskill-")
    login("kim", groups=["newskill-familie", "immich-users", "newskill-", "admins"])
    assert _groups_of(db, "kim") == {"newskill-familie": False}
    grp = db.Group.query.filter_by(name="newskill-familie").first()
    assert grp.display_name == "familie"


def test_invalid_claim_entries_are_ignored(login, db):
    login("kim", groups=["familie", "", "  ", None, 42])
    assert _groups_of(db, "kim") == {"familie": False}


def test_deleting_user_removes_memberships(login, db):
    admin = login("alex", groups=["admin"])
    login("kim", groups=["familie"])
    kim = _user(db, "kim")
    assert admin.post(f"/admin/users/{kim.id}/delete").status_code == 302
    assert db.GroupMember.query.filter_by(user_id=kim.id).count() == 0
    assert db.Group.query.filter_by(name="familie").first() is not None


# ─── Admin management ───

@pytest.fixture
def setup(login, db):
    admin = login("alex", groups=["admin"])
    member = login("kim", groups=["familie"])
    grp = db.Group.query.filter_by(name="familie").first()
    return admin, member, grp, _user(db, "kim")


def test_admin_group_pages(setup):
    admin, _, grp, _ = setup
    r = admin.get("/admin/groups")
    assert r.status_code == 200 and b"familie" in r.data
    r = admin.get(f"/admin/groups/{grp.id}")
    assert r.status_code == 200 and b"Kim" in r.data
    assert admin.get("/admin/groups/9999").status_code == 404


def _set_role(client, gid, uid, role):
    return client.post(f"/admin/groups/{gid}/members/{uid}/role", json={"role": role})


def test_admin_sets_role(setup, db):
    admin, _, grp, kim = setup
    assert _set_role(admin, grp.id, kim.id, "manager").get_json() == {"role": "manager"}
    assert _set_role(admin, grp.id, kim.id, "manager").get_json() == {"role": "manager"}   # idempotent
    assert _set_role(admin, grp.id, kim.id, "user").get_json() == {"role": "user"}
    assert _set_role(admin, grp.id, kim.id, "boss").status_code == 400
    assert _set_role(admin, grp.id, 9999, "manager").status_code == 404


def test_admins_are_managers_automatically(login, db):
    admin = login("alex", groups=["admin", "familie"])
    login("kim", groups=["familie"])
    grp = db.Group.query.filter_by(name="familie").first()
    alex = _user(db, "alex")
    assert [m.user.oidc_sub for m in grp.managers] == ["alex"]
    assert _set_role(admin, grp.id, alex.id, "user").status_code == 400
    html = admin.get(f"/admin/groups/{grp.id}").data.decode()
    assert "Rolle von Kim ändern" in html and "Rolle von Alex ändern" not in html


def test_admin_toggles_hidden(setup):
    admin, _, grp, _ = setup
    assert admin.post(f"/admin/groups/{grp.id}/toggle-hidden").get_json() == {"hidden": True}
    assert b"Ausgeblendet" in admin.get("/admin/groups").data


def test_member_cannot_manage_groups(setup):
    _, member, grp, kim = setup
    assert _set_role(member, grp.id, kim.id, "manager").status_code == 403
    assert member.post(f"/admin/groups/{grp.id}/toggle-hidden").status_code == 403


def test_orphaned_group_is_flagged(setup, login):
    admin, _, _, _ = setup
    login("kim", groups=[])
    assert b"Verwaist" in admin.get("/admin/groups").data
    assert b"ohne Mitglieder" in admin.get("/admin").data


def test_profile_shows_own_groups_and_role(setup, db):
    admin, member, grp, kim = setup
    _set_role(admin, grp.id, kim.id, "manager")
    r = member.get("/profile/groups")
    assert r.status_code == 200 and b"familie" in r.data and b"Manager" in r.data


def test_admin_revokes_api_token(setup, db):
    admin, member, _, kim = setup
    member.post("/profile/api-token/generate")
    assert _user(db, "kim").api_token
    r = admin.post(f"/admin/users/{kim.id}/revoke-api-token")
    assert r.status_code == 302
    db.db.session.expire_all()
    assert _user(db, "kim").api_token is None and _user(db, "kim").api_token_hint is None


def test_member_cannot_revoke_tokens(setup):
    _, member, _, kim = setup
    assert member.post(f"/admin/users/{kim.id}/revoke-api-token").status_code == 403
