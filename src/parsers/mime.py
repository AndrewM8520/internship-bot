"""MIME handling shared by every email parser.

Alert emails are multipart/alternative: a plain-text part that is usually a
degraded summary, and an HTML part that carries the real structure. The HTML
part is what parsers work from -- the text part frequently drops the location
or the closing date entirely.

Nothing here knows about any particular sender. Sender-specific structure
belongs in that sender's module.
"""

from __future__ import annotations

import html as html_module
import re
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parsedate_to_datetime
from datetime import date

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t\r\f\v]+")
_WS_ANY = re.compile(r"\s+")
_BLANKLINES = re.compile(r"\n{3,}")
_SCRIPT_STYLE = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)
_BLOCK_BREAK = re.compile(
    r"</?(?:br|p|div|tr|table|li|ul|ol|h[1-6]|td)\b[^>]*>", re.IGNORECASE
)
#: Tolerates a missing </a>: an anchor then runs to the next one or to the end
#: of the document. Bulk senders do emit unclosed tags, and quoted-printable
#: soft breaks can truncate a body mid-tag -- neither should cost the whole
#: message, since a dropped anchor is a dropped listing.
#:
#: Group 3 is the closing tag, or "" when there was none. link_text() needs
#: that distinction: real templates put block elements INSIDE the anchor
#: (SEEK Grad wraps the job title in an <h2>), so clipping at the first block
#: tag unconditionally throws the title away.
_ANCHOR = re.compile(
    r"<a\b[^>]*?href\s*=\s*[\"']([^\"']+)[\"'][^>]*>(.*?)(</a>|(?=<a\b)|$)",
    re.IGNORECASE | re.DOTALL,
)

