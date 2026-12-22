"""REST API v1 (/api/v1): bearer token per user, JSON only. Spec: static/openapi.yaml."""
import logging
from datetime import datetime, timezone
from functools import wraps

from flask import Blueprint, g, jsonify, request
from flask_babel import gettext as _

from newskill.config import BASE_URL
from newskill.extensions import csrf, db, limiter
from newskill.i18n import plural
from newskill.localauth import may_sign_in
from newskill.models import Article, Feed, Group, User, hash_token
from newskill.permissions import (_feed_perms, _membership, _pause_feed, _queue_fetch, _reactivate_errored_feeds,
                                  _resume_feed, _visible_feeds_query, feed_status)
from newskill.queries import _bulk_feed_stats

log = logging.getLogger("app")

api_v1 = Blueprint("api_v1", __name__)
csrf.exempt(api_v1)                       # bearer auth only, no session cookies
limiter.limit("60 per minute")(api_v1)

def _bearer_user():
    scheme, _sep, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer":     # scheme is case-insensitive per RFC 7235
        return None
    token = token.strip()
    if not token:
        return None
    user = User.query.filter_by(api_token=hash_token(token), is_active=True).first()
    return user if user is not None and may_sign_in(user) else None

def _api_error(status, message):
    return jsonify({"error": message}), status

def api_auth_required(f):
    @wraps(f)
    def decorated(*a, **kw):
        g.api_user = _bearer_user()
        if not g.api_user:
            return _api_error(401, "Unauthorized")
        return f(*a, **kw)
    return decorated

