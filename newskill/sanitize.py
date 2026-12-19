"""HTML sanitizing for articles – used by the worker and by resanitize_pending()."""
import re
from urllib.parse import urljoin
import bleach
from bleach.css_sanitizer import CSSSanitizer

_ALLOWED_TAGS = [
    'a','abbr','b','blockquote','br','caption','cite','code','col','colgroup',
    'dd','del','details','div','dl','dt','em','figcaption','figure','h1','h2',
    'h3','h4','h5','h6','hr','i','img','ins','li','ol','p','pre','s','section',
    'small','span','strong','sub','summary','sup','table','tbody','td','tfoot',
    'th','thead','tr','u','ul',
]
_ALLOWED_ATTRS = {
    # no class: the mail's <style> is dropped, so classes would have no effect – unless they are named like
    # classes of the app (header, container, btn …) and then break the article view
    '*':    ['style', 'dir'],
    'a':    ['href', 'title', 'target', 'rel'],
    'img':  ['src', 'alt', 'width', 'height', 'style'],
    'td':   ['colspan', 'rowspan', 'align', 'valign'],
    'th':   ['colspan', 'rowspan', 'align', 'valign'],
    'col':  ['span', 'width'],
    'table':['border', 'cellpadding', 'cellspacing', 'width', 'align'],
}
_CSS_SANITIZER = CSSSanitizer(allowed_css_properties=[
    'color','background-color','background','font-size','font-weight','font-family',
    'font-style','text-align','text-decoration','margin','margin-top','margin-bottom',
    'margin-left','margin-right','padding','padding-top','padding-bottom',
    'padding-left','padding-right','border','border-top','border-bottom',
    'border-left','border-right','border-radius','width','max-width','height',
    'display','line-height','vertical-align','float','clear','overflow',
    'white-space','word-break',
])

def _allow_attrs(tag, name, value):
    allowed = _ALLOWED_ATTRS.get(tag, []) + _ALLOWED_ATTRS.get('*', [])
    if name not in allowed:
        return False
    # Absolute URLs only: a relative one would point to Newskill in the reader or web reader
    if tag == 'img' and name == 'src':
        return value.startswith(('https://', 'http://', 'data:image/'))
    if tag == 'a' and name == 'href':
        return value.startswith(('https://', 'http://', 'mailto:'))
    return True

# Raise this when stored articles should be re-sanitized (see run_migrations)
SANITIZE_VERSION = 4

_IMG_TAG = re.compile(r'<img\b[^>]*>', re.IGNORECASE)
# Tracking pixels: tiny, invisible or under a typical open-tracking URL
_TINY = 3
_TRACKING_PATH = re.compile(r'/(?:track(?:ing)?/open|open\.php|wf/open|_t/open|beacon|pixel)'
                            r'(?!\.(?:png|jpe?g|webp|svg|avif)\b)(?:[/._?]|$)', re.IGNORECASE)
_LAZY_ATTRS = ('data-src', 'data-lazy-src', 'data-original')
_URL_ATTR = re.compile(r'(\s(?:href|src)\s*=\s*)(["\'])(.*?)\2', re.IGNORECASE | re.DOTALL)
_BASE_HREF = re.compile(r'<base\b[^>]*\bhref\s*=\s*(["\'])(https?://[^"\']+)\1', re.IGNORECASE)

def _attr(tag, name):
    """Attribute value from a tag, also unquoted (raw mail HTML, before bleach)."""
    m = re.search(r'\s' + name + r'\s*=\s*(?:(["\'])(.*?)\1|([^\s"\'>]+))', tag, re.IGNORECASE | re.DOTALL)
    return (m.group(2) if m.group(1) else m.group(3)).strip() if m else None

def _px(value):
    m = re.match(r'\s*(\d+(?:\.\d+)?)\s*(?:px)?\s*(?:!\s*important)?\s*$', value or '', re.IGNORECASE)
    return float(m.group(1)) if m else None

def is_tracking_img(tag):
    """True for tracking pixels: width or height at most 3 px, hidden via CSS or a typical open-tracking URL.
    Such images tell the sender when and where the article was read."""
    style = (_attr(tag, 'style') or '').lower()
    sizes = [_px(_attr(tag, 'width')), _px(_attr(tag, 'height'))]
    sizes += [_px(v) for v in re.findall(r'(?:^|;)\s*(?:max-)?(?:width|height)\s*:\s*([^;]+)', style)]
    if any(v is not None and v <= _TINY for v in sizes):
        return True
    if re.search(r'display\s*:\s*none|visibility\s*:\s*hidden', style):
        return True
    return bool(_TRACKING_PATH.search(_attr(tag, 'src') or ''))

def _promote_lazy(tag):
    """Lazy images: if the real URL is only in data-src (or similar), it moves to src – readers do not lazy-load."""
    # relative values too: _absolutize makes them absolute with <base href>, otherwise bleach filters them out
    lazy = next((v for v in (_attr(tag, a) for a in _LAZY_ATTRS)
                 if v and not re.match(r'^\s*(data|javascript):', v, re.IGNORECASE)), None)
    if not lazy:
        return tag
    src = _attr(tag, 'src')
    if src and not src.startswith('data:'):     # real image present, placeholders are data: GIFs/SVGs
        return tag
    tag = re.sub(r'\ssrc\s*=\s*(?:(["\']).*?\1|[^\s"\'>]+)', '', tag, flags=re.IGNORECASE | re.DOTALL)
    return tag[:4] + ' src="' + lazy.replace('"', '&quot;') + '"' + tag[4:]

