import os, email, email.utils, hashlib, time, logging, base64, re, threading
from imapclient import IMAPClient
import imapclient
from datetime import datetime, timezone, timedelta
from email.header import decode_header
from newskill.sanitize import sanitize_html, is_tracking_img
from newskill.feedlinks import find_feed_links
from newskill import imap_errors
from flask_babel import gettext as _, ngettext, force_locale
from app import app
from newskill.config import BASE_URL
from newskill.extensions import db
from newskill.i18n import plural, user_language, default_language
from newskill.imap_login import sign_in
from newskill.migrations import resanitize_pending
from newskill.models import Feed, Article, User
from newskill.notifications import send_notification
from newskill.settings import get_setting

# force: importing app has already configured logging with the web label "[app]"
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", force=True)
log = logging.getLogger("worker")
CHECK_INTERVAL = 60
DEFAULT_FETCH_INTERVAL = int(os.environ.get("FETCH_INTERVAL", 900))

def _decode(data, charset):
    """Decode bytes with the given charset; unknown charsets fall back to UTF-8."""
    try:
        return data.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")

def _decode_header(raw):
    parts = decode_header(raw or "")
    return "".join(_decode(b, enc) if isinstance(b, bytes) else b for b, enc in parts)

_CID_MAX_BYTES = 2 * 1024 * 1024  # 2 MB per inline image

def _get_body_html(msg):
    html_body = None
    cid_map = {}

    for part in msg.walk():
        ct = part.get_content_type()
        cid = part.get("Content-ID", "").strip().strip("<>")
        if ct == "text/html" and html_body is None:
            html_body = _decode(part.get_payload(decode=True) or b"", part.get_content_charset())
        elif cid and ct.startswith("image/"):
            data = part.get_payload(decode=True)
            if data and len(data) <= _CID_MAX_BYTES:
                cid_map[cid] = f"data:{ct};base64,{base64.b64encode(data).decode()}"

    if html_body is None and not msg.is_multipart():
        p = msg.get_payload(decode=True)
        if p:
            html_body = _decode(p, msg.get_content_charset())

    if html_body is None:
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                html_body = f"<pre>{_decode(part.get_payload(decode=True) or b'', part.get_content_charset())}</pre>"
                break

    if html_body and cid_map:
        def _replace_cid(m):
            cid = m.group(1).strip("<>")
            return f'src="{cid_map[cid]}"' if cid in cid_map else ""
        html_body = re.sub(r'src="cid:([^"]+)"', _replace_cid, html_body, flags=re.IGNORECASE)
        html_body = re.sub(r"src='cid:([^']+)'", _replace_cid, html_body, flags=re.IGNORECASE)

    return html_body or ""

def _id_hash(msg):
    """Hash of the Message-ID, None without a Message-ID. Also works with a mail that consists of the header only."""
    msg_id = (msg.get("Message-ID") or "").strip()
    return hashlib.sha256(msg_id.encode()).hexdigest() if msg_id else None

def _make_hash(msg):
    return _id_hash(msg) or hashlib.sha256(msg.as_bytes()).hexdigest()

_HEADER_FETCH = "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"

def _known_by_header(data, known_hashes):
    """True if the Message-ID header fetched in advance belongs to a known article."""
    head = next((v for k, v in data.items() if k.upper().startswith(b"BODY[HEADER")), None)
    return bool(head) and _id_hash(email.message_from_bytes(head)) in known_hashes

def _detect_feed_image(feed):
    if feed.image_path or feed.image_auto_url:
        return
    art = (Article.query.filter_by(feed_id=feed.id)
           .order_by(Article.received_at.desc()).first())
    if not art or not art.body_html:
        return
    # first real image, no tracking pixels (older articles may not have been re-sanitized yet)
    tags = (t for t in re.findall(r'<img\b[^>]*>', art.body_html, re.IGNORECASE) if not is_tracking_img(t))
    src = next((m.group(1) for m in (re.search(r'src=["\']([^"\']+)["\']', t) for t in tags) if m), None)
    if not src or not src.startswith(("http://", "https://")):
        return
    feed.image_auto_url = src[:1024]
    log.info(f"Feed '{feed.title}': image extracted from email → {src}")


