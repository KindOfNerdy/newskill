"""Who may do what: login decorators, OIDC group sync, permissions for feeds and mailboxes, feed status."""
import logging
from functools import wraps

from flask import g, request, session, redirect, url_for, abort
from flask_babel import gettext as _, ngettext, lazy_gettext as _l, force_locale
from sqlalchemy import or_, and_

from newskill import config
from newskill.config import BASE_URL
from newskill.extensions import db
from newskill.i18n import plural, user_language
from newskill.localauth import local_enabled
from newskill.models import Feed, Group, GroupMember, MailAccount
from newskill.notifications import send_notification

log = logging.getLogger("app")

# ---------------------------------------------------------------------------
# Decorators
# ---------------------------------------------------------------------------

def login_required(f):
    @wraps(f)
    def decorated(*a, **kw):
        if not g.user:
            from urllib.parse import urlparse
            _next = request.url
            if urlparse(_next).netloc != urlparse(BASE_URL).netloc:
                _next = url_for("dashboard.dashboard")
            session["next"] = _next
            return redirect(url_for("auth.auth_login"))
        if not g.user.is_active:
            abort(403)
        if g.user.must_change_password:      # signed in with a one-time password: nothing else until it is replaced
            return redirect(url_for("auth.auth_password"))
        return f(*a, **kw)
    return decorated

def admin_required(f):
    @wraps(f)
    @login_required
    def decorated(*a, **kw):
        if not g.user.is_admin:
            abort(403)
        return f(*a, **kw)
    return decorated

# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------

def _group_names_from_claim(claim_groups):
    """{claim name: display name} – filtered by OIDC_GROUP_PREFIX if set."""
    result = {}
    for name in claim_groups:
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if config.OIDC_GROUP_PREFIX:
            if not name.startswith(config.OIDC_GROUP_PREFIX) or len(name) == len(config.OIDC_GROUP_PREFIX):
                continue
            result[name] = name[len(config.OIDC_GROUP_PREFIX):]
        else:
            result[name] = name
    return result

def _join_group(user, grp):
    db.session.add(GroupMember(group_id=grp.id, user_id=user.id))
    log.info(f"{user.handle}: joined group '{grp.name}'")

def _leave_group(user, membership):
    """The manager role is lost with the membership, shared feeds become private again."""
    _unshare_owned_feeds(user, membership.group)
    _forget_rule_group(user, membership.group_id)
    db.session.delete(membership)
    log.info(f"{user.handle}: left group '{membership.group.name}'{' (was manager)' if membership.is_manager else ''}")

def _forget_rule_group(user, group_id):
    """Prefix rules must not share with a group the user left: not after rejoining without asking, and not
    with a new group either, because SQLite may give it the id of a deleted one."""
    for account in MailAccount.query.filter_by(user_id=user.id):
        if any(r.get("group_id") == group_id for r in account.plus_rules):
            account.plus_rules = [{**r, "group_id": None} if r.get("group_id") == group_id else r
                                  for r in account.plus_rules]

def account_can(user):
    """What an admin can do with a local account right now."""
    usable = user.is_local and local_enabled()
    return {
        "invite_link": usable and user.is_invited and user.is_active,
        "one_time_password": usable and not user.is_invited and user.id != g.user.id,   # own password: in the profile
    }

def _assignable_groups(user=None):
    """Groups an admin can choose for a local account: all visible ones plus those the user is already in."""
    current = {m.group_id for m in user.memberships} if user else set()
    return [grp for grp in Group.query.order_by(db.func.lower(Group.display_name)) if not grp.hidden or grp.id in current]

def _set_groups(user, group_ids):
    """Memberships of a local account as chosen by the admin. Existing ones keep their role."""
    wanted = {grp.id: grp for grp in _assignable_groups(user) if grp.id in group_ids}
    current = {m.group_id: m for m in user.memberships}
    for gid, m in current.items():
        if gid not in wanted:
            _leave_group(user, m)
    for gid, grp in wanted.items():
        if gid not in current:
            _join_group(user, grp)

