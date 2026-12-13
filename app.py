import os, re, uuid, hashlib, time, logging, secrets, json
from datetime import date, datetime, timezone, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo
from functools import wraps
from flask import (Flask, Blueprint, redirect, url_for, session, request,
                   abort, render_template, flash, jsonify, g, send_from_directory, send_file,
                   get_template_attribute, has_request_context)
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from authlib.integrations.flask_client import OAuth
from cryptography.fernet import Fernet
from sqlalchemy import text, func, or_, and_, MetaData, inspect as sa_inspect
from werkzeug.middleware.proxy_fix import ProxyFix
import requests

from flask_babel import Babel, gettext as _, ngettext, lazy_gettext as _l, get_locale, force_locale
from babel import dates as babel_dates, numbers as babel_numbers

import stats
import imap_errors

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [app] %(message)s")
log = logging.getLogger("app")

app = Flask(__name__, static_folder="static")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = os.environ["SECRET_KEY"]
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get("DATABASE_URL", "sqlite:///newskill.db")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["WTF_CSRF_TIME_LIMIT"] = 3600
app.config["SESSION_COOKIE_SECURE"]   = os.environ.get("HTTPS", "1") != "0"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# Languages of the interface: code → name shown in the pickers (each in its own language)
LANGUAGES = {"en": "English", "de": "Deutsch"}
DEFAULT_LANGUAGE = os.environ.get("DEFAULT_LANGUAGE", "en") if os.environ.get("DEFAULT_LANGUAGE", "en") in LANGUAGES else "en"

def default_language():
    """Fallback language of this instance (Admin › General); used when neither profile nor browser decide."""
    lang = get_setting("default_language", DEFAULT_LANGUAGE)
    return lang if lang in LANGUAGES else DEFAULT_LANGUAGE

def _select_locale():
    """Profile setting first, then the browser's Accept-Language, then the instance default."""
    user = (getattr(g, "user", None) or getattr(g, "api_user", None)) if has_request_context() else None
    if user is not None and user.language in LANGUAGES:
        return user.language
    if has_request_context():
        # in the browser's order of preference; "de-AT" counts as "de", "*" decides nothing
        for tag, _quality in request.accept_languages:
            lang = tag.split("-")[0].lower()
            if lang in LANGUAGES:
                return lang
    return default_language()

babel = Babel(app, locale_selector=_select_locale)

def user_language(user):
    """Language for texts a user reads outside their own request (notifications)."""
    return user.language if user is not None and user.language in LANGUAGES else default_language()

BASE_URL        = os.environ["BASE_URL"].rstrip("/")
APP_NAME        = "Newskill"     # default for page title and footer, can be changed in Admin › General
APP_VERSION     = os.environ.get("APP_VERSION", "dev")
REPO_URL        = os.environ.get("REPO_URL", "https://github.com/KindOfNerdy/newskill").rstrip("/")   # public repo; set it empty for a version without a link
_raw_origins    = os.environ.get("ALLOWED_ORIGINS", BASE_URL)
ALLOWED_ORIGINS = [o.strip() for o in _raw_origins.split(",") if o.strip()]
BRANDING_DIR    = os.environ.get("BRANDING_DIR", "/data/branding")
UPLOADS_DIR     = os.environ.get("UPLOADS_DIR", "/data/uploads")
TZ              = ZoneInfo(os.environ.get("TZ", "Europe/Berlin"))
OIDC_ADMIN_GROUP  = os.environ.get("OIDC_ADMIN_GROUP", "admin")
# Emergency admins independent of the OIDC group, e.g. in case the group gets renamed
ADMIN_EMAILS      = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
# Optional: only take over OIDC groups with this prefix (shown without the prefix). Empty = all groups.
OIDC_GROUP_PREFIX = os.environ.get("OIDC_GROUP_PREFIX", "").strip()
OIDC_LOGOUT_URL   = os.environ.get("OIDC_LOGOUT_URL", "")

db   = SQLAlchemy(app)

# SQLite: enable WAL journal mode and a 15-second busy timeout so the worker
# process and gunicorn workers don't immediately collide with "database is locked".
# Listen on the Engine *class* (not instance) — db.engine requires an app context
# that doesn't exist at import time. The isinstance guard limits this to SQLite only.
from sqlalchemy import event as _sa_event
from sqlalchemy.engine import Engine as _Engine
import sqlite3 as _sqlite3

@_sa_event.listens_for(_Engine, "connect")
def _sqlite_pragmas(conn, _rec):
    if isinstance(conn, _sqlite3.Connection):
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=15000")
        cur.close()

csrf = CSRFProtect(app)
oa   = OAuth(app)
CORS(app, origins=ALLOWED_ORIGINS, supports_credentials=True)
limiter = Limiter(get_remote_address, app=app, storage_uri="memory://", default_limits=[])
fer  = Fernet(os.environ["FERNET_KEY"].encode())

oidc = oa.register(
    "newskill",
    client_id=os.environ["OIDC_CLIENT_ID"],
    client_secret=os.environ["OIDC_CLIENT_SECRET"],
    server_metadata_url=os.environ["OIDC_DISCOVERY_URL"],
    client_kwargs={"scope": "openid email profile groups"},
)

# ---------------------------------------------------------------------------
# Jinja2 filters
# ---------------------------------------------------------------------------
# Date formats of the templates. Templates name the German strftime form (the app's original look);
# every other language gets the matching Babel pattern, so month names and order follow the language.
_DATE_PATTERNS = {
    "%d.%m.%Y %H:%M": "MMM d, y, HH:mm",
    "%d.%m.%Y":       "MMM d, y",
    "%d.%m. %H:%M":   "MMM d, HH:mm",
    "%d.%m.":         "MMM d",
}

def format_local(dt, fmt="%d.%m.%Y %H:%M"):
    """Format a date or an aware datetime for the current language (see _DATE_PATTERNS)."""
    lang = str(get_locale())
    if lang == "de" or fmt not in _DATE_PATTERNS:
        return dt.strftime(fmt)
    return babel_dates.format_datetime(dt, _DATE_PATTERNS[fmt], locale=lang) if isinstance(dt, datetime) \
        else babel_dates.format_date(dt, _DATE_PATTERNS[fmt], locale=lang)

@app.template_filter("local")
def local_time(dt, fmt="%d.%m.%Y %H:%M"):
    """Format a timestamp from the DB (UTC, usually without tzinfo) in local time (TZ). All date output
    in templates goes through this, never directly through strftime."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return format_local(dt.astimezone(TZ), fmt)

@app.template_filter("long_date")
def long_date(dt):
    """Weekday and full date in the current language, e.g. "Thursday, December 10, 2026"."""
    return babel_dates.format_date(dt, "full", locale=str(get_locale()))

# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

READER_URL_PLACEHOLDER = "{url}"   # placeholder in the subscribe link from Profile › Feed reader

class User(db.Model):
    __tablename__ = "users"
    id            = db.Column(db.Integer, primary_key=True)
    user_uuid     = db.Column(db.String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()))
    oidc_sub      = db.Column(db.String(256), unique=True, nullable=False)
    email         = db.Column(db.String(256), nullable=False)
    name          = db.Column(db.String(256))
    is_admin      = db.Column(db.Boolean, default=False)
    is_active     = db.Column(db.Boolean, default=True)
    note          = db.Column(db.String(500))
    picture_url   = db.Column(db.String(512))
    theme         = db.Column(db.String(64), default="")
    apprise_tag   = db.Column(db.String(128), default="")
    api_token     = db.Column(db.String(64), unique=True, nullable=True)   # SHA-256 hex of the token
    api_token_hint = db.Column(db.String(8))                              # last 8 characters for the preview
    # Feed reader for the "Subscribe in …" button: name and link with {url} as placeholder
    reader_name   = db.Column(db.String(64), default="")
    reader_url    = db.Column(db.String(1024), default="")
    # Own choice per notification event as JSON {key: bool}; if a key is missing, user_default applies
    notify_prefs  = db.Column(db.Text)
    # Interface language (key of LANGUAGES); empty = follow the browser
    language      = db.Column(db.String(8), default="")

    @property
    def reader_label(self):
        return self.reader_name or "Reader"

    def subscribe_link(self, feed_url):
        """Link for subscribing in the user's own reader: {url} is replaced by the feed address.
        None if no reader is set."""
        if not self.reader_url:
            return None
        return self.reader_url.replace(READER_URL_PLACEHOLDER, quote(feed_url, safe=""))
    created_at    = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    # No delete cascade: group feeds and group mailboxes survive the deletion of the user (see _delete_user)
    feeds         = db.relationship("Feed", backref="owner", lazy=True)
    mail_accounts = db.relationship("MailAccount", backref="owner", lazy=True)
    memberships   = db.relationship("GroupMember", backref="user", lazy=True, cascade="all, delete-orphan")

class Group(db.Model):
    """Group from the OIDC groups claim. Memberships are synced on every login."""
    __tablename__ = "groups"
    id           = db.Column(db.Integer, primary_key=True)
    group_uuid   = db.Column(db.String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()))
    name         = db.Column(db.String(256), unique=True, nullable=False)   # as in the claim
    display_name = db.Column(db.String(256), nullable=False)               # without OIDC_GROUP_PREFIX
    hidden       = db.Column(db.Boolean, default=False, nullable=False)
    created_at   = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    members      = db.relationship("GroupMember", backref="group", lazy=True, cascade="all, delete-orphan")
    feeds        = db.relationship("Feed", backref="group", lazy=True)
    mail_accounts = db.relationship("MailAccount", backref="group", lazy=True)

    @property
    def managers(self):
        """Members with manager rights. Admins have them in every group automatically."""
        return [m for m in self.members if m.is_manager or m.user.is_admin]

class GroupMember(db.Model):
    __tablename__ = "group_members"
    __table_args__ = (db.UniqueConstraint("group_id", "user_id"),
                      db.Index("ix_group_members_user_id", "user_id"))
    id         = db.Column(db.Integer, primary_key=True)
    group_id   = db.Column(db.Integer, db.ForeignKey("groups.id"), nullable=False)
    user_id    = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    is_manager = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

class MailAccount(db.Model):
    __tablename__ = "mail_accounts"
    __table_args__ = (db.Index("ix_mail_accounts_user_id", "user_id"),
                      db.Index("ix_mail_accounts_group_id", "group_id"))
    id            = db.Column(db.Integer, primary_key=True)
    user_id       = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)    # owner or creator
    group_id      = db.Column(db.Integer, db.ForeignKey("groups.id"), nullable=True)   # empty = private
    name          = db.Column(db.String(256), nullable=False)
    imap_host     = db.Column(db.String(256), nullable=False)
    imap_port     = db.Column(db.Integer, default=993)
    imap_user     = db.Column(db.String(256), nullable=False)
    imap_pass_enc  = db.Column(db.Text, nullable=False)
    fetch_interval = db.Column(db.Integer, default=900)
    is_default     = db.Column(db.Boolean, default=False, nullable=False)
    created_at     = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    feeds         = db.relationship("Feed", backref="account", lazy=True)

    @property
    def is_private(self):
        return self.group_id is None

    @property
    def imap_pass(self):
        return fer.decrypt(self.imap_pass_enc.encode()).decode()

    @imap_pass.setter
    def imap_pass(self, plain):
        self.imap_pass_enc = fer.encrypt(plain.encode()).decode()

class Feed(db.Model):
    __tablename__ = "feeds"
    __table_args__ = (db.Index("ix_feeds_user_id", "user_id"),
                      db.Index("ix_feeds_group_id", "group_id"))
    id              = db.Column(db.Integer, primary_key=True)
    feed_uuid       = db.Column(db.String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()))
    user_id         = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)    # owner or creator
    group_id        = db.Column(db.Integer, db.ForeignKey("groups.id"), nullable=True)   # empty = private
    mail_account_id = db.Column(db.Integer, db.ForeignKey("mail_accounts.id"), nullable=True)
    title           = db.Column(db.String(256), nullable=False)
    description     = db.Column(db.String(512))
    # Legacy IMAP fields – kept for existing feeds migrated before MailAccount existed
    imap_host       = db.Column(db.String(256))
    imap_port       = db.Column(db.Integer, default=993)
    imap_user       = db.Column(db.String(256))
    imap_pass_enc   = db.Column(db.Text)
    imap_folder     = db.Column(db.String(256), default="INBOX")
    is_active       = db.Column(db.Boolean, default=True)
    last_fetched    = db.Column(db.DateTime)   # last successful fetch
    last_attempt    = db.Column(db.DateTime)   # last fetch attempt (success or error); NULL = fetch immediately
    last_error      = db.Column(db.Text)
    error_count     = db.Column(db.Integer, default=0)
    created_at      = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    image_path      = db.Column(db.String(256))
    image_auto_url  = db.Column(db.String(1024))
    category        = db.Column(db.String(128))
    # The newsletter's own feeds (<link rel="alternate">) as JSON {sender: [{"url", "type"}]}
    native_feeds    = db.Column(db.Text)
    native_feed_dismissed = db.Column(db.Boolean, default=False)
    articles        = db.relationship("Article", backref="feed", lazy=True, cascade="all, delete-orphan")

    def _native_by_sender(self):
        try:
            data = json.loads(self.native_feeds or "{}")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    @property
    def native_feed_list(self):
        """All own feeds found across all senders, without duplicate addresses."""
        seen, out = set(), []
        for feeds in self._native_by_sender().values():
            for f in feeds:
                if f.get("url") and f["url"] not in seen:
                    seen.add(f["url"])
                    out.append(f)
        return out

    def set_native_feeds(self, sender, feeds):
        """Remembers the feeds of one sender (latest state wins, other senders stay).
        Returns True if a previously unknown address is among them; the notice then shows up again."""
        known = {f["url"] for f in self.native_feed_list}
        by_sender = self._native_by_sender()
        by_sender.pop(sender, None)      # move to the end: the most recently seen senders stay
        by_sender[sender] = feeds
        self.native_feeds = json.dumps(dict(list(by_sender.items())[-10:]))   # at most 10 senders
        is_new = any(f["url"] not in known for f in feeds)
        if is_new:
            self.native_feed_dismissed = False
        return is_new

    @property
    def show_native_feeds(self):
        return bool(self.native_feed_list) and not self.native_feed_dismissed

    @property
    def effective_host(self):
        return self.account.imap_host if self.account else (self.imap_host or "")

    @property
    def effective_port(self):
        return self.account.imap_port if self.account else (self.imap_port or 993)

    @property
    def effective_user(self):
        return self.account.imap_user if self.account else (self.imap_user or "")

    @property
    def effective_pass(self):
        if self.account:
            return self.account.imap_pass
        if self.imap_pass_enc:
            return fer.decrypt(self.imap_pass_enc.encode()).decode()
        return ""

    @property
    def display_account(self):
        if self.account:
            return f"{self.account.name} ({self.account.imap_user})"
        return self.imap_user or "—"

    @property
    def account_owner_id(self):
        """Owner of the mailbox: for a private mailbox its user, for legacy feeds the feed's user,
        for group mailboxes and feeds without a mailbox nobody."""
        if self.account:
            return self.account.user_id if self.account.is_private else None
        return self.user_id if self.imap_host else None

    @property
    def error_text(self):
        """last_error for display: stored codes of known IMAP errors become text in the reader's language."""
        return imap_errors.text(self.last_error)

    @property
    def account_missing(self):
        """Feed without a mailbox, e.g. after the owner was deleted."""
        return not self.account and not self.imap_host

    @property
    def public_url(self):
        if self.group_id:
            return f"{BASE_URL}/feeds/g/{self.group.group_uuid}/{self.feed_uuid}.xml"
        return f"{BASE_URL}/feeds/{self.owner.user_uuid}/{self.feed_uuid}.xml"

    @property
    def image_url(self):
        if self.image_path:
            return f"{BASE_URL}/feed-images/{self.image_path}"
        return self.image_auto_url or None

    @property
    def article_count(self):
        if hasattr(self, "_article_count"):
            return self._article_count
        return Article.query.filter_by(feed_id=self.id).count()

    @property
    def last_article_at(self):
        if hasattr(self, "_last_article_at"):
            return self._last_article_at
        art = Article.query.filter_by(feed_id=self.id).order_by(Article.received_at.desc()).first()
        return art.received_at if art else None

