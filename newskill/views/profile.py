"""Profile (self-service): overview, groups, appearance, language, API token, notifications, feed reader."""
import json
import logging
import secrets

from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request, url_for
from flask_babel import gettext as _, force_locale

from newskill import localauth
from newskill.config import LANGUAGES
from newskill.extensions import db, limiter
from newskill.i18n import _select_locale
from newskill.models import READER_URL_PLACEHOLDER, hash_token
from newskill.notifications import _notify_prefs, _send_apprise_test, _user_notify_choices
from newskill.permissions import login_required, _visible_feeds_query
from newskill.queries import _bulk_feed_stats
from newskill.settings import get_setting

log = logging.getLogger("app")

bp = Blueprint("profile", __name__)

@bp.route("/profile")
@login_required
def profile():
    feeds = _visible_feeds_query(g.user).all()
    active_feeds   = sum(1 for f in feeds if f.is_active)
    counts = _bulk_feed_stats([f.id for f in feeds])[0]
    total_articles = sum(counts.values())
    return render_template("profile/index.html",
        feed_count=len(feeds), active_feeds=active_feeds, total_articles=total_articles)

@bp.route("/profile/password", methods=["POST"])
@limiter.limit("10 per minute")
@login_required
def profile_password():
    """Local accounts only. Signs out all other devices."""
    if not g.user.is_local:
        abort(404)
    password = request.form.get("password", "")
    if not localauth.check_password(g.user, request.form.get("current_password", "")):
        log.warning(f"{g.user.handle}: password change with a wrong current password")
        error = _("The current password is wrong.")
    else:
        error = localauth.password_error(password, request.form.get("password_repeat", ""), g.user.username)
    if error:
        flash(error, "error")
    else:
        localauth.set_password(g.user, password)
        db.session.commit()
        localauth.start_session(g.user)
        log.info(f"{g.user.handle}: password changed")
        flash(_("Password changed. Other devices are signed out."), "success")
    return redirect(url_for("profile.profile"))

@bp.route("/profile/groups")
@login_required
def profile_groups():
    memberships = sorted(g.user.memberships, key=lambda m: m.group.display_name.lower())
    return render_template("profile/groups.html", memberships=memberships)

@bp.route("/profile/appearance")
@login_required
def profile_appearance():
    return render_template("profile/appearance.html")

@bp.route("/profile/api")
@login_required
def profile_api():
    api_token_preview = ("•" * 12 + (g.user.api_token_hint or "")) if g.user.api_token else None
    return render_template("profile/api.html", api_token_preview=api_token_preview)

@bp.route("/profile/notifications")
@login_required
def profile_notifications():
    return render_template("profile/notifications.html", notify_choices=_user_notify_choices(g.user))

@bp.route("/profile/notify-events", methods=["POST"])
@login_required
def profile_notify_events():
    """Saves only the events that were offered on the page; other choices stay."""
    prefs = _notify_prefs(g.user)
    for key, *_rest in _user_notify_choices(g.user):
        prefs[key] = bool(request.form.get(f"notify_{key}"))
    g.user.notify_prefs = json.dumps(prefs)
    db.session.commit()
    flash(_("Notifications saved."), "success")
    return redirect(url_for("profile.profile_notifications"))

def _reader_url_error(url):
    """Checks the subscribe link from Profile › Feed reader; empty is allowed (no button).
    Only http(s), so that a javascript: bookmarklet never ends up as a link in the browser."""
    if not url:
        return None
    if not url.lower().startswith(("http://", "https://")):
        return _("The link has to start with http:// or https://. A bookmarklet with javascript: does not work directly, only the link inside it.")
    if READER_URL_PLACEHOLDER not in url:
        return _("The link lacks %(placeholder)s where the feed address should go.", placeholder=READER_URL_PLACEHOLDER)
    if len(url) > 1024 or any(c.isspace() for c in url):
        return _("The link is too long or contains spaces.")
    return None

@bp.route("/profile/reader", methods=["GET", "POST"])
@login_required
def profile_reader():
    name = g.user.reader_name or ""
    url  = g.user.reader_url or ""
    if request.method == "POST":
        name = request.form.get("reader_name", "").strip()[:64]
        url  = request.form.get("reader_url", "").strip()
        error = _reader_url_error(url)
        if error:
            flash(error, "error")
            return render_template("profile/reader.html", reader_name=name, reader_url=url), 400
        g.user.reader_name, g.user.reader_url = name, url
        db.session.commit()
        flash(_("Feed reader saved.") if url else _("Feed reader removed."), "success")
        return redirect(url_for("profile.profile_reader"))
    return render_template("profile/reader.html", reader_name=name, reader_url=url)

@bp.route("/profile/api-token/generate", methods=["POST"])
@login_required
def profile_api_token_generate():
    token = secrets.token_urlsafe(32)
    g.user.api_token      = hash_token(token)
    g.user.api_token_hint = token[-8:]
    db.session.commit()
    return jsonify({"token": token})

@bp.route("/profile/language", methods=["POST"])
@login_required
def profile_language():
    lang = request.form.get("language", "")
    if lang and lang not in LANGUAGES:
        abort(400)
    g.user.language = lang          # empty = follow the browser
    db.session.commit()
    with force_locale(lang or _select_locale()):
        flash(_("Language saved."), "success")
    return redirect(url_for("profile.profile_appearance"))

@bp.route("/profile/theme", methods=["POST"])
@login_required
def profile_theme():
    import json as _json
    data = request.get_json(silent=True) or {}
    theme = data.get("theme", "")
    valid = {"", "theme-green-light", "theme-nord", "theme-dracula", "theme-solarized", "theme-catppuccin"}
    if theme not in valid:
        return {"ok": False}, 400
    g.user.theme = theme
    db.session.commit()
    return {"ok": True}

@bp.route("/profile/apprise-tag", methods=["POST"])
@login_required
def profile_apprise_tag():
    g.user.apprise_tag = request.form.get("apprise_tag", "").strip()[:128]
    db.session.commit()
    flash(_("Apprise tag saved."), "success")
    return redirect(url_for("profile.profile_notifications"))

@bp.route("/profile/apprise-tag/test", methods=["POST"])
@login_required
def profile_apprise_tag_test():
    g.user.apprise_tag = request.form.get("apprise_tag", "").strip()[:128]
    db.session.commit()
    tag = g.user.apprise_tag
    url = get_setting("notify_apprise_url", "").strip()
    if not tag:
        flash(_("Tag saved (empty). Enter a tag first to be able to test."), "error")
    elif not url:
        flash(_("Tag saved. The admin has not configured an Apprise URL yet."), "error")
    else:
        try:
            _send_apprise_test(url, tag)
            flash(_("Tag saved. Test message sent to tag '%(tag)s'.", tag=tag), "success")
        except Exception as e:
            flash(_("Tag saved. Test message failed: %(error)s", error=e), "error")
    return redirect(url_for("profile.profile_notifications"))
