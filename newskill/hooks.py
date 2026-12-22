"""App-wide wiring: request hooks, template context, filters and globals, error handlers.
app.py calls init_app(app) once."""
import os
import time
from datetime import datetime

from flask import g, request, session, render_template
from flask_babel import get_locale

from newskill import config, stats
from newskill.config import APP_NAME, BRANDING_DIR, LANGUAGES
from newskill.extensions import db
from newskill.i18n import local_time, long_date
from newskill.localauth import PASSWORD_MAX, PASSWORD_MIN, session_valid
from newskill.models import User
from newskill.permissions import account_can, feed_can, feed_status, feed_state
from newskill.settings import get_setting
from newskill.views.api import _api_error

def _version_url():
    """Link to the running version in the repo: release for tags (v13.6), commit for beta builds (edge-<sha>)."""
    if not config.REPO_URL or config.APP_VERSION == "dev":
        return None
    if config.APP_VERSION.startswith("edge-"):
        return f"{config.REPO_URL}/commit/{config.APP_VERSION[5:]}"
    return f"{config.REPO_URL}/releases/tag/{config.APP_VERSION}"

# ---------------------------------------------------------------------------
# Request hooks & context
# ---------------------------------------------------------------------------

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
    user = User.query.filter_by(oidc_sub=sub).first()
    if user is not None and not session_valid(user):
        session.clear()
        user = None
    g.user = user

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
        "now":              datetime.now(config.TZ),
        "app_version":      config.APP_VERSION,
        "app_version_url":  _version_url(),
        "session_expires_ms": expires_ms,
        "default_theme":    get_setting("default_theme", ""),
        "languages":        LANGUAGES,
        "current_language": str(get_locale()),
        "user_theme":       user.theme if user else None,
    }

# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------

def err_403(e):
    db.session.rollback()
    return render_template("errors/403.html"), 403

def _is_api_request():
    return request.path.startswith("/api/v1/")

def err_404(e):
    db.session.rollback()
    if _is_api_request():
        return _api_error(404, "Not Found")
    return render_template("errors/404.html"), 404

def err_405(e):
    if _is_api_request():
        return _api_error(405, "Method Not Allowed")
    return e

def err_429(e):
    db.session.rollback()
    if _is_api_request():
        return _api_error(429, "Too Many Requests")
    return render_template("errors/429.html"), 429

def err_500(e):
    db.session.rollback()
    return render_template("errors/500.html"), 500

def init_app(app):
    app.after_request(_security_headers)
    app.before_request(_load_user)
    app.context_processor(_inject_globals)
    app.add_template_filter(local_time, "local")
    app.add_template_filter(long_date, "long_date")
    app.add_template_global(feed_can)
    app.add_template_global(feed_status)
    app.add_template_global(feed_state)
    app.add_template_global(stats.sparkline, "sparkline")
    app.add_template_global(stats.SPARK_WEEKS, "spark_weeks")
    app.add_template_global(account_can)
    app.add_template_global(PASSWORD_MIN, "password_min")
    app.add_template_global(PASSWORD_MAX, "password_max")
    app.register_error_handler(403, err_403)
    app.register_error_handler(404, err_404)
    app.register_error_handler(405, err_405)
    app.register_error_handler(429, err_429)
    app.register_error_handler(500, err_500)
