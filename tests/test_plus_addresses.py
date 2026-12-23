"""Plus addresses: reading the tag, one pass per mailbox, suggestions, prefix rules, forms and rights."""
import email
import json
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from newskill import plusaddr, suggestions
from newskill.models import PlusAddress

BASES = {("news", "example.com")}


def _msg(**headers):
    return email.message_from_string("".join(f"{k.replace('_', '-')}: {v}\r\n" for k, v in headers.items()) + "\r\n")


@pytest.mark.parametrize("headers,tags", [
    (dict(To="news+golem@example.com"), {"golem"}),
    (dict(To="Kim <News+Golem@Example.com>"), {"golem"}),
    (dict(To="a@x.org, news+a@example.com", Cc="news+b@example.com"), {"a", "b"}),
    (dict(To="undisclosed-recipients:;", Delivered_To="news+golem@example.com"), {"golem"}),
    (dict(To="list@x.org", X_Original_To="<news+golem@example.com>"), {"golem"}),
    (dict(To="news+golem@example.com <news+golem@example.com>"), {"golem"}),
    (dict(To="Bad (x <a@b.c>", Delivered_To="news+golem@example.com"), {"golem"}),
    (dict(To="news@example.com"), set()),
    (dict(To="news+@example.com"), set()),
    (dict(To="other+golem@example.com"), set()),            # someone else's address
    (dict(To="news+golem@example.org"), set()),
    (dict(To="news+<script>@example.com"), set()),
    (dict(To="news+" + "x" * 65 + "@example.com"), set()),
    (dict(Subject="news+golem@example.com"), set()),
])
def test_tags_of(headers, tags):
    assert plusaddr.tags_of(_msg(**headers), BASES) == tags


@pytest.mark.parametrize("tag,prefix,rest", [
    ("tech-golem", "tech", "golem"), ("tech.golem", "tech", "golem"), ("technik", None, ""),
    ("tech", None, ""), ("tech--golem", "tech", "golem"), ("golem", None, ""), ("nltech-x", None, ""), ("nl-heise-security", "nl", "heise-security"),
])
def test_match_rule(tag, prefix, rest):
    rules = [{"prefix": "nl"}, {"prefix": "tech"}]
    rule, found = plusaddr.match_rule(rules, tag)
    assert (rule and rule["prefix"], found) == (prefix, rest)


def test_title_from_tag():
    assert plusaddr.title_from_tag("heise-security") == "Heise Security"
    assert plusaddr.title_from_tag("t3n") == "T3n"


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

NOW = datetime(2026, 12, 20, 9, tzinfo=timezone.utc)


def _mail(n, to, sender="Golem Newsletter <news@golem.example>"):
    return (f"Message-ID: <{n}@x>\r\nFrom: {sender}\r\nTo: {to}\r\nSubject: Mail {n}\r\n"
            f"Content-Type: text/html; charset=utf-8\r\n\r\n<p>Text {n}</p>").encode()


class Imap:
    """Mailbox with folders {name: {uid: raw mail}} that answers like IMAPClient."""
    def __init__(self, **folders):
        self.folders, self.logins, self.full, self.seen, self.fail = folders, 0, [], [], None

    def __call__(self, *a, **kw):
        self.logins += 1
        if self.fail:
            raise OSError(self.fail)
        client = MagicMock()
        client.__enter__.return_value = client
        client.select_folder.side_effect = self._select
        client.search.side_effect = lambda *_a: sorted(self.current)
        client.fetch.side_effect = self._fetch
        client.add_flags.side_effect = lambda uids, _flags: self.seen.extend(uids)
        return client

    def _select(self, name):
        if name not in self.folders:
            raise OSError(f"unknown folder {name}")
        self.current = self.folders[name]

    def _fetch(self, uids, items):
        out = {}
        for u in uids:
            raw, date = self.current[u], NOW + timedelta(hours=u)
            if "RFC822" in items:
                self.full.append(u)
                out[u] = {b"RFC822": raw, b"INTERNALDATE": date}
            else:
                head = raw.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
                out[u] = {b"BODY[HEADER.FIELDS (MESSAGE-ID FROM TO)]": head, b"INTERNALDATE": date}
        return out