def _iso(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

def _api_feed(f, counts, last_dates):
    paused_reason = None
    if not f.is_active:
        paused_reason = "errors" if feed_status(f) == "paused_errors" else "manual"
    return {
        "id":              f.feed_uuid,
        "title":           f.title,
        "description":     f.description,
        "category":        f.category,
        "group":           {"id": f.group.group_uuid, "name": f.group.display_name} if f.group else None,
        "rss_url":         f.public_url,
        "image_url":       f.image_url,
        "paused":          not f.is_active,
        "paused_reason":   paused_reason,
        "last_fetched":    _iso(f.last_fetched),
        "last_attempt":    _iso(f.last_attempt),
        "last_error":      f.error_text,
        "error_count":     f.error_count or 0,
        "article_count":   counts.get(f.id, 0),
        "last_article_at": _iso(last_dates.get(f.id)),
        "native_feeds":    f.native_feed_list,
    }

def _api_feed_single(f):
    counts, last_dates = _bulk_feed_stats([f.id])
    return jsonify(_api_feed(f, counts, last_dates))

def _api_user_feed(feed_id, perm="view"):
    """(feed, error response). Invisible feeds yield 404, missing permissions 403."""
    feed = Feed.query.filter_by(feed_uuid=feed_id).first()
    if not feed or not _feed_perms(g.api_user, feed)["view"]:
        return None, _api_error(404, _("Feed not found"))
    if not _feed_perms(g.api_user, feed)[perm]:
        return None, _api_error(403, _("No permission for this feed"))
    return feed, None

@api_v1.route("/feeds")
@api_auth_required
def api_v1_feeds():
    status = request.args.get("status", "all")
    q = _visible_feeds_query(g.api_user)
    if status == "active":
        q = q.filter_by(is_active=True)
    elif status == "paused":
        q = q.filter_by(is_active=False)
    elif status != "all":
        return _api_error(400, _("status must be active, paused or all"))
    group = request.args.get("group")
    if group == "private":
        q = q.filter(Feed.group_id.is_(None))
    elif group:
        grp = Group.query.filter_by(group_uuid=group).first()
        if not grp or not _membership(g.api_user, grp.id):
            return _api_error(404, _("Group not found"))
        q = q.filter(Feed.group_id == grp.id)
    feeds = q.order_by(db.func.lower(Feed.title)).all()
    counts, last_dates = _bulk_feed_stats([f.id for f in feeds])
    return jsonify([_api_feed(f, counts, last_dates) for f in feeds])

@api_v1.route("/feeds/<feed_id>")
@api_auth_required
def api_v1_feed(feed_id):
    feed, err = _api_user_feed(feed_id)
    if err:
        return err
    return _api_feed_single(feed)

@api_v1.route("/feeds/<feed_id>/pause", methods=["POST"])
@api_auth_required
def api_v1_feed_pause(feed_id):
    feed, err = _api_user_feed(feed_id, "edit")
    if err:
        return err
    if feed.is_active:
        _pause_feed(feed)
        db.session.commit()
        log.info(f"{g.api_user.handle} (API): feed '{feed.title}' paused")
    return _api_feed_single(feed)

@api_v1.route("/feeds/<feed_id>/resume", methods=["POST"])
@api_auth_required
def api_v1_feed_resume(feed_id):
    feed, err = _api_user_feed(feed_id, "edit")
    if err:
        return err
    if not feed.is_active:
        if not _resume_feed(feed):
            return _api_error(409, _("The feed has no mailbox"))
        db.session.commit()
        log.info(f"{g.api_user.handle} (API): feed '{feed.title}' activated")
    return _api_feed_single(feed)

@api_v1.route("/feeds/<feed_id>/fetch", methods=["POST"])
@limiter.limit("10 per minute")
@api_auth_required
def api_v1_feed_fetch(feed_id):
    feed, err = _api_user_feed(feed_id, "fetch")
    if err:
        return err
    if not feed.is_active:
        return _api_error(409, _("The feed is paused"))
    # Do not fetch synchronously: IMAP can take longer than the gunicorn timeout.
    _queue_fetch(feed)
    db.session.commit()
    log.info(f"{g.api_user.handle} (API): fetch requested for feed '{feed.title}'")
    return jsonify({"queued": True, "feed_id": feed.feed_uuid}), 202

@api_v1.route("/feeds/fetch", methods=["POST"])
@limiter.limit("5 per minute")
@api_auth_required
def api_v1_feeds_fetch():
    feeds = _visible_feeds_query(g.api_user).filter_by(is_active=True).all()
    for f in feeds:
        _queue_fetch(f)
    db.session.commit()
    log.info(f"{g.api_user.handle} (API): fetch requested for {plural(len(feeds), 'feed', 'feeds')}")
    return jsonify({"queued": len(feeds), "feed_ids": [f.feed_uuid for f in feeds]}), 202

@api_v1.route("/feeds/reactivate", methods=["POST"])
@api_auth_required
def api_v1_feeds_reactivate():
    feeds = _reactivate_errored_feeds(g.api_user)
    return jsonify({"reactivated": len(feeds), "feed_ids": [f.feed_uuid for f in feeds]})

def _parse_iso(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)   # DB stores naive UTC

@api_v1.route("/feeds/<feed_id>/articles")
@api_auth_required
def api_v1_feed_articles(feed_id):
    feed, err = _api_user_feed(feed_id)
    if err:
        return err
    try:
        limit = int(request.args.get("limit", 20))
    except ValueError:
        return _api_error(400, _("limit must be a number"))
    if not 1 <= limit <= 100:
        return _api_error(400, _("limit must be between 1 and 100"))
    q = Article.query.filter_by(feed_id=feed.id)
    if request.args.get("since"):
        try:
            q = q.filter(Article.received_at > _parse_iso(request.args["since"]))
        except ValueError:
            return _api_error(400, _("since must be an ISO 8601 timestamp"))
    with_body = request.args.get("body", "").lower() in ("1", "true")
    articles = q.order_by(Article.received_at.desc()).limit(limit).all()
    result = []
    for a in articles:
        item = {
            "id":          a.article_hash,
            "subject":     a.subject,
            "sender":      a.sender,
            "received_at": _iso(a.received_at),
            "url":         f"{BASE_URL}/{feed.feed_uuid}/{a.article_hash}.html",
        }
        if with_body:
            item["body_html"] = a.body_html
        result.append(item)
    return jsonify(result)

@api_v1.route("/me")
@api_auth_required
def api_v1_me():
    u = g.api_user
    feeds = _visible_feeds_query(u).all()
    counts = _bulk_feed_stats([f.id for f in feeds])[0]
    return jsonify({
        "id":       u.user_uuid,
        "email":    u.email,
        "name":     u.name,
        "is_admin": bool(u.is_admin),
        "opml_url": f"{BASE_URL}/feeds/{u.user_uuid}/feeds.opml",
        "feeds": {
            "total":         len(feeds),
            "active":        sum(1 for f in feeds if f.is_active),
            "paused":        sum(1 for f in feeds if not f.is_active),
            "paused_errors": sum(1 for f in feeds if feed_status(f) == "paused_errors"),
        },
        "article_count": sum(counts.values()),
    })
