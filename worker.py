import os, email, email.utils, hashlib, time, logging, base64, re, threading
from collections import defaultdict
from imapclient import IMAPClient
import imapclient
from datetime import datetime, timezone, timedelta
from email.errors import HeaderParseError
from email.header import decode_header
from newskill.sanitize import sanitize_html, is_tracking_img
from newskill.feedlinks import find_feed_links
from newskill import imap_errors, plusaddr, suggestions
from flask_babel import gettext as _, ngettext, force_locale
from sqlalchemy.exc import InvalidRequestError
from app import app
from newskill.config import BASE_URL
from newskill.extensions import db
from newskill.i18n import plural, user_language, default_language
from newskill.imap_login import sign_in
from newskill.migrations import resanitize_pending
from newskill.models import Article, Feed, MailAccount, User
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
    try:
        parts = decode_header(raw or "")
    except HeaderParseError:        # broken encoding: better unreadable than not fetched
        return str(raw)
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

FEED_WINDOW = 200     # mails looked at per feed and fetch, newest first
PLUS_WINDOW = 1000    # mails of a mailbox's plus folder whose headers are searched
PLUS_ERROR_WAIT = 6 * 3600   # seconds until a failed search for unknown plus addresses is repeated
_FETCH_CHUNK = 250    # mails per FETCH command, servers limit the length of a line

_HEADER_FETCH = "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"
_PLUS_HEADER_FETCH = f"BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM {' '.join(plusaddr.RECIPIENT_HEADERS).upper()})]"

def _head(data):
    """Header lines fetched in advance as a message, None if the server sent none."""
    head = next((v for k, v in data.items() if k.upper().startswith(b"BODY[HEADER")), None)
    return email.message_from_bytes(head) if head else None

def _known_by_header(data, known_hashes):
    """True if the Message-ID header fetched in advance belongs to a known article."""
    head = _head(data)
    return head is not None and _id_hash(head) in known_hashes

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


def _known_hashes(feed):
    """Loaded in one read-only query before the mails, so the IMAP loop runs without DB queries: SQLAlchemy
    never auto-flushes inside it and no write lock is held while waiting for IMAP responses."""
    return {row[0] for row in db.session.query(Article.article_hash).filter_by(feed_id=feed.id).all()}

def _load_new(client, feed, ids, heads, known_hashes):
    """Downloads the unknown ones among the mails ids of the selected folder and marks them as read.
    Returns (articles, {sender: own feeds from their newest new mail})."""
    new_articles, native = [], {}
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
        new_articles.append(Article(feed_id=feed.id, article_hash=art_hash,
                                    subject=_decode_header(msg.get("Subject", ""))[:512],
                                    sender=_decode_header(msg.get("From", ""))[:256],
                                    body_html=sanitize_html(raw_html),
                                    received_at=received_at, is_sanitized=True))
        known_hashes.add(art_hash)
        client.add_flags([uid], [imapclient.SEEN])
    return new_articles, native

def _save_new(feed, new_articles, native):
    """Stores a successful fetch in one short transaction. Returns True if a previously unknown feed
    of the newsletter's own turned up along the way (for the notification in the cycle)."""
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

def _save_error(feed, e):
    """Stores a failed fetch and pauses the feed after too many of them."""
    # If the commit itself failed (e.g. "database is locked"), the session has to be reset
    # first – before that, merely reading feed.title already raises the next error
    db.session.rollback()
    try:
        log.error(f"Feed '{feed.title}' error: {e}")
        feed.last_attempt = datetime.now(timezone.utc)   # next attempt only after the fetch interval
        feed.last_error  = imap_errors.stored(e)[:1000]
        feed.error_count = (feed.error_count or 0) + 1
        threshold = int(get_setting("max_feed_errors", "5"))
        if threshold > 0 and feed.error_count >= threshold:
            feed.is_active = False
            log.warning(f"Feed '{feed.title}' paused after {feed.error_count} errors")
        db.session.commit()
    except Exception as commit_err:
        db.session.rollback()       # e.g. the feed has been deleted in the meantime, so no access to it here
        log.error(f"Error status of a feed could not be saved: {commit_err}")