@pytest.fixture
def box(login, db):
    """Kim with a private mailbox whose plus folder is "News"."""
    c = login("kim", groups=["familie"])
    kim = db.User.query.filter_by(oidc_sub="kim").first()
    acc = db.MailAccount(user_id=kim.id, name="Post", imap_host="imap.example.com", imap_user="news@example.com",
                         plus_folder="News", plus_detect=True)
    acc.imap_pass = "pw"
    db.db.session.add(acc)
    db.db.session.commit()

    class Box:
        client, user, account = c, kim, acc
        group = db.Group.query.filter_by(name="familie").first()

        def feed(self, tag, **kw):
            f = db.Feed(user_id=kim.id, account=acc, title=tag, plus_tag=tag, imap_folder="", **kw)
            db.db.session.add(f)
            db.db.session.commit()
            return f

        def cycle(self, imap):
            import worker
            sent = []
            for a in db.MailAccount.query:
                a.plus_scanned_at = None
            for f in db.Feed.query:
                f.last_attempt = None
            db.db.session.commit()
            with patch.object(worker, "IMAPClient", imap), \
                 patch.object(worker, "send_notification", side_effect=lambda ev, **kw: sent.append((ev, kw))):
                worker.run_cycle()
            return sent

        def rows(self):
            return {p.tag: p for p in PlusAddress.query.filter_by(mail_account_id=acc.id)}
    return Box()


def _subjects(db, feed):
    return {a.subject for a in db.Article.query.filter_by(feed_id=feed.id)}


def test_one_login_sorts_the_folder_into_feeds(box, db):
    a, b = box.feed("a"), box.feed("b")
    imap = Imap(News={1: _mail(1, "news+a@example.com"), 2: _mail(2, "news+b@example.com"),
                      3: _mail(3, "news@example.com"), 4: _mail(4, "news+a@example.com, news+b@example.com")})
    box.cycle(imap)
    assert imap.logins == 1
    assert _subjects(db, a) == {"Mail 1", "Mail 4"} and _subjects(db, b) == {"Mail 2", "Mail 4"}
    assert 3 not in imap.full and 3 not in imap.seen           # other people's mail stays untouched
    assert a.error_count == 0 and a.last_fetched
    imap.full.clear()
    box.cycle(imap)
    assert imap.full == []                                     # everything known, only headers read


def test_whole_folder_feed_next_to_plus_feed(box, db):
    whole = db.Feed(user_id=box.user.id, account=box.account, title="alles", imap_folder="News")
    db.db.session.add(whole)
    a = box.feed("a")
    box.cycle(Imap(News={1: _mail(1, "news+a@example.com"), 2: _mail(2, "news@example.com")}))
    assert _subjects(db, whole) == {"Mail 1", "Mail 2"} and _subjects(db, a) == {"Mail 1"}


def test_unknown_addresses_are_suggested_not_created(box, db):
    box.feed("a")
    sent = box.cycle(Imap(News={1: _mail(1, "news+a@example.com"), 2: _mail(2, "news+golem@example.com"),
                                3: _mail(3, "news+golem@example.com", "=?utf-8?q?Golem_t=C3=A4glich?= <n@golem.example>")}))
    assert set(box.rows()) == {"golem"} and db.Feed.query.count() == 1 and not sent
    row = box.rows()["golem"]
    assert (row.sender, row.mail_count, row.last_seen) == ("Golem täglich", 2, datetime(2026, 12, 20, 12))
    html = box.client.get("/feeds").get_data(as_text=True)
    assert "1 neue Adresse erkannt" in html and "news+golem@example.com" in html


def test_odd_senders(box, db):
    """Broken encoding must not stop the search, special characters in the name must not swallow it."""
    box.cycle(Imap(News={1: _mail(1, "news+a@example.com", "=?utf-8?b?a?= <a@b.c>"),
                         2: _mail(2, "news+b@example.com", "=?utf-8?q?Doe=2C_John?= <a@b.c>"),
                         3: _mail(3, "news+c@example.com", "nur@adresse.example")}))
    assert {t: p.sender for t, p in box.rows().items()} == {
        "a": "=?utf-8?b?a?=", "b": "Doe, John", "c": "nur@adresse.example"}
    assert box.account.plus_error is None


