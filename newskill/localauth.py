"""Local accounts: which login methods are on, passwords, invitations, one-time passwords, setup token, sessions.

Users sign in either via OIDC or with a local account; both live in the `users` table and are never linked.
Tokens (invitation, setup) are stored only as SHA-256, passwords as a scrypt hash."""
import hmac
import logging
import re
import secrets
import time
import unicodedata
from datetime import timedelta

import click
from flask import session
from flask_babel import gettext as _
from sqlalchemy import and_, or_
from werkzeug.security import check_password_hash, generate_password_hash

from newskill import config
from newskill.extensions import db
from newskill.models import LOCAL_SUB_PREFIX, Setting, User, hash_token, utcnow
from newskill.settings import get_setting, set_setting

log = logging.getLogger("app")

PASSWORD_MIN       = 12
PASSWORD_MAX       = 256         # upper bound so that hashing cannot be abused as a load generator
ONE_TIME_HOURS     = 24
INVITE_DAYS        = (1, 7, 30)  # choices in the form
INVITE_DAYS_DEFAULT = 7
_USERNAME          = re.compile(r"[a-z0-9][a-z0-9._-]{1,31}")
_CODE_ALPHABET     = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # without l/1/I, 0/O/o/i


def _new_code():
    """Four groups of four characters, easy to read out and type."""
    return "-".join("".join(secrets.choice(_CODE_ALPHABET) for _i in range(4)) for _j in range(4))

# ---------------------------------------------------------------------------
# Login methods
# ---------------------------------------------------------------------------

def _stored(key, default=""):
    """Straight from the DB: the settings cache of the other web worker may lag behind by 30 seconds,
    and a login must not fail on one worker while it works on the other."""
    s = db.session.get(Setting, key)
    return s.value if s else default

def fixed_methods():
    """{method: True/False} if the configuration decides, None if Admin › Security does."""
    if not config.OIDC_CONFIGURED:
        return {"local": True, "oidc": False}
    return {"local": config.LOCAL_LOGIN, "oidc": config.OIDC_LOGIN}

def login_methods():
    """(local, oidc) – which login methods are on. At least one always is."""
    fixed = fixed_methods()
    local = _stored("login_local", "0") == "1" if fixed["local"] is None else fixed["local"]
    oidc = _stored("login_oidc", "1") == "1" if fixed["oidc"] is None else fixed["oidc"]
    return local or not oidc, oidc

def save_login_methods(local, oidc):
    """Stores the switches as far as the configuration leaves the choice.
    False (nothing stored) if no admin could sign in afterwards."""
    fixed = fixed_methods()
    open_ = {key: on for key, on in (("local", local), ("oidc", oidc)) if fixed[key] is None}
    if open_ and not admin_can_sign_in(**{**fixed, **open_}):
        return False
    for key, on in open_.items():
        set_setting(f"login_{key}", "1" if on else "0")
    return True

def local_enabled():
    return login_methods()[0]

def oidc_enabled():
    return login_methods()[1]

def may_sign_in(user):
    """Is the login method of this account switched on?"""
    local, oidc = login_methods()
    return local if user.is_local else oidc

def admin_can_sign_in(local, oidc):
    """Is there an active admin left who can sign in with these login methods?"""
    ways = []
    if local:
        ways.append(and_(User.is_local.is_(True), User.password_hash.isnot(None),
                         or_(User.password_expires_at.is_(None), User.password_expires_at > utcnow())))
    if oidc:
        ways.append(User.is_local.is_(False))
    if not ways:
        return False
    return User.query.filter(User.is_admin.is_(True), User.is_active.is_(True), or_(*ways)).first() is not None

# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------

def _normalize(password):
    """The same characters can be encoded differently depending on the device (umlauts)."""
    return unicodedata.normalize("NFKC", password)

def normalize_username(username):
    return (username or "").strip().lower()

def username_error(username):
    """Error text for a new, already normalized username, or None."""
    if not _USERNAME.fullmatch(username):
        return _("The username needs 2 to 32 characters: letters a–z, digits, dot, hyphen and underscore.")
    if User.query.filter_by(username=username).first():
        return _("This username is already taken.")
    return None

def password_error(password, repeat, username):
    """Error text for a new password, or None."""
    if len(password) < PASSWORD_MIN:
        return _("The password needs at least %(num)d characters.", num=PASSWORD_MIN)
    if len(password) > PASSWORD_MAX:
        return _("The password may have at most %(num)d characters.", num=PASSWORD_MAX)
    if password != repeat:
        return _("The two passwords do not match.")
    if password.strip().lower() == username:
        return _("The password must not be the username.")
    return None