#: Attribute carrying a human label, in preference order.
_TITLE_ATTR = re.compile(r"\btitle\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
_ALT_ATTR = re.compile(r"\balt\s*=\s*[\"']([^\"']*)[\"']", re.IGNORECASE)
#: Gmail/Outlook hide preheader text; it is not part of any listing.
_PREHEADER = re.compile(
    r"<div[^>]*(?:display\s*:\s*none|max-height\s*:\s*0)[^>]*>.*?</div>",
    re.IGNORECASE | re.DOTALL,
)


def decode_header_value(raw: str | None) -> str:
    """RFC 2047 header -> str. Never raises on malformed input."""
    if not raw:
        return ""
    try:
        return _WS.sub(" ", str(make_header(decode_header(raw)))).strip()
    except (UnicodeDecodeError, LookupError, ValueError):
        return _WS.sub(" ", raw).strip()


def part_text(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except (LookupError, UnicodeDecodeError):
        return payload.decode("utf-8", errors="replace")


def bodies(msg: Message) -> tuple[str, str]:
    """Return (html, plain). Either may be "".

    Takes the LONGEST part of each type rather than the first: forwarded and
    multipart/related mail can carry a short wrapper part ahead of the real
    body.
    """
    html_parts: list[str] = []
    text_parts: list[str] = []

    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() == "multipart":
            continue
        disposition = (part.get("Content-Disposition") or "").lower()
        if "attachment" in disposition:
            continue
        content_type = part.get_content_type()
        if content_type == "text/html":
            html_parts.append(part_text(part))
        elif content_type == "text/plain":
            text_parts.append(part_text(part))

    html = max(html_parts, key=len) if html_parts else ""
    plain = max(text_parts, key=len) if text_parts else ""
    return html, plain


def strip_html(fragment: str) -> str:
    """HTML -> readable text, preserving block boundaries as newlines."""
    if not fragment:
        return ""
    text = _SCRIPT_STYLE.sub(" ", fragment)
    text = _BLOCK_BREAK.sub("\n", text)
    text = _TAG.sub(" ", text)
    text = html_module.unescape(text)
    text = _WS.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    return _BLANKLINES.sub("\n\n", text).strip()


def text_lines(fragment: str) -> list[str]:
    """strip_html(), as its non-blank lines.

    What every card-shaped parser reads its fields off: one block of HTML per
    listing, one field per line.
    """
    return [ln.strip() for ln in strip_html(fragment).split("\n") if ln.strip()]


def link_text(inner: str, *, closed: bool = True) -> str:
    """Anchor text.

    An anchor that was properly closed is taken whole, block elements and all
    -- templates really do put the job title in an `<h2>` inside the link.
    Only an UNCLOSED anchor is clipped at the first block tag, because there
    the match ran to the end of the document and would otherwise swallow the
    rest of the page into the title.
    """
    inner = inner or ""
    if not closed:
        cut = _BLOCK_BREAK.search(inner)
        if cut:
            inner = inner[:cut.start()]
    return strip_html(inner).strip()


def anchors(fragment: str) -> list[tuple[str, str]]:
    """Every (href, link text) in document order.

    The workhorse of email parsing: in most alert templates the job title is
    the anchor text and the apply link is its href, so the anchor list is the
    listing list once the chrome is filtered out. Where the title is not in
    the anchor text at all, see attr_label().
    """
    return [
        (clean_href(href), link_text(inner, closed=bool(close)))
        for href, inner, close in _ANCHOR.findall(fragment or "")
    ]


def clean_href(href: str) -> str:
    """Decode and de-fold one href.

    Two things happen to URLs in email and both break naive handling:

    * They arrive HTML-escaped (`?actor_id=x&amp;email_id=y`). Left encoded,
      the query splits into `actor_id` and `amp;email_id`, so the second
      parameter matches nothing in links._TRACKING_PARAMS and the send id
      survives cleaning.
    * Long ones are line-folded by the sender, so a real href can contain a
      newline mid-token (SEEK does this). A URL cannot contain whitespace, so
      removing all of it is lossless -- and leaving it in would put a newline
      into a stored URL and from there into a spreadsheet cell.
    """
    return _WS_ANY.sub("", html_module.unescape(href or "").strip())


def anchor_blocks(fragment: str, keep) -> list[tuple[str, str, str]]:
    """Split a body into one block per job, delimited by its own link.

    Returns (href, anchor text, block html) per kept anchor, where a block
    runs from that anchor to the next kept one -- which is where that
    listing's company, location and dates sit.

    `keep(href, text) -> bool` is the per-source rule for "this anchor is a
    listing, not chrome". Templates differ wildly in markup but they all put
    each job behind its own link, so this is the one structural assumption
    worth sharing across parsers.
    """
    positions: list[tuple[int, str, str]] = []
    for match in _ANCHOR.finditer(fragment or ""):
        href = clean_href(match.group(1))
        text = link_text(match.group(2), closed=bool(match.group(3)))
        if keep(href, text):
            positions.append((match.start(), href, text))

    blocks = []
    for i, (start, href, text) in enumerate(positions):
        end = positions[i + 1][0] if i + 1 < len(positions) else len(fragment)
        blocks.append((href, text, fragment[start:end]))
    return blocks


def attr_label(tag_html: str, *, strip_prefix: str = "") -> str:
    """A human label from a tag's `title=` or `alt=` attribute.

    Templates that render the title as an image, or wrap it in markup the
    text extractor flattens, still label the link for accessibility:
    `title="Apply to Mechanical Engineering Internships"`,
    `alt="AECOM logo"`. That attribute is often the cleanest copy of the
    field in the whole message.
    """
    found = _TITLE_ATTR.search(tag_html or "") or _ALT_ATTR.search(tag_html or "")
    if not found:
        return ""
    label = html_module.unescape(found.group(1)).strip()
    if strip_prefix and label.lower().startswith(strip_prefix.lower()):
        label = label[len(strip_prefix):].strip()
    return _WS.sub(" ", label)


def drop_preheader(fragment: str) -> str:
    return _PREHEADER.sub(" ", fragment or "")


def sent_date(msg: Message) -> date | None:
    """The message's Date header, as a date. None if absent or unparseable.

    Used as the posted_date floor: an alert cannot be advertising a job that
    was posted after the alert was sent.
    """
    raw = msg.get("Date")
    if not raw:
        return None
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    return parsed.date() if parsed else None