class Article(db.Model):
    __tablename__ = "articles"
    id           = db.Column(db.Integer, primary_key=True)
    feed_id      = db.Column(db.Integer, db.ForeignKey("feeds.id"), nullable=False)
    article_hash = db.Column(db.String(64), nullable=False)
    subject      = db.Column(db.String(512))
    sender       = db.Column(db.String(256))
    body_html    = db.Column(db.Text)
    received_at  = db.Column(db.DateTime)
    created_at   = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    is_sanitized = db.Column(db.Boolean, default=False, nullable=False)
    __table_args__ = (
        db.UniqueConstraint("feed_id", "article_hash"),
        db.Index("ix_articles_feed_received", "feed_id", "received_at"),
    )

    @property
    def public_url(self):
        return f"{BASE_URL}/{self.feed.feed_uuid}/{self.article_hash}.html"

class Setting(db.Model):
    __tablename__ = "settings"
    key   = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text, default="")

# ---------------------------------------------------------------------------
# Settings helpers
# ---------------------------------------------------------------------------

def _version_url():
    """Link to the running version in the repo: release for tags (v13.6), commit for beta builds (edge-<sha>)."""
    if not REPO_URL or APP_VERSION == "dev":
        return None
    if APP_VERSION.startswith("edge-"):
        return f"{REPO_URL}/commit/{APP_VERSION[5:]}"
    return f"{REPO_URL}/releases/tag/{APP_VERSION}"

_settings_cache: dict = {}
_settings_cache_ts: float = 0.0
_SETTINGS_TTL = 30

def get_setting(key, default=""):
    global _settings_cache, _settings_cache_ts
    if time.time() - _settings_cache_ts > _SETTINGS_TTL:
        _settings_cache = {s.key: s.value for s in Setting.query.all()}
        _settings_cache_ts = time.time()
    return _settings_cache.get(key, default)

def set_setting(key, value):
    global _settings_cache_ts
    s = db.session.get(Setting, key)
    if s:
        s.value = value
    else:
        db.session.add(Setting(key=key, value=value))
    _settings_cache_ts = 0.0

# Notification events. The admin allows or blocks each one for everyone (Admin → Settings →
# Notifications, default: allowed). User events are chosen by each user (Profile → Notifications);
# user_default applies as long as they have not chosen anything. None = admin message without user choice.
# managers = only offered to group managers.
_NOTIFY_EVENTS = {
    "feed_disabled":       dict(user_default=True,  managers=False, label=_l("Feed paused automatically"),
                                admin=_l("Feed paused automatically (owner; for group feeds the managers)")),
    "feed_first_error":    dict(user_default=False, managers=False, label=_l("First fetch error of a feed"),
                                admin=_l("First fetch error of a feed (only the first until the next success)")),
    "native_feed_found":   dict(user_default=False, managers=False, label=_l("Newsletter has its own feed"),
                                admin=_l("Newsletter has its own RSS, Atom or JSON feed (only for a new address)")),
    "group_feed_unshared": dict(user_default=True,  managers=True,  label=_l("Owner leaves one of my groups, their feeds become private"),
                                admin=_l("Owner leaves a group, their shared feeds become private (managers)")),
    "group_feed_orphaned": dict(user_default=True,  managers=True,  label=_l("Owner deleted, shared feeds without a mailbox"),
                                admin=_l("Owner deleted, shared feeds without a mailbox (managers)")),
    "mass_feed_disable":   dict(user_default=None,  managers=False, label=None,
                                admin=_l("Mass outage detected (admin tag, when the threshold is reached)")),
}

def notify_event_enabled(event_key):
    """Allowed by the admin? Default: yes."""
    return get_setting(f"notify_event_{event_key}", "1") == "1"

def _notify_prefs(user):
    try:
        prefs = json.loads(user.notify_prefs or "{}")
    except ValueError:
        return {}
    return prefs if isinstance(prefs, dict) else {}

def user_wants_notification(user, event_key):
    default = _NOTIFY_EVENTS[event_key]["user_default"]
    if default is None:
        return True
    return bool(_notify_prefs(user).get(event_key, default))

def _user_notify_choices(user):
    """(key, label, on?) of the events this user can choose:
    allowed by the admin, user event, manager events only for managers (like Group.managers:
    admins only in groups they are a member of)."""
    is_manager = any(m.is_manager or user.is_admin for m in user.memberships)
    return [(key, ev["label"], user_wants_notification(user, key))
            for key, ev in _NOTIFY_EVENTS.items()
            if ev["user_default"] is not None and notify_event_enabled(key)
            and (is_manager or not ev["managers"])]

def send_notification(event_key, title, body, audience="user", level="info", user=None):
    """Best-effort webhook notification via a self-hosted
    Apprise API (one shared config key for the whole instance,
    routing via Apprise tags). Never raises — a notification error
    must affect neither the worker loop nor a request handler.

    audience="admin": tag = notify_admin_tag setting (default "admin").
                       The admin registers their own target in Apprise
                       under this tag.
    audience="user":  tag = user.apprise_tag. No tag set → no-op
                       (no fallback to "all targets")."""
    if not notify_event_enabled(event_key):
        return
    if audience != "admin" and user and not user_wants_notification(user, event_key):
        return
    url = get_setting("notify_apprise_url", "").strip()
    if not url:
        return
    if audience == "admin":
        tag = get_setting("notify_admin_tag", "admin").strip() or "admin"
    else:
        tag = (user.apprise_tag or "").strip() if user else ""
        if not tag:
            return
    try:
        requests.post(url, json={"title": title, "body": body, "type": level, "tag": tag}, timeout=10)
    except Exception as e:
        log.warning(f"Notification '{event_key}' could not be sent: {e}")

def _send_apprise_test(url, tag):
    """Test message for the 'Send test message' button. Unlike
    send_notification() errors are NOT swallowed here - the caller should see
    the error, that is the purpose of a test button."""
    r = requests.post(url, json={
        "title": _("Test message"),
        "body": _("Test message from %(app)s (tag: %(tag)s)", app=APP_NAME, tag=tag),
        "type": "info", "tag": tag,
    }, timeout=10)
    if r.status_code == 424:
        detail = (r.text or "").strip()[:200]
        raise RuntimeError(
            _("Apprise reports 424 for tag '%(tag)s'", tag=tag)
            + (f": {detail}" if detail else "")
            + _(". This means either: no target is registered with this tag, or sending to a registered "
                "target failed (e.g. a misconfigured service). Details are in Apprise's own log.")
        )
    r.raise_for_status()

def _bulk_feed_stats(feed_ids):
    """Return (counts, last_dates) dicts keyed by feed_id — single query each."""
    if not feed_ids:
        return {}, {}
    counts = dict(
        db.session.query(Article.feed_id, func.count(Article.id))
        .filter(Article.feed_id.in_(feed_ids))
        .group_by(Article.feed_id).all()
    )
    last_dates = dict(
        db.session.query(Article.feed_id, func.max(Article.received_at))
        .filter(Article.feed_id.in_(feed_ids))
        .group_by(Article.feed_id).all()
    )
    return counts, last_dates

def _article_rows(feed_ids, start, end):
    """(feed_id, received_at) of all articles of the feeds on the local-time days start..end."""
    if not feed_ids:
        return []
    lo, hi = stats.utc_bounds(start, end, TZ)
    return (db.session.query(Article.feed_id, Article.received_at)
            .filter(Article.feed_id.in_(feed_ids), Article.received_at >= lo, Article.received_at < hi).all())

def _attach_sparklines(feeds):
    """Articles per week of the last 12 weeks for the feed cards (feed._weekly)."""
    start, end = stats.spark_range(datetime.now(TZ).date())
    per_feed = stats.series(_article_rows([f.id for f in feeds], start, end), start, end, "week", TZ)[0]
    for f in feeds:
        f._weekly = per_feed.get(f.id, [0] * stats.SPARK_WEEKS)

# ---------------------------------------------------------------------------
# Request hooks & context
# ---------------------------------------------------------------------------

@app.after_request
def _security_headers(response):
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src * data: blob:; "
        "font-src 'self'; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none';"
    )
    response.headers.remove("Upgrade")
    response.headers.remove("Connection")
    return response

@app.before_request
def _load_user():
    sub = session.get("user_sub")
    if not sub:
        g.user = None
        return
    now = time.time()
    if now > session.get("session_expires_at", float("inf")):
        session.clear()
        g.user = None
        return
    g.user = User.query.filter_by(oidc_sub=sub).first()

@app.context_processor
def _inject_globals():
    user = getattr(g, 'user', None)
    expires_ms = None
    if user:
        expires_s = min(
            session.get("token_expires_at", float("inf")),
            session.get("session_expires_at", float("inf")),
        )
        if expires_s != float("inf"):
            expires_ms = int(expires_s * 1000)
    return {
        "current_user":     user,
        "site_title":       get_setting("site_title",   APP_NAME),
        "footer_text":      get_setting("footer_text",  APP_NAME),
        "has_logo":         os.path.exists(os.path.join(BRANDING_DIR, "Logo.png")),
        "has_favicon":      os.path.exists(os.path.join(BRANDING_DIR, "favicon.png")),
        "has_app_icon":     True,
        "now":              datetime.now(TZ),
        "app_version":      APP_VERSION,
        "app_version_url":  _version_url(),
        "session_expires_ms": expires_ms,
        "default_theme":    get_setting("default_theme", ""),
        "languages":        LANGUAGES,
        "current_language": str(get_locale()),
        "user_theme":       user.theme if user else None,
    }

# ---------------------------------------------------------------------------
# Decorators
# ---------------------------------------------------------------------------

def login_required(f):
    @wraps(f)
    def decorated(*a, **kw):
        if not g.user:
            from urllib.parse import urlparse
            _next = request.url
            if urlparse(_next).netloc != urlparse(BASE_URL).netloc:
                _next = url_for("dashboard")
            session["next"] = _next
            return redirect(url_for("auth_login"))
        if not g.user.is_active:
            abort(403)
        return f(*a, **kw)
    return decorated

def admin_required(f):
    @wraps(f)
    @login_required
    def decorated(*a, **kw):
        if not g.user.is_admin:
            abort(403)
        return f(*a, **kw)
    return decorated

# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------

def _group_names_from_claim(claim_groups):
    """{claim name: display name} – filtered by OIDC_GROUP_PREFIX if set."""
    result = {}
    for name in claim_groups:
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if OIDC_GROUP_PREFIX:
            if not name.startswith(OIDC_GROUP_PREFIX) or len(name) == len(OIDC_GROUP_PREFIX):
                continue
            result[name] = name[len(OIDC_GROUP_PREFIX):]
        else:
            result[name] = name
    return result