def fetch_feed(feed):
    """Fetches a feed's new mails. Returns True if a previously unknown feed of the
    newsletter's own turned up along the way (for the notification in the cycle)."""
    host = feed.effective_host
    port = feed.effective_port
    user = feed.effective_user
    pw   = feed.effective_pass
    if not host or not user or not pw:
        log.warning(f"Feed '{feed.title}': no mailbox configured, skipped")
        feed.last_attempt = datetime.now(timezone.utc)   # otherwise due again every minute
        db.session.commit()
        return False
    try:
        # Load all known hashes in one read-only query before opening IMAP.
        # This way the IMAP loop runs without any DB queries, so SQLAlchemy
        # never auto-flushes inside the loop — no write lock is held while
        # waiting for IMAP responses.
        known_hashes = {
            row[0] for row in
            db.session.query(Article.article_hash).filter_by(feed_id=feed.id).all()
        }

        new_articles = []
        native = {}    # sender → own feeds from their newest new mail
        with IMAPClient(host, port=port, ssl=True) as client:
            sign_in(client, user, pw)
            # select_folder() encodes non-ASCII names as modified UTF-7 and
            # quotes names containing spaces; raises IMAPClientError on NO/BAD
            client.select_folder(feed.imap_folder)
            ids = client.search("ALL")[-200:]
            # Fetch only the Message-IDs first; load complete mails (including images) only for unknown ones
            heads = client.fetch(ids, [_HEADER_FETCH]) if ids else {}
            for uid in reversed(ids):
                if _known_by_header(heads.get(uid, {}), known_hashes):
                    continue
                fetch_data = client.fetch([uid], ["INTERNALDATE", "RFC822"])
                msg_data   = fetch_data[uid]
                msg        = email.message_from_bytes(msg_data[b"RFC822"])
                art_hash   = _make_hash(msg)
                if art_hash in known_hashes:
                    continue
                # imapclient returns INTERNALDATE as an aware datetime already
                received_at = msg_data[b"INTERNALDATE"].astimezone(timezone.utc)
                raw_html    = _get_body_html(msg)
                # Look for <link rel="alternate"> before sanitizing, sanitize removes <link>;
                # the loop runs from newest to oldest, so the newest mail wins
                sender_addr = email.utils.parseaddr(msg.get("From", ""))[1].lower()
                if sender_addr not in native:
                    links = find_feed_links(raw_html)
                    if links:
                        native[sender_addr] = links
                art = Article(feed_id=feed.id, article_hash=art_hash,
                              subject=_decode_header(msg.get("Subject", ""))[:512],
                              sender=_decode_header(msg.get("From", ""))[:256],
                              body_html=sanitize_html(raw_html),
                              received_at=received_at, is_sanitized=True)
                new_articles.append(art)
                known_hashes.add(art_hash)
                client.add_flags([uid], [imapclient.SEEN])

        # IMAP connection is closed. The DB write below is a short, focused
        # transaction — no IMAP latency holds the write lock open.
        for art in new_articles:
            db.session.add(art)
        feed.last_fetched = feed.last_attempt = datetime.now(timezone.utc)
        feed.last_error   = None
        feed.error_count  = 0
        native_new = False
        for sender_addr, links in reversed(native.items()):   # oldest first, newest remembered last
            native_new = feed.set_native_feeds(sender_addr, links) or native_new
        _detect_feed_image(feed)
        db.session.commit()
        log.info(f"Feed '{feed.title}': {len(new_articles)} new articles")
        if native_new:
            log.info(f"Feed '{feed.title}': newsletter's own feed found")
        return native_new
    except Exception as e:
        # If the commit itself failed (e.g. "database is locked"), the session has to be reset
        # first – before that, merely reading feed.title already raises the next error
        db.session.rollback()
        log.error(f"Feed '{feed.title}' error: {e}")
        try:
            feed.last_attempt = datetime.now(timezone.utc)   # next attempt only after the fetch interval
            feed.last_error  = imap_errors.stored(e)[:1000]
            feed.error_count = (feed.error_count or 0) + 1
            threshold = int(get_setting("max_feed_errors", "5"))
            if threshold > 0 and feed.error_count >= threshold:
                feed.is_active = False
                log.warning(f"Feed '{feed.title}' paused after {feed.error_count} errors")
            db.session.commit()
        except Exception as commit_err:
            log.error(f"Feed '{feed.title}' error status could not be saved: {commit_err}")
            db.session.rollback()
        return False

def _feed_interval(feed):
    if feed.account and feed.account.fetch_interval:
        return feed.account.fetch_interval
    return DEFAULT_FETCH_INTERVAL

def _is_due(feed):
    """Due once the fetch interval has passed since the last attempt – also after errors, so that a failing
    mailbox does not get new logins every minute. last_attempt = NULL (permissions._queue_fetch) fetches right away."""
    if feed.last_attempt is None:
        return True
    elapsed = (datetime.now(timezone.utc) - feed.last_attempt.replace(tzinfo=timezone.utc)).total_seconds()
    return elapsed >= _feed_interval(feed)

def _cleanup_articles():
    limit = int(get_setting("max_articles_per_feed", "0"))
    if limit <= 0:
        return
    for feed in Feed.query.all():
        excess_ids = [row[0] for row in
            db.session.query(Article.id)
                .filter_by(feed_id=feed.id)
                .order_by(Article.received_at.desc())
                .offset(limit).all()]
        if excess_ids:
            Article.query.filter(Article.id.in_(excess_ids)).delete(synchronize_session=False)
            db.session.commit()
    log.info(f"Article cleanup: max {limit} per feed")

