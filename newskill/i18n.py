"""Interface language and output formatting: locale selection, date filters, plural."""
from datetime import datetime, timezone

from babel import dates as babel_dates
from flask import g, request, has_request_context
from flask_babel import get_locale

from newskill import config
from newskill.config import LANGUAGES, DEFAULT_LANGUAGE
from newskill.settings import get_setting


def default_language():
    """Fallback language of this instance (Admin › General); used when neither profile nor browser decide."""
    lang = get_setting("default_language", DEFAULT_LANGUAGE)
    return lang if lang in LANGUAGES else DEFAULT_LANGUAGE

def _select_locale():
    """Profile setting first, then the browser's Accept-Language, then the instance default."""
    user = (getattr(g, "user", None) or getattr(g, "api_user", None)) if has_request_context() else None
    if user is not None and user.language in LANGUAGES:
        return user.language
    if has_request_context():
        # in the browser's order of preference; "de-AT" counts as "de", "*" decides nothing
        for tag, _quality in request.accept_languages:
            lang = tag.split("-")[0].lower()
            if lang in LANGUAGES:
                return lang
    return default_language()

def user_language(user):
    """Language for texts a user reads outside their own request (notifications)."""
    return user.language if user is not None and user.language in LANGUAGES else default_language()

# ---------------------------------------------------------------------------
# Jinja2 filters
# ---------------------------------------------------------------------------
# Date formats of the templates. Templates name the German strftime form (the app's original look);
# every other language gets the matching Babel pattern, so month names and order follow the language.
_DATE_PATTERNS = {
    "%d.%m.%Y %H:%M": "MMM d, y, HH:mm",
    "%d.%m.%Y":       "MMM d, y",
    "%d.%m. %H:%M":   "MMM d, HH:mm",
    "%d.%m.":         "MMM d",
}

def format_local(dt, fmt="%d.%m.%Y %H:%M"):
    """Format a date or an aware datetime for the current language (see _DATE_PATTERNS)."""
    lang = str(get_locale())
    if lang == "de" or fmt not in _DATE_PATTERNS:
        return dt.strftime(fmt)
    return babel_dates.format_datetime(dt, _DATE_PATTERNS[fmt], locale=lang) if isinstance(dt, datetime) \
        else babel_dates.format_date(dt, _DATE_PATTERNS[fmt], locale=lang)

def local_time(dt, fmt="%d.%m.%Y %H:%M"):
    """Format a timestamp from the DB (UTC, usually without tzinfo) in local time (TZ). All date output
    in templates goes through this, never directly through strftime."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return format_local(dt.astimezone(config.TZ), fmt)

def long_date(dt):
    """Weekday and full date in the current language, e.g. "Thursday, December 10, 2026"."""
    return babel_dates.format_date(dt, "full", locale=str(get_locale()))

def plural(n, singular, plural_form, with_number=True):
    """Returns "1 feed" / "2 feeds" – also with a verb: plural(n, 'feed was', 'feeds were').
    with_number=False returns only the word when the number stands separately (e.g. in stat pills)."""
    word = singular if n == 1 else plural_form
    return f"{n} {word}" if with_number else word