def test_mail_with_broken_encoding_is_fetched(box, db):
    a = box.feed("a")
    box.cycle(Imap(News={1: _mail(1, "news+a@example.com", "=?utf-8?b?a?= <a@b.c>")}))
    assert _subjects(db, a) == {"Mail 1"} and a.error_count == 0


def _cycle_with(box, db, hook, imap):
    """Runs a cycle in which hook() happens while the first (folder) feed is fetched."""
    import worker
    real = worker.fetch_feed
    f = db.Feed(user_id=box.user.id, account=box.account, title="Ordner", imap_folder="News")
    db.db.session.add(f)
    db.db.session.commit()
    with patch.object(worker, "fetch_feed", side_effect=lambda feed: (real(feed), hook())[0]):
        return f, box.cycle(imap)


def test_mailbox_deleted_during_the_cycle(box, db):
    from sqlalchemy import text

    def hook():
        for t in ("feeds", "mail_accounts"):
            db.db.session.execute(text(f"DELETE FROM {t}"))
        db.db.session.commit()
    imap = Imap(News={})
    _cycle_with(box, db, hook, imap)
    assert imap.logins == 1


def test_feed_paused_by_hand_is_not_reported(box, db):
    a = box.feed("a")
    a_id = a.id

    def hook():
        box.client.post(f"/feeds/{a_id}/toggle")
    imap = Imap(News={1: _mail(1, "news+a@example.com")})
    _f, sent = _cycle_with(box, db, hook, imap)
    assert not sent
    db.db.session.expire_all()
    assert not a.is_active and not _subjects(db, a)


def test_settings_saved_during_the_scan_win(box, db):
    import worker
    real = worker._search_plus

    def _search(client, account):
        _save_account(box, plus_folder="Andere", plus_detect="1")
        return real(client, account)
    with patch.object(worker, "_search_plus", side_effect=_search):
        box.cycle(Imap(News={}))
    db.db.session.expire_all()
    assert box.account.plus_folder == "Andere" and box.account.plus_scanned_at is None


def test_feeds_created_by_hand_do_not_use_up_the_limit(box, db):
    for i in range(suggestions.AUTO_PER_DAY):
        box.feed(f"hand{i}")
    box.account.plus_rules = [{"prefix": "tech", "category": "", "group_id": None}]
    db.db.session.commit()
    box.cycle(Imap(News={1: _mail(1, "news+tech-golem@example.com")}))
    assert db.Feed.query.filter_by(plus_tag="tech-golem").count() == 1


def test_detection_off_by_default(box, db):
    box.account.plus_detect = False
    db.db.session.commit()
    imap = Imap(News={1: _mail(1, "news+golem@example.com")})
    box.cycle(imap)
    assert imap.logins == 0 and not box.rows()
    a = box.feed("a")
    box.cycle(imap)
    assert imap.logins == 1 and not box.rows() and a.last_fetched
    assert db.MailAccount(name="x").plus_detect is None or db.MailAccount(name="x").plus_detect is False


def test_search_waits_for_the_fetch_interval(box, db):
    import worker
    imap = Imap(News={})
    box.cycle(imap)
    with patch.object(worker, "IMAPClient", imap):
        worker.run_cycle()
    assert imap.logins == 1


def test_all_feeds_of_a_mailbox_come_along(box, db):
    """Feeds created at different times must not cause a login each."""
    import worker
    a, b, paused = box.feed("a"), box.feed("b"), box.feed("c", is_active=False)
    imap = Imap(News={1: _mail(1, "news+b@example.com"), 2: _mail(2, "news+c@example.com")})
    b.last_attempt = box.account.plus_scanned_at = datetime.now(timezone.utc)
    db.db.session.commit()
    with patch.object(worker, "IMAPClient", imap):
        worker.run_cycle()
        worker.run_cycle()
    assert imap.logins == 1 and a.last_fetched and _subjects(db, b) == {"Mail 1"} and not _subjects(db, paused)


