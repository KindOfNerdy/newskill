"""Admin area: users, groups, all feeds, settings."""
import logging
import os

from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request, url_for
from flask_babel import gettext as _, ngettext, lazy_gettext as _l

from newskill import config
from newskill.config import APP_NAME, BRANDING_DIR, LANGUAGES
from newskill.extensions import db
from newskill.i18n import default_language, plural
from newskill.models import Article, Feed, Group, GroupMember, User
from newskill.notifications import _NOTIFY_EVENTS, _send_apprise_test, notify_event_enabled
from newskill.permissions import admin_required, _delete_user, _membership, _pause_feed, _resume_feed
from newskill.queries import _bulk_feed_stats
from newskill.settings import get_setting, set_setting

log = logging.getLogger("app")

bp = Blueprint("admin", __name__)

# ---------------------------------------------------------------------------
# Admin – users & feeds
# ---------------------------------------------------------------------------

@bp.route("/admin")
@admin_required
def admin_index():
    users = User.query.order_by(User.created_at.desc()).all()
    groups = Group.query.all()
    return render_template("admin/index.html", users=users,
                           total_feeds=Feed.query.count(),
                           total_articles=Article.query.count(),
                           total_groups=len(groups),
                           orphaned_groups=sum(1 for grp in groups if not grp.members),
)

@bp.route("/admin/users")
@admin_required
def admin_users():
    return render_template("admin/users.html", users=User.query.order_by(User.created_at.desc()).all())

@bp.route("/admin/users/<int:uid>")
@admin_required
def admin_user_detail(uid):
    u = User.query.get_or_404(uid)
    counts = _bulk_feed_stats([f.id for f in u.feeds])[0]
    for f in u.feeds:
        f._article_count = counts.get(f.id, 0)
    total_articles = sum(counts.values())
    return render_template("admin/user_detail.html", u=u, total_articles=total_articles)

@bp.route("/admin/users/<int:uid>/note", methods=["POST"])
@admin_required
def admin_user_note(uid):
    u = User.query.get_or_404(uid)
    u.note = request.form.get("note", "")[:500]
    db.session.commit()
    flash(_("Note saved."), "success")
    return redirect(url_for("admin.admin_user_detail", uid=uid))

@bp.route("/admin/users/<int:uid>/apprise-tag", methods=["POST"])
@admin_required
def admin_user_apprise_tag(uid):
    u = User.query.get_or_404(uid)
    u.apprise_tag = request.form.get("apprise_tag", "").strip()[:128]
    db.session.commit()
    flash(_("Apprise tag saved."), "success")
    return redirect(url_for("admin.admin_user_detail", uid=uid))

@bp.route("/admin/users/<int:uid>/toggle-feeds", methods=["POST"])
@admin_required
def admin_user_toggle_feeds(uid):
    u = User.query.get_or_404(uid)
    any_active = any(f.is_active for f in u.feeds)
    for f in u.feeds:
        if any_active:
            _pause_feed(f)
        else:
            _resume_feed(f)
    db.session.commit()
    return jsonify({"active": not any_active})

@bp.route("/admin/users/<int:uid>/toggle-active", methods=["POST"])
@admin_required
def admin_user_toggle_active(uid):
    if uid == g.user.id:
        return jsonify({"error": _("You cannot disable your own account")}), 400
    u = User.query.get_or_404(uid)
    u.is_active = not u.is_active
    db.session.commit()
    return jsonify({"active": u.is_active})

@bp.route("/admin/users/<int:uid>/delete", methods=["POST"])
@admin_required
def admin_user_delete(uid):
    if uid == g.user.id:
        flash(_("You cannot delete yourself."), "error")
        return redirect(url_for("admin.admin_users"))
    u = User.query.get_or_404(uid)
    _delete_user(u)
    db.session.commit()
    flash(_("User %(email)s deleted.", email=u.email), "info")
    return redirect(url_for("admin.admin_users"))

@bp.route("/admin/users/<int:uid>/revoke-api-token", methods=["POST"])
@admin_required
def admin_user_revoke_api_token(uid):
    u = User.query.get_or_404(uid)
    u.api_token = None
    u.api_token_hint = None
    db.session.commit()
    log.info(f"{g.user.email}: API token of {u.email} reset")
    flash(_("API token of %(email)s reset. A new one has to be created in the profile.", email=u.email), "success")
    return redirect(url_for("admin.admin_user_detail", uid=uid))

# ---------------------------------------------------------------------------
# Admin – groups
# ---------------------------------------------------------------------------

