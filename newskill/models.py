"""SQLAlchemy models."""
import hashlib
import json
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

from newskill import imap_errors, plusaddr
from newskill.config import BASE_URL
from newskill.extensions import db, fer

LOCAL_SUB_PREFIX = "local:"         # User.oidc_sub of local accounts; never accepted from an OIDC provider
READER_URL_PLACEHOLDER = "{url}"   # placeholder in the subscribe link from Profile › Feed reader

def utcnow():
    """Naive UTC like all timestamps in the DB."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

class User(db.Model):
    __tablename__ = "users"
    id            = db.Column(db.Integer, primary_key=True)
    user_uuid     = db.Column(db.String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()))
    oidc_sub      = db.Column(db.String(256), unique=True, nullable=False)   # local accounts: LOCAL_SUB_PREFIX + UUID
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
    # Local accounts (newskill/localauth.py); all empty for OIDC accounts
    is_local      = db.Column(db.Boolean, default=False, nullable=False)
    username      = db.Column(db.String(64), unique=True, nullable=True)      # lower case; empty until the invitation is accepted
    password_hash = db.Column(db.String(256))
    password_expires_at = db.Column(db.DateTime)      # only for one-time passwords; empty once the user has chosen their own
    invite_token  = db.Column(db.String(64), unique=True, nullable=True)      # SHA-256 hex of the token in the link
    invite_expires_at = db.Column(db.DateTime)
    # Stored in the session cookie as well; raising it ends all sessions of the user
    session_version = db.Column(db.Integer, default=0, nullable=False)

    @property
    def label(self):
        """Name for the interface. The email is optional for local accounts."""
        return self.name or self.username or self.email or "—"

    @property
    def handle(self):
        """Unambiguous short name for log lines and confirmations."""
        return self.email or self.username or self.name or self.user_uuid[:8]

    @property
    def is_invited(self):
        """Invited, but has not chosen a password yet."""
        return bool(self.is_local and not self.password_hash)

    @property
    def invite_expired(self):
        return self.invite_expires_at is None or self.invite_expires_at <= utcnow()

    @property
    def must_change_password(self):
        """Signed in with a one-time password."""
        return self.password_expires_at is not None

    @property
    def password_expired(self):
        return self.password_expires_at is not None and self.password_expires_at <= utcnow()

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
    """Group from the OIDC groups claim (memberships are synced on every login) or created by an admin."""
    __tablename__ = "groups"
    id           = db.Column(db.Integer, primary_key=True)
    group_uuid   = db.Column(db.String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()))
    name         = db.Column(db.String(256), unique=True, nullable=False)   # as in the claim
    display_name = db.Column(db.String(256), nullable=False)               # without OIDC_GROUP_PREFIX
    hidden       = db.Column(db.Boolean, default=False, nullable=False)
    is_local     = db.Column(db.Boolean, default=False, nullable=False)    # created by an admin, not by the claim
    created_at   = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    members      = db.relationship("GroupMember", backref="group", lazy=True, cascade="all, delete-orphan")
    feeds        = db.relationship("Feed", backref="group", lazy=True)
    mail_accounts = db.relationship("MailAccount", backref="group", lazy=True)

    @property
    def managers(self):
        """Members with manager rights. Admins have them in every group automatically."""
        return [m for m in self.members if m.is_manager or m.user.is_admin]

    @property
    def is_orphaned(self):
        """Probably renamed or deleted in the login provider. A group created by an admin may be empty."""
        return not self.members and not self.is_local

    @property
    def is_deletable(self):
        return self.is_local and not (self.members or self.feeds or self.mail_accounts)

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
    # Plus addresses (name+tag@…): one folder per mailbox is searched for all of them.
    # server_default: an older version that does not know the columns can still add mailboxes
    plus_folder    = db.Column(db.String(256), default="INBOX", server_default="INBOX", nullable=False)
    plus_address   = db.Column(db.String(256), default="")                     # empty = imap_user
    plus_detect    = db.Column(db.Boolean, default=False, server_default="0", nullable=False)      # suggest unknown addresses
    plus_rules_json = db.Column(db.Text)      # [{"prefix", "category", "group_id"}]: create feeds automatically
    plus_scanned_at = db.Column(db.DateTime)  # last search for unknown addresses; NULL = right away
    plus_error     = db.Column(db.Text)       # like Feed.last_error, for the search itself
    feeds         = db.relationship("Feed", backref="account", lazy=True)
    plus_addresses = db.relationship("PlusAddress", backref="account", lazy=True, cascade="all, delete-orphan")

    @property
    def is_private(self):
        return self.group_id is None

    @property
    def base_address(self):
        """Address the tags are appended to; "" if neither the setting nor the user name is an email address."""
        return next((a for a in (self.plus_address, self.imap_user) if plusaddr.split_address(a)), "")

    def example_address(self, tag):
        """For explanations in the interface, also while the mailbox has no email address yet."""
        return plusaddr.with_tag(self.base_address or "name@example.com", tag)

    @property
    def plus_bases(self):
        """All addresses of this mailbox whose plus addresses count (see plusaddr.tags_of)."""
        return {parts for parts in map(plusaddr.split_address, (self.plus_address, self.imap_user)) if parts}

    @property
    def plus_rules(self):
        try:
            rules = json.loads(self.plus_rules_json or "[]")
        except ValueError:
            return []
        return rules if isinstance(rules, list) else []

    @plus_rules.setter
    def plus_rules(self, rules):
        self.plus_rules_json = json.dumps(rules) if rules else None

    @property
    def plus_error_text(self):
        return imap_errors.text(self.plus_error)

    @property
    def plus_suggestions(self):
        """Unknown addresses to suggest, newest mail first."""
        return sorted((p for p in self.plus_addresses if not p.hidden),
                      key=lambda p: p.last_seen or datetime.min, reverse=True)

    @property
    def plus_hidden(self):
        return sorted((p for p in self.plus_addresses if p.hidden), key=lambda p: p.tag)

    @property
    def imap_pass(self):
        return fer.decrypt(self.imap_pass_enc.encode()).decode()

    @imap_pass.setter
    def imap_pass(self, plain):
        self.imap_pass_enc = fer.encrypt(plain.encode()).decode()

class Feed(db.Model):
    __tablename__ = "feeds"
    __table_args__ = (db.Index("ix_feeds_user_id", "user_id"),
                      db.Index("ix_feeds_group_id", "group_id"),
                      db.Index("ix_feeds_account_tag", "mail_account_id", "plus_tag", unique=True))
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
    # Set = the feed only takes mails to name+<plus_tag>@…, searched in MailAccount.plus_folder. imap_folder is
    # "" then: an older version that does not know this column must not publish a whole folder instead.
    plus_tag        = db.Column(db.String(64))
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
    def plus_address(self):
        """name+tag@… of a feed on a plus address, else ""."""
        if not self.plus_tag:
            return ""
        return plusaddr.with_tag(self.account.base_address if self.account else "", self.plus_tag)

    @property
    def source_label(self):
        """What the feed reads: its plus address or its folder."""
        return self.plus_address or self.imap_folder

    @property
    def source_short(self):
        """For feed cards, where the mailbox is shown as well: +tag or the folder."""
        return f"+{self.plus_tag}" if self.plus_tag else self.imap_folder

    @property
    def source_icon(self):
        return "mdi-at" if self.plus_tag else "mdi-inbox-outline"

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

class PlusAddress(db.Model):
    """Plus address without a feed: suggested on "My feeds", or hidden by a user. Deleting a feed hides its
    address as well, otherwise the next search would suggest or create it again."""
    __tablename__ = "plus_addresses"
    __table_args__ = (db.UniqueConstraint("mail_account_id", "tag"),)
    id              = db.Column(db.Integer, primary_key=True)
    mail_account_id = db.Column(db.Integer, db.ForeignKey("mail_accounts.id"), nullable=False)
    tag             = db.Column(db.String(64), nullable=False)
    sender          = db.Column(db.String(256))      # name of the newest mail's sender
    mail_count      = db.Column(db.Integer, default=0, nullable=False)
    last_seen       = db.Column(db.DateTime)
    hidden          = db.Column(db.Boolean, default=False, nullable=False)

    @property
    def address(self):
        return plusaddr.with_tag(self.account.base_address, self.tag)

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


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()