def _sync_groups(user, claim_groups):
    """Syncs the user's memberships with the groups claim. New groups are
    created, removed memberships deleted (the manager role is lost with them)."""
    wanted = _group_names_from_claim(claim_groups)
    current = {m.group.name: m for m in user.memberships}
    for name, m in current.items():
        if name not in wanted:
            _unshare_owned_feeds(user, m.group)
            db.session.delete(m)
            log.info(f"{user.email}: left group '{name}'{' (was manager)' if m.is_manager else ''}")
    for name, display in wanted.items():
        if name in current:
            continue
        grp = Group.query.filter_by(name=name).first()
        if not grp:
            grp = Group(name=name, display_name=display)
            db.session.add(grp)
            db.session.flush()
            log.info(f"New group from OIDC: '{name}'")
        db.session.add(GroupMember(group_id=grp.id, user_id=user.id))
        log.info(f"{user.email}: joined group '{name}'")

def _notify_group_managers(grp, event_key, title, body, level="warning"):
    """title and body are callables: they are evaluated once per manager, in that manager's language."""
    for m in grp.managers:
        with force_locale(user_language(m.user)):
            send_notification(event_key, title(), body(), audience="user", level=level, user=m.user)

def _unshare_owned_feeds(user, grp):
    """Owner leaves the group: their shared feeds (from private mailboxes) become private again."""
    feeds = [f for f in Feed.query.filter_by(group_id=grp.id).all() if f.account_owner_id == user.id]
    if not feeds:
        return
    for f in feeds:
        f.group_id = None
    names = ", ".join(f.title for f in feeds)
    log.info(f"{user.email}: {plural(len(feeds), 'shared feed', 'shared feeds')} from '{grp.name}' private again: {names}")
    _notify_group_managers(grp, "group_feed_unshared",
        title=lambda: ngettext("%(num)d feed no longer in %(group)s", "%(num)d feeds no longer in %(group)s",
                               len(feeds), group=grp.display_name),
        body=lambda: _("%(user)s is no longer in the group %(group)s. These feeds from their mailbox are no "
                       "longer shared: %(feeds)s", user=user.name or user.email, group=grp.display_name, feeds=names))

def _delete_user(u):
    """Deletes a user. Private feeds and mailboxes disappear, group feeds and group mailboxes stay.
    Shared feeds from their private mailboxes keep their articles but are paused
    and no longer have a mailbox – a manager can move them to a group mailbox."""
    orphaned = {}
    for f in Feed.query.filter(Feed.group_id.isnot(None)).all():
        if f.account_owner_id == u.id:
            f.mail_account_id = None
            f.imap_host = f.imap_user = f.imap_pass_enc = None
            _pause_feed(f)
            orphaned.setdefault(f.group_id, []).append(f)
        if f.user_id == u.id:
            f.user_id = None
    for f in Feed.query.filter_by(user_id=u.id).all():
        db.session.delete(f)
    for a in MailAccount.query.filter_by(user_id=u.id).all():
        if a.is_private:
            db.session.delete(a)
        else:
            a.user_id = None
    db.session.flush()
    db.session.delete(u)
    for gid, feeds in orphaned.items():
        grp = db.session.get(Group, gid)
        names = ", ".join(f.title for f in feeds)
        log.info(f"{u.email} deleted: {plural(len(feeds), 'feed', 'feeds')} in '{grp.name}' paused without a mailbox: {names}")
        _notify_group_managers(grp, "group_feed_orphaned",
            title=lambda feeds=feeds, grp=grp: ngettext(
                "%(num)d feed in %(group)s without a mailbox", "%(num)d feeds in %(group)s without a mailbox",
                len(feeds), group=grp.display_name),
            body=lambda names=names: _(
                "The owner of the mailbox was deleted. The feeds keep all their articles but stay paused "
                "until they are moved to a group mailbox: %(feeds)s", feeds=names))

# ---------------------------------------------------------------------------
# Permissions for feeds and mailboxes
# ---------------------------------------------------------------------------
# Lists show where you are a member; the permissions themselves depend on the role.
# Admins have manager rights everywhere and may additionally do everything reserved for the owner.

def _membership(user, group_id):
    return next((m for m in user.memberships if m.group_id == group_id), None)

def _is_member(user, group_id):
    return bool(group_id) and (user.is_admin or _membership(user, group_id) is not None)

def _is_manager(user, group_id):
    if not group_id:
        return False
    if user.is_admin:
        return True
    m = _membership(user, group_id)
    return bool(m and m.is_manager)

def _group_filtered_feeds(user, group_filter):
    """Visible feeds, restricted to '' (all), 'private' or a group_uuid from the user's own groups.
    Returns (query, own groups sorted); a group_uuid of another group yields 404."""
    my_groups = sorted((m.group for m in user.memberships), key=lambda grp: grp.display_name.lower())
    q = _visible_feeds_query(user)
    if group_filter == 'private':
        q = q.filter(Feed.group_id.is_(None))
    elif group_filter:
        grp = next((grp for grp in my_groups if grp.group_uuid == group_filter), None)
        if not grp:
            abort(404)
        q = q.filter(Feed.group_id == grp.id)
    return q, my_groups

def _visible_feeds_query(user):
    """Own private feeds plus the feeds of all groups the user is a member of."""
    gids = [m.group_id for m in user.memberships]
    return Feed.query.filter(or_(and_(Feed.group_id.is_(None), Feed.user_id == user.id),
                                 Feed.group_id.in_(gids)))

def _feed_perms(user, feed):
    owner   = feed.account_owner_id is not None and feed.account_owner_id == user.id
    private = feed.group_id is None
    manager = _is_manager(user, feed.group_id)
    on_group_account = feed.account is not None and not feed.account.is_private
    view = (user.is_admin or (private and feed.user_id == user.id) or owner
            or _is_member(user, feed.group_id))
    return {
        "view":    view,
        "fetch":   view,
        "owner":   owner,
        "edit":    user.is_admin or owner or (private and feed.user_id == user.id) or manager,
        # Mailbox/folder: only those who may use the mailbox
        "source":  user.is_admin or owner or (private and feed.user_id == user.id)
                   or (manager and (on_group_account or feed.account_missing)),
        # Share with a group or switch the group: only the mailbox owner
        "share":   (user.is_admin or owner) and not on_group_account and not feed.account_missing,
        # Without a mailbox owner (e.g. deleted) the feed would have nobody left afterwards
        "unshare": not private and not on_group_account and feed.account_owner_id is not None
                   and (user.is_admin or owner or manager),
        # Managers may not delete feeds from other people's mailboxes
        "delete":  user.is_admin or owner or (private and feed.user_id == user.id)
                   or (manager and (on_group_account or feed.account_missing)),
    }

def _feed_or_404(fid, perm="view"):
    feed = db.session.get(Feed, fid)
    if not feed or not _feed_perms(g.user, feed)["view"]:
        abort(404)
    if not _feed_perms(g.user, feed)[perm]:
        abort(403)
    return feed

def _can_manage_account(user, acc):
    if acc.is_private:
        return user.is_admin or acc.user_id == user.id
    return _is_manager(user, acc.group_id)

def _account_or_404(aid):
    acc = db.session.get(MailAccount, aid)
    if not acc or not _can_manage_account(g.user, acc):
        abort(404)
    return acc

def _usable_accounts(user):
    """Mailboxes on which the user may create feeds: own private ones and group mailboxes
    in whose group they are a manager (admins: in every group they are a member of)."""
    managed = [m.group_id for m in user.memberships if m.is_manager or user.is_admin]
    return (MailAccount.query
            .filter(or_(and_(MailAccount.group_id.is_(None), MailAccount.user_id == user.id),
                        MailAccount.group_id.in_(managed)))
            .order_by(db.func.lower(MailAccount.name)).all())

def _share_groups(user):
    """Groups the mailbox owner may share with: their own, not hidden ones."""
    return sorted((m.group for m in user.memberships if not m.group.hidden),
                  key=lambda grp: grp.display_name.lower())

def _managed_groups(user):
    """Groups for which the user may create group mailboxes."""
    return [grp for grp in _share_groups(user) if _is_manager(user, grp.id)]

@app.template_global()
def feed_can(feed):
    return _feed_perms(g.user, feed)

# ---------------------------------------------------------------------------
# Feed status – one source for interface, API and toggle
# ---------------------------------------------------------------------------

# State → (text, icon, color of the badge: badge-<color>)
FEED_STATES = {
    "active":          (_l("Active"), "mdi-check-circle",         "green"),
    "error":           (_l("Error"), "mdi-alert-circle-outline", "red"),
    "paused_errors":   (_l("Paused (errors)"), "mdi-pause-circle-outline", "red"),
    "paused":          (_l("Paused"), "mdi-pause-circle-outline", "gray"),
    "account_missing": (_l("Mailbox missing"), "mdi-email-off-outline",    "orange"),
}

@app.template_global()
def feed_status(feed):
    """Key from FEED_STATES. error_count > 0 on an inactive feed means: paused by the worker –
    pausing manually resets the errors (see _pause_feed)."""
    if feed.account_missing:
        return "account_missing"
    failing = (feed.error_count or 0) > 0
    if not feed.is_active:
        return "paused_errors" if failing else "paused"
    return "error" if failing else "active"

@app.template_global()
def feed_state(feed):
    key = feed_status(feed)
    label, icon, color = FEED_STATES[key]
    return {"key": key, "label": label, "icon": icon, "color": color}

def _auto_paused(user):
    """Feeds paused by the worker because of errors that the user may reactivate – across all
    visible feeds, independent of filters (notice banner and reactivate count the same ones)."""
    feeds = _visible_feeds_query(user).filter_by(is_active=False).filter(Feed.error_count > 0).all()
    return [f for f in feeds if feed_status(f) == "paused_errors" and _feed_perms(user, f)["edit"]]

def plural(n, singular, plural_form, with_number=True):
    """Returns "1 feed" / "2 feeds" – also with a verb: plural(n, 'feed was', 'feeds were').
    with_number=False returns only the word when the number stands separately (e.g. in stat pills)."""
    word = singular if n == 1 else plural_form
    return f"{n} {word}" if with_number else word

app.add_template_global(stats.sparkline, "sparkline")
app.add_template_global(stats.SPARK_WEEKS, "spark_weeks")

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

@app.route("/auth/login")
@limiter.limit("20 per minute")
def auth_login():
    return oidc.authorize_redirect(url_for("auth_callback", _external=True))

@app.route("/auth/callback")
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
    return redirect(session.pop("next", url_for("dashboard")))

@app.route("/auth/logout")
def auth_logout():
    if g.user:
        log.info(f"Logout: {g.user.email}")
    session.clear()
    if OIDC_LOGOUT_URL and request.args.get("oidc") != "0":
        return redirect(OIDC_LOGOUT_URL)
    return redirect(url_for("index"))

@app.route("/auth/ping", methods=["POST"])
@limiter.limit("60 per minute")
def auth_ping():
    if not g.user:
        return jsonify({"ok": False}), 401
    lifetime = int(get_setting("session_lifetime", "480")) * 60
    new_expires = int(time.time()) + lifetime
    session["session_expires_at"] = new_expires
    session.modified = True
    return jsonify({"ok": True, "expires_ms": new_expires * 1000})

# ---------------------------------------------------------------------------
# Branding assets (served from BRANDING_DIR)
# ---------------------------------------------------------------------------

@app.route("/static/branding/<path:filename>")
@csrf.exempt
def branding(filename):
    return send_from_directory(BRANDING_DIR, filename)

@app.route("/feed-images/<path:filename>")
@csrf.exempt
def feed_image(filename):
    return send_from_directory(UPLOADS_DIR, filename)

# ---------------------------------------------------------------------------
# Public routes
# ---------------------------------------------------------------------------

@app.route("/health")
@csrf.exempt
def health():
    return jsonify({"status": "ok", "version": APP_VERSION})

@app.route("/manifest.json")
@csrf.exempt
def pwa_manifest():
    site_title = get_setting("site_title", APP_NAME)
    resp = jsonify({
        "name": site_title,
        "short_name": site_title,
        "start_url": "/",
        "display": "standalone",
        "background_color": "#102015",
        "theme_color": "#0d1a11",
        "icons": [
            {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}
        ]
    })
    resp.headers["Content-Type"] = "application/manifest+json"
    return resp

@app.route("/")
def index():
    if g.user:
        return redirect(url_for("dashboard"))
    return render_template("index.html")

def _feed_is_public(feed):
    """Private feeds of deactivated users are not served, group feeds depend on the group."""
    if not feed.is_active:
        return False
    return feed.group_id is not None or (feed.owner is not None and feed.owner.is_active)

def _conditional_response(body, mimetype, last_modified=None, **kw):
    """Response with ETag (hash of the content) and optionally Last-Modified. If a feed reader asks with
    If-None-Match/If-Modified-Since and nothing has changed, only a 304 without content goes out.
    The content must therefore not contain the time of the request."""
    resp = app.response_class(body, mimetype=mimetype, **kw)
    resp.add_etag()
    if last_modified:
        resp.last_modified = last_modified.replace(tzinfo=timezone.utc)
    return resp.make_conditional(request)

def _feed_changed_at(feed, articles):
    """State of the feed: when Newskill stored the newest of the delivered articles."""
    newest = max((a.created_at for a in articles if a.created_at), default=None)
    return newest or feed.created_at or datetime(1970, 1, 1)   # very old feeds without created_at

def _rss_response(feed):
    limit = int(get_setting("max_rss_articles", "50"))
    arts  = Article.query.filter_by(feed_id=feed.id).order_by(Article.received_at.desc()).limit(limit).all()
    # Only ETag, no Last-Modified: title, image or re-sanitized articles change the content
    # without a new article being added; the content hash notices that, a timestamp does not
    # Fallback texts in the instance language, never the fetcher's: the body must not vary per client (ETag)
    with force_locale(default_language()):
        body = _build_rss(feed, arts, _feed_changed_at(feed, arts))
    return _conditional_response(body, "application/rss+xml")

