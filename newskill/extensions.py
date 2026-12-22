"""Flask extensions. Created here without an app; app.py binds them with init_app()."""
import os
import sqlite3 as _sqlite3

from authlib.integrations.flask_client import OAuth
from cryptography.fernet import Fernet
from flask_babel import Babel
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect
from sqlalchemy import event as _sa_event
from sqlalchemy.engine import Engine as _Engine

from newskill import config

db   = SQLAlchemy()

# SQLite: enable WAL journal mode and a 15-second busy timeout so the worker
# process and gunicorn workers don't immediately collide with "database is locked".
# Listen on the Engine *class* (not instance) — db.engine requires an app context
# that doesn't exist at import time. The isinstance guard limits this to SQLite only.
@_sa_event.listens_for(_Engine, "connect")
def _sqlite_pragmas(conn, _rec):
    if isinstance(conn, _sqlite3.Connection):
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=15000")
        cur.close()

csrf = CSRFProtect()
oa   = OAuth()
limiter = Limiter(get_remote_address, storage_uri="memory://", default_limits=[])
babel = Babel()
fer  = Fernet(os.environ["FERNET_KEY"].encode())

# Proxy until oa.init_app(app); afterwards every access resolves to the same registered client.
# None without OIDC settings (local accounts only).
oidc = oa.register(
    "newskill",
    client_id=config.OIDC_CLIENT_ID,
    client_secret=config.OIDC_CLIENT_SECRET,
    server_metadata_url=config.OIDC_DISCOVERY_URL,
    issuer=config.OIDC_ISSUER or None,
    client_kwargs={"scope": "openid email profile groups"},
) if config.OIDC_CONFIGURED else None
