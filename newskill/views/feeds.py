"""Feeds: list, create, edit, share, delete, fetch, pause/activate, personal OPML export."""
import logging
import os

from flask import (Blueprint, abort, current_app, flash, g, get_template_attribute, jsonify, redirect,
                   render_template, request, url_for)
from flask_babel import gettext as _, ngettext

from newskill.config import UPLOADS_DIR
from newskill.extensions import db, limiter
from newskill.models import Article, Feed, Group, User
from newskill.permissions import (login_required, _auto_paused, _feed_or_404, _feed_perms, _group_filtered_feeds,
                                  _membership, _pause_feed, _queue_fetch, _reactivate_errored_feeds, _resume_feed,
                                  _share_groups, _usable_accounts, _visible_feeds_query, feed_status)
from newskill.queries import _attach_sparklines, _bulk_feed_stats
from newskill.rss import _opml, _opml_feeds
from newskill.views.accounts import _form_group_id
from newskill.views.admin import _allowed_img

log = logging.getLogger("app")

bp = Blueprint("feeds", __name__)

@bp.route("/feeds")
@login_required
def feeds_manage():
    active_filter = request.args.get('filter', 'all')
    group_filter  = request.args.get('group', '')      # '' = all, 'private' or group_uuid
    q, my_groups = _group_filtered_feeds(g.user, group_filter)
    all_feeds = q.all()
    counts, last_dates = _bulk_feed_stats([f.id for f in all_feeds])
    for f in all_feeds:
        f._article_count = counts.get(f.id, 0)
        f._last_article_at = last_dates.get(f.id)
    _attach_sparklines(all_feeds)
    if active_filter == 'active':
        feeds = [f for f in all_feeds if f.is_active]
    elif active_filter == 'paused':
        feeds = [f for f in all_feeds if not f.is_active]
    elif active_filter == 'error':
        feeds = [f for f in all_feeds if f.error_count and f.error_count > 0]
    else:
        feeds = all_feeds
    feeds_auto_paused = len(_auto_paused(g.user))
    return render_template('feeds/manage.html',
        my_groups=my_groups,
        group_filter=group_filter,
        feeds=feeds,
        feeds_total=len(all_feeds),
        feeds_active=sum(1 for f in all_feeds if f.is_active),
        feeds_error=sum(1 for f in all_feeds if f.error_count and f.error_count > 0),
        feeds_auto_paused=feeds_auto_paused,
        total_articles=sum(f.article_count for f in all_feeds),
        active_filter=active_filter,
    )

def _form_account(accounts):
    """Selected mailbox from the form, only from the allowed list."""
    raw = request.form.get("mail_account_id") or ""
    acc = next((a for a in accounts if str(a.id) == raw), None)
    if not acc:
        abort(400 if not raw else 403)
    return acc

def _feed_group_for(account, allowed_groups):
    """Group of a feed on this mailbox: for group mailboxes always their group,
    otherwise the selection in the form (private or one of the owner's groups)."""
    if not account.is_private:
        return account.group_id
    return _form_group_id(allowed_groups)

def _categories_for(user):
    return sorted({f.category for f in _visible_feeds_query(user).all() if f.category})

@bp.route("/feeds/create", methods=["GET", "POST"])
@login_required
def feed_create():
    accounts = _usable_accounts(g.user)
    share_groups = _share_groups(g.user)
    if not accounts and request.method == "GET":
        flash(_("Add a mailbox first – Newskill reads the newsletters from its folders."), "info")
        return redirect(url_for("accounts.account_create"))
    default_account_id = next((a.id for a in accounts if a.is_default and a.user_id == g.user.id),
                              accounts[0].id if len(accounts) == 1 else None)
    if request.method == "POST":
        account = _form_account(accounts)
        group_id = _feed_group_for(account, share_groups)
        try:
            f = Feed(
                user_id=g.user.id,
                group_id=group_id,
                title=request.form.get("title", "").strip() or _("New feed"),
                description=request.form.get("description", "").strip() or None,
                category=request.form.get("category", "").strip() or None,
                mail_account_id=account.id,
                imap_folder=request.form.get("imap_folder", "INBOX") or "INBOX",
            )
            db.session.add(f)
            db.session.commit()
            log.info(f"{g.user.handle}: feed created '{f.title}' ({f.imap_folder})")
            flash(_("Feed created! The first articles arrive with the next fetch. "
                    "You find the RSS link for your reader above."), "success")
            return redirect(url_for("feeds.feed_preview", fid=f.id))
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"feed_create error: {e}", exc_info=True)
            flash(_("Error: %(error)s", error=e), "error")
    return render_template("feeds/create.html", accounts=accounts, default_account_id=default_account_id,
                           share_groups=share_groups, existing_categories=_categories_for(g.user))

