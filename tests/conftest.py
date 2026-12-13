"""Shared fixtures. app.py reads its configuration from the environment at import time,
so it is set here before any test imports `app`."""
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

import app as newskill  # noqa: E402


@pytest.fixture
def app_module():
    """Fresh database per test, rate limits off."""
    with newskill.app.app_context():
        newskill.db.drop_all()
    newskill.run_migrations()
    newskill._settings_cache_ts = 0.0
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