@bp.route("/admin/groups")
@admin_required
def admin_groups():
    groups = Group.query.order_by(db.func.lower(Group.display_name)).all()
    return render_template("admin/groups.html", groups=groups, group_prefix=config.OIDC_GROUP_PREFIX)

@bp.route("/admin/groups/<int:gid>")
@admin_required
def admin_group_detail(gid):
    grp = Group.query.get_or_404(gid)
    members = sorted(grp.members, key=lambda m: (not m.is_manager, (m.user.name or m.user.email).lower()))
    targets = Group.query.filter(Group.id != grp.id).order_by(db.func.lower(Group.display_name)).all()
    return render_template("admin/group_detail.html", grp=grp, members=members, targets=targets,
                           feeds=sorted(grp.feeds, key=lambda f: f.title.lower()),
                           accounts=sorted(grp.mail_accounts, key=lambda a: a.name.lower()))

@bp.route("/admin/groups/<int:gid>/reassign", methods=["POST"])
@admin_required
def admin_group_reassign(gid):
    """Assign the feeds and group mailboxes of an orphaned group (e.g. renamed in the login provider) to another
    group. Shared feeds from private mailboxes stay shared only if the owner
    is in the target group – otherwise they become private."""
    grp = Group.query.get_or_404(gid)
    if grp.members:
        flash(_("Only orphaned groups (without members) can be reassigned."), "error")
        return redirect(url_for("admin.admin_group_detail", gid=gid))
    target = db.session.get(Group, request.form.get("target_id", type=int) or 0)
    if not target or target.id == grp.id:
        abort(400)
    accounts, feeds, private = list(grp.mail_accounts), list(grp.feeds), 0
    for a in accounts:
        a.group_id = target.id
    for f in feeds:
        owner = db.session.get(User, f.account_owner_id) if f.account_owner_id else None
        if owner and not _membership(owner, target.id):
            f.group_id = None
            private += 1
        else:
            f.group_id = target.id
    db.session.commit()
    log.info(f"{g.user.email}: orphaned group '{grp.name}' → '{target.name}': "
             f"{plural(len(feeds), 'feed', 'feeds')}, {plural(len(accounts), 'mailbox', 'mailboxes')}")
    feeds_text = ngettext("%(num)d feed", "%(num)d feeds", len(feeds) - private)
    mailboxes_text = ngettext("%(num)d mailbox", "%(num)d mailboxes", len(accounts))
    message = _("%(feeds)s and %(mailboxes)s handed over to %(group)s", feeds=feeds_text, mailboxes=mailboxes_text,
                group=target.display_name)
    if private:
        message += _(", %(feeds)s private again (owner not in %(group)s)",
                     feeds=ngettext("%(num)d feed", "%(num)d feeds", private), group=target.display_name)
    flash(message + ".", "success")
    return redirect(url_for("admin.admin_group_detail", gid=target.id))

@bp.route("/admin/groups/<int:gid>/members/<int:uid>/role", methods=["POST"])
@admin_required
def admin_group_set_role(gid, uid):
    m = GroupMember.query.filter_by(group_id=gid, user_id=uid).first_or_404()
    role = (request.get_json(silent=True) or request.form).get("role")
    if role not in ("manager", "user"):
        return jsonify({"error": _("role must be manager or user")}), 400
    if m.user.is_admin:
        return jsonify({"error": _("Admins automatically have all rights in every group")}), 400
    m.is_manager = role == "manager"
    db.session.commit()
    log.info(f"{g.user.email}: {m.user.email} in group '{m.group.name}' is now {role}")
    return jsonify({"role": role})

@bp.route("/admin/groups/<int:gid>/toggle-hidden", methods=["POST"])
@admin_required
def admin_group_toggle_hidden(gid):
    grp = Group.query.get_or_404(gid)
    grp.hidden = not grp.hidden
    db.session.commit()
    log.info(f"{g.user.email}: group '{grp.name}' {'hidden' if grp.hidden else 'shown'}")
    return jsonify({"hidden": grp.hidden})

@bp.route("/admin/feeds")
@admin_required
def admin_feeds():
    return render_template("admin/feeds.html",
                           feeds=Feed.query.order_by(db.func.lower(Feed.title)).all())

@bp.route("/admin/feeds/<int:fid>/delete", methods=["POST"])
@admin_required
def admin_feed_delete(fid):
    feed = Feed.query.get_or_404(fid)
    db.session.delete(feed)
    db.session.commit()
    flash(_("Feed deleted."), "info")
    return redirect(url_for("admin.admin_feeds"))

# ---------------------------------------------------------------------------
# Admin – settings
# ---------------------------------------------------------------------------

_ALLOWED_IMG = {"png", "jpg", "jpeg", "gif", "ico", "webp"}

