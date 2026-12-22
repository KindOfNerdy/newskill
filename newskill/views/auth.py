"""Login and logout: OIDC and local accounts (password, invitation, one-time password, first setup)."""
import logging
import time

from authlib.integrations.base_client import OAuthError
from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request, session, url_for
from flask_babel import gettext as _
from flask_wtf.csrf import CSRFError
from sqlalchemy.exc import IntegrityError

from newskill import localauth
from newskill.config import ADMIN_EMAILS, OIDC_ADMIN_GROUP, OIDC_LOGOUT_URL
from newskill.extensions import db, limiter, oidc
from newskill.models import LOCAL_SUB_PREFIX, User
from newskill.permissions import _sync_groups

log = logging.getLogger("app")

bp = Blueprint("auth", __name__)

def _signed_in(user, **kwargs):
    """Start the session and go to the page the user wanted to see."""
    return redirect(localauth.start_session(user, **kwargs) or url_for("dashboard.dashboard"))

@bp.after_request
def _no_store(response):
    """Pages with passwords, tokens or invitations must not end up in a cache."""
    response.headers["Cache-Control"] = "no-store"
    return response

@bp.errorhandler(CSRFError)
def _form_too_old(e):
    """Sign-in pages are often left open for hours: reload the form instead of showing a bare error page."""
    if request.endpoint == "auth.auth_ping":
        return e
    flash(_("The page was open for too long. Please try again."), "error")
    return redirect(request.path)

# ---------------------------------------------------------------------------
# Sign in
# ---------------------------------------------------------------------------

@bp.route("/auth/login")
@limiter.limit("20 per minute")
def auth_login():
    local, with_oidc = localauth.login_methods()
    if not local:
        return _oidc_redirect()
    if g.user:
        return redirect(url_for("dashboard.dashboard"))
    setup = localauth.setup_open()
    if setup and not with_oidc:
        return redirect(url_for("auth.auth_setup"))
    return render_template("auth/login.html", with_oidc=with_oidc, setup=setup, username="")

@bp.route("/auth/login", methods=["POST"])
@limiter.limit("10 per minute;100 per hour")
def auth_login_post():
    local, with_oidc = localauth.login_methods()
    if not local:
        abort(404)
    username = localauth.normalize_username(request.form.get("username"))
    user = User.query.filter_by(username=username).first() if username else None
    error = None
    if not localauth.check_password(user, request.form.get("password", "")):
        log.warning(f"Failed login for {username[:64]!r} from {request.remote_addr}")
        error = _("Username or password is wrong.")
    elif user.password_expired:
        error = _("The one-time password has expired. Ask your admin for a new one.")
    if error:
        flash(error, "error")
        return render_template("auth/login.html", with_oidc=with_oidc, setup=False, username=username[:64]), 401
    log.info(f"Login: {user.handle} (local, admin={user.is_admin})")
    return _signed_in(user)

@bp.route("/auth/oidc")
@limiter.limit("20 per minute")
def auth_oidc():
    if not localauth.oidc_enabled():
        abort(404)
    return _oidc_redirect()

def _oidc_redirect():
    return oidc.authorize_redirect(url_for("auth.auth_callback", _external=True))

@bp.route("/auth/callback")
@limiter.limit("20 per minute")
def auth_callback():
    if not localauth.oidc_enabled():
        abort(404)
    try:
        token = oidc.authorize_access_token()
    except OAuthError as e:
        # Cancelled at the provider, page reloaded, or the attempt expired or began before an update
        log.warning(f"OIDC login failed: {str(e)!r}")     # contains text from the URL
        if g.user:
            return redirect(url_for("dashboard.dashboard"))
        flash(_("Signing in did not work. Please try again."), "error")
        # With OIDC only, the login page leads straight back to the provider and could end in a loop
        return redirect(url_for("auth.auth_login" if localauth.local_enabled() else "public.index"))
    info     = token.get("userinfo") or oidc.userinfo()
    sub      = info["sub"]
    if sub.startswith(LOCAL_SUB_PREFIX):      # would sign in to a local account
        log.warning(f"OIDC login refused: subject {sub[:64]!r} is reserved for local accounts")
        abort(403)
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
    return _signed_in(user, token_expires_at=token.get("expires_at") or (time.time() + token.get("expires_in", 3600)))