def _absolutize(html, base):
    """//host/x becomes https, relative URLs become absolute with <base href>; without a base they stay and are dropped by the filter."""
    def fix(m):
        url = m.group(3).strip()
        if url.startswith('//'):
            url = 'https:' + url
        elif base and not re.match(r'^[a-z][a-z0-9+.-]*:', url, re.IGNORECASE) and not url.startswith('#'):
            url = urljoin(base, url)
        return f'{m.group(1)}{m.group(2)}{url}{m.group(2)}'
    return _URL_ATTR.sub(fix, html)

# Hidden elements (preheader text, hidden duplicates …): invisible in the mail and the web reader, but feed readers
# drop inline styles and would show them. Only display:none and the hidden attribute count: other hiding styles
# (visibility, max-height:0, mso-hide) are revealed by media queries, child styles or non-Outlook clients.
# Quoted values only after "=", so a stray quote in an unquoted value makes the match fail instead of
# swallowing the following tags.
_TAG_ATTRS = r'((?:[^>"\']|=\s*"[^"]*"|=\s*\'[^\']*\')*)>'
_START_TAG = re.compile(r'<([a-zA-Z][a-zA-Z0-9]*)\b' + _TAG_ATTRS)
_ANY_TAG = re.compile(r'<(/?)([a-zA-Z][a-zA-Z0-9]*)\b' + _TAG_ATTRS)
_DISPLAY_NONE = re.compile(r'(?:^|;)\s*display\s*:\s*none\b', re.IGNORECASE)
_VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'source', 'track', 'wbr'}
# Filler characters newsletters put behind the preheader so the inbox preview shows nothing else
_FILLER = (r'(?:[\u034f\u00ad\u2007\u200b-\u200d\u2060\ufeff]|&shy;|&zwn?j;'
           r'|&#x(?:34f|ad|2007|200[bcd]|2060|feff);|&#(?:847|173|8199|820[345]|8288|65279);)')
_FILLER_RUN = re.compile(r'(?:' + _FILLER + r'(?:\s|&nbsp;|&#xa0;|&#160;|\u00a0)*){3,}', re.IGNORECASE)

def _is_hidden(attrs):
    if _DISPLAY_NONE.search(_attr(attrs, 'style') or ''):
        return True
    names = re.sub(r'=\s*(?:"[^"]*"|\'[^\']*\'|[^\s"\'>]+)', '', attrs)    # attribute names only, values removed
    return bool(re.search(r'(?:^|\s)hidden(?:\s|/|$)', names, re.IGNORECASE))

def _mark_hidden(html):
    """Gives hidden start tags display:none, the one hiding style bleach keeps."""
    def mark(m):
        tag, attrs = m.group(1), m.group(2)
        if not _is_hidden(attrs) or _DISPLAY_NONE.search(_attr(attrs, 'style') or ''):
            return m.group(0)
        attrs = re.sub(r'\sstyle\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s"\'>]+)', '', attrs, flags=re.IGNORECASE)
        return f'<{tag} style="display:none"{attrs}>'
    return _START_TAG.sub(mark, html)

def _drop_hidden(html):
    """Removes elements with display:none including their content; expects balanced HTML (bleach output)."""
    out, pos, skip = [], 0, None     # skip = [tag name, nesting depth of that name]
    for m in _ANY_TAG.finditer(html):
        closing, name = m.group(1), m.group(2).lower()
        if skip:
            if name == skip[0] and name not in _VOID:
                skip[1] += -1 if closing else 1
                if skip[1] == 0:
                    skip, pos = None, m.end()
            continue
        if not closing and _DISPLAY_NONE.search(_attr(m.group(3), 'style') or ''):
            out.append(html[pos:m.start()])
            pos = m.end()
            if name not in _VOID and not m.group(3).rstrip().endswith('/'):
                skip = [name, 1]
    if skip:                         # unclosed hidden element: drop the rest
        return ''.join(out)
    out.append(html[pos:])
    return ''.join(out)

def sanitize_html(html):
    # <base href> lives in the <head>, so read it before the <head> is removed
    base = _BASE_HREF.search(html)
    # Strip tags whose text content must not leak (style/script/head)
    html = re.sub(r'<(style|script|head)[^>]*>.*?</\1>', '', html, flags=re.DOTALL | re.IGNORECASE)
    html = _IMG_TAG.sub(lambda m: '' if is_tracking_img(m.group(0)) else _promote_lazy(m.group(0)), html)
    html = _absolutize(html, base.group(2) if base else None)
    html = bleach.clean(_mark_hidden(html), tags=_ALLOWED_TAGS, attributes=_allow_attrs,
                        css_sanitizer=_CSS_SANITIZER, strip=True)
    return _FILLER_RUN.sub(' ', _drop_hidden(html))