def _sync_groups(user, claim_groups):
    """Syncs the user's memberships with the groups claim. New groups are
    created, removed memberships deleted (the manager role is lost with them)."""
    wanted = _group_names_from_claim(claim_groups)
    current = {m.group.name: m for m in user.memberships}
    for name, m in current.items():
        if name not in wanted:
            _leave_group(user, m)
    for name, display in wanted.items():
        if name in current:
            continue
        grp = Group.query.filter_by(name=name).first()
        if not grp:
            grp = Group(name=name, display_name=display)
            db.session.add(grp)
            db.session.flush()
            log.info(f"New group from OIDC: '{name}'")
        _join_group(user, grp)

def _notify_group_managers(grp, event_key, title, body, level="warning"):
    """title and body are callables: they are evaluated once per manager, in that manager's language."""
    for m in grp.managers:
        with force_locale(user_language(m.user)):
            send_notification(event_key, title(), body(), audience="user", level=level, user=m.user)

def _unshare_owned_feeds(user, grp):
    """Owner leaves the group: their shared feeds (from private mailboxes) become private again."""
    feeds = [f for f in Feed.query.filter_by(group_id=grp.id).all() if f.account_owner_id == user.id]
    if not feeds:
        return
    for f in feeds:
        f.group_id = None
    names = ", ".join(f.title for f in feeds)
    log.info(f"{user.handle}: {plural(len(feeds), 'shared feed', 'shared feeds')} from '{grp.name}' private again: {names}")
    _notify_group_managers(grp, "group_feed_unshared",
        title=lambda: ngettext("%(num)d feed no longer in %(group)s", "%(num)d feeds no longer in %(group)s",
                               len(feeds), group=grp.display_name),
        body=lambda: _("%(user)s is no longer in the group %(group)s. These feeds from their mailbox are no "
                       "longer shared: %(feeds)s", user=user.label, group=grp.display_name, feeds=names))

def _delete_user(u):
    """Deletes a user. Private feeds and mailboxes disappear, group feeds and group mailboxes stay.
    Shared feeds from their private mailboxes keep their articles but are paused
    and no longer have a mailbox – a manager can move them to a group mailbox."""
    orphaned = {}
    for f in Feed.query.filter(Feed.group_id.isnot(None)).all():
        if f.account_owner_id == u.id:
            f.mail_account_id = None
            f.imap_host = f.imap_user = f.imap_pass_enc = None
            _pause_feed(f)
            orphaned.setdefault(f.group_id, []).append(f)
        if f.user_id == u.id:
            f.user_id = None
    for f in Feed.query.filter_by(user_id=u.id).all():
        db.session.delete(f)
    for a in MailAccount.query.filter_by(user_id=u.id).all():
        if a.is_private:
            db.session.delete(a)
        else:
            a.user_id = None
    db.session.flush()
    db.session.delete(u)
    for gid, feeds in orphaned.items():
        grp = db.session.get(Group, gid)
        names = ", ".join(f.title for f in feeds)
        log.info(f"{u.handle} deleted: {plural(len(feeds), 'feed', 'feeds')} in '{grp.name}' paused without a mailbox: {names}")
        _notify_group_managers(grp, "group_feed_orphaned",
            title=lambda feeds=feeds, grp=grp: ngettext(
                "%(num)d feed in %(group)s without a mailbox", "%(num)d feeds in %(group)s without a mailbox",
                len(feeds), group=grp.display_name),
            body=lambda names=names: _(
                "The owner of the mailbox was deleted. The feeds keep all their articles but stay paused "
                "until they are moved to a group mailbox: %(feeds)s", feeds=names))

# ---------------------------------------------------------------------------
# Permissions for feeds and mailboxes
# ---------------------------------------------------------------------------
# Lists show where you are a member; the permissions themselves depend on the role.
# Admins have manager rights everywhere and may additionally do everything reserved for the owner.

def _membership(user, group_id):
    return next((m for m in user.memberships if m.group_id == group_id), None)