@app.route("/feeds/<user_uuid>/<feed_uuid>.xml")
@csrf.exempt
def public_feed(user_uuid, feed_uuid):
    feed = Feed.query.filter_by(feed_uuid=feed_uuid).first_or_404()
    if not _feed_is_public(feed):
        abort(404)
    if feed.group_id:
        # Feed was shared: the old user URL redirects to the group URL
        return redirect(feed.public_url, code=301)
    if feed.owner.user_uuid != user_uuid:
        abort(404)
    return _rss_response(feed)

@app.route("/feeds/g/<group_uuid>/<feed_uuid>.xml")
@csrf.exempt
def public_group_feed(group_uuid, feed_uuid):
    feed = Feed.query.filter_by(feed_uuid=feed_uuid).first_or_404()
    if not _feed_is_public(feed):
        abort(404)
    if not feed.group_id:
        # Private again: no redirect, otherwise former group members would keep reading along
        abort(410)
    if feed.group.group_uuid != group_uuid:
        # Moved to another group (e.g. orphaned group reassigned)
        return redirect(feed.public_url, code=301)
    return _rss_response(feed)

@app.route("/<feed_uuid>/<article_hash>.html")
def public_article(feed_uuid, article_hash):
    feed = Feed.query.filter_by(feed_uuid=feed_uuid).first_or_404()
    if not _feed_is_public(feed):
        abort(404)
    art  = Article.query.filter_by(feed_id=feed.id, article_hash=article_hash).first_or_404()
    prev_article = (Article.query
        .filter_by(feed_id=feed.id)
        .filter(Article.received_at > art.received_at)
        .order_by(Article.received_at.asc())
        .first())
    next_article = (Article.query
        .filter_by(feed_id=feed.id)
        .filter(Article.received_at < art.received_at)
        .order_by(Article.received_at.desc())
        .first())
    return render_template("article.html", article=art, feed=feed,
                           prev_article=prev_article, next_article=next_article)

# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@app.route("/dashboard")
@login_required
def dashboard():
    feeds = _visible_feeds_query(g.user).order_by(db.func.lower(Feed.title)).all()
    counts, last_dates = _bulk_feed_stats([f.id for f in feeds])
    for f in feeds:
        f._article_count = counts.get(f.id, 0)
        f._last_article_at = last_dates.get(f.id)
    total_articles = sum(counts.values())
    feed_ids = [f.id for f in feeds]
    _attach_sparklines(feeds)

    today = datetime.now(TZ).date()
    since = today - timedelta(days=10)
    activity = []
    if feed_ids:
        # count by local-time day, matching the axis and the article list
        totals, days = stats.series(_article_rows(feed_ids, since, today), since, today, "day", TZ)[1:]
        activity = stats.chart_points(days, totals, "day", since, today, lang=str(get_locale()))

    recent_articles = []
    if feed_ids:
        recent_articles = (
            Article.query.filter(Article.feed_id.in_(feed_ids))
            .order_by(Article.received_at.desc()).limit(15).all()
        )

    # "Getting started" stays until a reader is set as well (or the user hides the card)
    setup = None if feeds and g.user.reader_url else {
        "has_account": bool(feeds) or bool(_usable_accounts(g.user)),
        "has_feed": bool(feeds), "has_reader": bool(g.user.reader_url)}
    return render_template("dashboard.html", feeds=feeds, total_articles=total_articles, setup=setup,
                           activity=activity, recent_articles=recent_articles,
                           feeds_auto_paused=len(_auto_paused(g.user)))

# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------

STATS_QUIET_DAYS = 28        # active feeds without articles for this many days count as dormant
STATS_MAX_DAYS   = 10 * 366  # longest selectable period
_UNIT_LABELS = {"day": _l("day"), "week": _l("week"), "month": _l("month")}     # "Articles per …"

def _stats_presets(today):
    """Quick selection in the filter: name → (start, end). "12 weeks" matches the card sparklines."""
    return {
        _("4 weeks"):  (today - timedelta(days=27), today),
        _("12 weeks"): _default_stats_range(today),
        _("1 year"):   (today - timedelta(days=364), today),
    }

def _default_stats_range(today):
    return stats.spark_range(today)

STATS_MIN_DATE = date(2000, 1, 1)  # earlier dates count as invalid (and would break the date arithmetic)

def _parse_day(value):
    try:
        d = date.fromisoformat(value) if value else None
    except ValueError:
        return None
    return d if d and d >= STATS_MIN_DATE else None

def _days_label(days):
    if days is None:
        return "–"
    if days < 1:
        return _("< 1 day")
    return ngettext("%(num)d day", "%(num)d days", round(days))

@app.route("/stats")
@login_required
def stats_page():
    today = datetime.now(TZ).date()
    presets = _stats_presets(today)
    raw_start, raw_end = request.args.get("start", ""), request.args.get("end", "")
    start, end = _parse_day(raw_start), _parse_day(raw_end)
    if (raw_start and not start) or (raw_end and not end):
        flash(_("Invalid date – showing the last 12 weeks."), "error")
        start = end = None
    default_start, default_end = _default_stats_range(today)
    start, end = start or default_start, end or default_end
    if start > end:
        start, end = end, start
    end = min(end, today)                      # there are no articles in the future
    start = max(min(start, end), end - timedelta(days=STATS_MAX_DAYS))

    group_filter = request.args.get("group", "")
    q, my_groups = _group_filtered_feeds(g.user, group_filter)
    feeds = q.all()
    ids = [f.id for f in feeds]
    counts, last_dates = _bulk_feed_stats(ids)
    rows = _article_rows(ids, start, end)
    unit = stats.unit_for(start, end)
    per_feed, total, starts = stats.series(rows, start, end, unit, TZ)
    times = {}
    for fid, received in rows:
        times.setdefault(fid, []).append(received)

    now_utc = datetime.now(timezone.utc)
    table = []
    for f in feeds:
        f._article_count = counts.get(f.id, 0)
        f._last_article_at = last_dates.get(f.id)
        values = per_feed.get(f.id, [0] * len(starts))
        last = last_dates.get(f.id)
        idle_days = (now_utc - stats.to_local(last, timezone.utc)).days if last else None
        table.append({
            "feed": f, "count": sum(values), "series": values, "last": last,
            "gap": _days_label(stats.mean_gap_days(times.get(f.id, []))),
            "quiet": f.is_active and idle_days is not None and idle_days >= STATS_QUIET_DAYS,
            "idle_weeks": idle_days // 7 if idle_days is not None else None,
        })
    table.sort(key=lambda r: (-r["count"], (r["feed"].title or "").lower()))

    n_total, days = sum(total), (end - start).days + 1
    heat = stats.heatmap(rows, start, end, TZ)
    return render_template(
        "stats.html",
        start=start, end=end, today=today, range_label=_("%(start)s to %(end)s", start=format_local(start, "%d.%m.%Y"), end=format_local(end, "%d.%m.%Y")), group_filter=group_filter, my_groups=my_groups,
        presets=[(name, s, e, (s, e) == (start, end)) for name, (s, e) in presets.items()],
        n_total=n_total, per_week=babel_numbers.format_decimal(round(n_total / days * 7, 1), format="0.0", locale=str(get_locale())),
        n_with_articles=sum(1 for r in table if r["count"]), n_quiet=sum(1 for r in table if r["quiet"]),
        unit_label=_UNIT_LABELS[unit],
        chart=stats.chart_points(starts, total, unit, start, end, lang=str(get_locale())),
        table=table, heat=heat, heat_max=max(max(r) for r in heat), weekdays=stats.weekdays_short(str(get_locale())),
    )

# ---------------------------------------------------------------------------
# Mail accounts
# ---------------------------------------------------------------------------

@app.route("/accounts")
@login_required
def accounts_manage():
    return render_template("accounts/manage.html", accounts=_usable_accounts(g.user))

@app.route("/accounts/test-imap", methods=["POST"])
@login_required
@limiter.limit("10 per minute")
def account_test_imap():
    import imaplib
    host = request.form.get("imap_host", "")
    port = int(request.form.get("imap_port", 993))
    user = request.form.get("imap_user", "")
    pw   = request.form.get("imap_pass", "")
    aid  = request.form.get("account_id")
    if aid and not pw:
        acc = db.session.get(MailAccount, int(aid))
        if acc and _can_manage_account(g.user, acc):
            pw = acc.imap_pass
    try:
        M = imaplib.IMAP4_SSL(host, port)
        M.login(user, pw)
        M.logout()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": imap_errors.friendly(e, fallback=_("Connection failed"))})

@app.route("/accounts/create", methods=["GET", "POST"])
@login_required
def account_create():
    groups = _managed_groups(g.user)
    if request.method == "POST":
        group_id = _form_group_id(groups)
        a = MailAccount(
            user_id=g.user.id,
            group_id=group_id,
            name=request.form["name"],
            imap_host=request.form["imap_host"],
            imap_port=int(request.form.get("imap_port", 993)),
            imap_user=request.form["imap_user"],
            fetch_interval=int(request.form.get("fetch_interval", 900)),
        )
        a.imap_pass = request.form["imap_pass"]
        is_first = not group_id and MailAccount.query.filter_by(user_id=g.user.id, group_id=None).count() == 0
        if is_first:
            a.is_default = True
        db.session.add(a)
        db.session.commit()
        log.info(f"{g.user.email}: mailbox added '{a.name}' ({a.imap_host})"
                 + (f" for group '{a.group.name}'" if a.group_id else ""))
        if not _visible_feeds_query(g.user).first():
            flash(_("Mailbox added! Now create your first feed."), "success")
            return redirect(url_for("feed_create"))
        flash(_("Mailbox added!"), "success")
        return redirect(url_for("accounts_manage"))
    return render_template("accounts/create.html", groups=groups)

def _form_group_id(allowed_groups):
    """group_id from the form; empty = private. Only groups from allowed_groups are permitted."""
    raw = request.form.get("group_id") or ""
    if not raw:
        return None
    try:
        gid = int(raw)
    except ValueError:
        abort(400)
    if gid not in {grp.id for grp in allowed_groups}:
        abort(403)
    return gid

@app.route("/accounts/<int:aid>/edit", methods=["GET", "POST"])
@login_required
def account_edit(aid):
    account = _account_or_404(aid)
    # The owner can hand a private mailbox over to a group in which they are a manager –
    # its feeds then belong to the group. Going back to private is not possible.
    groups = _managed_groups(g.user) if account.is_private and account.user_id == g.user.id else []
    if request.method == "POST":
        if groups and request.form.get("group_id"):
            account.group_id = _form_group_id(groups)
            account.is_default = False
            for f in account.feeds:
                f.group_id = account.group_id
            log.info(f"{g.user.email}: mailbox '{account.name}' handed over to group '{account.group.name}'")
        account.name           = request.form["name"]
        account.imap_host      = request.form["imap_host"]
        account.imap_port      = int(request.form.get("imap_port", 993))
        account.imap_user      = request.form["imap_user"]
        account.fetch_interval = int(request.form.get("fetch_interval", 900))
        if request.form.get("imap_pass"):
            account.imap_pass = request.form["imap_pass"]
        if account.is_private and request.form.get("is_default"):
            MailAccount.query.filter_by(user_id=account.user_id, group_id=None).update({"is_default": False})
            account.is_default = True
        else:
            account.is_default = False
        db.session.commit()
        flash(_("Mailbox updated!"), "success")
        return redirect(url_for("accounts_manage"))
    return render_template("accounts/edit.html", account=account, groups=groups)

_SYSTEM_FOLDER_FLAGS = {b"\\Sent", b"\\Drafts", b"\\Junk", b"\\Trash"}
_SYSTEM_FOLDER_RE = re.compile(r"\b(trash|spam|junk|drafts?|sent|papierkorb|entw[üu]rfe|gesendete?|gel[öo]schte)\b", re.IGNORECASE)

def _is_system_folder(flags, sep, name):
    """Sent, drafts, spam, trash: via the IMAP flags (RFC 6154) or whole words in the
    last part of the name – not by substring, otherwise e.g. "Sentry" would be dropped."""
    if any(f in _SYSTEM_FOLDER_FLAGS for f in flags or ()):
        return True
    sep = sep.decode() if isinstance(sep, bytes) else sep
    leaf = name.rsplit(sep, 1)[-1] if sep else name
    return bool(_SYSTEM_FOLDER_RE.search(leaf))

@app.route("/accounts/<int:aid>/folders")
@login_required
def account_folders(aid):
    from imapclient import IMAPClient
    account = _account_or_404(aid)
    try:
        with IMAPClient(account.imap_host, port=account.imap_port, ssl=True) as client:
            client.login(account.imap_user, account.imap_pass)
            # list_folders() decodes modified UTF-7 names back to Unicode automatically
            raw_folders = client.list_folders()
        folders = sorted(name for flags, sep, name in raw_folders if not _is_system_folder(flags, sep, name))
        return jsonify({"folders": folders})
    except Exception as e:
        log.info(f"Folders for mailbox {account.id} could not be loaded: {e}")
        return jsonify({"error": imap_errors.friendly(e)}), 500

