"""Admin area: users, groups, all feeds, settings."""
import logging
import os

from flask import Blueprint, abort, flash, g, jsonify, make_response, redirect, render_template, request, url_for
from flask_babel import gettext as _, ngettext, lazy_gettext as _l

from newskill import config, localauth, suggestions
from newskill.config import APP_NAME, BRANDING_DIR, LANGUAGES
from newskill.extensions import db
from newskill.i18n import default_language, plural
from newskill.models import Article, Feed, Group, GroupMember, User
from newskill.notifications import _NOTIFY_EVENTS, _send_apprise_test, notify_event_enabled
from newskill.permissions import (account_can, admin_required, _assignable_groups, _delete_user, _membership, _pause_feed,
                                  _resume_feed, _set_groups)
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
                           orphaned_groups=sum(1 for grp in groups if grp.is_orphaned),
)

@bp.route("/admin/users")
@admin_required
def admin_users():
    return render_template("admin/users.html", users=User.query.order_by(User.created_at.desc()).all(),
                           local_enabled=localauth.local_enabled())

@bp.route("/admin/users/<int:uid>")
@admin_required
def admin_user_detail(uid):
    u = User.query.get_or_404(uid)
    counts = _bulk_feed_stats([f.id for f in u.feeds])[0]
    for f in u.feeds:
        f._article_count = counts.get(f.id, 0)
    total_articles = sum(counts.values())
    return render_template("admin/user_detail.html", u=u, total_articles=total_articles,
                           groups=_assignable_groups(u) if u.is_local else [])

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
    flash(_("User %(email)s deleted.", email=u.handle), "info")
    return redirect(url_for("admin.admin_users"))

@bp.route("/admin/users/<int:uid>/revoke-api-token", methods=["POST"])
@admin_required
def admin_user_revoke_api_token(uid):
    u = User.query.get_or_404(uid)
    u.api_token = None
    u.api_token_hint = None
    db.session.commit()
    log.info(f"{g.user.handle}: API token of {u.handle} reset")
    flash(_("API token of %(email)s reset. A new one has to be created in the profile.", email=u.handle), "success")
    return redirect(url_for("admin.admin_user_detail", uid=uid))

# ---------------------------------------------------------------------------
# Admin – local accounts
# ---------------------------------------------------------------------------

def _local_account_form(form):
    """Fields shared by the invitation and the user page: (name, email, group ids, admin)."""
    return (form.get("name", "").strip()[:256], form.get("email", "").strip()[:256],
            set(form.getlist("groups", type=int)), bool(form.get("is_admin")))

def _show_once(**kwargs):
    """Page with a link or password that is only stored as a hash and cannot be shown again."""
    response = make_response(render_template("admin/user_secret.html", **kwargs))
    response.headers["Cache-Control"] = "no-store"
    return response

def _show_invite(user, days=localauth.INVITE_DAYS_DEFAULT):
    token = localauth.new_invite(user, days)
    db.session.commit()
    log.info(f"{g.user.handle}: invitation for {user.handle} created, valid for {plural(days, 'day', 'days')}")
    return _show_once(u=user, kind="invite", value=f"{config.BASE_URL}{url_for('auth.auth_invite', token=token)}")

def _local_user_or_404(uid):
    u = User.query.get_or_404(uid)
    if not u.is_local:
        abort(404)
    return u

def _not_possible(u):
    """The page was out of date, e.g. the invitation was accepted in the meantime."""
    flash(_("That is not possible for this account right now."), "error")
    return redirect(url_for("admin.admin_user_detail", uid=u.id))

@bp.route("/admin/users/invite", methods=["GET", "POST"])
@admin_required
def admin_user_invite():
    if not localauth.local_enabled():
        flash(_("Local accounts are switched off (Admin › Security)."), "error")
        return redirect(url_for("admin.admin_users"))
    name, email, group_ids, is_admin = _local_account_form(request.form)
    days = request.form.get("days", localauth.INVITE_DAYS_DEFAULT, type=int)
    if days not in localauth.INVITE_DAYS:
        days = localauth.INVITE_DAYS_DEFAULT
    if request.method == "POST":
        if name:
            user = localauth.new_local_user(name, email, is_admin)
            db.session.add(user)
            db.session.flush()
            _set_groups(user, group_ids)
            return _show_invite(user, days)
        flash(_("Please enter a name."), "error")
    return render_template("admin/user_invite.html", groups=_assignable_groups(), group_ids=group_ids, name=name,
                           email=email, is_admin=is_admin, days=days, day_choices=localauth.INVITE_DAYS)

@bp.route("/admin/users/<int:uid>/invite-link", methods=["POST"])
@admin_required
def admin_user_invite_link(uid):
    """New link for an open invitation; the old one stops working."""
    u = _local_user_or_404(uid)
    if not account_can(u)["invite_link"]:
        return _not_possible(u)
    return _show_invite(u)

