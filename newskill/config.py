"""Configuration from the environment, read once at import.

Tests monkeypatch TZ, OIDC_GROUP_PREFIX, REPO_URL, APP_VERSION, OIDC_CONFIGURED, LOCAL_LOGIN and OIDC_LOGIN
here, so code reads those as `config.X` at call time instead of importing a copy."""
import os
from zoneinfo import ZoneInfo

def _env_switch(name):
    """True/False if the variable is set, otherwise None (= the setting in the interface decides)."""
    value = os.environ.get(name, "").strip().lower()
    return None if not value else value not in ("0", "false", "no", "off")

# Languages of the interface: code → name shown in the pickers (each in its own language)
LANGUAGES = {"en": "English", "de": "Deutsch"}
DEFAULT_LANGUAGE = os.environ.get("DEFAULT_LANGUAGE", "en") if os.environ.get("DEFAULT_LANGUAGE", "en") in LANGUAGES else "en"

BASE_URL        = os.environ["BASE_URL"].rstrip("/")
APP_NAME        = "Newskill"     # default for page title and footer, can be changed in Admin › General
APP_VERSION     = os.environ.get("APP_VERSION", "dev")
REPO_URL        = os.environ.get("REPO_URL", "https://github.com/KindOfNerdy/newskill").rstrip("/")   # public repo; set it empty for a version without a link
_raw_origins    = os.environ.get("ALLOWED_ORIGINS", BASE_URL)
ALLOWED_ORIGINS = [o.strip() for o in _raw_origins.split(",") if o.strip()]
BRANDING_DIR    = os.environ.get("BRANDING_DIR", "/data/branding")
UPLOADS_DIR     = os.environ.get("UPLOADS_DIR", "/data/uploads")
TZ              = ZoneInfo(os.environ.get("TZ", "Europe/Berlin"))
# Login methods. Without client ID and discovery URL Newskill runs with local accounts only (public clients have no secret).
OIDC_CLIENT_ID     = os.environ.get("OIDC_CLIENT_ID", "").strip()
OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET", "").strip()
OIDC_DISCOVERY_URL = os.environ.get("OIDC_DISCOVERY_URL", "").strip()
# Only if the discovery document names another issuer than its URL, e.g. behind an internal host name
OIDC_ISSUER        = os.environ.get("OIDC_ISSUER", "").strip()
OIDC_CONFIGURED    = bool(OIDC_CLIENT_ID and OIDC_DISCOVERY_URL)
# Optional: fix a login method; the switch under Admin › Security is locked then
LOCAL_LOGIN        = _env_switch("LOCAL_LOGIN")
OIDC_LOGIN         = _env_switch("OIDC_LOGIN")
OIDC_ADMIN_GROUP  = os.environ.get("OIDC_ADMIN_GROUP", "admin")
# Emergency admins independent of the OIDC group, e.g. in case the group gets renamed
ADMIN_EMAILS      = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
# Optional: only take over OIDC groups with this prefix (shown without the prefix). Empty = all groups.
OIDC_GROUP_PREFIX = os.environ.get("OIDC_GROUP_PREFIX", "").strip()
OIDC_LOGOUT_URL   = os.environ.get("OIDC_LOGOUT_URL", "")
