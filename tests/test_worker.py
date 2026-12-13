"""Worker: decoding mails, error status, folder filter."""
import email
from unittest.mock import MagicMock, patch

import pytest


def test_unknown_charset_in_header(db):
    import worker
    assert worker._decode_header("=?x-unknown?Q?Hallo?=") == "Hallo"


def test_unknown_charset_in_body(db):
    import worker
    msg = email.message_from_bytes(
        b"Content-Type: text/html; charset=x-kaputt\r\n\r\n<p>Hallo</p>")
    assert worker._get_body_html(msg) == "<p>Hallo</p>"
    msg = email.message_from_bytes(
        b'Content-Type: multipart/alternative; boundary="b"\r\n\r\n'
        b"--b\r\nContent-Type: text/plain; charset=unknown-8bit\r\n\r\nNur Text\r\n--b--\r\n")
    assert worker._get_body_html(msg) == "<pre>Nur Text</pre>"


def _imap(search=()):
    client = MagicMock()
    client.__enter__.return_value = client
    client.search.return_value = list(search)
    return client


def test_failed_commit_still_saves_error_status(login, db):
    """If the commit itself fails, the except branch must roll back the session and store the error."""
    import worker
    login("kim", groups=[])
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    f = db.Feed(user_id=kim.id, title="f", imap_host="imap.example.com", imap_user="u",
                imap_pass_enc=db.fer.encrypt(b"pw").decode())
    db.db.session.add(f)
    db.db.session.commit()
    db.db.session.add(db.Article(feed_id=f.id, article_hash="dup", subject="x"))
    db.db.session.commit()

    def _dup(feed):          # simulates a unique conflict when saving
        db.db.session.add(db.Article(feed_id=feed.id, article_hash="dup", subject="y"))
        db.db.session.flush()

    with patch.object(worker, "IMAPClient", return_value=_imap()), \
         patch.object(worker, "_detect_feed_image", side_effect=_dup):
        worker.fetch_feed(f)
    db.db.session.expire_all()
    f = db.db.session.get(db.Feed, f.id)
    assert f.error_count == 1 and f.last_attempt is not None and "UNIQUE" in f.last_error.upper()


@pytest.mark.parametrize("flags,name,hidden", [
    ((b"\\HasNoChildren",), "INBOX", False),
    ((), "Newsletter/Sentry", False),
    ((), "Consent", False),
    ((), "Sent", True),
    ((), "INBOX.Sent Items", True),
    ((), "Spam", True),
    ((), "Entwürfe", True),
    ((b"\\Sent",), "Gesendete Objekte", True),
    ((b"\\Junk",), "Werbung", True),
    ((), "Gesendete Objekte", True),
    ((), "Gelöschte Elemente", True),
])
def test_system_folder_filter(db, flags, name, hidden):
    sep = "." if "INBOX." in name else "/"
    assert db._is_system_folder(flags, sep.encode(), name) is hidden


def _mail(mid, subject):
    return (f"Message-ID: {mid}\r\nSubject: {subject}\r\nFrom: news@example.com\r\n"
            f"Content-Type: text/html; charset=utf-8\r\n\r\n<p>{subject}</p>").encode()


def test_only_unknown_mails_are_downloaded(login, db):
    """The worker recognises known mails by the header fetched up front and does not download them in full."""
    from datetime import datetime, timezone
    import worker
    login("kim", groups=[])
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    f = db.Feed(user_id=kim.id, title="f", imap_host="imap.example.com", imap_user="u",
                imap_pass_enc=db.fer.encrypt(b"pw").decode())
    db.db.session.add(f)
    db.db.session.commit()
    mails = {1: _mail("<alt@x>", "Alt"), 2: _mail("<neu@x>", "Neu"),
             3: b"Subject: Ohne ID\r\n\r\nText"}
    db.db.session.add(db.Article(feed_id=f.id, subject="Alt",
                                 article_hash=worker._make_hash(email.message_from_bytes(mails[1]))))
    db.db.session.commit()

    client = _imap(search=[1, 2, 3])
    full = []

    def _fetch(uids, items):
        if items == [worker._HEADER_FETCH]:
            # Servers return the header including the blank line; key without .PEEK
            return {u: {b"BODY[HEADER.FIELDS (MESSAGE-ID)]":
                        (mails[u].split(b"\r\n")[0] + b"\r\n\r\n") if u != 3 else b"\r\n"} for u in uids}
        full.extend(uids)
        return {u: {b"RFC822": mails[u], b"INTERNALDATE": datetime(2026, 12, 5, tzinfo=timezone.utc)}
                for u in uids}
    client.fetch.side_effect = _fetch

    with patch.object(worker, "IMAPClient", return_value=client):
        worker.fetch_feed(f)
    assert sorted(full) == [2, 3]
    subjects = {a.subject for a in db.Article.query.filter_by(feed_id=f.id)}
    assert subjects == {"Alt", "Neu", "Ohne ID"}
    # Second run: everything known except the mail without a Message-ID, which is only recognised by its full text
    full.clear()
    with patch.object(worker, "IMAPClient", return_value=client):
        worker.fetch_feed(f)
    assert full == [3] and db.Article.query.filter_by(feed_id=f.id).count() == 3