def test_failed_search_waits_longer(box, db):
    import worker
    imap = Imap(News={})
    imap.fail = "Connection refused"
    box.cycle(imap)
    for minutes, logins in ((60, 1), (361, 2)):
        box.account.plus_scanned_at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        db.db.session.commit()
        with patch.object(worker, "IMAPClient", imap):
            worker.run_cycle()
        assert imap.logins == logins
    # saving the mailbox (e.g. with a new password) tries again right away
    _save_account(box, plus_folder="News", plus_detect="1")
    db.db.session.expire_all()
    assert box.account.plus_scanned_at is None and box.account.plus_error is None


def test_hidden_group_in_a_rule_stays(box, db):
    """The settings keep offering a chosen group that has been hidden since, so the worker uses it as well."""
    box.account.plus_rules = [{"prefix": "fam", "category": "", "group_id": box.group.id}]
    box.group.hidden = True
    db.db.session.commit()
    assert "Gruppe familie" in box.client.get(f"/accounts/{box.account.id}/edit").get_data(as_text=True)
    box.cycle(Imap(News={1: _mail(1, "news+fam-kita@example.com")}))
    assert db.Feed.query.one().group_id == box.group.id


def test_feed_deleted_during_the_scan_is_harmless(box, db):
    import worker
    a, b = box.feed("a"), box.feed("b")
    a_id, real = a.id, worker._load_new

    def _load(client, feed, *rest):
        if feed.plus_tag == "a":
            from sqlalchemy import text
            db.db.session.execute(text("DELETE FROM feeds WHERE id = :id"), {"id": a_id})
            db.db.session.commit()
        return real(client, feed, *rest)
    with patch.object(worker, "_load_new", side_effect=_load), \
         patch.object(worker, "IMAPClient", Imap(News={1: _mail(1, "news+b@example.com")})):
        worker.scan_plus(box.account, [a, b])
    assert _subjects(db, b) == {"Mail 1"} and b.error_count == 0


def test_prefix_creates_feed_with_category_and_message(box, db):
    box.account.plus_rules = [{"prefix": "tech", "category": "Tech", "group_id": None},
                              {"prefix": "fam", "category": "Familie", "group_id": box.group.id}]
    db.db.session.commit()
    sent = box.cycle(Imap(News={1: _mail(1, "news+tech-golem@example.com"), 2: _mail(2, "news+fam-kita@example.com")}))
    feeds = {f.title: f for f in db.Feed.query}
    assert set(feeds) == {"Golem", "Kita"} and not box.rows()
    assert feeds["Golem"].category == "Tech" and feeds["Golem"].group_id is None and feeds["Golem"].user_id == box.user.id
    assert feeds["Kita"].category == "Familie" and feeds["Kita"].group_id == box.group.id
    assert _subjects(db, feeds["Golem"]) == {"Mail 1"}          # filled in the same pass
    events = [ev for ev, _kw in sent]
    assert events == ["plus_feed_created"] and "Golem" in sent[0][1]["body"]


def test_rule_for_a_group_the_owner_left_stays_private(box, db, login):
    gid = box.group.id
    box.account.plus_rules = [{"prefix": "fam", "category": "", "group_id": gid}]
    db.db.session.commit()
    login("kim", groups=[])
    db.db.session.expire_all()
    box.cycle(Imap(News={1: _mail(1, "news+fam-kita@example.com")}))
    f = db.Feed.query.one()
    assert f.group_id is None and f.category is None
    # not shared again without asking after rejoining
    login("kim", groups=["familie"])
    db.db.session.expire_all()
    assert box.account.plus_rules == [{"prefix": "fam", "category": "", "group_id": None}]


def test_group_mailbox_feeds_belong_to_the_group(box, db):
    box.account.group_id = box.group.id
    box.account.plus_rules = [{"prefix": "tech", "category": "Tech", "group_id": None}]
    db.db.session.commit()
    box.cycle(Imap(News={1: _mail(1, "news+tech-golem@example.com")}))
    assert db.Feed.query.one().group_id == box.group.id