@app.route("/accounts/<int:aid>/delete", methods=["POST"])
@login_required
def account_delete(aid):
    account = _account_or_404(aid)
    if account.feeds:
        flash(ngettext("The mailbox is used by %(num)d feed – change the feed first.",
                       "The mailbox is used by %(num)d feeds – change the feeds first.", len(account.feeds)), "error")
        return redirect(url_for("accounts_manage"))
    log.info(f"{g.user.email}: mailbox deleted '{account.name}'")
    db.session.delete(account)
    db.session.commit()
    flash(_("Mailbox deleted."), "info")
    return redirect(url_for("accounts_manage"))

# ---------------------------------------------------------------------------
# Feeds
# ---------------------------------------------------------------------------

@app.route("/feeds")
@login_required
def feeds_manage():
    active_filter = request.args.get('filter', 'all')
    group_filter  = request.args.get('group', '')      # '' = all, 'private' or group_uuid
    q, my_groups = _group_filtered_feeds(g.user, group_filter)
    all_feeds = q.all()
    counts, last_dates = _bulk_feed_stats([f.id for f in all_feeds])
    for f in all_feeds:
        f._article_count = counts.get(f.id, 0)
        f._last_article_at = last_dates.get(f.id)
    _attach_sparklines(all_feeds)
    if active_filter == 'active':
        feeds = [f for f in all_feeds if f.is_active]
    elif active_filter == 'paused':
        feeds = [f for f in all_feeds if not f.is_active]
    elif active_filter == 'error':
        feeds = [f for f in all_feeds if f.error_count and f.error_count > 0]
    else:
        feeds = all_feeds
    feeds_auto_paused = len(_auto_paused(g.user))
    return render_template('feeds/manage.html',
        my_groups=my_groups,
        group_filter=group_filter,
        feeds=feeds,
        feeds_total=len(all_feeds),
        feeds_active=sum(1 for f in all_feeds if f.is_active),
        feeds_error=sum(1 for f in all_feeds if f.error_count and f.error_count > 0),
        feeds_auto_paused=feeds_auto_paused,
        total_articles=sum(f.article_count for f in all_feeds),
        active_filter=active_filter,
    )

def _form_account(accounts):
    """Selected mailbox from the form, only from the allowed list."""
    raw = request.form.get("mail_account_id") or ""
    acc = next((a for a in accounts if str(a.id) == raw), None)
    if not acc:
        abort(400 if not raw else 403)
    return acc

def _feed_group_for(account, allowed_groups):
    """Group of a feed on this mailbox: for group mailboxes always their group,
    otherwise the selection in the form (private or one of the owner's groups)."""
    if not account.is_private:
        return account.group_id
    return _form_group_id(allowed_groups)

def _categories_for(user):
    return sorted({f.category for f in _visible_feeds_query(user).all() if f.category})

@app.route("/feeds/create", methods=["GET", "POST"])
@login_required
def feed_create():
    accounts = _usable_accounts(g.user)
    share_groups = _share_groups(g.user)
    if not accounts and request.method == "GET":
        flash(_("Add a mailbox first – Newskill reads the newsletters from its folders."), "info")
        return redirect(url_for("account_create"))
    default_account_id = next((a.id for a in accounts if a.is_default and a.user_id == g.user.id),
                              accounts[0].id if len(accounts) == 1 else None)
    if request.method == "POST":
        account = _form_account(accounts)
        group_id = _feed_group_for(account, share_groups)
        try:
            f = Feed(
                user_id=g.user.id,
                group_id=group_id,
                title=request.form.get("title", "").strip() or _("New feed"),
                description=request.form.get("description", "").strip() or None,
                category=request.form.get("category", "").strip() or None,
                mail_account_id=account.id,
                imap_folder=request.form.get("imap_folder", "INBOX") or "INBOX",
            )
            db.session.add(f)
            db.session.commit()
            log.info(f"{g.user.email}: feed created '{f.title}' ({f.imap_folder})")
            flash(_("Feed created! The first articles arrive with the next fetch. "
                    "You find the RSS link for your reader above."), "success")
            return redirect(url_for("feed_preview", fid=f.id))
        except Exception as e:
            db.session.rollback()
            app.logger.error(f"feed_create error: {e}", exc_info=True)
            flash(_("Error: %(error)s", error=e), "error")
    return render_template("feeds/create.html", accounts=accounts, default_account_id=default_account_id,
                           share_groups=share_groups, existing_categories=_categories_for(g.user))

def _share_groups_for(owner, current_group=None):
    """Share selection for feeds from owner's mailbox. A group that has been hidden in the
    meantime but is already shared with stays selectable."""
    groups = _share_groups(owner)
    if current_group and current_group not in groups and _membership(owner, current_group.id):
        groups.append(current_group)
    return groups

@app.route("/feeds/<int:fid>/edit", methods=["GET", "POST"])
@login_required
def feed_edit(fid):
    feed  = _feed_or_404(fid, "edit")
    perms = _feed_perms(g.user, feed)
    accounts = _usable_accounts(g.user) if perms["source"] else []
    if perms["source"] and feed.account and feed.account not in accounts:
        accounts.append(feed.account)     # e.g. an admin edits someone else's feed
    owner = db.session.get(User, feed.account_owner_id) if feed.account_owner_id else None
    share_groups = _share_groups_for(owner, feed.group) if owner else []
    if request.method == "POST":
        old_group_id = feed.group_id
        source_changed = False
        if perms["source"]:
            account     = _form_account(accounts)
            new_folder  = request.form.get("imap_folder", "INBOX") or "INBOX"
            was_missing = feed.account_missing
            source_changed = not was_missing and (feed.mail_account_id != account.id or
                                                  feed.imap_folder != new_folder)
            if feed.account is not account:
                feed.account = account
                if account.is_private:
                    # The feed now belongs to this mailbox; it stays shared only if the owner is in the group
                    feed.user_id = account.user_id
                    owner = account.owner
                    share_groups = _share_groups_for(owner, feed.group)
                    if feed.group_id and not _membership(owner, feed.group_id):
                        feed.group_id = None
                else:
                    feed.group_id = account.group_id
                    owner, share_groups = None, []
            feed.imap_folder = new_folder
            if was_missing:
                # Moved feed (owner was deleted): articles stay, fetching runs again
                _resume_feed(feed)
        if owner and "group_id" in request.form and (g.user.is_admin or owner.id == g.user.id):
            feed.group_id = _form_group_id(share_groups)
        if feed.group_id != old_group_id:
            log.info(f"{g.user.email}: feed '{feed.title}' "
                     + (f"shared with group '{db.session.get(Group, feed.group_id).name}'"
                        if feed.group_id else "private again"))
        feed.title          = request.form.get("title", feed.title).strip() or feed.title
        feed.description    = request.form.get("description", "").strip() or None
        feed.category       = request.form.get("category", "").strip() or None
        if request.form.get("remove_image"):
            if feed.image_path:
                try:
                    os.remove(os.path.join(UPLOADS_DIR, feed.image_path))
                except OSError:
                    pass
            feed.image_path     = None
            feed.image_auto_url = None
        else:
            img_file = request.files.get("feed_image")
            if img_file and img_file.filename and _allowed_img(img_file.filename):
                ext = img_file.filename.rsplit(".", 1)[1].lower()
                fname = f"{feed.feed_uuid}.{ext}"
                os.makedirs(UPLOADS_DIR, exist_ok=True)
                if feed.image_path and feed.image_path != fname:
                    try:
                        os.remove(os.path.join(UPLOADS_DIR, feed.image_path))
                    except OSError:
                        pass
                img_file.save(os.path.join(UPLOADS_DIR, fname))
                feed.image_path     = fname
                feed.image_auto_url = None
        if source_changed:
            Article.query.filter_by(feed_id=feed.id).delete()
            feed.last_fetched = None
            feed.last_error   = None
            feed.error_count  = 0
            _queue_fetch(feed)
            flash(_("Feed updated – articles deleted because the source changed."), "info")
        else:
            flash(_("Feed updated!"), "success")
        db.session.commit()
        return redirect(url_for("feeds_manage"))
    return render_template("feeds/edit.html", feed=feed, accounts=accounts, perms=perms,
                           share_groups=share_groups, existing_categories=_categories_for(g.user))

@app.route("/feeds/<int:fid>/unshare", methods=["POST"])
@login_required
def feed_unshare(fid):
    feed = _feed_or_404(fid, "unshare")
    grp = feed.group
    feed.group_id = None
    feed.user_id  = feed.account_owner_id     # private means: belongs to the mailbox owner
    db.session.commit()
    log.info(f"{g.user.email}: feed '{feed.title}' removed from group '{grp.name}'")
    flash(_("Feed '%(feed)s' is no longer shared with %(group)s.", feed=feed.title, group=grp.display_name), "info")
    return redirect(url_for("feeds_manage"))

@app.route("/feeds/<int:fid>/delete", methods=["POST"])
@login_required
def feed_delete(fid):
    feed = _feed_or_404(fid, "delete")
    log.info(f"{g.user.email}: feed deleted '{feed.title}'")
    db.session.delete(feed)
    db.session.commit()
    flash(_("Feed deleted."), "info")
    return redirect(url_for("feeds_manage"))

@app.route("/feeds/<int:fid>/native-feed/dismiss", methods=["POST"])
@login_required
def feed_native_dismiss(fid):
    """Hides the notice about the newsletter's own feed until a new address shows up."""
    feed = _feed_or_404(fid, "edit")
    feed.native_feed_dismissed = True
    db.session.commit()
    return redirect(url_for("feed_preview", fid=feed.id))

@app.route("/feeds/<int:fid>/fetch-now", methods=["POST"])
@limiter.limit("10 per minute")
@login_required
def feed_fetch_now(fid):
    feed = _feed_or_404(fid, "fetch")
    if not feed.is_active:
        flash(_("Feed '%(feed)s' is paused – activate it first.", feed=feed.title), "error")
        return redirect(url_for("feeds_manage"))
    # Do not fetch synchronously: IMAP can take longer than the gunicorn timeout (like the API)
    _queue_fetch(feed)
    db.session.commit()
    flash(_("Feed '%(feed)s' will be fetched within a minute.", feed=feed.title), "success")
    if request.form.get("back") == "preview":
        return redirect(url_for("feed_preview", fid=feed.id))
    return redirect(url_for("feeds_manage"))

def _xml_attr(s):
    return s.replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;').replace('>', '&gt;')

def _opml_outline(f, indent):
    t = _xml_attr(f.title)
    return f'{indent}<outline type="rss" text="{t}" title="{t}" xmlUrl="{_xml_attr(f.public_url)}"/>'

def _opml_body_lines(feeds, flat=False):
    """Feeds grouped by category; flat=True without the category level (OPML of a single category)."""
    feeds = sorted(feeds, key=lambda x: x.title.lower())
    if flat:
        return [_opml_outline(f, '    ') for f in feeds]
    from collections import defaultdict
    grouped = defaultdict(list)
    for f in feeds:
        grouped[f.category or "Uncategorized"].append(f)
    lines = []
    for cat in sorted(grouped, key=str.lower):
        cat_esc = _xml_attr(cat)
        lines.append(f'    <outline text="{cat_esc}" title="{cat_esc}">')
        lines += [_opml_outline(f, '      ') for f in grouped[cat]]
        lines.append('    </outline>')
    return lines

def _opml(feeds, title=f"{APP_NAME} Feeds", flat=False, **kw):
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<opml version="2.0">',
             f'  <head><title>{_xml_attr(title)}</title></head>',
             '  <body>']
    lines += _opml_body_lines(feeds, flat)
    lines += ['  </body>', '</opml>']
    return _conditional_response('\n'.join(lines), "text/x-opml", **kw)

def _opml_feeds(user):
    """Personal OPML: own private feeds plus the feeds of all own groups."""
    return [f for f in _visible_feeds_query(user).filter_by(is_active=True).all() if _feed_is_public(f)]

@app.route("/feeds/export.opml")
@login_required
def feeds_opml():
    return _opml(_opml_feeds(g.user),
                 headers={"Content-Disposition": "attachment; filename=newskill-feeds.opml"})

@app.route("/feeds/g/<group_uuid>/feeds.opml")
def public_group_opml(group_uuid):
    grp = Group.query.filter_by(group_uuid=group_uuid).first_or_404()
    feeds = Feed.query.filter_by(group_id=grp.id, is_active=True).all()
    return _opml(feeds, title=f"{grp.display_name} – {APP_NAME}")

@app.route("/feeds/<user_uuid>/feeds.opml")
def public_opml(user_uuid):
    user  = User.query.filter_by(user_uuid=user_uuid, is_active=True).first_or_404()
    feeds = _opml_feeds(user)
    cat_filter = request.args.get('category')
    if cat_filter is not None:
        if cat_filter == '':
            feeds = [f for f in feeds if not f.category]
            with force_locale(default_language()):      # public file: instance language, not the fetcher's
                title = _("No category")
        else:
            feeds = [f for f in feeds if f.category == cat_filter]
            title = cat_filter
        return _opml(feeds, title=f"{title} – {APP_NAME}", flat=True)
    return _opml(feeds)

@app.route("/feeds/<int:fid>/preview")
@login_required
def feed_preview(fid):
    feed = _feed_or_404(fid, "view")
    articles = Article.query.filter_by(feed_id=feed.id).order_by(Article.received_at.desc()).limit(5).all()
    return render_template("feeds/preview.html", feed=feed, articles=articles)

