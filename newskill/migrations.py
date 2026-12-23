"""Startup work: schema migrations, one-time data adjustments, deferred article sanitizing.
Nothing runs on import – docker-entrypoint.sh, the dev server (app.py) and the worker call these."""
import logging
import os

from sqlalchemy import text, MetaData, inspect as sa_inspect

from newskill import imap_errors, localauth
from newskill.config import APP_NAME, BRANDING_DIR, UPLOADS_DIR
from newskill.extensions import db
from newskill.models import User, Feed, MailAccount, Article, Setting, hash_token
from newskill.settings import set_setting

log = logging.getLogger("app")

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

def run_migrations(app):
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
                             {"h": hash_token(tok), "hint": tok[-8:], "id": uid})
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
                         "ALTER TABLE users ADD COLUMN language VARCHAR(8) DEFAULT ''",
                         "ALTER TABLE users ADD COLUMN is_local BOOLEAN NOT NULL DEFAULT FALSE",
                         "ALTER TABLE users ADD COLUMN username VARCHAR(64)",
                         "ALTER TABLE users ADD COLUMN password_hash VARCHAR(256)",
                         "ALTER TABLE users ADD COLUMN password_expires_at DATETIME",
                         "ALTER TABLE users ADD COLUMN invite_token VARCHAR(64)",
                         "ALTER TABLE users ADD COLUMN invite_expires_at DATETIME",
                         "ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0",
                         "ALTER TABLE groups ADD COLUMN is_local BOOLEAN NOT NULL DEFAULT FALSE",
                         "ALTER TABLE feeds ADD COLUMN plus_tag VARCHAR(64)",
                         "ALTER TABLE mail_accounts ADD COLUMN plus_folder VARCHAR(256) NOT NULL DEFAULT 'INBOX'",
                         "ALTER TABLE mail_accounts ADD COLUMN plus_address VARCHAR(256) DEFAULT ''",
                         "ALTER TABLE mail_accounts ADD COLUMN plus_detect BOOLEAN NOT NULL DEFAULT FALSE",
                         "ALTER TABLE mail_accounts ADD COLUMN plus_rules_json TEXT",
                         "ALTER TABLE mail_accounts ADD COLUMN plus_scanned_at DATETIME",
                         "ALTER TABLE mail_accounts ADD COLUMN plus_error TEXT"):
                try:
                    conn.execute(text(stmt))
                    conn.commit()
                except Exception:
                    pass
            # Migration: user_id optional (group feeds/mailboxes survive the deletion of their creator)
            for model in (MailAccount, Feed):
                _make_user_id_nullable(conn, model.__table__)
            for col in ("username", "invite_token"):
                conn.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS ix_users_{col} ON users ({col}) WHERE {col} IS NOT NULL"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_feeds_user_id ON feeds (user_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_feeds_group_id ON feeds (group_id)"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_feeds_account_tag ON feeds (mail_account_id, plus_tag)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_mail_accounts_user_id ON mail_accounts (user_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_mail_accounts_group_id ON mail_accounts (group_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_articles_feed_received ON articles (feed_id, received_at)"))
            conn.commit()
        _migrate_data()
        localauth.prepare_setup_token()
        os.makedirs(BRANDING_DIR, exist_ok=True)
        os.makedirs(UPLOADS_DIR, exist_ok=True)


_OLD_APP_NAME = "Newskill Pro"

def _migrate_data():
    """One-time data adjustments after an update."""
    from newskill.sanitize import SANITIZE_VERSION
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


def resanitize_pending(app):
    """Re-sanitize articles still flagged unprocessed. Deferrable – safe to run in the background."""
    with app.app_context():
        # Sanitize any articles not yet processed (incremental, crash-safe)
        try:
            pending = Article.query.filter_by(is_sanitized=False).filter(Article.body_html.isnot(None)).count()
            if pending > 0:
                log.info(f"Article sanitization: sanitizing {pending} articles…")
                from newskill.sanitize import sanitize_html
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