@bp.route("/admin/users/<int:uid>/one-time-password", methods=["POST"])
@admin_required
def admin_user_one_time_password(uid):
    u = _local_user_or_404(uid)
    if not account_can(u)["one_time_password"]:
        return _not_possible(u)
    code = localauth.set_one_time_password(u)
    db.session.commit()
    log.info(f"{g.user.handle}: one-time password set for {u.handle}")
    return _show_once(u=u, kind="password", value=code, hours=localauth.ONE_TIME_HOURS)

@bp.route("/admin/users/<int:uid>/account", methods=["POST"])
@admin_required
def admin_user_account(uid):
    """Name, email, groups and admin rights of a local account (for OIDC accounts the provider decides)."""
    u = _local_user_or_404(uid)
    name, email, group_ids, is_admin = _local_account_form(request.form)
    if not name:
        flash(_("Please enter a name."), "error")
    elif u.id == g.user.id and not is_admin:
        flash(_("You cannot remove your own admin rights."), "error")
    else:
        u.name, u.email = name, email
        if u.is_admin != is_admin:
            log.info(f"{g.user.handle}: admin rights of {u.handle} {'granted' if is_admin else 'removed'}")
        u.is_admin = is_admin
        _set_groups(u, group_ids)
        db.session.commit()
        flash(_("Account saved."), "success")
    return redirect(url_for("admin.admin_user_detail", uid=uid))

# ---------------------------------------------------------------------------
# Admin – groups
# ---------------------------------------------------------------------------

@bp.route("/admin/groups")
@admin_required
def admin_groups():
    groups = Group.query.order_by(db.func.lower(Group.display_name)).all()
    return render_template("admin/groups.html", groups=groups, group_prefix=config.OIDC_GROUP_PREFIX,
                           oidc_enabled=localauth.oidc_enabled())

@bp.route("/admin/groups/create", methods=["POST"])
@admin_required
def admin_group_create():
    name = request.form.get("name", "").strip()[:256]
    taken = {n.casefold() for grp in Group.query.all() for n in (grp.name, grp.display_name)}
    if not name:
        flash(_("Please enter a name."), "error")
    elif name.casefold() in taken:
        flash(_("There is already a group named %(name)s.", name=name), "error")
    else:
        db.session.add(Group(name=name, display_name=name, is_local=True))
        db.session.commit()
        log.info(f"{g.user.handle}: group '{name}' created")
        flash(_("Group %(name)s created. You assign local accounts on the user's page.", name=name), "success")
    return redirect(url_for("admin.admin_groups"))

@bp.route("/admin/groups/<int:gid>/delete", methods=["POST"])
@admin_required
def admin_group_delete(gid):
    """Only groups created here and not in use, e.g. after a typo."""
    grp = Group.query.get_or_404(gid)
    if not grp.is_deletable:
        flash(_("Only empty groups created here can be deleted."), "error")
        return redirect(url_for("admin.admin_group_detail", gid=gid))
    db.session.delete(grp)
    db.session.commit()
    log.info(f"{g.user.handle}: group '{grp.name}' deleted")
    flash(_("Group %(name)s deleted.", name=grp.display_name), "info")
    return redirect(url_for("admin.admin_groups"))

@bp.route("/admin/groups/<int:gid>")
@admin_required
def admin_group_detail(gid):
    grp = Group.query.get_or_404(gid)
    members = sorted(grp.members, key=lambda m: (not m.is_manager, m.user.label.lower()))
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
    log.info(f"{g.user.handle}: orphaned group '{grp.name}' → '{target.name}': "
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
    log.info(f"{g.user.handle}: {m.user.handle} in group '{m.group.name}' is now {role}")
    return jsonify({"role": role})

@bp.route("/admin/groups/<int:gid>/toggle-hidden", methods=["POST"])
@admin_required
def admin_group_toggle_hidden(gid):
    grp = Group.query.get_or_404(gid)
    grp.hidden = not grp.hidden
    db.session.commit()
    log.info(f"{g.user.handle}: group '{grp.name}' {'hidden' if grp.hidden else 'shown'}")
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
    suggestions.delete_feed(feed)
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
        if not localauth.save_login_methods(local=bool(form.get("login_local")), oidc=bool(form.get("login_oidc"))):
            return _("Not saved: afterwards no admin could sign in any more.")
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
        error = _save_admin_settings(section, request.form, request.files)
        if error:
            db.session.rollback()
            flash(error, "error")
        else:
            db.session.commit()
            flash(_("Settings saved."), "success")
        return redirect(url_for("admin.admin_settings", section=section))

    return render_template("admin/settings.html",
        section                   = section,
        section_title             = _SETTINGS_SECTIONS[section],
        site_title_val            = get_setting("site_title",            APP_NAME),
        footer_text_val           = get_setting("footer_text",           APP_NAME),
        max_rss_articles_val      = get_setting("max_rss_articles",      "50"),
        login_local               = localauth.local_enabled(),
        login_oidc                = localauth.oidc_enabled(),
        login_fixed               = localauth.fixed_methods(),
        oidc_configured           = config.OIDC_CONFIGURED,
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
