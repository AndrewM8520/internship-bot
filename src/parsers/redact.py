"""Strip personal data out of an alert email before it becomes a fixture.

`tests/fixtures/email/` gets committed. Every file in it started life as real
mail addressed to a real person, carrying the alert inbox address, delivery
routing, and per-recipient tracking tokens that identify the subscriber.

The hard constraint is that redaction must not make the fixture unrepresentative.
Flattening click-wrapper URLs down to their destinations would produce fixtures
that pass while the real parser fails, because unwrapping those wrappers is
most of what src/parsers/links.py does. So the wrapper SHAPE is preserved and
the destination is left intact; only the identifying token is replaced.
"""

from __future__ import annotations

import base64
import email
import json
import re
from email.charset import QP, Charset
from urllib.parse import quote, unquote

PLACEHOLDER_ADDRESS = "alerts@example.com"
PLACEHOLDER_TOKEN = "REDACTED-TRACKING-TOKEN"

#: Dropped entirely -- delivery routing and signatures. No parser reads these.
DROP_HEADERS = frozenset({
    "received", "delivered-to", "return-path", "x-original-to", "x-received",
    "dkim-signature", "arc-seal", "arc-message-signature",
    "arc-authentication-results", "authentication-results",
    "x-google-dkim-signature", "x-gm-message-state", "x-google-smtp-source",
    "x-gm-gg", "x-gm-features", "feedback-id", "x-campaign-id",
    "x-mailer-recptid", "x-report-abuse", "x-sg-eid", "x-sg-id",
    # Found on real SEEK Grad mail: both carry the per-send bounce address
    # (0108019ff...-000000@bounce-k2if.gradconnection.com), which is a
    # subscriber-scoped identifier even though it is not the inbox address.
    "received-spf", "message-id", "x-ses-outgoing", "x-original-sender",
    "x-original-authentication-results", "x-mailgun-sending-ip", "x-envelope-from",
    "errors-to", "bounces-to", "x-complaints-to", "precedence",
    # Found on real Prosple (customer.io via Mailgun) and Indeed (SparkPost)
    # mail. Every one of these carries a subscriber-scoped value in a place no
    # body-level rule looks:
    #   X-Mailgun-Sid          base64 of ["…","<the inbox address>","…"]
    #   X-Mailer               "Customer.io (<email_id>; …)"
    #   X-Mailgun-Variables    {"email_id": "<the subscriber's id>"}
    #   X-MSFBL                base64 SparkPost message/recipient ids
    #   List-ID                <jobalert.<the alert's id>.indeed.com>
    "x-mailgun-sid", "x-mailer", "x-mailgun-variables", "x-msfbl",
    "list-id", "x-feedback-id", "x-mailgun-native-send", "x-mailgun-dkim",
    "x-mailgun-track-clicks", "x-mailgun-track-opens",
    # Prosple puts the READER'S PROFILE in custom headers -- the study fields,
    # location preferences and work rights I entered on their site, plus the
    # ids of every job recommended to me. None of it is listing data and all
    # of it is personal.
    "recommendation_job_ids", "sponsored_job_ids", "work_rights_text", "filters",
    # Found on the Macquarie newsletter, which arrives FORWARDED from my
    # university Outlook: Exchange stamps the forwarder's tenant id, an
    # encrypted user principal name and a thread index on the way out.
    "thread-index", "thread-topic", "msip_labels", "x-originatororg",
    "references", "in-reply-to",
})

#: Header-name PREFIXES dropped wholesale. Exchange's `x-ms-*`,
#: `x-microsoft-*` and `x-forefront-*` families are dozens of per-tenant
#: routing and antispam values and not one of them is listing data.
DROP_HEADER_PREFIXES = ("x-ms-", "x-microsoft-", "x-forefront-")

#: Replaced with the placeholder recipient.
RECIPIENT_HEADERS = ("To", "Cc", "Bcc", "List-Unsubscribe", "List-Unsubscribe-Post",
                     "X-Forwarded-To", "Reply-To")

