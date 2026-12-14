"""Pages and files without login: start page, RSS, OPML, article reader, branding, health, API docs."""
from flask import Blueprint, abort, g, jsonify, redirect, render_template, request, send_from_directory, url_for
from flask_babel import gettext as _, force_locale

from newskill import config
from newskill.config import APP_NAME, BRANDING_DIR, UPLOADS_DIR
from newskill.extensions import csrf
from newskill.i18n import default_language
from newskill.models import Article, Feed, Group, User
from newskill.rss import _feed_is_public, _opml, _opml_feeds, _rss_response
from newskill.settings import get_setting

bp = Blueprint("public", __name__)

# ---------------------------------------------------------------------------
# Branding assets (served from BRANDING_DIR)
# ---------------------------------------------------------------------------

@bp.route("/static/branding/<path:filename>")
@csrf.exempt
def branding(filename):
    return send_from_directory(BRANDING_DIR, filename)

@bp.route("/feed-images/<path:filename>")
@csrf.exempt
def feed_image(filename):
    return send_from_directory(UPLOADS_DIR, filename)

# ---------------------------------------------------------------------------
# Public routes
# ---------------------------------------------------------------------------

@bp.route("/health")
@csrf.exempt
def health():
    return jsonify({"status": "ok", "version": config.APP_VERSION})

@bp.route("/manifest.json")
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

@bp.route("/")
def index():
    if g.user:
        return redirect(url_for("dashboard.dashboard"))
    return render_template("index.html")

@bp.route("/feeds/<user_uuid>/<feed_uuid>.xml")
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

@bp.route("/feeds/g/<group_uuid>/<feed_uuid>.xml")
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

@bp.route("/<feed_uuid>/<article_hash>.html")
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

@bp.route("/feeds/g/<group_uuid>/feeds.opml")
def public_group_opml(group_uuid):
    grp = Group.query.filter_by(group_uuid=group_uuid).first_or_404()
    feeds = Feed.query.filter_by(group_id=grp.id, is_active=True).all()
    return _opml(feeds, title=f"{grp.display_name} – {APP_NAME}")

@bp.route("/feeds/<user_uuid>/feeds.opml")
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


@bp.route("/api/docs")
def api_docs():
    return render_template("api_docs.html")
