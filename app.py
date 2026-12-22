"""Entry point: builds the Flask app and wires the newskill package together.

    gunicorn app:app                              # production (supervisord.conf)
    python -c "import app; app.run_migrations()"  # schema migrations (docker-entrypoint.sh)
    python app.py                                 # dev server

The code lives in the newskill package; see the module map in CLAUDE.md."""
import logging
import os

from flask import Flask
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix

from newskill import hooks, localauth, migrations
from newskill.config import ALLOWED_ORIGINS, BASE_URL
from newskill.extensions import babel, csrf, db, limiter, oa
from newskill.i18n import _select_locale
from newskill.views import accounts, admin, api, auth, dashboard, feeds, profile, public

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [app] %(message)s")

app = Flask(__name__, static_folder="static")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = os.environ["SECRET_KEY"]
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get("DATABASE_URL", "sqlite:///newskill.db")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["WTF_CSRF_TIME_LIMIT"] = 3600
app.config["SESSION_COOKIE_SECURE"]   = os.environ.get("HTTPS", "0" if BASE_URL.startswith("http://") else "1") != "0"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

babel.init_app(app, locale_selector=_select_locale)
db.init_app(app)
csrf.init_app(app)
oa.init_app(app)
CORS(app, origins=ALLOWED_ORIGINS, supports_credentials=True)
limiter.init_app(app)
hooks.init_app(app)
localauth.init_app(app)

app.register_blueprint(auth.bp)
app.register_blueprint(public.bp)
app.register_blueprint(dashboard.bp)
app.register_blueprint(accounts.bp)
app.register_blueprint(feeds.bp)
app.register_blueprint(profile.bp)
app.register_blueprint(admin.bp)
app.register_blueprint(api.api_v1, url_prefix="/api/v1")


def run_migrations():
    """Create tables and apply the schema migrations (docker-entrypoint.sh, before web and worker start)."""
    migrations.run_migrations(app)


if __name__ == "__main__":
    # Dev server: run the one-shot startup work inline before serving.
    run_migrations()
    migrations.resanitize_pending(app)
    app.run(debug=False)
