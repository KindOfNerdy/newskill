"""Mailboxes (IMAP accounts): list, create, edit, folder list, connection test."""
import logging
import re

from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request, url_for
from flask_babel import gettext as _, ngettext

from newskill import imap_errors
from newskill.extensions import db, limiter
from newskill.imap_login import sign_in
from newskill.models import MailAccount
from newskill.permissions import (login_required, _account_or_404, _can_manage_account, _managed_groups,
                                  _usable_accounts, _visible_feeds_query)

log = logging.getLogger("app")

bp = Blueprint("accounts", __name__)

@bp.route("/accounts")
@login_required
def accounts_manage():
    return render_template("accounts/manage.html", accounts=_usable_accounts(g.user))

IMAP_UI_TIMEOUT = 15  # seconds; an unreachable host must not block a web worker


def _server_changed(account, host, port, user):
    """The stored password only goes to the server and user it was entered for. Whoever
    points a mailbox elsewhere has to type the password again, otherwise a group manager
    could send the owner's password to a server of their choice."""
    return (host, port, user) != (account.imap_host, account.imap_port, account.imap_user)


def _password_again_text():
    return _("Enter the password again when you change the server, port or user name.")


@bp.route("/accounts/test-imap", methods=["POST"])
@login_required
@limiter.limit("10 per minute")
def account_test_imap():
    import imaplib
    host = request.form.get("imap_host", "")
    port = int(request.form.get("imap_port", 993))
    user = request.form.get("imap_user", "")
    pw   = request.form.get("imap_pass", "")
    aid  = request.form.get("account_id")
    if aid and not pw:
        acc = db.session.get(MailAccount, int(aid))
        if acc and _can_manage_account(g.user, acc):
            if _server_changed(acc, host, port, user):
                return jsonify({"ok": False, "error": _password_again_text()})
            pw = acc.imap_pass
    try:
        M = imaplib.IMAP4_SSL(host, port, timeout=IMAP_UI_TIMEOUT)
        M.login(user, pw)
        M.logout()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": imap_errors.friendly(e, fallback=_("Connection failed"))})

@bp.route("/accounts/create", methods=["GET", "POST"])
@login_required
def account_create():
    groups = _managed_groups(g.user)
    if request.method == "POST":
        group_id = _form_group_id(groups)
        a = MailAccount(
            user_id=g.user.id,
            group_id=group_id,
            name=request.form["name"],
            imap_host=request.form["imap_host"],
            imap_port=int(request.form.get("imap_port", 993)),
            imap_user=request.form["imap_user"],
            fetch_interval=int(request.form.get("fetch_interval", 900)),
        )
        a.imap_pass = request.form["imap_pass"]
        is_first = not group_id and MailAccount.query.filter_by(user_id=g.user.id, group_id=None).count() == 0
        if is_first:
            a.is_default = True
        db.session.add(a)
        db.session.commit()
        log.info(f"{g.user.handle}: mailbox added '{a.name}' ({a.imap_host})"
                 + (f" for group '{a.group.name}'" if a.group_id else ""))
        if not _visible_feeds_query(g.user).first():
            flash(_("Mailbox added! Now create your first feed."), "success")
            return redirect(url_for("feeds.feed_create"))
        flash(_("Mailbox added!"), "success")
        return redirect(url_for("accounts.accounts_manage"))
    return render_template("accounts/create.html", groups=groups)

def _form_group_id(allowed_groups):
    """group_id from the form; empty = private. Only groups from allowed_groups are permitted."""
    raw = request.form.get("group_id") or ""
    if not raw:
        return None
    try:
        gid = int(raw)
    except ValueError:
        abort(400)
    if gid not in {grp.id for grp in allowed_groups}:
        abort(403)
    return gid

