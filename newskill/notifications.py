"""Notifications via a self-hosted Apprise API: events, admin switches and per-user choices."""
import json
import logging

import requests
from flask_babel import gettext as _, lazy_gettext as _l

from newskill.config import APP_NAME
from newskill.settings import get_setting

log = logging.getLogger("app")

# Notification events. The admin allows or blocks each one for everyone (Admin → Settings →
# Notifications, default: allowed). User events are chosen by each user (Profile → Notifications);
# user_default applies as long as they have not chosen anything. None = admin message without user choice.
# managers = only offered to group managers.
_NOTIFY_EVENTS = {
    "feed_disabled":       dict(user_default=True,  managers=False, label=_l("Feed paused automatically"),
                                admin=_l("Feed paused automatically (owner; for group feeds the managers)")),
    "feed_first_error":    dict(user_default=False, managers=False, label=_l("First fetch error of a feed"),
                                admin=_l("First fetch error of a feed (only the first until the next success)")),
    "native_feed_found":   dict(user_default=False, managers=False, label=_l("Newsletter has its own feed"),
                                admin=_l("Newsletter has its own RSS, Atom or JSON feed (only for a new address)")),
    "plus_feed_created":   dict(user_default=True,  managers=False, label=_l("Feed created automatically for a plus address"),
                                admin=_l("Feed created automatically for a plus address (owner of the mailbox; for group feeds the managers)")),
    "group_feed_unshared": dict(user_default=True,  managers=True,  label=_l("Owner leaves one of my groups, their feeds become private"),
                                admin=_l("Owner leaves a group, their shared feeds become private (managers)")),
    "group_feed_orphaned": dict(user_default=True,  managers=True,  label=_l("Owner deleted, shared feeds without a mailbox"),
                                admin=_l("Owner deleted, shared feeds without a mailbox (managers)")),
    "mass_feed_disable":   dict(user_default=None,  managers=False, label=None,
                                admin=_l("Mass outage detected (admin tag, when the threshold is reached)")),
}

def notify_event_enabled(event_key):
    """Allowed by the admin? Default: yes."""
    return get_setting(f"notify_event_{event_key}", "1") == "1"

def _notify_prefs(user):
    try:
        prefs = json.loads(user.notify_prefs or "{}")
    except ValueError:
        return {}
    return prefs if isinstance(prefs, dict) else {}

def user_wants_notification(user, event_key):
    default = _NOTIFY_EVENTS[event_key]["user_default"]
    if default is None:
        return True
    return bool(_notify_prefs(user).get(event_key, default))

def _user_notify_choices(user):
    """(key, label, on?) of the events this user can choose:
    allowed by the admin, user event, manager events only for managers (like Group.managers:
    admins only in groups they are a member of)."""
    is_manager = any(m.is_manager or user.is_admin for m in user.memberships)
    return [(key, ev["label"], user_wants_notification(user, key))
            for key, ev in _NOTIFY_EVENTS.items()
            if ev["user_default"] is not None and notify_event_enabled(key)
            and (is_manager or not ev["managers"])]

def send_notification(event_key, title, body, audience="user", level="info", user=None):
    """Best-effort webhook notification via a self-hosted
    Apprise API (one shared config key for the whole instance,
    routing via Apprise tags). Never raises — a notification error
    must affect neither the worker loop nor a request handler.

    audience="admin": tag = notify_admin_tag setting (default "admin").
                       The admin registers their own target in Apprise
                       under this tag.
    audience="user":  tag = user.apprise_tag. No tag set → no-op
                       (no fallback to "all targets")."""
    if not notify_event_enabled(event_key):
        return
    if audience != "admin" and user and not user_wants_notification(user, event_key):
        return
    url = get_setting("notify_apprise_url", "").strip()
    if not url:
        return
    if audience == "admin":
        tag = get_setting("notify_admin_tag", "admin").strip() or "admin"
    else:
        tag = (user.apprise_tag or "").strip() if user else ""
        if not tag:
            return
    try:
        requests.post(url, json={"title": title, "body": body, "type": level, "tag": tag}, timeout=10)
    except Exception as e:
        log.warning(f"Notification '{event_key}' could not be sent: {e}")

def _send_apprise_test(url, tag):
    """Test message for the 'Send test message' button. Unlike
    send_notification() errors are NOT swallowed here - the caller should see
    the error, that is the purpose of a test button."""
    r = requests.post(url, json={
        "title": _("Test message"),
        "body": _("Test message from %(app)s (tag: %(tag)s)", app=APP_NAME, tag=tag),
        "type": "info", "tag": tag,
    }, timeout=10)
    if r.status_code == 424:
        detail = (r.text or "").strip()[:200]
        raise RuntimeError(
            _("Apprise reports 424 for tag '%(tag)s'", tag=tag)
            + (f": {detail}" if detail else "")
            + _(". This means either: no target is registered with this tag, or sending to a registered "
                "target failed (e.g. a misconfigured service). Details are in Apprise's own log.")
        )
    r.raise_for_status()
