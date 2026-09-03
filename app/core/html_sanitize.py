"""
HTML sanitiser for admin-authored blog content.

Uses `nh3` (fast, Rust) when available. If nh3 is not installed it falls back to
a conservative stdlib parser so the app still boots and content stays safe —
scripts, styles, event handlers and javascript: URLs are always removed.
"""

import re
from html.parser import HTMLParser
from html import escape

ALLOWED_TAGS = {
    "p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6",
    "strong", "b", "em", "i", "u", "s", "strike", "sub", "sup", "mark", "small",
    "ul", "ol", "li", "blockquote", "pre", "code",
    "a", "img", "figure", "figcaption",
    "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption",
    "span", "div",
}
ALLOWED_ATTRS = {
    "a": {"href", "title", "target"},
    "img": {"src", "alt", "title", "width", "height", "loading", "data-align"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan", "scope"},
    "*": {"class"},
}
_URL_ATTRS = {"href", "src"}
_SAFE_URL = re.compile(r"^(https?:|mailto:|/|#|data:image/)", re.I)


def _nh3_clean(raw: str) -> str:
    import nh3

    return nh3.clean(
        raw or "",
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer",
        strip_comments=True,
    )


class _FallbackSanitizer(HTMLParser):
    """Minimal allowlist sanitiser used only when nh3 is unavailable."""

    _VOID = {"br", "hr", "img"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip_depth = 0  # inside <script>/<style>

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip_depth += 1
            return
        if tag not in ALLOWED_TAGS:
            return
        allowed = ALLOWED_ATTRS.get(tag, set()) | ALLOWED_ATTRS["*"]
        kept = []
        for name, value in attrs:
            name = (name or "").lower()
            if name.startswith("on") or name not in allowed:
                continue
            value = value or ""
            if name in _URL_ATTRS and not _SAFE_URL.match(value.strip()):
                continue
            kept.append(f'{name}="{escape(value, quote=True)}"')
        if tag == "a":
            kept.append('rel="noopener noreferrer"')
        attr_str = (" " + " ".join(kept)) if kept else ""
        self.out.append(f"<{tag}{attr_str}{' /' if tag in self._VOID else ''}>")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if tag in ALLOWED_TAGS and tag not in self._VOID:
            self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if self._skip_depth == 0:
            self.out.append(escape(data))


def _fallback_clean(raw: str) -> str:
    p = _FallbackSanitizer()
    p.feed(raw or "")
    p.close()
    return "".join(p.out)


def sanitize_html(raw: str) -> str:
    try:
        return _nh3_clean(raw)
    except ImportError:
        return _fallback_clean(raw)


def strip_tags(raw: str) -> str:
    """Return the visible text of an HTML string."""
    try:
        import nh3

        return nh3.clean(raw or "", tags=set(), attributes={})
    except ImportError:
        return re.sub(r"<[^>]+>", " ", raw or "")