def test_limits_against_invented_addresses(box, db):
    box.account.plus_rules = [{"prefix": "tech", "category": "", "group_id": None}]
    db.db.session.commit()
    imap = Imap(News={i: _mail(i, f"news+tech-x{i}@example.com") for i in range(1, 80)})
    box.cycle(imap)
    box.cycle(imap)
    assert db.Feed.query.count() == suggestions.AUTO_PER_DAY
    assert len(box.rows()) == suggestions.MAX_SUGGESTIONS


def test_deleted_feed_does_not_come_back(box, db):
    box.account.plus_rules = [{"prefix": "tech", "category": "", "group_id": None}]
    db.db.session.commit()
    imap = Imap(News={1: _mail(1, "news+tech-golem@example.com")})
    box.cycle(imap)
    r = box.client.post(f"/feeds/{db.Feed.query.one().id}/delete", follow_redirects=True)
    assert "ignoriert ab jetzt neue Mails an news+tech-golem@example.com" in r.get_data(as_text=True)
    db.db.session.expire_all()
    assert box.rows()["tech-golem"].hidden
    box.cycle(imap)
    assert db.Feed.query.count() == 0
    # bring it back: the rule applies again
    html = box.client.get(f"/accounts/{box.account.id}/edit").get_data(as_text=True)
    assert "1 ausgeblendete Adresse" in html
    box.client.post(f"/accounts/{box.account.id}/plus-addresses/{box.rows()['tech-golem'].id}", data={"action": "show"})
    db.db.session.expire_all()
    box.cycle(imap)
    assert db.Feed.query.count() == 1 and not box.rows()


def test_failed_login_marks_all_feeds_and_the_search(box, db):
    a, b = box.feed("a"), box.feed("b", error_count=4)
    imap = Imap(News={})
    imap.fail = "Connection refused"
    sent = box.cycle(imap)
    db.db.session.expire_all()
    assert imap.logins == 1 and a.error_count == 1 and a.is_active and not b.is_active
    assert "feed_disabled" in [ev for ev, _kw in sent]
    assert box.account.plus_error and box.account.plus_scanned_at
    assert "Letzte Suche fehlgeschlagen" in box.client.get(f"/accounts/{box.account.id}/edit").get_data(as_text=True)
    imap.fail = None
    box.cycle(imap)
    db.db.session.expire_all()
    assert a.error_count == 0 and box.account.plus_error is None


def test_broken_mail_only_affects_its_feed(box, db):
    import worker
    a, b = box.feed("a"), box.feed("b")
    real = worker.sanitize_html
    with patch.object(worker, "sanitize_html", side_effect=lambda h: 1 / 0 if "Text 1" in h else real(h)):
        box.cycle(Imap(News={1: _mail(1, "news+a@example.com"), 2: _mail(2, "news+b@example.com")}))
    db.db.session.expire_all()
    assert a.error_count == 1 and b.error_count == 0 and _subjects(db, b) == {"Mail 2"}


def test_failing_detection_does_not_stop_the_feeds(box, db):
    a = box.feed("a")
    with patch.object(suggestions, "update", side_effect=RuntimeError("kaputt")):
        box.cycle(Imap(News={1: _mail(1, "news+a@example.com")}))
    db.db.session.expire_all()
    assert _subjects(db, a) == {"Mail 1"} and a.error_count == 0 and "kaputt" in box.account.plus_error


# ---------------------------------------------------------------------------
# Forms
# ---------------------------------------------------------------------------

def _create(box, **data):
    return box.client.post("/feeds/create", data={"mail_account_id": box.account.id, "title": "Golem",
                                                  "source": "plus", "plus_tag": "golem", **data})