@bp.route("/auth/logout")
def auth_logout():
    local_user = g.user is not None and g.user.is_local
    if g.user:
        log.info(f"Logout: {g.user.handle}")
    session.clear()
    if OIDC_LOGOUT_URL and not local_user and request.args.get("oidc") != "0":
        return redirect(OIDC_LOGOUT_URL)
    return redirect(url_for("public.index"))

@bp.route("/auth/ping", methods=["POST"])
@limiter.limit("60 per minute")
def auth_ping():
    if not g.user:
        return jsonify({"ok": False}), 401
    return jsonify({"ok": True, "expires_ms": localauth.extend_session() * 1000})

# ---------------------------------------------------------------------------
# Local accounts: replace the one-time password, accept an invitation, first setup
# ---------------------------------------------------------------------------

@bp.route("/auth/password", methods=["GET", "POST"])
@limiter.limit("20 per minute")
def auth_password():
    """After signing in with a one-time password. Everyone else changes it in the profile."""
    if not g.user:
        return redirect(url_for("auth.auth_login"))
    if not g.user.is_active:
        abort(403)
    if not g.user.must_change_password:
        return redirect(url_for("profile.profile"))
    if request.method == "POST":
        password = request.form.get("password", "")
        error = localauth.password_error(password, request.form.get("password_repeat", ""), g.user.username)
        if not error and localauth.check_password(g.user, password):
            error = _("Please choose a password other than the one-time password.")
        if not error:
            localauth.set_password(g.user, password)
            db.session.commit()
            log.info(f"{g.user.handle}: one-time password replaced")
            flash(_("Password changed."), "success")
            return _signed_in(g.user)
        flash(error, "error")
    return render_template("auth/password.html")

@bp.route("/invite/<token>", methods=["GET", "POST"])
@limiter.limit("20 per minute")
def auth_invite(token):
    user = localauth.find_invite(token)
    if user is None:
        return render_template("auth/invite_invalid.html"), 404
    form = {"name": user.name or "", "username": ""}
    if request.method == "POST":
        form = _name_and_username()
        if _create_login(user, form):
            log.info(f"{user.handle}: invitation accepted")
            return _signed_in(user)
    return render_template("auth/invite.html", invited=user, form=form)

@bp.route("/setup", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def auth_setup():
    if not localauth.setup_needed():
        return redirect(url_for("auth.auth_login"))
    form = {"name": "", "username": ""}
    is_open = localauth.setup_open()
    if request.method == "POST" and is_open:
        form = _name_and_username()
        if not localauth.check_setup_token(request.form.get("setup_token", "")):
            log.warning(f"Setup: wrong setup token from {request.remote_addr}")
            flash(_("The setup token is wrong. You find the current one in the container log."), "error")
        else:
            user = localauth.new_local_user(form["name"], is_admin=True)
            if _create_login(user, form, before_commit=localauth.finish_setup):
                log.info(f"Setup finished: {user.handle} is admin")
                return _signed_in(user)
    return render_template("auth/setup.html", form=form, is_open=is_open)

def _name_and_username():
    return {"name": request.form.get("name", "").strip()[:256],
            "username": localauth.normalize_username(request.form.get("username"))}

def _create_login(user, form, before_commit=None):
    """Name, username and password from the invitation or setup form. True if saved, otherwise the error is flashed."""
    password = request.form.get("password", "")
    error = _("Please enter a name.") if not form["name"] else (
        localauth.username_error(form["username"])
        or localauth.password_error(password, request.form.get("password_repeat", ""), form["username"]))
    if not error:
        user.name, user.username = form["name"], form["username"]
        user.invite_token = user.invite_expires_at = None
        localauth.set_password(user, password)
        db.session.add(user)
        try:
            if before_commit:
                before_commit()
            db.session.commit()
            return True
        except IntegrityError:          # the same name was taken in the same moment
            db.session.rollback()
            error = _("This username is already taken.")
    flash(error, "error")
    return False
