"""Source of a feed and the plus addresses that have none: suggest them on "My feeds" or create the feed right
away if a prefix rule of the mailbox matches. Callers commit."""
import logging
from datetime import timedelta

from newskill import plusaddr
from newskill.extensions import db
from newskill.models import Feed, PlusAddress, utcnow
from newskill.permissions import _rule_groups

log = logging.getLogger("app")

# Anyone who knows the address can invent tags. These limits keep that from flooding the interface; what is
# above AUTO_PER_DAY is suggested instead and created later, once the limit allows it.
AUTO_PER_DAY = 10
MAX_SUGGESTIONS = 50

def _address_row(account_id, tag):
    return PlusAddress.query.filter_by(mail_account_id=account_id, tag=tag).first()

def _hide_address(feed):
    """The feed gives up its address: hide it, otherwise the next search suggests or creates the feed again."""
    if not feed.plus_tag or not feed.account:
        return
    row = _address_row(feed.account.id, feed.plus_tag)
    if not row:
        row = PlusAddress(account=feed.account, tag=feed.plus_tag, sender=feed.title)
        db.session.add(row)
    row.hidden = True

def set_source(feed, account, folder, tag):
    """The one place that decides what a feed reads: a whole folder (tag None) or a plus address (folder "").
    Returns True if that changed."""
    changed = (feed.mail_account_id, feed.imap_folder, feed.plus_tag) != (account.id, folder, tag)
    if changed:
        _hide_address(feed)
        if tag and (row := _address_row(account.id, tag)):      # no longer suggested or hidden
            db.session.delete(row)
    feed.account, feed.imap_folder, feed.plus_tag = account, folder, tag
    return changed

def delete_feed(feed):
    """Deletes a feed. Returns the plus address that is ignored from now on, "" if there is none."""
    ignored = feed.plus_address if feed.account and feed.account.plus_detect else ""
    _hide_address(feed)
    db.session.delete(feed)
    return ignored

def _create(account, rule, tag, rest):
    group_id = account.group_id
    if account.is_private and rule.get("group_id") in {grp.id for grp in _rule_groups(account)}:
        group_id = rule["group_id"]
    feed = Feed(user_id=account.user_id, group_id=group_id, title=plusaddr.title_from_tag(rest),
                category=rule.get("category") or None)
    set_source(feed, account, "", tag)
    db.session.add(feed)
    log.info(f"Mailbox '{account.name}': feed '{feed.title}' created automatically for +{tag}")
    return feed

def update(account, found):
    """found = {tag: {"count", "sender", "last_seen"}} of the latest search. Returns the feeds created."""
    taken = {f.plus_tag for f in Feed.query.filter_by(mail_account_id=account.id) if f.plus_tag}
    rows, rules = {p.tag: p for p in account.plus_addresses}, account.plus_rules
    recent = Feed.query.filter(Feed.mail_account_id == account.id, Feed.plus_tag.isnot(None),
                               Feed.created_at > utcnow() - timedelta(days=1))
    budget = AUTO_PER_DAY - sum(1 for f in recent if plusaddr.match_rule(rules, f.plus_tag)[0])
    room = MAX_SUGGESTIONS - sum(not p.hidden for p in rows.values())
    created = []
    for tag, info in sorted(found.items(), key=lambda item: item[1]["last_seen"], reverse=True):
        row = rows.get(tag)
        if tag in taken or (row and row.hidden):
            continue
        rule, rest = plusaddr.match_rule(rules, tag)
        if rule and budget > 0:
            budget -= 1
            created.append(_create(account, rule, tag, rest))
            continue
        if not row:
            if room <= 0:
                continue
            room -= 1
            row = PlusAddress(account=account, tag=tag)
            db.session.add(row)
        row.mail_count, row.sender, row.last_seen = info["count"], info["sender"], info["last_seen"]
    return created