def test_create_feed_on_plus_address(box, db):
    db.db.session.add(PlusAddress(account=box.account, tag="golem", sender="Golem Newsletter", mail_count=1))
    db.db.session.commit()
    html = box.client.get(f"/feeds/create?address={box.rows()['golem'].id}").get_data(as_text=True)
    assert 'value="Golem Newsletter"' in html and re.search(r'name="plus_tag"[^>]*value="golem"', html)
    assert _create(box, plus_tag="Golem").status_code == 302
    f = db.Feed.query.one()
    assert (f.plus_tag, f.imap_folder, f.source_label) == ("golem", "", "news+golem@example.com")
    db.db.session.expire_all()
    assert not box.rows()
    for url in ("/feeds", "/dashboard", f"/feeds/{f.id}/preview", f"/feeds/{f.id}/edit"):
        assert "news+golem@example.com" in box.client.get(url).get_data(as_text=True) or url.endswith("edit")


@pytest.mark.parametrize("data,text", [
    ({"plus_tag": "golem"}, "nutzt diese Adresse schon"),
    ({"plus_tag": "go lem"}, "darf nur Buchstaben"),
    ({"plus_tag": ""}, "darf nur Buchstaben"),
])
def test_rejected_address_keeps_the_form(box, db, data, text):
    box.feed("golem")
    r = _create(box, title="Mein Titel", category="Tech", **data)
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and text in html and 'value="Mein Titel"' in html and 'value="Tech"' in html
    assert db.Feed.query.count() == 1


def test_username_without_address_needs_the_setting(box, db):
    box.account.imap_user = "kim"
    db.db.session.commit()
    assert "Trage zuerst die E-Mail-Adresse" in _create(box).get_data(as_text=True)
    box.account.plus_address = "Alias@Example.org"
    db.db.session.commit()
    assert _create(box).status_code == 302
    f = db.Feed.query.one()
    assert f.plus_address == "Alias+golem@Example.org"
    box.cycle(Imap(News={1: _mail(1, "alias+golem@example.org")}))
    assert _subjects(db, f) == {"Mail 1"}


def test_foreign_suggestion_is_not_shown(box, db, login):
    db.db.session.add(PlusAddress(account=box.account, tag="geheim", sender="Kims Bank", mail_count=1))
    db.db.session.commit()
    row = box.rows()["geheim"]
    max_ = login("max", groups=["familie"])
    assert "geheim" not in max_.get("/feeds").get_data(as_text=True)
    assert "Kims Bank" not in max_.get(f"/feeds/create?address={row.id}", follow_redirects=True).get_data(as_text=True)
    assert max_.post(f"/accounts/{box.account.id}/plus-addresses/{row.id}").status_code == 404
    db.db.session.expire_all()
    assert not box.rows()["geheim"].hidden


def test_switch_between_folder_and_address(box, db):
    f = db.Feed(user_id=box.user.id, account=box.account, title="Golem", imap_folder="Golem")
    db.db.session.add(f)
    db.db.session.commit()
    data = {"mail_account_id": box.account.id, "title": "Golem"}
    box.client.post(f"/feeds/{f.id}/edit", data={**data, "source": "plus", "plus_tag": "golem"})
    db.db.session.expire_all()
    assert (f.plus_tag, f.imap_folder) == ("golem", "")
    box.client.post(f"/feeds/{f.id}/edit", data={**data, "source": "folder", "imap_folder": "Golem"})
    db.db.session.expire_all()
    assert (f.plus_tag, f.imap_folder) == (None, "Golem") and box.rows()["golem"].hidden


def test_unchanged_address_keeps_articles(box, db):
    f = box.feed("golem")
    db.db.session.add(db.Article(feed_id=f.id, article_hash="h", subject="alt"))
    db.db.session.commit()
    box.client.post(f"/feeds/{f.id}/edit", data={"mail_account_id": box.account.id, "title": "Neu",
                                                 "source": "plus", "plus_tag": "golem"})
    db.db.session.expire_all()
    assert f.title == "Neu" and _subjects(db, f) == {"alt"} and not box.rows()


def _save_account(box, **data):
    return box.client.post(f"/accounts/{box.account.id}/edit", follow_redirects=True, data={
        "name": "Post", "imap_host": "imap.example.com", "imap_port": 993, "imap_user": "news@example.com", **data})