def check_password(user, password):
    """Always computes a hash, so the response time does not reveal whether a username exists."""
    if len(password) > PASSWORD_MAX:
        return False
    stored = user.password_hash if user is not None else None
    ok = check_password_hash(stored or _dummy_hash(), _normalize(password))
    return ok and stored is not None

_dummy = None

def _dummy_hash():
    global _dummy
    if _dummy is None:
        _dummy = generate_password_hash(secrets.token_hex(16))
    return _dummy

def _store_password(user, password):
    user.password_hash = generate_password_hash(_normalize(password))
    end_sessions(user)

def set_password(user, password):
    """The user's own password. Ends all sessions – the caller starts a new one for this browser."""
    _store_password(user, password)
    user.password_expires_at = None

def set_one_time_password(user):
    """Replaces the password with a random one that has to be changed at the next login. Returns it in plain text."""
    code = _new_code()
    _store_password(user, code)
    user.password_expires_at = utcnow() + timedelta(hours=ONE_TIME_HOURS)
    return code

# ---------------------------------------------------------------------------
# Invitations
# ---------------------------------------------------------------------------

def new_local_user(name, email="", is_admin=False):
    return User(oidc_sub=LOCAL_SUB_PREFIX + secrets.token_hex(16), email=email, name=name, is_admin=is_admin, is_local=True)

def new_invite(user, days=INVITE_DAYS_DEFAULT):
    """Creates a new invitation (an older link stops working) and returns the token for the link."""
    token = secrets.token_urlsafe(32)
    user.invite_token = hash_token(token)
    user.invite_expires_at = utcnow() + timedelta(days=days)
    return token

def find_invite(token):
    """The invited user, or None if the link is unknown, used, expired or the account was disabled."""
    user = User.query.filter_by(invite_token=hash_token(token)).first()
    if user is None or not user.is_invited or not user.is_active or user.invite_expired or not local_enabled():
        return None
    return user

# ---------------------------------------------------------------------------
# First setup
# ---------------------------------------------------------------------------

def setup_needed():
    local, oidc = login_methods()
    return local and not admin_can_sign_in(local, oidc)

def setup_open():
    """The setup page only exists while nobody can sign in as admin and a token was written to the log."""
    return bool(_stored("setup_token")) and setup_needed()

def prepare_setup_token():
    """On every start: a new setup token as long as no admin can sign in, otherwise remove the old one."""
    if setup_needed():
        code = _new_code()
        set_setting("setup_token", hash_token(code))
        db.session.commit()
        log.warning(f"No admin account yet. Open {config.BASE_URL}/setup and enter this setup token:")
        log.warning(f"Setup token: {code}")
    elif _stored("setup_token"):
        set_setting("setup_token", "")
        db.session.commit()

def check_setup_token(token):
    stored = _stored("setup_token")
    return bool(stored) and hmac.compare_digest(stored, hash_token(token.strip()))

def finish_setup():
    """Used up the token. Local login stays on even if OIDC settings are added later."""
    set_setting("setup_token", "")
    set_setting("login_local", "1")

# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def start_session(user, token_expires_at=None):
    """Signs the user in. Starts from an empty session, only the page to return to is kept.
    Returns that page or None."""
    target = session.get("next")
    session.clear()
    session["user_sub"] = user.oidc_sub
    session["session_version"] = user.session_version or 0
    if token_expires_at:
        session["token_expires_at"] = int(token_expires_at)
    extend_session()
    if user.is_admin and _stored("setup_token"):      # there is an admin now: the token from the log is void
        set_setting("setup_token", "")
        db.session.commit()
    return target

def extend_session():
    """Restarts the inactivity timeout and returns when it ends (Unix time)."""
    session["session_expires_at"] = int(time.time()) + int(get_setting("session_lifetime", "480")) * 60
    return session["session_expires_at"]

def session_valid(user):
    """False after end_sessions() or when the login method of the account was switched off."""
    return session.get("session_version", 0) == (user.session_version or 0) and may_sign_in(user)

def end_sessions(user):
    user.session_version = (user.session_version or 0) + 1

# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def init_app(app):
    @app.cli.command("reset-password")
    @click.argument("username")
    def reset_password(username):
        """Set a one-time password for a local account (e.g. for a locked-out admin)."""
        user = User.query.filter_by(username=normalize_username(username)).first()
        if user is None:
            names = [u.username for u in User.query.filter(User.username.isnot(None)).order_by(User.username)]
            raise click.ClickException(f"No local account '{username}'. Local accounts: {', '.join(names) or 'none'}")
        code = set_one_time_password(user)
        db.session.commit()
        log.info(f"{user.handle}: one-time password set on the command line")
        click.echo(f"One-time password for {user.username} (valid for {ONE_TIME_HOURS} hours): {code}")
