"""URL unwrapping and stable native-id extraction.

This module exists because of one property of alert email: **every link is
wrapped in a click tracker, and the tracker token is generated per send.**

    https://click.gradconnection.com/CL0/https%3A%2F%2Fau.gradconnection
    .com%2Femployers%2Farup%2Fjobs%2Farup-2027-vacation-program%2F/1/
    0100019xxxxxxxxx-abc123...-000000/9Kd8...

The token differs in tomorrow's email for the same job. `src/dedupe.py` stage 1
matches on `source_ids`, so keying on anything drawn from the wrapper mints a
fresh identity on every send: the same role accumulates one row per alert, and
dedup silently degrades to fuzzy title matching, which is the stage that was
never meant to carry the load alone.

So: unwrap to the real destination first, strip the per-send query junk, then
pull an id out of the path -- the only part of the URL the sender does not
personalise.

The fallback when no id can be extracted is a hash of (source, company, title).
Stable across sends by construction. Never a uuid, never a tracker token.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from urllib.parse import parse_qsl, unquote, urlparse, urlunparse

#: Query params that carry the destination of a redirect wrapper.
_REDIRECT_PARAMS = (
    "url", "u", "redirect", "redirect_url", "redirecturl", "destination",
    "dest", "target", "targeturl", "link", "r", "q", "to",
)

#: Stripped from the destination. These vary per send and would otherwise
#: leak into the id.
_TRACKING_PARAM_PREFIXES = ("utm_", "mc_", "pk_", "hsa_", "_hs")
_TRACKING_PARAMS = {
    "trk", "trkemail", "midtoken", "mididtoken", "eid", "otptoken", "lipi",
    "licu", "midsig", "refid", "trackingid", "sharedid", "campaign_id",
    "sender", "recipient", "rcid", "cid", "sid", "mkt_tok", "ss", "src",
    "source", "from", "referrer", "ref", "gclid", "fbclid", "email",
    "subscriber_id", "alert_id", "alertid", "jobalert", "sub_source",
    "tracking", "trackingref",
    # SEEK Grad: actor_id is the SUBSCRIBER's uuid and email_id the send's.
    # Both would otherwise be stored in jobs.db and written to the Google
    # Sheet, so they are stripped at the point the URL is cleaned.
    "actor_id", "email_id", "recipient_id", "subscriber", "contact_id",
    # LinkedIn: savedsearchauthtoken is account-scoped, and alertaction
    # MUTATES the alert when the link is followed.
    "savedsearchid", "savedsearchauthtoken", "alertaction", "alerta",
    "alertac", "aleac", "seealljobs",
}

#: Hosts that only ever appear as wrappers. Reaching one of these after the
#: hop cap means the unwrap failed and the URL is not usable as an id.
_WRAPPER_HOST_HINTS = (
    "click.", "email.", "links.", "link.", "e.", "t.", "url", "track",
    "redirect", "sendgrid", "mailgun", "mandrill", "sparkpost", "cmail",
    "list-manage", "awstrack", "mailanyone", "clicks.",
)

_MAX_HOPS = 4

#: Per-host id extraction. First match wins; group 1 is the id.
_ID_PATTERNS: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    # seek.com.au/job/12345678
    (re.compile(r"(?:^|\.)seek\.com\.au$"), re.compile(r"/job/(\d+)")),
    # au.gradconnection.com/employers/<employer>/jobs/<slug>/
    (re.compile(r"(?:^|\.)gradconnection\.com(?:\.au)?$"),
     re.compile(r"/jobs/([a-z0-9][a-z0-9-]{3,})/?")),
    (re.compile(r"(?:^|\.)seekgrad\.com\.au$"),
     re.compile(r"/jobs/([a-z0-9][a-z0-9-]{3,})/?")),
    # prosple.com/graduate-employers/<employer>/jobs/<slug>
    (re.compile(r"(?:^|\.)prosple\.com$"),
     re.compile(r"/(?:jobs|opportunities)/([a-z0-9][a-z0-9-]{3,})/?")),
    # indeed.com/viewjob?jk=<hex>  -- handled by _ID_QUERY_KEYS, path fallback here
    (re.compile(r"(?:^|\.)indeed\.com(?:\.au)?$"), re.compile(r"/rc/clk/([a-f0-9]{8,})")),
    # linkedin.com/jobs/view/4012345678
    (re.compile(r"(?:^|\.)linkedin\.com$"), re.compile(r"/jobs/view/(\d+)")),
    # adzuna, for completeness
    (re.compile(r"(?:^|\.)adzuna\.com(?:\.au)?$"), re.compile(r"/land/ad/(\d+)")),
)

#: Query params that ARE the id rather than tracking noise. Checked before
#: _TRACKING_PARAMS strips anything.
_ID_QUERY_KEYS = ("jk", "jobid", "job_id", "currentjobid", "vacancyid")

_SLUG_TAIL_NOISE = re.compile(r"-\d{6,}$")


def _looks_like_wrapper(host: str) -> bool:
    host = host.lower()
    return any(hint in host for hint in _WRAPPER_HOST_HINTS)


def _try_base64(value: str) -> str | None:
    """LinkedIn and a few ESPs base64 the destination into the path."""
    candidate = value.strip().replace("-", "+").replace("_", "/")
    if len(candidate) < 16:
        return None
    candidate += "=" * (-len(candidate) % 4)
    try:
        decoded = base64.b64decode(candidate, validate=True).decode("utf-8", "ignore")
    except (binascii.Error, ValueError):
        return None
    return decoded if decoded.startswith(("http://", "https://")) else None


def _destination_from_path(url: str) -> str | None:
    """Wrappers that embed the target in the PATH rather than a query param.

    Two shapes in the wild:
      .../CL0/https%3A%2F%2Fau.gradconnection.com%2F.../1/0100019...
      .../e/<base64 of the destination>
    """
    path = urlparse(url).path
    for segment in path.split("/"):
        if not segment:
            continue
        decoded = unquote(segment)
        if decoded.startswith(("http://", "https://")):
            return decoded
        # A doubly-encoded segment needs a second pass.
        twice = unquote(decoded)
        if twice.startswith(("http://", "https://")):
            return twice
        from_b64 = _try_base64(segment)
        if from_b64:
            return from_b64
    return None


def unwrap(url: str) -> str:
    """Follow redirect wrappers to the real destination, offline.

    Purely textual -- no network request is ever made. A wrapper we cannot
    decode is returned as-is rather than raising; the caller falls back to a
    content hash for the id.
    """
    current = (url or "").strip()
    if not current:
        return ""

    for _ in range(_MAX_HOPS):
        parsed = urlparse(current)
        if not parsed.scheme.startswith("http"):
            return current

        query = dict(parse_qsl(parsed.query, keep_blank_values=False))
        nxt = None
        for key in _REDIRECT_PARAMS:
            candidate = query.get(key) or query.get(key.upper())
            if not candidate:
                continue
            candidate = unquote(candidate)
            if candidate.startswith(("http://", "https://")):
                nxt = candidate
                break
            from_b64 = _try_base64(candidate)
            if from_b64:
                nxt = from_b64
                break

        if nxt is None:
            nxt = _destination_from_path(current)

        if nxt is None or nxt == current:
            return current
        current = nxt

    return current


def clean(url: str) -> str:
    """Unwrap, then strip per-send tracking params and the fragment."""
    target = unwrap(url)
    if not target:
        return ""
    parsed = urlparse(target)

    kept = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=False):
        low = key.lower()
        if low in _ID_QUERY_KEYS:
            kept.append((key, value))
            continue
        if low in _TRACKING_PARAMS:
            continue
        if any(low.startswith(prefix) for prefix in _TRACKING_PARAM_PREFIXES):
            continue
        kept.append((key, value))

    query = "&".join(f"{k}={v}" for k, v in kept)
    return urlunparse(
        (parsed.scheme, parsed.netloc, parsed.path.rstrip("/") or "/", "", query, "")
    )


def content_id(source: str, company_norm: str, title_norm: str) -> str:
    """The fallback identity: stable across sends, derived from content.

    Note this is a *source id*, not the row's primary key -- `Job.id` stays a
    surrogate uuid (see src/models.py). So the objection that killed content
    hashing as a primary key does not apply: if this value changes because
    normalisation improved, dedup stage 2 still matches the row on
    company/title and store.merge() folds it back together with the user's
    columns intact.
    """
    digest = hashlib.sha1(
        f"{source}|{company_norm}|{title_norm}".encode("utf-8")
    ).hexdigest()
    return f"h{digest[:16]}"


def native_id(url: str, *, source: str = "", company_norm: str = "",
              title_norm: str = "") -> str:
    """Extract a send-stable id from `url`, or fall back to a content hash.

    Returns "" only when there is nothing at all to work with.
    """
    target = clean(url)
    if target:
        parsed = urlparse(target)
        host = parsed.netloc.lower().split(":")[0]

        if not _looks_like_wrapper(host):
            for key, value in parse_qsl(parsed.query):
                if key.lower() in _ID_QUERY_KEYS and value:
                    return value

            for host_pattern, id_pattern in _ID_PATTERNS:
                if not host_pattern.search(host):
                    continue
                found = id_pattern.search(parsed.path)
                if found:
                    return _SLUG_TAIL_NOISE.sub("", found.group(1))

    if company_norm or title_norm:
        return content_id(source, company_norm, title_norm)
    return ""