@bp.route("/accounts/<int:aid>/edit", methods=["GET", "POST"])
@login_required
def account_edit(aid):
    account = _account_or_404(aid)
    # The owner can hand a private mailbox over to a group in which they are a manager –
    # its feeds then belong to the group. Going back to private is not possible.
    groups = _managed_groups(g.user) if account.is_private and account.user_id == g.user.id else []
    if request.method == "POST":
        if not request.form.get("imap_pass") and _server_changed(
                account, request.form["imap_host"], int(request.form.get("imap_port", 993)),
                request.form["imap_user"]):
            flash(_password_again_text(), "error")
            return redirect(url_for("accounts.account_edit", aid=account.id))
        if groups and request.form.get("group_id"):
            account.group_id = _form_group_id(groups)
            account.is_default = False
            for f in account.feeds:
                f.group_id = account.group_id
            log.info(f"{g.user.handle}: mailbox '{account.name}' handed over to group '{account.group.name}'")
        account.name           = request.form["name"]
        account.imap_host      = request.form["imap_host"]
        account.imap_port      = int(request.form.get("imap_port", 993))
        account.imap_user      = request.form["imap_user"]
        account.fetch_interval = int(request.form.get("fetch_interval", 900))
        if request.form.get("imap_pass"):
            account.imap_pass = request.form["imap_pass"]
        if account.is_private and request.form.get("is_default"):
            MailAccount.query.filter_by(user_id=account.user_id, group_id=None).update({"is_default": False})
            account.is_default = True
        else:
            account.is_default = False
        db.session.commit()
        flash(_("Mailbox updated!"), "success")
        return redirect(url_for("accounts.accounts_manage"))
    return render_template("accounts/edit.html", account=account, groups=groups)

_SYSTEM_FOLDER_FLAGS = {b"\\Sent", b"\\Drafts", b"\\Junk", b"\\Trash"}
_SYSTEM_FOLDER_RE = re.compile(r"\b(trash|spam|junk|drafts?|sent|papierkorb|entw[üu]rfe|gesendete?|gel[öo]schte)\b", re.IGNORECASE)

def _is_system_folder(flags, sep, name):
    """Sent, drafts, spam, trash: via the IMAP flags (RFC 6154) or whole words in the
    last part of the name – not by substring, otherwise e.g. "Sentry" would be dropped."""
    if any(f in _SYSTEM_FOLDER_FLAGS for f in flags or ()):
        return True
    sep = sep.decode() if isinstance(sep, bytes) else sep
    leaf = name.rsplit(sep, 1)[-1] if sep else name
    return bool(_SYSTEM_FOLDER_RE.search(leaf))

@bp.route("/accounts/<int:aid>/folders")
@login_required
def account_folders(aid):
    from imapclient import IMAPClient
    account = _account_or_404(aid)
    try:
        with IMAPClient(account.imap_host, port=account.imap_port, ssl=True, timeout=IMAP_UI_TIMEOUT) as client:
            sign_in(client, account.imap_user, account.imap_pass)
            # list_folders() decodes modified UTF-7 names back to Unicode automatically
            raw_folders = client.list_folders()
        folders = sorted(name for flags, sep, name in raw_folders if not _is_system_folder(flags, sep, name))
        return jsonify({"folders": folders})
    except Exception as e:
        log.info(f"Folders for mailbox {account.id} could not be loaded: {e}")
        return jsonify({"error": imap_errors.friendly(e)}), 500

@bp.route("/accounts/<int:aid>/delete", methods=["POST"])
@login_required
def account_delete(aid):
    account = _account_or_404(aid)
    if account.feeds:
        flash(ngettext("The mailbox is used by %(num)d feed – change the feed first.",
                       "The mailbox is used by %(num)d feeds – change the feeds first.", len(account.feeds)), "error")
        return redirect(url_for("accounts.accounts_manage"))
    log.info(f"{g.user.handle}: mailbox deleted '{account.name}'")
    db.session.delete(account)
    db.session.commit()
    flash(_("Mailbox deleted."), "info")
    return redirect(url_for("accounts.accounts_manage"))