#: Domains whose addresses identify the USER. Sender/employer domains are kept,
#: because parsers key off them and flattening every address would make the
#: fixture unrepresentative.
PERSONAL_DOMAINS = (b"gmail.com", b"googlemail.com", b"hotmail.com",
                    b"outlook.com", b"live.com", b"yahoo.com", b"icloud.com")

_EMAIL_RE = re.compile(rb"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL_RE = re.compile(rb"https?://[^\s\"'<>\\)]+")
#: A quoted link, spaces included. Glassdoor writes `keywords=mechanical
#: intern&JAK=<token>` with the space unescaped; _URL_RE stops there, so
#: everything after it reached two committed fixtures unredacted.
_HREF_RE = re.compile(rb"(href\s*=\s*([\"']))(https?://[^\"'<>]*)(?=\2)", re.IGNORECASE)
#: A query parameter that is itself a token, with no name. LinkedIn sends one
#: ending in `=` padding, so _redact_query reads the token as the NAME and
#: keeps it. The shortest seen is 28 characters; the longest real name is 26
#: (`originToLandingJobPostings`).
_BARE_TOKEN = re.compile(rb"([?&](?:amp;)?)([A-Za-z0-9_-]{27,})(?![A-Za-z0-9_.:%-])")
_MIN_TOKEN_LEN = 20

#: Hosts whose path IS the job identity. src/parsers/links.py extracts the
#: native id from these paths, so nothing in them may be touched -- redacting
#: `arup-vacation-2027` would produce a fixture that passes while the real
#: parser fails, which is worse than having no fixture at all.
_IDENTITY_HOSTS = (
    b"gradconnection.com", b"seekgrad.com.au", b"seek.com.au", b"prosple.com",
    b"indeed.com", b"linkedin.com", b"adzuna.com",
)


def _keep_business_addresses(match: re.Match) -> bytes:
    address = match.group(0)
    domain = address.split(b"@")[-1].lower().rstrip(b".")
    return PLACEHOLDER_ADDRESS.encode() if domain in PERSONAL_DOMAINS else address


def _looks_like_a_slug(segment: bytes) -> bool:
    """Word-shaped, hyphen-separated -> editorial slug, not a token.

    'arup-vacation-program-2027' is a slug; '0100019abc...xyz012345' is not.
    """
    parts = [p for p in re.split(rb"[-_.]", segment) if p]
    words = [p for p in parts if p.isalpha() and len(p) >= 3]
    if len(words) < 2:
        return False
    return sum(len(w) for w in words) >= len(segment) * 0.4


def _is_destination(segment: bytes) -> bool:
    """A wrapper segment that decodes to the real URL must survive."""
    text = segment.decode("ascii", "ignore")
    if unquote(text).startswith(("http://", "https://")):
        return True
    from src.parsers.links import _try_base64
    return bool(_try_base64(text))


#: Keys inside a base64'd JSON wrapper payload that identify the SUBSCRIBER
#: rather than the job. Everything not in _JSON_KEEP_KEYS is dropped outright.
_JSON_KEEP_KEYS = ("href", "url", "link", "destination")
#: Query params inside the surviving href that repeat the subscriber id.
_JSON_HREF_SCRUB = ("utm_content", "utm_term", "email_id")


def _scrub_href(href: str) -> str:
    """Blank the params inside a wrapper's href that carry the subscriber id."""
    head, sep, query = href.partition("?")
    if not sep:
        return href
    kept = []
    for pair in query.split("&"):
        key = pair.split("=", 1)[0]
        if key.lower() in _JSON_HREF_SCRUB:
            kept.append(f"{key}={PLACEHOLDER_TOKEN}")
        else:
            kept.append(pair)
    return head + "?" + "&".join(kept)


def _redact_b64_json(segment: bytes) -> bytes | None:
    """Rewrite a base64'd JSON wrapper payload in place, or None if it is not one.

    customer.io -- which is what Prosple's whole alert is built from -- puts
    `{"email_id": <the subscriber's id>, "href": <the job>}` in the path,
    base64'd. Both halves matter and they pull in opposite directions:
    `email_id` must not reach a committed fixture, and `href` must survive or
    src/parsers/links.py has nothing to unwrap and the fixture proves nothing.

    So the payload is decoded, reduced to its destination, and re-encoded --
    keeping the wrapper shape the module docstring insists on, rather than
    replacing the whole segment with a placeholder the way an opaque token is
    handled.
    """
    from src.parsers.links import decode_b64_segment

    text = segment.decode("ascii", "ignore")
    decoded = decode_b64_segment(text)
    if not decoded or not decoded.lstrip().startswith("{"):
        return None
    try:
        payload, _end = json.JSONDecoder().raw_decode(decoded.lstrip())
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None

    rebuilt: dict[str, str] = {}
    for key in _JSON_KEEP_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            rebuilt[key] = _scrub_href(value)
    if not rebuilt:
        return None
    # The placeholder is kept under the original key so the fixture still
    # LOOKS like what customer.io sends -- a payload with the key missing
    # entirely would be a shape the parser never meets in production.
    rebuilt["email_id"] = PLACEHOLDER_TOKEN

    encoded = base64.urlsafe_b64encode(
        json.dumps(rebuilt, separators=(",", ":")).encode("utf-8")
    ).rstrip(b"=")
    return encoded


#: Paths on an identity host that are still per-subscriber, not job identity.
#: `/update` and `/alerts` are Indeed's:
#: `subscriptions.indeed.com/update/<the saved search's id>` sits on
#: indeed.com, so without them the identity-host allowlist keeps the whole
#: path and publishes the alert id.
_PERSONAL_PATHS = (b"/unsubscribe", b"/track-link", b"/dashboard", b"/profile",
                   b"/manage", b"/preferences", b"/verify", b"/reset",
                   b"/account", b"/settings", b"/optout", b"/opt-out",
                   b"/update", b"/alerts", b"/subscription")

#: Query values worth keeping: the ones links.native_id() reads.
_KEEP_QUERY_KEYS = (b"jk", b"jobid", b"job_id", b"currentjobid", b"vacancyid",
                    # Glassdoor's listing id; the parser rebuilds the URL from it.
                    b"joblistingid")


def _redact_query(query: bytes) -> bytes:
    """Drop every query value except the ones that carry job identity.

    Real SEEK Grad links carry `actor_id=<the subscriber's uuid>` on every
    single job link in the message. Keeping the path but not the query would
    have published that in the fixture.
    """
    kept = []
    for pair in query.split(b"&"):
        key, _sep, value = pair.partition(b"=")
        # Bodies are HTML, so the separator is often `&amp;` and the split
        # leaves "amp;" on the next key. Unstripped, Glassdoor's
        # `&amp;jobListingId=` never matched the keep list and every id in
        # the fixture was blanked -- 0 listings parsed (2026-10-18). The
        # written key keeps its prefix and its case: the fixture has to look
        # like the mail.
        name = key.lower()
        if name.startswith(b"amp;"):
            name = name[4:]
        if name in _KEEP_QUERY_KEYS:
            kept.append(pair)
        elif value and _is_destination(value):
            # A wrapper that carries its destination in the QUERY, not the
            # path: CareerHub's `et.careerhub.com.au/Link/v1/<token>?url=
            # https%3a%2f%2fwww.careerhub.mq.edu.au%2f...`. Blanking it left
            # a fixture whose 91 job links unwrapped to nothing, so the
            # parser found 0 -- the "passes while the real parser fails"
            # failure the module docstring describes, in reverse. The
            # destination is itself a URL, so it gets the same treatment
            # before it is put back.
            inner = unquote(value.decode("ascii", "ignore")).encode()
            kept.append(key + b"=" + quote(_redact_url(inner), safe="").encode())
        elif name:
            kept.append(key + b"=" + PLACEHOLDER_TOKEN.encode())
    return b"&".join(kept)


def _redact_url(url: bytes) -> bytes:
    from src.parsers.links import _looks_like_wrapper

    head, sep, query = url.partition(b"?")
    host = head.split(b"//", 1)[-1].split(b"/", 1)[0].lower()
    path = head[len(head.split(b"//", 1)[0]) + 2 + len(host):]

    # `click.gradconnection.com` ends with an identity host but is a wrapper,
    # and its path is where the per-send token lives. Wrapper subdomains do
    # not inherit the allowlist -- and neither do per-subscriber paths on the
    # real host: /unsubscribe/<uuid> and /track-link/<uuid> identify the
    # reader, not the job.
    is_wrapper = _looks_like_wrapper(host.decode("ascii", "ignore"))
    on_identity_host = any(host.endswith(h) for h in _IDENTITY_HOSTS)
    personal = any(marker in path.lower() for marker in _PERSONAL_PATHS)

    if on_identity_host and not is_wrapper and not personal:
        return head + (sep + _redact_query(query) if sep else b"")

    out = []
    for segment in head.split(b"/"):
        # Checked before the length rule: a JSON payload is long and not
        # slug-shaped, so the generic rule would replace it wholesale and take
        # the job URL with it.
        rewritten = _redact_b64_json(segment) if len(segment) >= _MIN_TOKEN_LEN else None
        if rewritten is not None:
            out.append(rewritten)
        elif (len(segment) >= _MIN_TOKEN_LEN
                and not _looks_like_a_slug(segment)
                and not _is_destination(segment)):
            out.append(PLACEHOLDER_TOKEN.encode())
        else:
            out.append(segment)
    rebuilt = b"/".join(out)
    return rebuilt + (sep + _redact_query(query) if sep else b"")


def redact_tracking_tokens(raw: bytes) -> bytes:
    """Replace per-send tracking tokens, keeping every URL still parseable.

        https://click.host.com/CL0/<encoded destination>/1/<per-send token>
                                    ^^^^ must survive     ^^^^ must not

    Three things are protected: the encoded destination (links.unwrap() reads
    it), anything on a job host (links.native_id() reads it), and
    word-shaped slugs.
    """
    raw = _HREF_RE.sub(lambda m: m.group(1) + _redact_url(m.group(3)), raw)
    raw = _URL_RE.sub(lambda m: _redact_url(m.group(0)), raw)
    return _BARE_TOKEN.sub(rb"\1" + PLACEHOLDER_TOKEN.encode(), raw)


def _redact_parts(msg, inbox: str = "") -> None:
    """Redact each text part's DECODED payload, in place.

    Doing this on the raw bytes does not work, and failing to notice that is
    how `otpToken` reached a committed fixture: real alert bodies are
    quoted-printable, so on the wire a URL reads

        ...?otpToken=3DNzBkNWIwNjMx=\\n YTg4ZmZjZGVj...

    with `=3D` for `=` and soft line breaks mid-token. A URL regex over that
    matches fragments, and the query never parses, so every value-stripping
    rule silently no-ops. Decode first, redact, then re-encode.

    The re-encode deliberately keeps quoted-printable rather than letting
    set_payload default to base64: a fixture that is no longer QP would stop
    exercising the decode path that mime.bodies() takes on real mail.
    """
    charset = Charset("utf-8")
    charset.body_encoding = QP

    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        if part.get_content_type() not in ("text/html", "text/plain"):
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        cleaned = redact_tracking_tokens(text.encode("utf-8")).decode("utf-8", "replace")
        if inbox:
            # In the DECODED text, where the address is whole. On the wire a
            # quoted-printable soft break can split it ("bot-in=\r\n
            # box@gmail.com"), so the byte-level pass in redact() matched only
            # the tail and left the first half + placeholder in a Glassdoor
            # footer (2026-10-18).
            cleaned = cleaned.replace(inbox, PLACEHOLDER_ADDRESS)
            local = inbox.split("@")[0]
            if len(local) > 4:
                cleaned = cleaned.replace(local, "alerts")
        del part["Content-Transfer-Encoding"]
        part.set_payload(cleaned, charset=charset)


def redact(raw: bytes, inbox: str = "") -> bytes:
    """Redact one raw RFC822 message. Structure and MIME layout are preserved."""
    msg = email.message_from_bytes(raw)

    for header in list(msg.keys()):
        name = header.lower()
        if name in DROP_HEADERS or name.startswith(DROP_HEADER_PREFIXES):
            del msg[header]
    for header in RECIPIENT_HEADERS:
        del msg[header]
    msg["To"] = PLACEHOLDER_ADDRESS

    _redact_parts(msg, inbox)
    out = msg.as_bytes()

    if inbox:
        # The address survives in body links and preheader text, and in
        # percent- and quoted-printable-encoded forms inside URLs.
        for variant in (
            inbox,
            quote(inbox, safe=""),
            inbox.replace("@", "=40"),
            inbox.replace("@", "%40"),
        ):
            out = out.replace(variant.encode(), PLACEHOLDER_ADDRESS.encode())
        local = inbox.split("@")[0]
        if len(local) > 4:
            out = out.replace(local.encode(), b"alerts")

    out = _redact_header_urls(out)
    return _EMAIL_RE.sub(_keep_business_addresses, out)


def _redact_header_urls(raw: bytes) -> bytes:
    """Run the URL pass over the HEADER BLOCK only.

    It used to run over the whole message, and on quoted-printable bodies that
    is actively destructive rather than merely useless. A soft line break
    splits a long URL as `…base64=\\r\\n…`, so _URL_RE matches a FRAGMENT; the
    fragment does not decode, so the generic token rule replaces it with a
    placeholder and the destination is gone. On one real Prosple alert that
    cost 9 of its 11 job links -- fixtures that would have proved the parser
    worked while the real mail failed, which is the failure this module's
    docstring calls out by name.

    The bodies do not need it: _redact_parts() has already redacted each part
    from its DECODED form, which is the only form where the rules apply
    correctly. Headers are not quoted-printable-folded that way, so the pass
    is safe there and still catches a URL in something like List-Unsubscribe.
    """
    for separator in (b"\r\n\r\n", b"\n\n"):
        head, found, body = raw.partition(separator)
        if found:
            return redact_tracking_tokens(head) + found + body
    return redact_tracking_tokens(raw)


#: Bounce/return addresses carry a per-send, subscriber-scoped token even
#: when they are not the inbox address itself.
_BOUNCE_ADDRESS = re.compile(
    rb"[A-Za-z0-9._%+-]*\d[A-Za-z0-9._%+-]{15,}@[A-Za-z0-9.-]*"
    rb"(?:bounce|bounces|reply|return|mailer)[A-Za-z0-9.-]*\.[A-Za-z]{2,}",
    re.IGNORECASE,
)


#: Query parameters that are credentials or account-scoped handles. If one of
#: these still has a value after redaction, something is wrong.
_SECRET_PARAMS = (
    "otptoken", "midtoken", "midsig", "savedsearchauthtoken", "authtoken",
    "actor_id", "email_id", "trkemail", "eid", "csrftoken", "sessionid",
    "jak", "uservalidationkey", "&key", "&amp;key",
)


def find_leaks(raw: bytes, inbox: str) -> list[str]:
    """Post-redaction assertion. A hit here is a bug, not a warning.

    Deliberately broader than what redact() removes, and it checks the
    DECODED bodies rather than the raw bytes -- a quoted-printable body hides
    `otpToken=3DNzBk...` from any check that reads the wire form, which is
    precisely how one reached a committed fixture.
    """
    problems = []
    problems += _decoded_body_leaks(raw)
    if inbox:
        if inbox.encode() in raw:
            problems.append("still contains the inbox address")
        local = inbox.split("@")[0]
        if len(local) > 4 and local.encode() in raw:
            problems.append("still contains the inbox local-part")
        problems += _b64_inbox_leaks(raw, inbox)
    for header in (b"Delivered-To:", b"Received:", b"Return-Path:",
                   b"Received-SPF:", b"Message-ID:", b"X-SES-Outgoing:"):
        if re.search(rb"^" + re.escape(header), raw, re.MULTILINE | re.IGNORECASE):
            problems.append(f"still contains a {header.decode().rstrip(':')} header")
    found = _BOUNCE_ADDRESS.search(raw)
    if found:
        problems.append(
            f"still contains a per-send bounce address "
            f"({found.group(0)[:40].decode('ascii', 'ignore')}…)"
        )
    return problems


#: Any base64-ish run long enough to hide an email address.
_B64_RUN = re.compile(rb"[A-Za-z0-9+/_-]{16,}={0,2}")


def _b64_inbox_leaks(raw: bytes, inbox: str) -> list[str]:
    """The inbox address again, but base64'd so no literal search finds it.

    Real Prosple mail carries
    `X-Mailgun-Sid: WyI0MTU3YSIsImJvdC1pbmJveEBnbWFpbC5jb20iLCIxODg2MGEiXQ==`,
    which is base64 of `["4157a","<the inbox address>","18860a"]`. The header
    is dropped now, but the check belongs here rather than relying on the drop
    list staying complete -- the next sender will invent a different header.
    """
    from src.parsers.links import decode_b64_segment

    local = inbox.split("@")[0]
    problems = []
    for found in _B64_RUN.finditer(raw):
        decoded = decode_b64_segment(found.group(0).decode("ascii", "ignore"))
        if not decoded:
            continue
        if inbox in decoded or (len(local) > 4 and local in decoded):
            problems.append(
                f"the inbox address is still present, base64-encoded "
                f"({found.group(0)[:28].decode('ascii', 'ignore')}…)"
            )
            break
    return problems


def _decoded_body_leaks(raw: bytes) -> list[str]:
    problems = []
    try:
        msg = email.message_from_bytes(raw)
    except Exception:
        return ["could not parse the message to check its body"]

    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        for name in _SECRET_PARAMS:
            for found in re.finditer(
                rf"{re.escape(name)}=([^&\"'\s<>]+)", text, re.IGNORECASE
            ):
                value = found.group(1)
                if value and PLACEHOLDER_TOKEN not in value:
                    problems.append(
                        f"{name} still has a value ({value[:24]}…) in a "
                        f"{part.get_content_type()} part"
                    )
                    break
        bare = _BARE_TOKEN.search(text.encode("utf-8"))
        if bare:
            problems.append(
                f"a bare token ({bare.group(2)[:24].decode()}…) in a "
                f"{part.get_content_type()} part"
            )
        problems += _encoded_payload_leaks(text, part.get_content_type())
    return problems


#: base64url path segments long enough to hold a JSON payload.
_B64_SEGMENT = re.compile(r"/([A-Za-z0-9_-]{40,})(?=[/?\"'\s<>]|$)")


def _encoded_payload_leaks(text: str, content_type: str) -> list[str]:
    """The same secrets again, but hidden inside a base64'd wrapper payload.

    The `name=value` scan above cannot see these: customer.io writes
    `{"email_id":"…"}` as JSON inside base64, so nothing in the wire text ever
    reads `email_id=`. Without this the leak detector reports a clean fixture
    that is still carrying the subscriber's id.
    """
    from src.parsers.links import decode_b64_segment

    problems = []
    for found in _B64_SEGMENT.finditer(text):
        decoded = decode_b64_segment(found.group(1))
        if not decoded:
            continue
        for name in _SECRET_PARAMS:
            for hit in re.finditer(
                rf"[\"']{re.escape(name)}[\"']\s*:\s*[\"']([^\"']+)[\"']",
                decoded, re.IGNORECASE,
            ):
                value = hit.group(1)
                if value and PLACEHOLDER_TOKEN not in value:
                    problems.append(
                        f"{name} still has a value ({value[:24]}…) inside a "
                        f"base64 wrapper payload in a {content_type} part"
                    )
                    break
    return problems