@app.route("/feeds/<int:fid>/toggle", methods=["POST"])
@login_required
def feed_toggle(fid):
    feed = _feed_or_404(fid, "edit")
    if feed.is_active:
        _pause_feed(feed)
    elif not _resume_feed(feed):
        return jsonify({"error": _("The feed has no mailbox")}), 409
    db.session.commit()
    log.info(f"{g.user.email}: feed '{feed.title}' {'activated' if feed.is_active else 'paused'}")
    badge = get_template_attribute("_feed_status.html", "status_badge")
    return jsonify({"active": feed.is_active, "status": feed_status(feed), "badge": str(badge(feed))})

def _queue_fetch(feed):
    """Fetch the feed in the next worker cycle (≤ 60 s), independent of the fetch interval (see worker._is_due)."""
    feed.last_attempt = None

def _pause_feed(feed):
    """Pause manually. Clears the error state so the feed does not count as "paused because of errors"."""
    feed.is_active   = False
    feed.error_count = 0
    feed.last_error  = None

def _resume_feed(feed):
    """Activate like "Reactivate": reset the error state, fetch in the next worker cycle.
    Returns False if the feed has no mailbox (it then stays paused)."""
    if feed.account_missing:
        return False
    feed.is_active   = True
    feed.error_count = 0
    feed.last_error  = None
    _queue_fetch(feed)
    return True

def _reactivate_errored_feeds(user):
    """Reactivates all feeds paused by the worker because of errors that the user may pause."""
    feeds = _auto_paused(user)
    for f in feeds:
        _resume_feed(f)
    db.session.commit()
    log.info(f"{user.email}: {plural(len(feeds), 'automatically paused feed', 'automatically paused feeds')} reactivated")
    return feeds

@app.route("/feeds/reactivate-all", methods=["POST"])
@login_required
def feeds_reactivate_all():
    feeds = _reactivate_errored_feeds(g.user)
    if feeds:
        flash(ngettext("%(num)d feed reactivated – it will be fetched within the next minute.",
                       "%(num)d feeds reactivated – they will be fetched within the next minute.", len(feeds)),
              "success")
    else:
        flash(_("No automatically paused feeds found."), "info")
    # The notice banner is shown on the dashboard and on Feeds; back to where the click happened
    back = "dashboard" if request.form.get("back") == "dashboard" else "feeds_manage"
    return redirect(url_for(back))

# ---------------------------------------------------------------------------
# Profile (self-service)
# ---------------------------------------------------------------------------

@app.route("/profile")
@login_required
def profile():
    feeds = _visible_feeds_query(g.user).all()
    active_feeds   = sum(1 for f in feeds if f.is_active)
    counts = _bulk_feed_stats([f.id for f in feeds])[0]
    total_articles = sum(counts.values())
    return render_template("profile/index.html",
        feed_count=len(feeds), active_feeds=active_feeds, total_articles=total_articles)

@app.route("/profile/groups")
@login_required
def profile_groups():
    memberships = sorted(g.user.memberships, key=lambda m: m.group.display_name.lower())
    return render_template("profile/groups.html", memberships=memberships)

@app.route("/profile/appearance")
@login_required
def profile_appearance():
    return render_template("profile/appearance.html")

@app.route("/profile/api")
@login_required
def profile_api():
    api_token_preview = ("•" * 12 + (g.user.api_token_hint or "")) if g.user.api_token else None
    return render_template("profile/api.html", api_token_preview=api_token_preview)

@app.route("/profile/notifications")
@login_required
def profile_notifications():
    return render_template("profile/notifications.html", notify_choices=_user_notify_choices(g.user))

@app.route("/profile/notify-events", methods=["POST"])
@login_required
def profile_notify_events():
    """Saves only the events that were offered on the page; other choices stay."""
    prefs = _notify_prefs(g.user)
    for key, *_rest in _user_notify_choices(g.user):
        prefs[key] = bool(request.form.get(f"notify_{key}"))
    g.user.notify_prefs = json.dumps(prefs)
    db.session.commit()
    flash(_("Notifications saved."), "success")
    return redirect(url_for("profile_notifications"))

def _reader_url_error(url):
    """Checks the subscribe link from Profile › Feed reader; empty is allowed (no button).
    Only http(s), so that a javascript: bookmarklet never ends up as a link in the browser."""
    if not url:
        return None
    if not url.lower().startswith(("http://", "https://")):
        return _("The link has to start with http:// or https://. A bookmarklet with javascript: does not work directly, only the link inside it.")
    if READER_URL_PLACEHOLDER not in url:
        return _("The link lacks %(placeholder)s where the feed address should go.", placeholder=READER_URL_PLACEHOLDER)
    if len(url) > 1024 or any(c.isspace() for c in url):
        return _("The link is too long or contains spaces.")
    return None

@app.route("/profile/reader", methods=["GET", "POST"])
@login_required
def profile_reader():
    name = g.user.reader_name or ""
    url  = g.user.reader_url or ""
    if request.method == "POST":
        name = request.form.get("reader_name", "").strip()[:64]
        url  = request.form.get("reader_url", "").strip()
        error = _reader_url_error(url)
        if error:
            flash(error, "error")
            return render_template("profile/reader.html", reader_name=name, reader_url=url), 400
        g.user.reader_name, g.user.reader_url = name, url
        db.session.commit()
        flash(_("Feed reader saved.") if url else _("Feed reader removed."), "success")
        return redirect(url_for("profile_reader"))
    return render_template("profile/reader.html", reader_name=name, reader_url=url)

@app.route("/profile/api-token/generate", methods=["POST"])
@login_required
def profile_api_token_generate():
    token = secrets.token_urlsafe(32)
    g.user.api_token      = _hash_api_token(token)
    g.user.api_token_hint = token[-8:]
    db.session.commit()
    return jsonify({"token": token})

@app.route("/profile/language", methods=["POST"])
@login_required
def profile_language():
    lang = request.form.get("language", "")
    if lang and lang not in LANGUAGES:
        abort(400)
    g.user.language = lang          # empty = follow the browser
    db.session.commit()
    with force_locale(lang or _select_locale()):
        flash(_("Language saved."), "success")
    return redirect(url_for("profile_appearance"))

@app.route("/profile/theme", methods=["POST"])
@login_required
def profile_theme():
    import json as _json
    data = request.get_json(silent=True) or {}
    theme = data.get("theme", "")
    valid = {"", "theme-green-light", "theme-nord", "theme-dracula", "theme-solarized", "theme-catppuccin"}
    if theme not in valid:
        return {"ok": False}, 400
    g.user.theme = theme
    db.session.commit()
    return {"ok": True}

@app.route("/profile/apprise-tag", methods=["POST"])
@login_required
def profile_apprise_tag():
    g.user.apprise_tag = request.form.get("apprise_tag", "").strip()[:128]
    db.session.commit()
    flash(_("Apprise tag saved."), "success")
    return redirect(url_for("profile_notifications"))

@app.route("/profile/apprise-tag/test", methods=["POST"])
@login_required
def profile_apprise_tag_test():
    g.user.apprise_tag = request.form.get("apprise_tag", "").strip()[:128]
    db.session.commit()
    tag = g.user.apprise_tag
    url = get_setting("notify_apprise_url", "").strip()
    if not tag:
        flash(_("Tag saved (empty). Enter a tag first to be able to test."), "error")
    elif not url:
        flash(_("Tag saved. The admin has not configured an Apprise URL yet."), "error")
    else:
        try:
            _send_apprise_test(url, tag)
            flash(_("Tag saved. Test message sent to tag '%(tag)s'.", tag=tag), "success")
        except Exception as e:
            flash(_("Tag saved. Test message failed: %(error)s", error=e), "error")
    return redirect(url_for("profile_notifications"))

# ---------------------------------------------------------------------------
# Admin – users & feeds
# ---------------------------------------------------------------------------

@app.route("/admin")
@admin_required
def admin_index():
    users = User.query.order_by(User.created_at.desc()).all()
    groups = Group.query.all()
    return render_template("admin/index.html", users=users,
                           total_feeds=Feed.query.count(),
                           total_articles=Article.query.count(),
                           total_groups=len(groups),
                           orphaned_groups=sum(1 for grp in groups if not grp.members),
)

@app.route("/admin/users")
@admin_required
def admin_users():
    return render_template("admin/users.html", users=User.query.order_by(User.created_at.desc()).all())

@app.route("/admin/users/<int:uid>")
@admin_required
def admin_user_detail(uid):
    u = User.query.get_or_404(uid)
    counts = _bulk_feed_stats([f.id for f in u.feeds])[0]
    for f in u.feeds:
        f._article_count = counts.get(f.id, 0)
    total_articles = sum(counts.values())
    return render_template("admin/user_detail.html", u=u, total_articles=total_articles)

@app.route("/admin/users/<int:uid>/note", methods=["POST"])
@admin_required
def admin_user_note(uid):
    u = User.query.get_or_404(uid)
    u.note = request.form.get("note", "")[:500]
    db.session.commit()
    flash(_("Note saved."), "success")
    return redirect(url_for("admin_user_detail", uid=uid))

@app.route("/admin/users/<int:uid>/apprise-tag", methods=["POST"])
@admin_required
def admin_user_apprise_tag(uid):
    u = User.query.get_or_404(uid)
    u.apprise_tag = request.form.get("apprise_tag", "").strip()[:128]
    db.session.commit()
    flash(_("Apprise tag saved."), "success")
    return redirect(url_for("admin_user_detail", uid=uid))

@app.route("/admin/users/<int:uid>/toggle-feeds", methods=["POST"])
@admin_required
def admin_user_toggle_feeds(uid):
    u = User.query.get_or_404(uid)
    any_active = any(f.is_active for f in u.feeds)
    for f in u.feeds:
        if any_active:
            _pause_feed(f)
        else:
            _resume_feed(f)
    db.session.commit()
    return jsonify({"active": not any_active})

@app.route("/admin/users/<int:uid>/toggle-active", methods=["POST"])
@admin_required
def admin_user_toggle_active(uid):
    if uid == g.user.id:
        return jsonify({"error": _("You cannot disable your own account")}), 400
    u = User.query.get_or_404(uid)
    u.is_active = not u.is_active
    db.session.commit()
    return jsonify({"active": u.is_active})

@app.route("/admin/users/<int:uid>/delete", methods=["POST"])
@admin_required
def admin_user_delete(uid):
    if uid == g.user.id:
        flash(_("You cannot delete yourself."), "error")
        return redirect(url_for("admin_users"))
    u = User.query.get_or_404(uid)
    _delete_user(u)
    db.session.commit()
    flash(_("User %(email)s deleted.", email=u.email), "info")
    return redirect(url_for("admin_users"))

@app.route("/admin/users/<int:uid>/revoke-api-token", methods=["POST"])
@admin_required
def admin_user_revoke_api_token(uid):
    u = User.query.get_or_404(uid)
    u.api_token = None
    u.api_token_hint = None
    db.session.commit()
    log.info(f"{g.user.email}: API token of {u.email} reset")
    flash(_("API token of %(email)s reset. A new one has to be created in the profile.", email=u.email), "success")
    return redirect(url_for("admin_user_detail", uid=uid))

# ---------------------------------------------------------------------------
# Admin – groups
# ---------------------------------------------------------------------------

@app.route("/admin/groups")
@admin_required
def admin_groups():
    groups = Group.query.order_by(db.func.lower(Group.display_name)).all()
    return render_template("admin/groups.html", groups=groups, group_prefix=OIDC_GROUP_PREFIX)

@app.route("/admin/groups/<int:gid>")
@admin_required
def admin_group_detail(gid):
    grp = Group.query.get_or_404(gid)
    members = sorted(grp.members, key=lambda m: (not m.is_manager, (m.user.name or m.user.email).lower()))
    targets = Group.query.filter(Group.id != grp.id).order_by(db.func.lower(Group.display_name)).all()
    return render_template("admin/group_detail.html", grp=grp, members=members, targets=targets,
                           feeds=sorted(grp.feeds, key=lambda f: f.title.lower()),
                           accounts=sorted(grp.mail_accounts, key=lambda a: a.name.lower()))

@app.route("/admin/groups/<int:gid>/reassign", methods=["POST"])
@admin_required
def admin_group_reassign(gid):
    """Assign the feeds and group mailboxes of an orphaned group (e.g. renamed in the login provider) to another
    group. Shared feeds from private mailboxes stay shared only if the owner
    is in the target group – otherwise they become private."""
    grp = Group.query.get_or_404(gid)
    if grp.members:
        flash(_("Only orphaned groups (without members) can be reassigned."), "error")
        return redirect(url_for("admin_group_detail", gid=gid))
    target = db.session.get(Group, request.form.get("target_id", type=int) or 0)
    if not target or target.id == grp.id:
        abort(400)
    accounts, feeds, private = list(grp.mail_accounts), list(grp.feeds), 0
    for a in accounts:
        a.group_id = target.id
    for f in feeds:
        owner = db.session.get(User, f.account_owner_id) if f.account_owner_id else None
        if owner and not _membership(owner, target.id):
            f.group_id = None
            private += 1
        else:
            f.group_id = target.id
    db.session.commit()
    log.info(f"{g.user.email}: orphaned group '{grp.name}' → '{target.name}': "
             f"{plural(len(feeds), 'feed', 'feeds')}, {plural(len(accounts), 'mailbox', 'mailboxes')}")
    feeds_text = ngettext("%(num)d feed", "%(num)d feeds", len(feeds) - private)
    mailboxes_text = ngettext("%(num)d mailbox", "%(num)d mailboxes", len(accounts))
    message = _("%(feeds)s and %(mailboxes)s handed over to %(group)s", feeds=feeds_text, mailboxes=mailboxes_text,
                group=target.display_name)
    if private:
        message += _(", %(feeds)s private again (owner not in %(group)s)",
                     feeds=ngettext("%(num)d feed", "%(num)d feeds", private), group=target.display_name)
    flash(message + ".", "success")
    return redirect(url_for("admin_group_detail", gid=target.id))