def _share_groups_for(owner, current_group=None):
    """Share selection for feeds from owner's mailbox. A group that has been hidden in the
    meantime but is already shared with stays selectable."""
    groups = _share_groups(owner)
    if current_group and current_group not in groups and _membership(owner, current_group.id):
        groups.append(current_group)
    return groups

@bp.route("/feeds/<int:fid>/edit", methods=["GET", "POST"])
@login_required
def feed_edit(fid):
    feed  = _feed_or_404(fid, "edit")
    perms = _feed_perms(g.user, feed)
    accounts = _usable_accounts(g.user) if perms["source"] else []
    if perms["source"] and feed.account and feed.account not in accounts:
        accounts.append(feed.account)     # e.g. an admin edits someone else's feed
    owner = db.session.get(User, feed.account_owner_id) if feed.account_owner_id else None
    share_groups = _share_groups_for(owner, feed.group) if owner else []
    if request.method == "POST":
        old_group_id = feed.group_id
        source_changed = False
        if perms["source"]:
            account     = _form_account(accounts)
            new_folder  = request.form.get("imap_folder", "INBOX") or "INBOX"
            was_missing = feed.account_missing
            source_changed = not was_missing and (feed.mail_account_id != account.id or
                                                  feed.imap_folder != new_folder)
            if feed.account is not account:
                feed.account = account
                if account.is_private:
                    # The feed now belongs to this mailbox; it stays shared only if the owner is in the group
                    feed.user_id = account.user_id
                    owner = account.owner
                    share_groups = _share_groups_for(owner, feed.group)
                    if feed.group_id and not _membership(owner, feed.group_id):
                        feed.group_id = None
                else:
                    feed.group_id = account.group_id
                    owner, share_groups = None, []
            feed.imap_folder = new_folder
            if was_missing:
                # Moved feed (owner was deleted): articles stay, fetching runs again
                _resume_feed(feed)
        if owner and "group_id" in request.form and (g.user.is_admin or owner.id == g.user.id):
            feed.group_id = _form_group_id(share_groups)
        if feed.group_id != old_group_id:
            log.info(f"{g.user.handle}: feed '{feed.title}' "
                     + (f"shared with group '{db.session.get(Group, feed.group_id).name}'"
                        if feed.group_id else "private again"))
        feed.title          = request.form.get("title", feed.title).strip() or feed.title
        feed.description    = request.form.get("description", "").strip() or None
        feed.category       = request.form.get("category", "").strip() or None
        if request.form.get("remove_image"):
            if feed.image_path:
                try:
                    os.remove(os.path.join(UPLOADS_DIR, feed.image_path))
                except OSError:
                    pass
            feed.image_path     = None
            feed.image_auto_url = None
        else:
            img_file = request.files.get("feed_image")
            if img_file and img_file.filename and _allowed_img(img_file.filename):
                ext = img_file.filename.rsplit(".", 1)[1].lower()
                fname = f"{feed.feed_uuid}.{ext}"
                os.makedirs(UPLOADS_DIR, exist_ok=True)
                if feed.image_path and feed.image_path != fname:
                    try:
                        os.remove(os.path.join(UPLOADS_DIR, feed.image_path))
                    except OSError:
                        pass
                img_file.save(os.path.join(UPLOADS_DIR, fname))
                feed.image_path     = fname
                feed.image_auto_url = None
        if source_changed:
            Article.query.filter_by(feed_id=feed.id).delete()
            feed.last_fetched = None
            feed.last_error   = None
            feed.error_count  = 0
            _queue_fetch(feed)
            flash(_("Feed updated – articles deleted because the source changed."), "info")
        else:
            flash(_("Feed updated!"), "success")
        db.session.commit()
        return redirect(url_for("feeds.feeds_manage"))
    return render_template("feeds/edit.html", feed=feed, accounts=accounts, perms=perms,
                           share_groups=share_groups, existing_categories=_categories_for(g.user))