def fetch_feed(feed):
    """Fetches the new mails of a feed on a folder. Returns True if a previously unknown feed of the
    newsletter's own turned up (see _save_new)."""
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
        known_hashes = _known_hashes(feed)
        with IMAPClient(host, port=port, ssl=True) as client:
            sign_in(client, user, pw)
            # select_folder() encodes non-ASCII names as modified UTF-7 and
            # quotes names containing spaces; raises IMAPClientError on NO/BAD
            client.select_folder(feed.imap_folder)
            ids = client.search("ALL")[-FEED_WINDOW:]
            # Fetch only the Message-IDs first; load complete mails (including images) only for unknown ones
            heads = client.fetch(ids, [_HEADER_FETCH]) if ids else {}
            new_articles, native = _load_new(client, feed, ids, heads, known_hashes)
        # The IMAP connection is closed, no latency holds the write lock open
        return _save_new(feed, new_articles, native)
    except Exception as e:
        _save_error(feed, e)
        return False

def _search_plus(client, account):
    """Headers of the newest mails in the selected folder. Returns (heads, {tag: mails to this address})."""
    ids = client.search("ALL")[-PLUS_WINDOW:]
    heads, by_tag = {}, defaultdict(list)
    for i in range(0, len(ids), _FETCH_CHUNK):
        heads.update(client.fetch(ids[i:i + _FETCH_CHUNK], [_PLUS_HEADER_FETCH, "INTERNALDATE"]))
    bases = account.plus_bases
    for uid in ids:
        msg = _head(heads.get(uid, {}))
        for tag in plusaddr.tags_of(msg, bases) if msg else ():
            by_tag[tag].append(uid)
    return heads, by_tag

def _plus_info(heads, uids):
    """What a suggestion shows about an address (see suggestions.update)."""
    newest = heads[uids[-1]]
    # split first, then decode: the decoded name may contain a comma or an @
    name, address = email.utils.parseaddr(str(_head(newest).get("From", "")), strict=False)
    return {"count": len(uids), "sender": (_decode_header(name) or address)[:256],
            "last_seen": newest[b"INTERNALDATE"].astimezone(timezone.utc).replace(tzinfo=None)}

def _handle_unknown(account, heads, by_tag):
    """Suggests or creates feeds for unknown addresses. Returns (feeds created, error code); an error here
    must not keep the existing feeds from being fetched."""
    try:
        created = suggestions.update(account, {tag: _plus_info(heads, uids) for tag, uids in by_tag.items()})
        db.session.commit()
        return created, None
    except Exception as e:
        db.session.rollback()
        log.error(f"Mailbox '{account.name}', unknown plus addresses: {e}")
        return [], imap_errors.stored(e)[:1000]

def scan_plus(account, feeds):
    """One pass over the mailbox's plus folder for all given feeds on plus addresses. If switched on, it also
    looks for unknown addresses. Returns (feeds created automatically, feeds whose newsletter has its own feed)."""
    created, native_found, error = [], [], None
    name = account.name
    # Set at the start: if the settings are saved during the pass (plus_scanned_at = NULL, see
    # permissions._queue_plus_scan), that wins and the next cycle searches again
    account.plus_scanned_at = datetime.now(timezone.utc)
    db.session.commit()
    try:
        with IMAPClient(account.imap_host, port=account.imap_port, ssl=True) as client:
            sign_in(client, account.imap_user, account.imap_pass)
            client.select_folder(account.plus_folder)
            heads, by_tag = _search_plus(client, account)
            if account.plus_detect:
                created, error = _handle_unknown(account, heads, by_tag)
            for feed in [*feeds, *created]:
                try:
                    # Saved per feed: the first fetch of many addresses must not pile up in memory
                    found = _load_new(client, feed, by_tag.get(feed.plus_tag, [])[-FEED_WINDOW:], heads,
                                      _known_hashes(feed))
                    if _save_new(feed, *found):
                        native_found.append(feed)
                except Exception as e:
                    _save_error(feed, e)
    except Exception as e:      # login, folder or search failed, no feed has been touched yet
        db.session.rollback()
        log.error(f"Mailbox '{name}', plus addresses: {e}")
        error = imap_errors.stored(e)[:1000]
        for feed in feeds:
            _save_error(feed, e)
    try:
        db.session.refresh(account)
        if account.plus_scanned_at:
            account.plus_error = error
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        log.error(f"Result of the search for plus addresses could not be saved: {e}")
    return created, native_found

def _interval(account):
    return (account and account.fetch_interval) or DEFAULT_FETCH_INTERVAL

def _feed_interval(feed):
    return _interval(feed.account)

def _passed(since, interval):
    """True once interval seconds have passed; without a timestamp right away."""
    return since is None or (datetime.now(timezone.utc) - since.replace(tzinfo=timezone.utc)).total_seconds() >= interval