def _is_member(user, group_id):
    return bool(group_id) and (user.is_admin or _membership(user, group_id) is not None)

def _is_manager(user, group_id):
    if not group_id:
        return False
    if user.is_admin:
        return True
    m = _membership(user, group_id)
    return bool(m and m.is_manager)

def _group_filtered_feeds(user, group_filter):
    """Visible feeds, restricted to '' (all), 'private' or a group_uuid from the user's own groups.
    Returns (query, own groups sorted); a group_uuid of another group yields 404."""
    my_groups = sorted((m.group for m in user.memberships), key=lambda grp: grp.display_name.lower())
    q = _visible_feeds_query(user)
    if group_filter == 'private':
        q = q.filter(Feed.group_id.is_(None))
    elif group_filter:
        grp = next((grp for grp in my_groups if grp.group_uuid == group_filter), None)
        if not grp:
            abort(404)
        q = q.filter(Feed.group_id == grp.id)
    return q, my_groups

def _visible_feeds_query(user):
    """Own private feeds plus the feeds of all groups the user is a member of."""
    gids = [m.group_id for m in user.memberships]
    return Feed.query.filter(or_(and_(Feed.group_id.is_(None), Feed.user_id == user.id),
                                 Feed.group_id.in_(gids)))

def _feed_perms(user, feed):
    owner   = feed.account_owner_id is not None and feed.account_owner_id == user.id
    private = feed.group_id is None
    manager = _is_manager(user, feed.group_id)
    on_group_account = feed.account is not None and not feed.account.is_private
    view = (user.is_admin or (private and feed.user_id == user.id) or owner
            or _is_member(user, feed.group_id))
    return {
        "view":    view,
        "fetch":   view,
        "owner":   owner,
        "edit":    user.is_admin or owner or (private and feed.user_id == user.id) or manager,
        # Mailbox/folder: only those who may use the mailbox
        "source":  user.is_admin or owner or (private and feed.user_id == user.id)
                   or (manager and (on_group_account or feed.account_missing)),
        # Share with a group or switch the group: only the mailbox owner
        "share":   (user.is_admin or owner) and not on_group_account and not feed.account_missing,
        # Without a mailbox owner (e.g. deleted) the feed would have nobody left afterwards
        "unshare": not private and not on_group_account and feed.account_owner_id is not None
                   and (user.is_admin or owner or manager),
        # Managers may not delete feeds from other people's mailboxes
        "delete":  user.is_admin or owner or (private and feed.user_id == user.id)
                   or (manager and (on_group_account or feed.account_missing)),
    }

def _feed_or_404(fid, perm="view"):
    feed = db.session.get(Feed, fid)
    if not feed or not _feed_perms(g.user, feed)["view"]:
        abort(404)
    if not _feed_perms(g.user, feed)[perm]:
        abort(403)
    return feed

def _can_manage_account(user, acc):
    if acc.is_private:
        return user.is_admin or acc.user_id == user.id
    return _is_manager(user, acc.group_id)

def _account_or_404(aid):
    acc = db.session.get(MailAccount, aid)
    if not acc or not _can_manage_account(g.user, acc):
        abort(404)
    return acc

def _usable_accounts(user):
    """Mailboxes on which the user may create feeds: own private ones and group mailboxes
    in whose group they are a manager (admins: in every group they are a member of)."""
    managed = [m.group_id for m in user.memberships if m.is_manager or user.is_admin]
    return (MailAccount.query
            .filter(or_(and_(MailAccount.group_id.is_(None), MailAccount.user_id == user.id),
                        MailAccount.group_id.in_(managed)))
            .order_by(db.func.lower(MailAccount.name)).all())

def _share_groups(user):
    """Groups the mailbox owner may share with: their own, not hidden ones."""
    return sorted((m.group for m in user.memberships if not m.group.hidden),
                  key=lambda grp: grp.display_name.lower())

