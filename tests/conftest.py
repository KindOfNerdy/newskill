"""Shared fixtures. The newskill package reads its configuration from the environment at import time,
so it is set here before any test imports `app` or `newskill`."""
import os
import sys
import tempfile
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet

_TMP = tempfile.mkdtemp(prefix="newskill-tests-")
os.environ.update(
    BASE_URL="http://localhost",
    SECRET_KEY="test-secret",
    FERNET_KEY=Fernet.generate_key().decode(),
    OIDC_CLIENT_ID="test",
    OIDC_CLIENT_SECRET="test",
    OIDC_DISCOVERY_URL="http://localhost/.well-known/openid-configuration",
    DATABASE_URL=f"sqlite:///{_TMP}/test.db",
    BRANDING_DIR=f"{_TMP}/branding",
    UPLOADS_DIR=f"{_TMP}/uploads",
    HTTPS="0",
    ADMIN_EMAILS="boss@example.com",
    DEFAULT_LANGUAGE="de",          # the test suite reads the German texts; test_i18n.py covers English
)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import subprocess  # noqa: E402

# the app loads compiled catalogs (.mo); they are build products and not in the repository
subprocess.run([sys.executable, "-m", "babel.messages.frontend", "compile", "-d", "translations"],
               cwd=sys.path[0], check=True, capture_output=True)

import app as entry  # noqa: E402
from newskill import config, extensions, i18n, migrations, models, notifications, permissions, settings  # noqa: E402
from newskill.views import accounts  # noqa: E402


class _Namespace:
    """Read-only short access to the app, models and helpers. To patch something, patch the module
    whose code reads it (e.g. config.TZ, settings._settings_cache_ts, permissions.send_notification)."""
    def __init__(self, **attrs):
        self.__dict__.update(attrs)

    def __setattr__(self, name, value):
        raise AttributeError(f"read-only: set or patch {name!r} on its module instead")

    __delattr__ = __setattr__


newskill = _Namespace(
    app=entry.app,
    db=extensions.db,
    fer=extensions.fer,
    limiter=extensions.limiter,
    oidc=extensions.oa.create_client("newskill"),        # the client behind the extensions.oidc proxy
    run_migrations=entry.run_migrations,
    resanitize_pending=lambda: migrations.resanitize_pending(entry.app),
    User=models.User, Group=models.Group, GroupMember=models.GroupMember, MailAccount=models.MailAccount,
    Feed=models.Feed, Article=models.Article, Setting=models.Setting,
    _hash_api_token=models._hash_api_token,
    get_setting=settings.get_setting, set_setting=settings.set_setting,
    local_time=i18n.local_time, long_date=i18n.long_date, plural=i18n.plural,
    _NOTIFY_EVENTS=notifications._NOTIFY_EVENTS, notify_event_enabled=notifications.notify_event_enabled,
    user_wants_notification=notifications.user_wants_notification,
    send_notification=notifications.send_notification,
    feed_status=permissions.feed_status, _feed_perms=permissions._feed_perms,
    _is_system_folder=accounts._is_system_folder,
    APP_NAME=config.APP_NAME, BRANDING_DIR=config.BRANDING_DIR,
)


@pytest.fixture
def app_module():
    """Fresh database per test, rate limits off."""
    with newskill.app.app_context():
        newskill.db.drop_all()
    newskill.run_migrations()
    settings._settings_cache_ts = 0.0
    newskill.app.config["WTF_CSRF_ENABLED"] = False
    newskill.limiter.enabled = False
    newskill.limiter.reset()
    yield newskill
    newskill.limiter.enabled = False
    with newskill.app.app_context():
        newskill.db.session.remove()


@pytest.fixture
def client(app_module):
    return app_module.app.test_client()


@pytest.fixture
def login(app_module):
    """Login via the OIDC callback with an arbitrary userinfo claim. Returns a logged-in client."""
    def _login(sub, email=None, groups=None, client=None, **claims):
        info = {"sub": sub, "email": email or f"{sub}@example.com", "name": sub.title(), **claims}
        if groups is not None:
            info["groups"] = groups
        c = client or app_module.app.test_client()
        with patch.object(app_module.oidc, "authorize_access_token",
                          return_value={"userinfo": info, "expires_in": 3600}):
            r = c.get("/auth/callback")
        assert r.status_code == 302, r.data
        return c
    return _login


@pytest.fixture
def db(app_module):
    """Short access to models and session inside an app context."""
    with app_module.app.app_context():
        yield app_module