@app.route("/admin/groups/<int:gid>/members/<int:uid>/role", methods=["POST"])
@admin_required
def admin_group_set_role(gid, uid):
    m = GroupMember.query.filter_by(group_id=gid, user_id=uid).first_or_404()
    role = (request.get_json(silent=True) or request.form).get("role")
    if role not in ("manager", "user"):
        return jsonify({"error": _("role must be manager or user")}), 400
    if m.user.is_admin:
        return jsonify({"error": _("Admins automatically have all rights in every group")}), 400
    m.is_manager = role == "manager"
    db.session.commit()
    log.info(f"{g.user.email}: {m.user.email} in group '{m.group.name}' is now {role}")
    return jsonify({"role": role})

@app.route("/admin/groups/<int:gid>/toggle-hidden", methods=["POST"])
@admin_required
def admin_group_toggle_hidden(gid):
    grp = Group.query.get_or_404(gid)
    grp.hidden = not grp.hidden
    db.session.commit()
    log.info(f"{g.user.email}: group '{grp.name}' {'hidden' if grp.hidden else 'shown'}")
    return jsonify({"hidden": grp.hidden})

@app.route("/admin/feeds")
@admin_required
def admin_feeds():
    return render_template("admin/feeds.html",
                           feeds=Feed.query.order_by(db.func.lower(Feed.title)).all())

@app.route("/admin/feeds/<int:fid>/delete", methods=["POST"])
@admin_required
def admin_feed_delete(fid):
    feed = Feed.query.get_or_404(fid)
    db.session.delete(feed)
    db.session.commit()
    flash(_("Feed deleted."), "info")
    return redirect(url_for("admin_feeds"))

# ---------------------------------------------------------------------------
# Admin – settings
# ---------------------------------------------------------------------------

_ALLOWED_IMG = {"png", "jpg", "jpeg", "gif", "ico", "webp"}