def _is_due(feed):
    """Due once the fetch interval has passed since the last attempt – also after errors, so that a failing
    mailbox does not get new logins every minute. last_attempt = NULL (permissions._queue_fetch) fetches right away."""
    return _passed(feed.last_attempt, _feed_interval(feed))

def _search_due(account):
    """Is the search for unknown addresses due? After an error it waits longer: unlike feeds it is never paused,
    and a mailbox with a wrong password must not get a login every few minutes forever."""
    interval = _interval(account)
    return _passed(account.plus_scanned_at, max(interval, PLUS_ERROR_WAIT) if account.plus_error else interval)

def _split_due(feeds):
    """Splits the due work into (feeds on folders, {mailbox: feeds on its plus addresses}). As soon as one
    of a mailbox's plus feeds is due, all active ones come along: the pass over the folder costs the same,
    and the feeds stay in step instead of causing a login each."""
    on_folder, by_account = [], defaultdict(list)
    for f in feeds:
        if f.plus_tag and f.account:
            by_account[f.account].append(f)
        elif _is_due(f):
            on_folder.append(f)
    searching = [a for a in MailAccount.query.filter_by(plus_detect=True) if _search_due(a)]
    scans = {a: fs for a, fs in by_account.items() if a in searching or any(map(_is_due, fs))}
    return on_folder, scans | {a: [] for a in searching if a not in scans}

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

def _with_link(f):
    return f"{f.title} ({BASE_URL}/feeds/{f.id}/preview)"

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
                          feeds=_name_list(fs, _with_link)),
    )

def _notify_plus_created(feeds):
    _notify_feed_recipients(
        "plus_feed_created", feeds, "info",
        title=lambda fs: ngettext("%(num)d feed created automatically", "%(num)d feeds created automatically", len(fs)),
        body=lambda fs: _("New feeds for plus addresses: %(feeds)s",
                          feeds=_name_list(fs, _with_link)),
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

def _exists(row):
    """Reloads a row. False if it has been deleted in the meantime: a cycle can take minutes."""
    try:
        db.session.refresh(row)
        return True
    except InvalidRequestError:
        return False

def run_cycle():
    """One pass: fetch due feeds, clean up, send collected notifications."""
    feeds = Feed.query.filter_by(is_active=True).all()
    on_folder, scans = _split_due(feeds)
    due = on_folder + [f for fs in scans.values() for f in fs]
    if not due and not scans:
        return
    if due:
        log.info(f"{len(due)}/{len(feeds)} feeds due...")
    created, native_found, newly_disabled, first_errors = [], [], [], []

    def _note(feed, errors_before):
        """Right after the fetch, so that a pause by the user later in the cycle is not mistaken for one by the worker."""
        if not _exists(feed) or not feed.error_count:
            return
        if not feed.is_active:
            newly_disabled.append(feed)
        elif not errors_before and feed.error_count == 1:   # first error since the last success
            first_errors.append(feed)

    for f in on_folder:
        if _exists(f) and f.is_active:
            errors_before = f.error_count
            if fetch_feed(f):
                native_found.append(f)
            _note(f, errors_before)
    for account, plus_feeds in scans.items():
        if not _exists(account):
            continue
        errors_before = {f: f.error_count for f in plus_feeds if _exists(f) and f.is_active}
        new, native = scan_plus(account, list(errors_before))
        created += new
        native_found += native
        for f in [*errors_before, *new]:
            _note(f, errors_before.get(f))
    _cleanup_articles()
    newly_disabled, first_errors, native_found, created = (
        [f for f in found if _exists(f)] for found in (newly_disabled, first_errors, native_found, created))
    if newly_disabled:
        _notify_feeds_disabled(newly_disabled)
    _notify_first_errors(first_errors)
    _notify_native_feeds(native_found)
    _notify_plus_created(created)

def run():
    log.info(f"Worker started. Check interval: {CHECK_INTERVAL}s, default fetch interval: {DEFAULT_FETCH_INTERVAL}s")
    # Re-sanitizing of articles in the background – holds up neither the worker loop nor the web.
    threading.Thread(target=resanitize_pending, args=(app,), name="resanitize", daemon=True).start()
    while True:
        with app.app_context():
            try:
                run_cycle()
            except Exception:       # must not end the process, the next cycle starts afresh
                log.exception("Cycle aborted")
                db.session.rollback()
        time.sleep(CHECK_INTERVAL)

if __name__ == "__main__":
    run()