@bp.route("/feeds/<int:fid>/unshare", methods=["POST"])
@login_required
def feed_unshare(fid):
    feed = _feed_or_404(fid, "unshare")
    grp = feed.group
    feed.group_id = None
    feed.user_id  = feed.account_owner_id     # private means: belongs to the mailbox owner
    db.session.commit()
    log.info(f"{g.user.handle}: feed '{feed.title}' removed from group '{grp.name}'")
    flash(_("Feed '%(feed)s' is no longer shared with %(group)s.", feed=feed.title, group=grp.display_name), "info")
    return redirect(url_for("feeds.feeds_manage"))

@bp.route("/feeds/<int:fid>/delete", methods=["POST"])
@login_required
def feed_delete(fid):
    feed = _feed_or_404(fid, "delete")
    log.info(f"{g.user.handle}: feed deleted '{feed.title}'")
    db.session.delete(feed)
    db.session.commit()
    flash(_("Feed deleted."), "info")
    return redirect(url_for("feeds.feeds_manage"))

@bp.route("/feeds/<int:fid>/native-feed/dismiss", methods=["POST"])
@login_required
def feed_native_dismiss(fid):
    """Hides the notice about the newsletter's own feed until a new address shows up."""
    feed = _feed_or_404(fid, "edit")
    feed.native_feed_dismissed = True
    db.session.commit()
    return redirect(url_for("feeds.feed_preview", fid=feed.id))

@bp.route("/feeds/<int:fid>/fetch-now", methods=["POST"])
@limiter.limit("10 per minute")
@login_required
def feed_fetch_now(fid):
    feed = _feed_or_404(fid, "fetch")
    if not feed.is_active:
        flash(_("Feed '%(feed)s' is paused – activate it first.", feed=feed.title), "error")
        return redirect(url_for("feeds.feeds_manage"))
    # Do not fetch synchronously: IMAP can take longer than the gunicorn timeout (like the API)
    _queue_fetch(feed)
    db.session.commit()
    flash(_("Feed '%(feed)s' will be fetched within a minute.", feed=feed.title), "success")
    if request.form.get("back") == "preview":
        return redirect(url_for("feeds.feed_preview", fid=feed.id))
    return redirect(url_for("feeds.feeds_manage"))

@bp.route("/feeds/export.opml")
@login_required
def feeds_opml():
    return _opml(_opml_feeds(g.user),
                 headers={"Content-Disposition": "attachment; filename=newskill-feeds.opml"})

@bp.route("/feeds/<int:fid>/preview")
@login_required
def feed_preview(fid):
    feed = _feed_or_404(fid, "view")
    articles = Article.query.filter_by(feed_id=feed.id).order_by(Article.received_at.desc()).limit(5).all()
    return render_template("feeds/preview.html", feed=feed, articles=articles)

@bp.route("/feeds/<int:fid>/toggle", methods=["POST"])
@login_required
def feed_toggle(fid):
    feed = _feed_or_404(fid, "edit")
    if feed.is_active:
        _pause_feed(feed)
    elif not _resume_feed(feed):
        return jsonify({"error": _("The feed has no mailbox")}), 409
    db.session.commit()
    log.info(f"{g.user.handle}: feed '{feed.title}' {'activated' if feed.is_active else 'paused'}")
    badge = get_template_attribute("_feed_status.html", "status_badge")
    return jsonify({"active": feed.is_active, "status": feed_status(feed), "badge": str(badge(feed))})

@bp.route("/feeds/reactivate-all", methods=["POST"])
@login_required
def feeds_reactivate_all():
    feeds = _reactivate_errored_feeds(g.user)
    if feeds:
        flash(ngettext("%(num)d feed reactivated – it will be fetched within the next minute.",
                       "%(num)d feeds reactivated – they will be fetched within the next minute.", len(feeds)),
              "success")
    else:
        flash(_("No automatically paused feeds found."), "info")
    # The notice banner is shown on the dashboard and on Feeds; back to where the click happened
    back = "dashboard.dashboard" if request.form.get("back") == "dashboard" else "feeds.feeds_manage"
    return redirect(url_for(back))