def test_save_rules(box, db):
    _save_account(box, plus_folder="Abos", plus_address="", plus_detect="1", rule_prefix=["Tech-", "", "fam"],
                  rule_category=["Tech", "egal", "Familie"], rule_group=["", "", str(box.group.id)])
    db.db.session.expire_all()
    acc = box.account
    assert acc.plus_folder == "Abos" and acc.plus_detect and json.loads(acc.plus_rules_json) == [
        {"prefix": "tech", "category": "Tech", "group_id": None},
        {"prefix": "fam", "category": "Familie", "group_id": box.group.id}]
    _save_account(box, plus_folder="Abos", plus_address="")
    db.db.session.expire_all()
    assert not acc.plus_detect and acc.plus_rules == []


@pytest.mark.parametrize("data,text", [
    ({"rule_prefix": ["tech", "TECH"], "rule_category": ["", ""], "rule_group": ["", ""]}, "kommt doppelt vor"),
    ({"rule_prefix": ["te ch"], "rule_category": [""], "rule_group": [""]}, "nur Buchstaben und Ziffern"),
    ({"plus_address": "news+x@example.com"}, "ohne Plus-Teil"),
])
def test_invalid_settings_change_nothing(box, db, data, text):
    html = _save_account(box, name="Anders", plus_folder="X", **data).get_data(as_text=True)
    db.db.session.expire_all()
    assert text in html and box.account.plus_folder == "News" and box.account.name == "Post"


def test_plus_addresses_need_an_email_address(box, db):
    for data in ({"plus_detect": "1"}, {}):         # {}: a feed on a plus address exists
        html = _save_account(box, imap_user="kim", imap_pass="pw", plus_folder="News", **data).get_data(as_text=True)
        db.db.session.expire_all()
        assert "Benutzername ist keine E-Mail-Adresse" in html and box.account.imap_user == "news@example.com"
        box.feed("a") if data else None
    _save_account(box, imap_user="kim", imap_pass="pw", plus_folder="News", plus_address="kim@example.com")
    db.db.session.expire_all()
    assert box.account.imap_user == "kim" and box.account.base_address == "kim@example.com"


def test_rule_with_foreign_group_is_rejected(box, db, login):
    login("max", groups=["chef"])
    chef = db.Group.query.filter_by(name="chef").first()
    r = _save_account(box, plus_folder="News", rule_prefix=["x"], rule_category=[""], rule_group=[str(chef.id)])
    db.db.session.expire_all()
    assert r.status_code == 403 and box.account.plus_rules == []


def test_deleting_the_mailbox_removes_its_addresses(box, db):
    db.db.session.add(PlusAddress(account=box.account, tag="golem", mail_count=1, hidden=True))
    db.db.session.commit()
    box.client.post(f"/accounts/{box.account.id}/delete")
    db.db.session.expire_all()
    assert PlusAddress.query.count() == 0


def test_migration_adds_the_columns(db):
    """An installation with v14.2 gets the new columns; its feeds and mailboxes stay as they are."""
    from sqlalchemy import text
    s = db.db.session
    s.execute(text("DROP INDEX ix_feeds_account_tag"))
    s.execute(text("DROP TABLE plus_addresses"))
    s.execute(text("ALTER TABLE feeds DROP COLUMN plus_tag"))
    for col in ("folder", "address", "detect", "rules_json", "scanned_at", "error"):
        s.execute(text(f"ALTER TABLE mail_accounts DROP COLUMN plus_{col}"))
    s.execute(text("INSERT INTO mail_accounts (id, name, imap_host, imap_user, imap_pass_enc, is_default) VALUES (1,'a','h','u','p',0)"))
    s.execute(text("INSERT INTO feeds (id, feed_uuid, title, mail_account_id, imap_folder) VALUES (1,'u1','f',1,'Golem'),(2,'u2','g',1,'Heise')"))
    s.commit()
    db.run_migrations()
    acc = s.get(db.MailAccount, 1)
    assert (acc.plus_folder, acc.plus_detect, acc.plus_rules) == ("INBOX", False, [])
    assert [f.source_label for f in db.Feed.query.order_by(db.Feed.id)] == ["Golem", "Heise"]