def _share_groups_for(owner, *current):
    """Share selection for the mailbox of owner. Groups that have been hidden in the meantime but are
    already chosen (current) stay selectable."""
    groups = _share_groups(owner)
    groups += [grp for grp in dict.fromkeys(current) if grp and grp not in groups and _membership(owner, grp.id)]
    return groups

def _rule_groups(account):
    """Groups the prefix rules of a mailbox may share new feeds with – for the form and, because rules outlive
    memberships, again when the worker applies them. Feeds of a group mailbox always belong to its group."""
    if not account.is_private or not account.owner:
        return []
    chosen = [db.session.get(Group, r["group_id"]) for r in account.plus_rules if r.get("group_id")]
    return _share_groups_for(account.owner, *chosen)

def _managed_groups(user):
    """Groups for which the user may create group mailboxes."""
    return [grp for grp in _share_groups(user) if _is_manager(user, grp.id)]

def feed_can(feed):
    return _feed_perms(g.user, feed)

# ---------------------------------------------------------------------------
# Feed status – one source for interface, API and toggle
# ---------------------------------------------------------------------------

# State → (text, icon, color of the badge: badge-<color>)
FEED_STATES = {
    "active":          (_l("Active"), "mdi-check-circle",         "green"),
    "error":           (_l("Error"), "mdi-alert-circle-outline", "red"),
    "paused_errors":   (_l("Paused (errors)"), "mdi-pause-circle-outline", "red"),
    "paused":          (_l("Paused"), "mdi-pause-circle-outline", "gray"),
    "account_missing": (_l("Mailbox missing"), "mdi-email-off-outline",    "orange"),
}

def feed_status(feed):
    """Key from FEED_STATES. error_count > 0 on an inactive feed means: paused by the worker –
    pausing manually resets the errors (see _pause_feed)."""
    if feed.account_missing:
        return "account_missing"
    failing = (feed.error_count or 0) > 0
    if not feed.is_active:
        return "paused_errors" if failing else "paused"
    return "error" if failing else "active"

def feed_state(feed):
    key = feed_status(feed)
    label, icon, color = FEED_STATES[key]
    return {"key": key, "label": label, "icon": icon, "color": color}

def _auto_paused(user):
    """Feeds paused by the worker because of errors that the user may reactivate – across all
    visible feeds, independent of filters (notice banner and reactivate count the same ones)."""
    feeds = _visible_feeds_query(user).filter_by(is_active=False).filter(Feed.error_count > 0).all()
    return [f for f in feeds if feed_status(f) == "paused_errors" and _feed_perms(user, f)["edit"]]

# Feed state changes – UI toggle, reactivate, admin bulk, API, re-linking orphaned feeds

def _queue_fetch(feed):
    """Fetch the feed in the next worker cycle (≤ 60 s), independent of the fetch interval (see worker._is_due)."""
    feed.last_attempt = None

def _queue_plus_scan(account):
    """The same for everything on plus addresses of a mailbox: its feeds and the search for unknown ones."""
    account.plus_scanned_at = account.plus_error = None
    for feed in account.feeds:
        if feed.plus_tag:
            _queue_fetch(feed)

def _pause_feed(feed):
    """Pause manually. Clears the error state so the feed does not count as "paused because of errors"."""
    feed.is_active   = False
    feed.error_count = 0
    feed.last_error  = None

def _resume_feed(feed):
    """Activate like "Reactivate": reset the error state, fetch in the next worker cycle.
    Returns False if the feed has no mailbox (it then stays paused)."""
    if feed.account_missing:
        return False
    feed.is_active   = True
    feed.error_count = 0
    feed.last_error  = None
    _queue_fetch(feed)
    return True

def _reactivate_errored_feeds(user):
    """Reactivates all feeds paused by the worker because of errors that the user may pause."""
    feeds = _auto_paused(user)
    for f in feeds:
        _resume_feed(f)
    db.session.commit()
    log.info(f"{user.handle}: {plural(len(feeds), 'automatically paused feed', 'automatically paused feeds')} reactivated")
    return feeds
