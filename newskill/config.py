"""Configuration from the environment, read once at import.

Tests monkeypatch TZ, OIDC_GROUP_PREFIX, REPO_URL and APP_VERSION here, so code reads those four
as `config.X` at call time instead of importing a copy."""
import os
from zoneinfo import ZoneInfo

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
OIDC_ADMIN_GROUP  = os.environ.get("OIDC_ADMIN_GROUP", "admin")
# Emergency admins independent of the OIDC group, e.g. in case the group gets renamed
ADMIN_EMAILS      = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
# Optional: only take over OIDC groups with this prefix (shown without the prefix). Empty = all groups.
OIDC_GROUP_PREFIX = os.environ.get("OIDC_GROUP_PREFIX", "").strip()
OIDC_LOGOUT_URL   = os.environ.get("OIDC_LOGOUT_URL", "")
