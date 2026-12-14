"""Login and logout via OIDC."""
import logging
import time

from flask import Blueprint, g, jsonify, redirect, request, session, url_for

from newskill.config import ADMIN_EMAILS, OIDC_ADMIN_GROUP, OIDC_LOGOUT_URL
from newskill.extensions import db, limiter, oidc
from newskill.models import User
from newskill.permissions import _sync_groups
from newskill.settings import get_setting

log = logging.getLogger("app")

bp = Blueprint("auth", __name__)

@bp.route("/auth/login")
@limiter.limit("20 per minute")
def auth_login():
    return oidc.authorize_redirect(url_for("auth.auth_callback", _external=True))

@bp.route("/auth/callback")
@limiter.limit("20 per minute")
def auth_callback():
    token    = oidc.authorize_access_token()
    info     = token.get("userinfo") or oidc.userinfo()
    sub      = info["sub"]
    email    = info.get("email") or ""
    name        = info.get("name") or email
    is_admin    = OIDC_ADMIN_GROUP in (info.get("groups") or [])
    if not is_admin and email.lower() in ADMIN_EMAILS:
        # Only trust verified addresses; if the claim is missing, we rely on the provider
        if info.get("email_verified") is False:
            log.warning(f"{email} is listed in ADMIN_EMAILS but is not verified at the OIDC provider – no admin rights")
        else:
            is_admin = True
    picture_url = info.get("picture") or None
    user = User.query.filter_by(oidc_sub=sub).first()
    if not user:
        user = User(oidc_sub=sub, email=email, name=name, is_admin=is_admin, picture_url=picture_url)
        db.session.add(user)
        log.info(f"New user: {email} (admin={is_admin})")
    else:
        user.email = email; user.name = name; user.is_admin = is_admin; user.picture_url = picture_url
        log.info(f"Login: {email} (admin={is_admin})")
    db.session.flush()
    if "groups" in info:
        _sync_groups(user, info["groups"] or [])
    else:
        # Without a groups claim remove nothing – otherwise e.g. manager roles would be lost
        log.warning(f"{email}: OIDC delivers no groups claim – groups not synced")
    db.session.commit()
    session["user_sub"] = sub
    session["token_expires_at"] = int(token.get("expires_at") or (time.time() + token.get("expires_in", 3600)))
    session["session_expires_at"] = int(time.time()) + int(get_setting("session_lifetime", "480")) * 60
    return redirect(session.pop("next", url_for("dashboard.dashboard")))

@bp.route("/auth/logout")
def auth_logout():
    if g.user:
        log.info(f"Logout: {g.user.email}")
    session.clear()
    if OIDC_LOGOUT_URL and request.args.get("oidc") != "0":
        return redirect(OIDC_LOGOUT_URL)
    return redirect(url_for("public.index"))

@bp.route("/auth/ping", methods=["POST"])
@limiter.limit("60 per minute")
def auth_ping():
    if not g.user:
        return jsonify({"ok": False}), 401
    lifetime = int(get_setting("session_lifetime", "480")) * 60
    new_expires = int(time.time()) + lifetime
    session["session_expires_at"] = new_expires
    session.modified = True
    return jsonify({"ok": True, "expires_ms": new_expires * 1000})