def _allowed_img(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in _ALLOWED_IMG


# Fields per settings section; each page saves only its own fields,
# so that e.g. checkboxes of other sections do not fall back to "off".
_SETTINGS_SECTIONS = {
    "general":       _l("General"),
    "feeds":         _l("Feeds & RSS"),
    "security":      _l("Security"),
    "notifications": _l("Notifications"),
}

def _save_admin_settings(section, form, files):
    """Saves the fields of one section. No commit() of its own – the caller commits
    (the test route needs the values before sending the test, both in one transaction)."""
    if section == "general":
        set_setting("site_title",    form.get("site_title",    APP_NAME).strip())
        set_setting("footer_text",   form.get("footer_text",   APP_NAME).strip())
        set_setting("default_theme", form.get("default_theme", "").strip())
        if form.get("default_language") in LANGUAGES:
            set_setting("default_language", form["default_language"])
        os.makedirs(BRANDING_DIR, exist_ok=True)
        for field, fname in [("logo", "Logo.png"), ("favicon", "favicon.png")]:
            path = os.path.join(BRANDING_DIR, fname)
            f = files.get(field)
            if f and f.filename and _allowed_img(f.filename):
                f.save(path)
            elif form.get(f"remove_{field}") and os.path.exists(path):   # back to the bundled logo/favicon
                os.remove(path)
    elif section == "feeds":
        set_setting("max_rss_articles",      form.get("max_rss_articles",      "50").strip())
        set_setting("max_articles_per_feed", form.get("max_articles_per_feed", "0").strip())
        set_setting("max_feed_errors",       form.get("max_feed_errors",       "5").strip())
    elif section == "security":
        set_setting("session_lifetime", form.get("session_lifetime", "480").strip())
    elif section == "notifications":
        set_setting("notify_apprise_url",             form.get("notify_apprise_url", "").strip())
        set_setting("notify_admin_tag",               form.get("notify_admin_tag", "admin").strip() or "admin")
        set_setting("notify_mass_disable_threshold",  form.get("notify_mass_disable_threshold", "3").strip())
        for event in _NOTIFY_EVENTS:
            set_setting(f"notify_event_{event}", "1" if form.get(f"notify_event_{event}") else "0")

@app.route("/admin/settings/test-notification", methods=["POST"])
@admin_required
def admin_test_notification():
    _save_admin_settings("notifications", request.form, request.files)
    db.session.commit()
    url = get_setting("notify_apprise_url", "").strip()
    tag = get_setting("notify_admin_tag", "admin").strip() or "admin"
    if not url:
        flash(_("Settings saved. Enter an Apprise URL first to be able to test."), "error")
    else:
        try:
            _send_apprise_test(url, tag)
            flash(_("Settings saved. Test message sent to tag '%(tag)s'.", tag=tag), "success")
        except Exception as e:
            flash(_("Settings saved. Test message failed: %(error)s", error=e), "error")
    return redirect(url_for("admin_settings", section="notifications"))

@app.route("/admin/settings")
@admin_required
def admin_settings_index():
    return redirect(url_for("admin_settings", section="general"))

@app.route("/admin/settings/<section>", methods=["GET", "POST"])
@admin_required
def admin_settings(section):
    if section not in _SETTINGS_SECTIONS:
        abort(404)
    if request.method == "POST":
        _save_admin_settings(section, request.form, request.files)
        db.session.commit()
        flash(_("Settings saved."), "success")
        return redirect(url_for("admin_settings", section=section))

    return render_template("admin/settings.html",
        section                   = section,
        section_title             = _SETTINGS_SECTIONS[section],
        site_title_val            = get_setting("site_title",            APP_NAME),
        footer_text_val           = get_setting("footer_text",           APP_NAME),
        max_rss_articles_val      = get_setting("max_rss_articles",      "50"),
        session_lifetime_val      = get_setting("session_lifetime",      "480"),
        max_articles_per_feed_val = get_setting("max_articles_per_feed", "0"),
        max_feed_errors_val       = get_setting("max_feed_errors",       "5"),
        default_theme_val         = get_setting("default_theme",         ""),
        default_language_val      = default_language(),
        notify_apprise_url_val             = get_setting("notify_apprise_url", ""),
        notify_admin_tag_val               = get_setting("notify_admin_tag", "admin"),
        notify_mass_disable_threshold_val  = get_setting("notify_mass_disable_threshold", "3"),
        notify_events             = [(e, ev["admin"], notify_event_enabled(e)) for e, ev in _NOTIFY_EVENTS.items()],
        has_logo                  = os.path.exists(os.path.join(BRANDING_DIR, "Logo.png")),
        has_favicon               = os.path.exists(os.path.join(BRANDING_DIR, "favicon.png")),
        has_app_icon              = True,
    )

# ---------------------------------------------------------------------------
# API v1
# ---------------------------------------------------------------------------

api_v1 = Blueprint("api_v1", __name__)
csrf.exempt(api_v1)                       # bearer auth only, no session cookies
limiter.limit("60 per minute")(api_v1)

def _hash_api_token(token):
    return hashlib.sha256(token.encode()).hexdigest()

def _bearer_user():
    scheme, _sep, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer":     # scheme is case-insensitive per RFC 7235
        return None
    token = token.strip()
    if not token:
        return None
    return User.query.filter_by(api_token=_hash_api_token(token), is_active=True).first()

def _api_error(status, message):
    return jsonify({"error": message}), status

def api_auth_required(f):
    @wraps(f)
    def decorated(*a, **kw):
        g.api_user = _bearer_user()
        if not g.api_user:
            return _api_error(401, "Unauthorized")
        return f(*a, **kw)
    return decorated

def _iso(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

def _api_feed(f, counts, last_dates):
    paused_reason = None
    if not f.is_active:
        paused_reason = "errors" if feed_status(f) == "paused_errors" else "manual"
    return {
        "id":              f.feed_uuid,
        "title":           f.title,
        "description":     f.description,
        "category":        f.category,
        "group":           {"id": f.group.group_uuid, "name": f.group.display_name} if f.group else None,
        "rss_url":         f.public_url,
        "image_url":       f.image_url,
        "paused":          not f.is_active,
        "paused_reason":   paused_reason,
        "last_fetched":    _iso(f.last_fetched),
        "last_attempt":    _iso(f.last_attempt),
        "last_error":      f.error_text,
        "error_count":     f.error_count or 0,
        "article_count":   counts.get(f.id, 0),
        "last_article_at": _iso(last_dates.get(f.id)),
        "native_feeds":    f.native_feed_list,
    }

def _api_feed_single(f):
    counts, last_dates = _bulk_feed_stats([f.id])
    return jsonify(_api_feed(f, counts, last_dates))

def _api_user_feed(feed_id, perm="view"):
    """(feed, error response). Invisible feeds yield 404, missing permissions 403."""
    feed = Feed.query.filter_by(feed_uuid=feed_id).first()
    if not feed or not _feed_perms(g.api_user, feed)["view"]:
        return None, _api_error(404, _("Feed not found"))
    if not _feed_perms(g.api_user, feed)[perm]:
        return None, _api_error(403, _("No permission for this feed"))
    return feed, None

@api_v1.route("/feeds")
@api_auth_required
def api_v1_feeds():
    status = request.args.get("status", "all")
    q = _visible_feeds_query(g.api_user)
    if status == "active":
        q = q.filter_by(is_active=True)
    elif status == "paused":
        q = q.filter_by(is_active=False)
    elif status != "all":
        return _api_error(400, _("status must be active, paused or all"))
    group = request.args.get("group")
    if group == "private":
        q = q.filter(Feed.group_id.is_(None))
    elif group:
        grp = Group.query.filter_by(group_uuid=group).first()
        if not grp or not _membership(g.api_user, grp.id):
            return _api_error(404, _("Group not found"))
        q = q.filter(Feed.group_id == grp.id)
    feeds = q.order_by(db.func.lower(Feed.title)).all()
    counts, last_dates = _bulk_feed_stats([f.id for f in feeds])
    return jsonify([_api_feed(f, counts, last_dates) for f in feeds])

@api_v1.route("/feeds/<feed_id>")
@api_auth_required
def api_v1_feed(feed_id):
    feed, err = _api_user_feed(feed_id)
    if err:
        return err
    return _api_feed_single(feed)

@api_v1.route("/feeds/<feed_id>/pause", methods=["POST"])
@api_auth_required
def api_v1_feed_pause(feed_id):
    feed, err = _api_user_feed(feed_id, "edit")
    if err:
        return err
    if feed.is_active:
        _pause_feed(feed)
        db.session.commit()
        log.info(f"{g.api_user.email} (API): feed '{feed.title}' paused")
    return _api_feed_single(feed)

@api_v1.route("/feeds/<feed_id>/resume", methods=["POST"])
@api_auth_required
def api_v1_feed_resume(feed_id):
    feed, err = _api_user_feed(feed_id, "edit")
    if err:
        return err
    if not feed.is_active:
        if not _resume_feed(feed):
            return _api_error(409, _("The feed has no mailbox"))
        db.session.commit()
        log.info(f"{g.api_user.email} (API): feed '{feed.title}' activated")
    return _api_feed_single(feed)

@api_v1.route("/feeds/<feed_id>/fetch", methods=["POST"])
@limiter.limit("10 per minute")
@api_auth_required
def api_v1_feed_fetch(feed_id):
    feed, err = _api_user_feed(feed_id, "fetch")
    if err:
        return err
    if not feed.is_active:
        return _api_error(409, _("The feed is paused"))
    # Do not fetch synchronously: IMAP can take longer than the gunicorn timeout.
    _queue_fetch(feed)
    db.session.commit()
    log.info(f"{g.api_user.email} (API): fetch requested for feed '{feed.title}'")
    return jsonify({"queued": True, "feed_id": feed.feed_uuid}), 202

@api_v1.route("/feeds/fetch", methods=["POST"])
@limiter.limit("5 per minute")
@api_auth_required
def api_v1_feeds_fetch():
    feeds = _visible_feeds_query(g.api_user).filter_by(is_active=True).all()
    for f in feeds:
        _queue_fetch(f)
    db.session.commit()
    log.info(f"{g.api_user.email} (API): fetch requested for {plural(len(feeds), 'feed', 'feeds')}")
    return jsonify({"queued": len(feeds), "feed_ids": [f.feed_uuid for f in feeds]}), 202

@api_v1.route("/feeds/reactivate", methods=["POST"])
@api_auth_required
def api_v1_feeds_reactivate():
    feeds = _reactivate_errored_feeds(g.api_user)
    return jsonify({"reactivated": len(feeds), "feed_ids": [f.feed_uuid for f in feeds]})

def _parse_iso(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)   # DB stores naive UTC

@api_v1.route("/feeds/<feed_id>/articles")
@api_auth_required
def api_v1_feed_articles(feed_id):
    feed, err = _api_user_feed(feed_id)
    if err:
        return err
    try:
        limit = int(request.args.get("limit", 20))
    except ValueError:
        return _api_error(400, _("limit must be a number"))
    if not 1 <= limit <= 100:
        return _api_error(400, _("limit must be between 1 and 100"))
    q = Article.query.filter_by(feed_id=feed.id)
    if request.args.get("since"):
        try:
            q = q.filter(Article.received_at > _parse_iso(request.args["since"]))
        except ValueError:
            return _api_error(400, _("since must be an ISO 8601 timestamp"))
    with_body = request.args.get("body", "").lower() in ("1", "true")
    articles = q.order_by(Article.received_at.desc()).limit(limit).all()
    result = []
    for a in articles:
        item = {
            "id":          a.article_hash,
            "subject":     a.subject,
            "sender":      a.sender,
            "received_at": _iso(a.received_at),
            "url":         f"{BASE_URL}/{feed.feed_uuid}/{a.article_hash}.html",
        }
        if with_body:
            item["body_html"] = a.body_html
        result.append(item)
    return jsonify(result)

@api_v1.route("/me")
@api_auth_required
def api_v1_me():
    u = g.api_user
    feeds = _visible_feeds_query(u).all()
    counts = _bulk_feed_stats([f.id for f in feeds])[0]
    return jsonify({
        "id":       u.user_uuid,
        "email":    u.email,
        "name":     u.name,
        "is_admin": bool(u.is_admin),
        "opml_url": f"{BASE_URL}/feeds/{u.user_uuid}/feeds.opml",
        "feeds": {
            "total":         len(feeds),
            "active":        sum(1 for f in feeds if f.is_active),
            "paused":        sum(1 for f in feeds if not f.is_active),
            "paused_errors": sum(1 for f in feeds if feed_status(f) == "paused_errors"),
        },
        "article_count": sum(counts.values()),
    })

@app.route("/api/docs")
def api_docs():
    return render_template("api_docs.html")

app.register_blueprint(api_v1, url_prefix="/api/v1")

# ---------------------------------------------------------------------------
# RSS builder
# ---------------------------------------------------------------------------

def _build_rss(feed, articles, changed_at):
    from feedgen.feed import FeedGenerator
    fg = FeedGenerator()
    if changed_at:
        # otherwise feedgen sets the current time, then every response would differ (no ETag/304)
        fg.lastBuildDate(changed_at.replace(tzinfo=timezone.utc))
    fg.id(feed.public_url)
    fg.title(feed.title)
    fg.link(href=feed.public_url, rel="self")
    fg.description(feed.description or feed.title)
    fg.language(default_language())
    if feed.image_url:
        fg.image(url=feed.image_url, title=feed.title, link=feed.public_url)
    for art in articles:
        fe = fg.add_entry()
        fe.id(art.public_url)
        fe.title(art.subject or _("(no subject)"))
        fe.link(href=art.public_url)
        fe.author({"name": art.sender or _("Unknown")})
        if art.received_at:
            fe.published(art.received_at.replace(tzinfo=timezone.utc))
        fe.content(art.body_html or "", type="html")
    return fg.rss_str(pretty=True)

# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------

@app.errorhandler(403)
def err_403(e):
    db.session.rollback()
    return render_template("errors/403.html"), 403

def _is_api_request():
    return request.path.startswith("/api/v1/")

@app.errorhandler(404)
def err_404(e):
    db.session.rollback()
    if _is_api_request():
        return _api_error(404, "Not Found")
    return render_template("errors/404.html"), 404

@app.errorhandler(405)
def err_405(e):
    if _is_api_request():
        return _api_error(405, "Method Not Allowed")
    return e

@app.errorhandler(429)
def err_429(e):
    db.session.rollback()
    if _is_api_request():
        return _api_error(429, "Too Many Requests")
    return render_template("errors/429.html"), 429

@app.errorhandler(500)
def err_500(e):
    db.session.rollback()
    return render_template("errors/500.html"), 500

# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

def _make_user_id_nullable(conn, table):
    """SQLite cannot drop NOT NULL via ALTER: recreate the table from the model, copy the
    data, drop the old one, rename the new one (this keeps foreign keys of other tables intact)."""
    if conn.dialect.name != "sqlite":
        cols = {c["name"]: c for c in sa_inspect(conn).get_columns(table.name)}
        if not cols["user_id"]["nullable"]:
            conn.execute(text(f"ALTER TABLE {table.name} ALTER COLUMN user_id DROP NOT NULL"))
            conn.commit()
        return
    info = conn.execute(text(f"PRAGMA table_info({table.name})")).fetchall()
    if {c[1]: c[3] for c in info}.get("user_id", 0) != 1:
        return
    tmp = f"{table.name}_migrated"
    md = MetaData()                        # separate copy so that foreign keys get resolved
    for t in db.metadata.tables.values():
        t.to_metadata(md)
    new = table.to_metadata(md, name=tmp)
    for idx in list(new.indexes):          # indexes are added after the rename by run_migrations()
        new.indexes.discard(idx)
    cols = ", ".join(c[1] for c in info if c[1] in new.c)
    conn.execute(text("PRAGMA foreign_keys=OFF"))
    new.create(conn)
    conn.execute(text(f"INSERT INTO {tmp} ({cols}) SELECT {cols} FROM {table.name}"))
    conn.execute(text(f"DROP TABLE {table.name}"))
    conn.execute(text(f"ALTER TABLE {tmp} RENAME TO {table.name}"))
    conn.execute(text("PRAGMA foreign_keys=ON"))
    conn.commit()
    log.info(f"Migration: {table.name}.user_id is now optional")

def run_migrations():
    """Create tables and apply the inline schema migrations. Must finish before the app serves requests."""
    with app.app_context():
        db.create_all()
        # Migration: add mail_account_id column to feeds for existing installs
        with db.engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE feeds ADD COLUMN mail_account_id INTEGER REFERENCES mail_accounts(id)"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE mail_accounts ADD COLUMN fetch_interval INTEGER NOT NULL DEFAULT 900"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE mail_accounts ADD COLUMN is_default INTEGER NOT NULL DEFAULT 0"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE users ADD COLUMN note VARCHAR(500)"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE feeds ADD COLUMN last_error TEXT"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE feeds ADD COLUMN imap_folder VARCHAR(256) DEFAULT 'INBOX'"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE feeds ADD COLUMN error_count INTEGER DEFAULT 0"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE feeds ADD COLUMN description VARCHAR(512)"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE feeds ADD COLUMN last_attempt DATETIME"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE feeds ADD COLUMN category VARCHAR(128)"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE users ADD COLUMN picture_url VARCHAR(512)"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE users ADD COLUMN theme VARCHAR(64) NOT NULL DEFAULT ''"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE users ADD COLUMN apprise_tag VARCHAR(128)"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE users ADD COLUMN api_token VARCHAR(64)"))
                conn.commit()
            except Exception:
                pass
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_api_token ON users (api_token) WHERE api_token IS NOT NULL"))
            conn.commit()
            try:
                conn.execute(text("ALTER TABLE users ADD COLUMN api_token_hint VARCHAR(8)"))
                conn.commit()
            except Exception:
                pass
            # Migration: replace plaintext tokens (43 characters) with their SHA-256 hash (64 hex) – existing tokens stay valid
            plain = conn.execute(text("SELECT id, api_token FROM users WHERE api_token IS NOT NULL AND length(api_token) != 64")).fetchall()
            for uid, tok in plain:
                conn.execute(text("UPDATE users SET api_token = :h, api_token_hint = :hint WHERE id = :id"),
                             {"h": _hash_api_token(tok), "hint": tok[-8:], "id": uid})
            if plain:
                conn.commit()
            # Migration: make imap_host/imap_user/imap_pass_enc nullable (old schema had NOT NULL)
            cols_info = conn.execute(text("PRAGMA table_info(feeds)")).fetchall()
            col_names  = [c[1] for c in cols_info]
            notnull    = {c[1]: c[3] for c in cols_info}
            if notnull.get("imap_host", 0) == 1:
                def _sel(col, fallback="NULL"):
                    return col if col in col_names else f"{fallback} AS {col}"
                select_cols = ", ".join([
                    "id", "feed_uuid", "user_id",
                    _sel("mail_account_id"),
                    "title", "imap_host", "imap_port", "imap_user", "imap_pass_enc",
                    _sel("imap_folder", "'INBOX'"),
                    "is_active", "last_fetched",
                    _sel("last_error"),
                    "created_at",
                ])
                conn.execute(text("PRAGMA foreign_keys=OFF"))
                conn.execute(text("""
                    CREATE TABLE feeds_migrated (
                        id INTEGER PRIMARY KEY,
                        feed_uuid VARCHAR(36) NOT NULL UNIQUE,
                        user_id INTEGER NOT NULL,
                        mail_account_id INTEGER,
                        title VARCHAR(256) NOT NULL,
                        imap_host VARCHAR(256),
                        imap_port INTEGER DEFAULT 993,
                        imap_user VARCHAR(256),
                        imap_pass_enc TEXT,
                        imap_folder VARCHAR(256) DEFAULT 'INBOX',
                        is_active BOOLEAN DEFAULT 1,
                        last_fetched DATETIME,
                        last_error TEXT,
                        created_at DATETIME
                    )
                """))
                conn.execute(text(f"INSERT INTO feeds_migrated SELECT {select_cols} FROM feeds"))
                conn.execute(text("DROP TABLE feeds"))
                conn.execute(text("ALTER TABLE feeds_migrated RENAME TO feeds"))
                conn.execute(text("PRAGMA foreign_keys=ON"))
                conn.commit()
            try:
                conn.execute(text("ALTER TABLE articles ADD COLUMN is_sanitized INTEGER NOT NULL DEFAULT 0"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE feeds ADD COLUMN image_path VARCHAR(256)"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE feeds ADD COLUMN image_auto_url VARCHAR(1024)"))
                conn.commit()
            except Exception:
                pass
            for table in ("feeds", "mail_accounts"):
                try:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN group_id INTEGER REFERENCES groups(id)"))
                    conn.commit()
                except Exception:
                    pass
            for stmt in ("ALTER TABLE feeds ADD COLUMN native_feeds TEXT",
                         "ALTER TABLE feeds ADD COLUMN native_feed_dismissed BOOLEAN DEFAULT FALSE",
                         "ALTER TABLE users ADD COLUMN reader_name VARCHAR(64) DEFAULT ''",
                         "ALTER TABLE users ADD COLUMN reader_url VARCHAR(1024) DEFAULT ''",
                         "ALTER TABLE users ADD COLUMN notify_prefs TEXT",
                         "ALTER TABLE users ADD COLUMN language VARCHAR(8) DEFAULT ''"):
                try:
                    conn.execute(text(stmt))
                    conn.commit()
                except Exception:
                    pass
            # Migration: user_id optional (group feeds/mailboxes survive the deletion of their creator)
            for model in (MailAccount, Feed):
                _make_user_id_nullable(conn, model.__table__)
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_feeds_user_id ON feeds (user_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_feeds_group_id ON feeds (group_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_mail_accounts_user_id ON mail_accounts (user_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_mail_accounts_group_id ON mail_accounts (group_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_articles_feed_received ON articles (feed_id, received_at)"))
            conn.commit()
        _migrate_data()
        os.makedirs(BRANDING_DIR, exist_ok=True)
        os.makedirs(UPLOADS_DIR, exist_ok=True)


_OLD_APP_NAME = "Newskill Pro"

def _migrate_data():
    """One-time data adjustments after an update."""
    from sanitize import SANITIZE_VERSION
    # First start with v14.0 or later, decided exactly once. An instance that already has users existed before
    # and was German-only: keep it German unless the admin chooses otherwise, and turn the German sentences the
    # worker used to store in Feed.last_error into codes, so they follow the reader's language from now on.
    if db.session.get(Setting, "i18n_initialized") is None:
        if User.query.first() is not None:
            if db.session.get(Setting, "default_language") is None:
                db.session.add(Setting(key="default_language", value="de"))
            for code, old_text in imap_errors.FORMER_GERMAN_TEXTS.items():
                Feed.query.filter_by(last_error=old_text).update({Feed.last_error: code})
        db.session.add(Setting(key="i18n_initialized", value="1"))
    # Old default name: only if the admin has not changed it themselves
    for key in ("site_title", "footer_text"):
        s = db.session.get(Setting, key)
        if s and s.value == _OLD_APP_NAME:
            s.value = APP_NAME
    # Apply new sanitizing rules (tracking pixels, classes) to stored articles as well; resanitize_pending
    # takes care of that in the background.
    done = db.session.get(Setting, "sanitize_version")       # straight from the DB, not from the cache
    old = int(done.value) if done and done.value.isdigit() else 1
    if old < SANITIZE_VERSION:
        Article.query.update({Article.is_sanitized: False})
        if old < 2:      # v2 removed tracking pixels – only for that the feed images have to be detected again
            Feed.query.filter(Feed.image_path.is_(None)).update({Feed.image_auto_url: None})
        set_setting("sanitize_version", str(SANITIZE_VERSION))
        log.info(f"Articles are being re-sanitized with sanitizing v{SANITIZE_VERSION}")
    db.session.commit()


def resanitize_pending():
    """Re-sanitize articles still flagged unprocessed. Deferrable – safe to run in the background."""
    with app.app_context():
        # Sanitize any articles not yet processed (incremental, crash-safe)
        try:
            pending = Article.query.filter_by(is_sanitized=False).filter(Article.body_html.isnot(None)).count()
            if pending > 0:
                log.info(f"Article sanitization: sanitizing {pending} articles…")
                from sanitize import sanitize_html
                done = 0
                while True:
                    arts = Article.query.filter_by(is_sanitized=False).filter(
                        Article.body_html.isnot(None)).limit(200).all()
                    if not arts:
                        break
                    for a in arts:
                        if a.body_html:
                            a.body_html = sanitize_html(a.body_html)
                        a.is_sanitized = True
                    db.session.commit()
                    done += len(arts)
                log.info(f"Article sanitization: {done} articles sanitized")
        except Exception as e:
            log.error(f"Article sanitization failed: {e}")


if __name__ == "__main__":
    # Dev server: run the one-shot startup work inline before serving.
    run_migrations()
    resanitize_pending()
    app.run(debug=False)