def _feed_recipients(feed):
    """Who learns about a paused feed: for private feeds the owner, for group feeds
    the group's managers and – if the feed comes from a private mailbox – that mailbox's owner."""
    if not feed.group_id:
        return {feed.user_id} if feed.user_id else set()
    ids = {m.user_id for m in feed.group.managers}
    if feed.account_owner_id:
        ids.add(feed.account_owner_id)
    return ids

def _name_list(items, label=lambda f: f.title, limit=10):
    names = ", ".join(label(f) for f in items[:limit])
    if len(items) > limit:
        names += " " + _("(+%(num)d more)", num=len(items) - limit)
    return names

def _notify_feed_recipients(event_key, feeds, level, title, body):
    """One collected message per recipient (see _feed_recipients) about their feeds.
    title/body receive the feeds of the respective recipient and return the text."""
    if not feeds:
        return
    from collections import defaultdict
    by_user = defaultdict(list)
    for f in feeds:
        for uid in _feed_recipients(f):
            by_user[uid].append(f)
    for uid, user_feeds in by_user.items():
        user = db.session.get(User, uid)
        if not user:
            continue
        with force_locale(user_language(user)):      # each recipient reads their own language
            send_notification(event_key, audience="user", level=level, user=user,
                              title=title(user_feeds), body=body(user_feeds))

def _notify_first_errors(feeds):
    _notify_feed_recipients(
        "feed_first_error", feeds, "warning",
        title=lambda fs: ngettext("Fetch error in %(num)d feed", "Fetch error in %(num)d feeds", len(fs)),
        body=lambda fs: _("First error while fetching: %(feeds)s. Newskill tries again in the next fetch interval.",
                          feeds=_name_list(fs, lambda f: f"{f.title} ({(f.error_text or '')[:120]})")),
    )

def _notify_native_feeds(feeds):
    _notify_feed_recipients(
        "native_feed_found", feeds, "info",
        title=lambda fs: ngettext("Own feed found for %(num)d newsletter", "Own feed found for %(num)d newsletters", len(fs)),
        body=lambda fs: _("These newsletters offer a feed of their own: %(feeds)s. The feed page shows the suggestion.",
                          feeds=_name_list(fs, lambda f: f"{f.title} ({BASE_URL}/feeds/{f.id}/preview)")),
    )

def _notify_feeds_disabled(feeds):
    _notify_feed_recipients(
        "feed_disabled", feeds, "warning",
        title=lambda fs: ngettext("%(num)d feed paused automatically", "%(num)d feeds paused automatically", len(fs)),
        body=lambda fs: _("These feeds were paused automatically after too many errors: %(feeds)s", feeds=_name_list(fs)),
    )

    threshold = int(get_setting("notify_mass_disable_threshold", "3") or 0)
    if threshold > 0 and len(feeds) >= threshold:
        with force_locale(default_language()):       # the admin tag has no user, so the instance language
            send_notification(
                "mass_feed_disable", audience="admin", level="failure",
                title=_("Mass outage: %(num)d feeds paused at once", num=len(feeds)),
                body=_("%(num)d feeds were paused automatically in this cycle – possibly a common cause "
                       "(e.g. the IMAP mailbox): %(feeds)s", num=len(feeds), feeds=_name_list(feeds)),
            )
    log.info(f"Notification triggered for {plural(len(feeds), 'automatically paused feed', 'automatically paused feeds')}")

def run_cycle():
    """One pass: fetch due feeds, clean up, send collected notifications."""
    feeds = Feed.query.filter_by(is_active=True).all()
    due = [f for f in feeds if _is_due(f)]
    if not due:
        return
    log.info(f"{len(due)}/{len(feeds)} feeds due...")
    newly_disabled, first_errors, native_found = [], [], []
    for f in due:
        errors_before = f.error_count or 0
        if fetch_feed(f):
            native_found.append(f)
        if not f.is_active:
            newly_disabled.append(f)
        elif errors_before == 0 and f.error_count == 1:   # first error since the last success
            first_errors.append(f)
    _cleanup_articles()
    if newly_disabled:
        _notify_feeds_disabled(newly_disabled)
    _notify_first_errors(first_errors)
    _notify_native_feeds(native_found)

def run():
    log.info(f"Worker started. Check interval: {CHECK_INTERVAL}s, default fetch interval: {DEFAULT_FETCH_INTERVAL}s")
    # Re-sanitizing of articles in the background – holds up neither the worker loop nor the web.
    threading.Thread(target=resanitize_pending, args=(app,), name="resanitize", daemon=True).start()
    while True:
        with app.app_context():
            run_cycle()
        time.sleep(CHECK_INTERVAL)

if __name__ == "__main__":
    run()