def _allowed_img(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in _ALLOWED_IMG


# Fields per settings section; each page saves only its own fields,
# so that e.g. checkboxes of other sections do not fall back to "off".
_SETTINGS_SECTIONS = {
    "general":       _l("General"),
    "feeds":         _l("Feeds & RSS"),
    "security":      _l("Security"),
    "notifications": _l("Notifications"),
}

def _save_admin_settings(section, form, files):
    """Saves the fields of one section. No commit() of its own – the caller commits
    (the test route needs the values before sending the test, both in one transaction)."""
    if section == "general":
        set_setting("site_title",    form.get("site_title",    APP_NAME).strip())
        set_setting("footer_text",   form.get("footer_text",   APP_NAME).strip())
        set_setting("default_theme", form.get("default_theme", "").strip())
        if form.get("default_language") in LANGUAGES:
            set_setting("default_language", form["default_language"])
        os.makedirs(BRANDING_DIR, exist_ok=True)
        for field, fname in [("logo", "Logo.png"), ("favicon", "favicon.png")]:
            path = os.path.join(BRANDING_DIR, fname)
            f = files.get(field)
            if f and f.filename and _allowed_img(f.filename):
                f.save(path)
            elif form.get(f"remove_{field}") and os.path.exists(path):   # back to the bundled logo/favicon
                os.remove(path)
    elif section == "feeds":
        set_setting("max_rss_articles",      form.get("max_rss_articles",      "50").strip())
        set_setting("max_articles_per_feed", form.get("max_articles_per_feed", "0").strip())
        set_setting("max_feed_errors",       form.get("max_feed_errors",       "5").strip())
    elif section == "security":
        set_setting("session_lifetime", form.get("session_lifetime", "480").strip())
    elif section == "notifications":
        set_setting("notify_apprise_url",             form.get("notify_apprise_url", "").strip())
        set_setting("notify_admin_tag",               form.get("notify_admin_tag", "admin").strip() or "admin")
        set_setting("notify_mass_disable_threshold",  form.get("notify_mass_disable_threshold", "3").strip())
        for event in _NOTIFY_EVENTS:
            set_setting(f"notify_event_{event}", "1" if form.get(f"notify_event_{event}") else "0")

@bp.route("/admin/settings/test-notification", methods=["POST"])
@admin_required
def admin_test_notification():
    _save_admin_settings("notifications", request.form, request.files)
    db.session.commit()
    url = get_setting("notify_apprise_url", "").strip()
    tag = get_setting("notify_admin_tag", "admin").strip() or "admin"
    if not url:
        flash(_("Settings saved. Enter an Apprise URL first to be able to test."), "error")
    else:
        try:
            _send_apprise_test(url, tag)
            flash(_("Settings saved. Test message sent to tag '%(tag)s'.", tag=tag), "success")
        except Exception as e:
            flash(_("Settings saved. Test message failed: %(error)s", error=e), "error")
    return redirect(url_for("admin.admin_settings", section="notifications"))

@bp.route("/admin/settings")
@admin_required
def admin_settings_index():
    return redirect(url_for("admin.admin_settings", section="general"))

@bp.route("/admin/settings/<section>", methods=["GET", "POST"])
@admin_required
def admin_settings(section):
    if section not in _SETTINGS_SECTIONS:
        abort(404)
    if request.method == "POST":
        _save_admin_settings(section, request.form, request.files)
        db.session.commit()
        flash(_("Settings saved."), "success")
        return redirect(url_for("admin.admin_settings", section=section))

    return render_template("admin/settings.html",
        section                   = section,
        section_title             = _SETTINGS_SECTIONS[section],
        site_title_val            = get_setting("site_title",            APP_NAME),
        footer_text_val           = get_setting("footer_text",           APP_NAME),
        max_rss_articles_val      = get_setting("max_rss_articles",      "50"),
        session_lifetime_val      = get_setting("session_lifetime",      "480"),
        max_articles_per_feed_val = get_setting("max_articles_per_feed", "0"),
        max_feed_errors_val       = get_setting("max_feed_errors",       "5"),
        default_theme_val         = get_setting("default_theme",         ""),
        default_language_val      = default_language(),
        notify_apprise_url_val             = get_setting("notify_apprise_url", ""),
        notify_admin_tag_val               = get_setting("notify_admin_tag", "admin"),
        notify_mass_disable_threshold_val  = get_setting("notify_mass_disable_threshold", "3"),
        notify_events             = [(e, ev["admin"], notify_event_enabled(e)) for e, ev in _NOTIFY_EVENTS.items()],
    )
