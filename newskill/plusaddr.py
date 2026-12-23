"""Plus addresses (name+tag@example.com): parse them, find them in mail headers, match prefix rules.
Pure functions without database access; what happens with the tags found is in newskill/suggestions.py."""
import re
from email.utils import getaddresses

# Where the address the mail was sent to can show up. To/Cc is enough for most newsletters; the others are
# written by mail servers and are needed when the recipient only got a blind copy.
RECIPIENT_HEADERS = ("To", "Cc", "Delivered-To", "X-Original-To", "Envelope-To", "X-Envelope-To")
TAG_MAX = 64
_TAG_RE = re.compile(r"[a-z0-9](?:[a-z0-9._+-]*[a-z0-9])?")
_PREFIX_RE = re.compile(r"[a-z0-9]{1,20}")
_SEPARATORS = "-._+"
_SPLIT_RE = re.compile(r"[-._+]+")

def split_address(address):
    """(local part, domain) in lower case, None if it is not an email address."""
    local, at, domain = (address or "").strip().lower().rpartition("@")
    return (local, domain) if at and local and domain and " " not in local + domain else None

def clean_tag(raw):
    """Tag as stored (lower case); "" if it is not usable."""
    tag = (raw or "").strip().lower()
    return tag if len(tag) <= TAG_MAX and _TAG_RE.fullmatch(tag) else ""

def clean_prefix(raw):
    """Prefix of a rule without a trailing separator; "" if it is not usable."""
    prefix = (raw or "").strip().lower().rstrip(_SEPARATORS)
    return prefix if _PREFIX_RE.fullmatch(prefix) else ""

def with_tag(address, tag):
    """name@example.com + golem → name+golem@example.com; without an address just +golem"""
    if not address:
        return f"+{tag}"
    local, _at, domain = address.strip().rpartition("@")
    return f"{local}+{tag}@{domain}"

def tags_of(msg, bases):
    """Tags of all plus addresses in the recipient headers that belong to one of the bases
    (set of split_address results). Other people's plus addresses do not count."""
    # Each header on its own and not strict: the strict parser drops everything as soon as one value looks odd,
    # even the common "a@b.c <a@b.c>". A wrong guess does no harm, only the mailbox's own bases count.
    values = (str(v) for h in RECIPIENT_HEADERS for v in msg.get_all(h, []))
    tags = set()
    for _name, address in (pair for v in values for pair in getaddresses([v], strict=False)):
        parts = split_address(address)
        if not parts:
            continue
        name, plus, raw = parts[0].partition("+")
        tag = clean_tag(raw) if plus else ""
        if tag and (name, parts[1]) in bases:
            tags.add(tag)
    return tags

def match_rule(rules, tag):
    """(rule, rest of the tag) if the tag starts with the prefix of a rule and a separator, else (None, "").
    "tech" matches "tech-golem", but neither "technik" nor "tech"."""
    prefix, *rest = _SPLIT_RE.split(tag, maxsplit=1)
    rule = next((r for r in rules if r["prefix"] == prefix), None) if rest else None
    return (rule, rest[0]) if rule else (None, "")

def title_from_tag(tag):
    """heise-security → Heise Security"""
    return " ".join(w[:1].upper() + w[1:] for w in _SPLIT_RE.split(tag) if w)
