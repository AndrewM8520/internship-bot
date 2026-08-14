"""The Saturday digest and the urgent alert (PLAN.md s9).

Section order is the plan's, and it is deliberately not score order: a role
closing on Tuesday outranks a better role closing in a month, because a great
listing you missed the deadline on is worth exactly zero.

Two departures from PLAN.md s9, both forced by what the first live run
actually showed:

* s9 has "new and eligible" then "new but unclear". On real data those are
  0 and 0 -- across 435 stored listings the classifier returns `open` for
  four, all from one email, and `unknown` for 90%. A digest built only from
  s9's sections would arrive empty every week while genuinely interesting
  jobs sat in the sheet. So `unknown` gets its own ranked section rather
  than being lumped in with soft-gated listings, and the header states the
  count plainly instead of implying the shortlist is exhaustive.

* Every section is capped and the caps live in config.yaml. An uncapped
  "unknown" section is 376 rows long, which is not a digest, it is the
  database with extra steps.

`penultimate_only`, `final_year` and `graduates_only` never appear here at
all. They stay in the sheet as the 2028 reconnaissance calendar (s2.3).
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import date, timedelta

from src.models import SURFACED_VERDICTS, Job
from src.relevance import SURFACED_RELEVANCE
from src.rolelevel import SURFACED_LEVELS
from src.notify import Message
from src.store import Store

#: Statuses that mean "I have already acted on this".
ACTED = frozenset({"applied", "interviewing", "rejected", "not_interested"})

VERDICT_LABEL = {
    "open": "open to your year level",
    "soft_penultimate": "penultimate preferred, but open",
    "unknown": "year level not stated",
}


@dataclass
class Section:
    key: str
    heading: str
    blurb: str
    jobs: list[Job] = field(default_factory=list)
    total: int = 0          # before the cap, so the digest can say "+N more"

    @property
    def hidden(self) -> int:
        return max(0, self.total - len(self.jobs))


@dataclass
class ChangedPage:
    """A watchlist careers page whose hash moved (PLAN.md s6).

    Deliberately NOT a Section: the payload is a nudge, not a listing. These
    are the employers nothing could be extracted from, so there is no title,
    no closing date and no score to rank on -- only "something changed at
    Cochlear, go look". Forcing it into the Job-shaped sections would mean
    inventing fields that do not exist.
    """

    name: str
    url: str
    changed_on: date | None = None
    listings: int = 0


@dataclass
class Digest:
    sections: list[Section]
    subject: str
    stats: dict[str, int]
    generated: date
    since: date | None
    sheet_url: str = ""
    changed_pages: list[ChangedPage] = field(default_factory=list)
    #: Days since any listing was last seen by an ingest, when that exceeds
    #: the configured cadence. None when the data is fresh. A failed ingest is
    #: otherwise visible only in journalctl: the digest keeps arriving happily
    #: from a stale store, and "0 new" is the only tell.
    stale_days: int | None = None

    @property
    def is_empty(self) -> bool:
        return (
            not any(section.jobs for section in self.sections)
            and not self.changed_pages
        )


def is_surfaced(job: Job) -> bool:
    """Worth showing a first-year at all.

    TWO gates, because there are two independent ways a listing can be wrong
    for this reader, and each one alone lets the other through:

      * eligibility -- what year the listing wants. Filters graduate programs
        and penultimate-only vacation schemes.
      * role level  -- whether it is a student role in the first place.
        Filters "Senior Anthropologist", "Software Engineer", "Maintenance
        Fitter": full-time positions that never mention a year level, so
        eligibility correctly returns `unknown` and, before this gate
        existed, they were shown.
      * relevance   -- whether it is engineering. Filters "Chef de Cuisine"
        and a JPMorgan finance traineeship: real student roles, wrong field.

    Nothing is deleted by failing either gate. It stays in the sheet.
    """
    return (
        job.eligibility_verdict in SURFACED_VERDICTS
        and job.role_level in SURFACED_LEVELS
        and job.relevance in SURFACED_RELEVANCE
    )


def _open_and_unacted(job: Job) -> bool:
    return job.status not in ACTED


def _days_left(job: Job, today: date) -> int | None:
    if job.closing_date is None:
        return None
    return (job.closing_date - today).days


def _rank(jobs: list[Job]) -> list[Job]:
    return sorted(jobs, key=lambda j: j.score, reverse=True)


def build(
    store: Store,
    config,
    *,
    today: date | None = None,
    since: date | None = None,
) -> Digest:
    today = today or date.today()
    since = since if since is not None else store.get_last_digest()

    closing_days = int(config.get("digest.closing_within_days", 7))
    caps = {
        "closing": int(config.get("digest.caps.closing", 15)),
        "open": int(config.get("digest.caps.open", 10)),
        "soft": int(config.get("digest.caps.soft", 10)),
        "unknown": int(config.get("digest.caps.unknown", 10)),
        "shortlisted": int(config.get("digest.caps.shortlisted", 15)),
    }

    jobs = store.all_jobs()
    surfaced = [j for j in jobs if is_surfaced(j)]

    def is_new(job: Job) -> bool:
        # No previous digest means the first one covers everything currently
        # surfaced, rather than nothing.
        return since is None or (job.first_seen is not None and job.first_seen > since)

    closing_soon = [
        j for j in surfaced
        if _open_and_unacted(j)
        and (days := _days_left(j, today)) is not None
        and 0 <= days <= closing_days
    ]
    closing_soon.sort(key=lambda j: (j.closing_date, -j.score))
    closing_ids = {j.id for j in closing_soon}

    def bucket(verdict: str) -> list[Job]:
        return _rank([
            j for j in surfaced
            if j.eligibility_verdict == verdict
            and is_new(j)
            and _open_and_unacted(j)
            and j.id not in closing_ids       # already shown at the top
        ])

    new_open, new_soft, new_unknown = bucket("open"), bucket("soft_penultimate"), bucket("unknown")

    shortlisted = _rank([
        j for j in surfaced
        if j.status == "shortlisted" and j.id not in closing_ids
    ])

    sections = [
        Section("closing", f"Closing within {closing_days} days",
                "Deadline first. Everything else can wait a week; these cannot.",
                closing_soon[:caps["closing"]], len(closing_soon)),
        Section("open", "New and open to your year level",
                "The classifier found explicit language saying all students may apply.",
                new_open[:caps["open"]], len(new_open)),
        Section("soft", "New, penultimate preferred but open",
                "Worth a manual read — this is where the Arup-type wording lands.",
                new_soft[:caps["soft"]], len(new_soft)),
        Section("unknown", "New, year level not stated",
                "The listing text never said. Most postings are like this — it is "
                "not evidence that you are eligible, or that you are not.",
                new_unknown[:caps["unknown"]], len(new_unknown)),
        Section("shortlisted", "Shortlisted, still not applied",
                "The nag list.",
                shortlisted[:caps["shortlisted"]], len(shortlisted)),
    ]

    stats = {
        "new": sum(1 for j in surfaced if is_new(j)),
        "surfaced": len(surfaced),
        "stored": len(jobs),
        "applied": sum(1 for j in jobs if j.status == "applied"),
        "shortlisted": sum(1 for j in jobs if j.status == "shortlisted"),
        "filed_for_2028": len(jobs) - len(surfaced),
        "with_deadline": sum(1 for j in surfaced if j.closing_date),
    }

    urgent = len(closing_soon)
    subject = (
        f"{urgent} closing soon · {stats['new']} new"
        if urgent else f"{stats['new']} new listings"
    )

    return Digest(
        sections=sections,
        subject=f"[internships] {subject}",
        stats=stats,
        generated=today,
        since=since,
        sheet_url=_sheet_url(),
        changed_pages=changed_pages(store, config, today=today, since=since),
        stale_days=_staleness(jobs, config, today=today),
    )


def _staleness(jobs: list[Job], config, *, today: date) -> int | None:
    """Days since the last ingest saw anything, if that is longer than it
    should be.

    Ingest runs Mon/Wed/Fri/Sat, so more than a few days without a single row
    being re-seen means it has not run -- an expired app password, an
    exhausted quota, a broken checkout. None of that reaches the reader: the
    digest sends happily from the stale store, and only `0 new` hints at it.
    `last_seen` is stamped on every row an ingest matches, so its maximum is
    the last time the pipeline ran and got answers.
    """
    threshold = int(config.get("digest.stale_after_days", 5))
    if threshold <= 0:
        return None
    seen = [j.last_seen for j in jobs if j.last_seen]
    if not seen:
        return None
    days = (today - max(seen)).days
    return days if days > threshold else None


def changed_pages(store, config, *, today: date, since: date | None) -> list[ChangedPage]:
    """Watchlist careers pages that moved since the last digest.

    Read from watchlist_state rather than from the ingest run, so a page that
    changed on Wednesday still appears in Saturday's digest. The ingest that
    noticed it has long since exited.
    """
    try:
        rows = store.all_watchlist_state()
    except Exception:
        return []                        # pre-Phase-9 store; nothing to report
    if not rows:
        return []

    from src.watchlist import employers as watchlist_employers

    display = {e.slug: e.name for e in watchlist_employers(config)}
    # With no previous digest, "since the last one" means the last week rather
    # than all history -- otherwise the first digest after this phase ships
    # lists every employer at once.
    cutoff = since or (today - timedelta(days=7))
    limit = int(config.get("watchlist_check.digest_limit", 8))

    out = []
    for row in rows:
        changed_on = _to_date(row.get("last_changed"))
        if changed_on is None or changed_on <= cutoff:
            continue
        # A page we could extract listings from has already contributed them to
        # the ranked sections above. Repeating it here as a bare "go look" is
        # noise, and worse, it reads as if the listings were missed.
        if row.get("listing_count"):
            continue
        slug = row.get("slug", "")
        out.append(ChangedPage(
            name=display.get(slug, slug.replace("-", " ")),
            url=row.get("url", ""),
            changed_on=changed_on,
            listings=int(row.get("listing_count") or 0),
        ))
    out.sort(key=lambda p: (p.changed_on or today), reverse=True)
    return out[:limit]


def _to_date(value) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _sheet_url() -> str:
    from src.config import Config
    sheet_id = Config.secret("SHEET_ID", required=False)
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit" if sheet_id else ""


# -- rendering ---------------------------------------------------------------

def _relocation_note(job: Job) -> str:
    """Shown only when it changes the decision.

    A Sydney role needs no note, and neither does the silence that most
    out-of-range rows carry -- flagging "no relocation stated" on 500 listings
    is noise. What is worth a line is the rare ad that says it pays, because
    that is the difference between a job he can take and one he cannot.
    """
    from src.relocation import PROVIDED, REFUSED, needs_relocation

    if not needs_relocation(job.location_bucket):
        return ""
    if job.relocation_support == PROVIDED:
        return "relocation support stated"
    if job.relocation_support == REFUSED:
        return "relocation NOT provided"
    return ""


def _deadline_note(job: Job, today: date) -> str:
    days = _days_left(job, today)
    if days is None:
        return ""
    if days < 0:
        return f"closed {abs(days)}d ago"
    if days == 0:
        return "CLOSES TODAY"
    return f"closes in {days}d ({job.closing_date:%a %d %b})"


def render_text(digest: Digest) -> str:
    lines = [f"internship digest — {digest.generated:%a %d %b %Y}"]
    if digest.since:
        lines.append(f"new since {digest.since:%d %b}")
    lines.append("")

    # First, before anything it might be an explanation for: a thin digest
    # built on stale data reads like a quiet week rather than like a broken
    # ingest.
    if digest.stale_days is not None:
        lines.append(f"!! Nothing has been ingested for {digest.stale_days} days — "
                     f"this digest is built on stale data.")
        lines.append("   journalctl --user -u internship-ingest -n 40")
        lines.append("")

    for section in digest.sections:
        if not section.jobs:
            continue
        lines.append(f"{section.heading.upper()}  ({section.total})")
        lines.append("-" * 68)
        for job in section.jobs:
            note = _deadline_note(job, digest.generated)
            lines.append(f"  {job.score:5.1f}  {job.company or '?'} — {job.title}")
            detail = "  ".join(x for x in (
                job.location or "location unknown",
                _relocation_note(job),
                VERDICT_LABEL.get(job.eligibility_verdict, job.eligibility_verdict),
                note,
            ) if x)
            lines.append(f"         {detail}")
            if job.eligibility_evidence:
                lines.append(f"         evidence: {job.eligibility_evidence[:100]}")
            lines.append(f"         {job.url}")
            lines.append("")
        if section.hidden:
            lines.append(f"  … {section.hidden} more in the sheet")
        lines.append("")

    # Last, and deliberately so. PLAN.md s9 orders the digest by urgency and
    # this is reconnaissance: a careers page that changed is a lead, not a
    # deadline.
    if digest.changed_pages:
        lines.append(f"CAREERS PAGES THAT CHANGED  ({len(digest.changed_pages)})")
        lines.append("-" * 68)
        lines.append("  Nothing could be read off these automatically — the hash")
        lines.append("  moved, which is the signal to go and look.")
        lines.append("")
        for page in digest.changed_pages:
            when = f"{page.changed_on:%a %d %b}" if page.changed_on else ""
            lines.append(f"  {page.name}{('  — ' + when) if when else ''}")
            lines.append(f"         {page.url}")
        lines.append("")

    if digest.is_empty:
        lines.append("Nothing new to show this week.")
        lines.append("")

    s = digest.stats
    lines.append("-" * 68)
    lines.append(
        f"{s['new']} new · {s['surfaced']} worth looking at · {s['applied']} applied · "
        f"{s['shortlisted']} shortlisted"
    )
    lines.append(
        f"{s['filed_for_2028']} filed as penultimate/graduate-only for 2028 "
        f"(in the sheet, not here)"
    )
    lines.append(
        f"{s['with_deadline']}/{s['surfaced']} have a stated closing date — "
        f"the email sources and the employer watchlist supply one; Adzuna never does"
    )
    if digest.sheet_url:
        lines.append(digest.sheet_url)
    return "\n".join(lines)


def _esc(value: str) -> str:
    return html.escape(value or "", quote=True)


def render_html(digest: Digest) -> str:
    """Plain HTML, no images, no external CSS (PLAN.md s9).

    Inline styles only: Gmail strips <style> blocks in some clients, and this
    has to be readable on a phone on a Saturday morning.
    """
    body = [
        '<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,'
        'sans-serif;font-size:15px;line-height:1.45;color:#1a1a1a;max-width:680px">',
        f'<h2 style="margin:0 0 2px;font-size:18px">Internship digest</h2>',
        f'<div style="color:#666;font-size:13px;margin-bottom:18px">'
        f'{digest.generated:%A %d %B %Y}'
        + (f' · new since {digest.since:%d %b}' if digest.since else '')
        + '</div>',
    ]

    if digest.stale_days is not None:
        body.append(
            '<div style="border:1px solid #b00020;background:#fdf3f4;color:#b00020;'
            'padding:10px 12px;border-radius:4px;margin-bottom:18px">'
            f'Nothing has been ingested for {digest.stale_days} days — this digest '
            'is built on stale data.<br>'
            '<span style="color:#666;font-size:13px">journalctl --user -u '
            'internship-ingest -n 40</span></div>'
        )

    for section in digest.sections:
        if not section.jobs:
            continue
        accent = "#b00020" if section.key == "closing" else "#1a1a1a"
        body.append(
            f'<h3 style="margin:22px 0 2px;font-size:15px;color:{accent}">'
            f'{_esc(section.heading)} '
            f'<span style="color:#888;font-weight:normal">({section.total})</span></h3>'
        )
        body.append(
            f'<div style="color:#666;font-size:13px;margin-bottom:10px">'
            f'{_esc(section.blurb)}</div>'
        )
        for job in section.jobs:
            note = _deadline_note(job, digest.generated)
            note_html = (
                f'<span style="color:#b00020;font-weight:600">{_esc(note)}</span>'
                if note and "closed" not in note else _esc(note)
            )
            body.append(
                '<div style="padding:10px 0;border-top:1px solid #eee">'
                f'<div><a href="{_esc(job.url)}" '
                f'style="color:#0b57d0;text-decoration:none;font-weight:600">'
                f'{_esc(job.title)}</a></div>'
                f'<div style="color:#333">{_esc(job.company or "?")}'
                f'<span style="color:#888"> · {_esc(job.location or "location unknown")}'
                f' · score {job.score:.0f}</span></div>'
                + (f'<div style="color:#0a7d33;font-size:13px">'
                   f'{_esc(_relocation_note(job))}</div>'
                   if _relocation_note(job) else '')
                + f'<div style="color:#666;font-size:13px">'
                + f'{_esc(VERDICT_LABEL.get(job.eligibility_verdict, ""))}'
                + (f' · {note_html}' if note else '')
                + '</div>'
                + (f'<div style="color:#888;font-size:12px">'
                   f'{_esc(job.eligibility_evidence[:140])}</div>'
                   if job.eligibility_evidence else '')
                + '</div>'
            )
        if section.hidden:
            body.append(
                f'<div style="color:#888;font-size:13px;padding-top:6px">'
                f'… {section.hidden} more in the sheet</div>'
            )

    if digest.changed_pages:
        body.append(
            '<h3 style="margin:22px 0 2px;font-size:15px">Careers pages that '
            'changed <span style="color:#888;font-weight:normal">'
            f'({len(digest.changed_pages)})</span></h3>'
            '<div style="color:#666;font-size:13px;margin-bottom:10px">'
            'Nothing could be read off these automatically — the page changed, '
            'which is the signal to go and look.</div>'
        )
        for page in digest.changed_pages:
            when = f"{page.changed_on:%a %d %b}" if page.changed_on else ""
            body.append(
                '<div style="padding:8px 0;border-top:1px solid #eee">'
                f'<a href="{_esc(page.url)}" style="color:#0b57d0;'
                f'text-decoration:none;font-weight:600">{_esc(page.name)}</a>'
                + (f'<span style="color:#888;font-size:13px"> · changed '
                   f'{_esc(when)}</span>' if when else '')
                + '</div>'
            )

    if digest.is_empty:
        body.append('<p>Nothing new to show this week.</p>')

    s = digest.stats
    body.append('<hr style="border:0;border-top:1px solid #ddd;margin:24px 0 12px">')
    body.append(
        f'<div style="color:#666;font-size:13px">'
        f"<b>{s['new']}</b> new · <b>{s['surfaced']}</b> worth looking at · "
        f"<b>{s['applied']}</b> applied · <b>{s['shortlisted']}</b> shortlisted<br>"
        f"{s['filed_for_2028']} filed as penultimate/graduate-only for 2028 — "
        f"in the sheet, not here<br>"
        f"{s['with_deadline']}/{s['surfaced']} have a stated closing date; the email "
        f"sources and the employer watchlist supply one, Adzuna never does</div>"
    )
    if digest.sheet_url:
        body.append(
            f'<p><a href="{_esc(digest.sheet_url)}" style="color:#0b57d0">'
            f'Open the sheet</a></p>'
        )
    body.append("</div>")
    return "\n".join(body)


def as_message(digest: Digest) -> Message:
    return Message(
        subject=digest.subject,
        html=render_html(digest),
        text=render_text(digest),
    )


# -- urgent alert ------------------------------------------------------------

def urgent_candidates(
    jobs: list[Job], config, *, today: date | None = None, already_sent=frozenset()
) -> list[Job]:
    """Listings worth interrupting for: surfaced, unacted, closing very soon.

    PLAN.md s9 says `eligible` or `unclear`; here that is SURFACED_VERDICTS,
    which additionally covers `unknown`. That is deliberate given the data --
    excluding `unknown` would mean the urgent path never fires at all.
    """
    today = today or date.today()
    window = int(config.get("scoring.closing_urgency.urgent_days", 5))
    out = [
        j for j in jobs
        if is_surfaced(j)
        and _open_and_unacted(j)
        and j.id not in already_sent
        and (days := _days_left(j, today)) is not None
        and 0 <= days <= window
    ]
    return sorted(out, key=lambda j: (j.closing_date, -j.score))


@dataclass
class UrgentAlert:
    """One employer's roles sharing one deadline — i.e. one email."""

    company: str
    closing_date: date | None
    jobs: list[Job] = field(default_factory=list)


def group_urgent(jobs: list[Job]) -> list[UrgentAlert]:
    """One alert per (employer, deadline), preserving the input order.

    WSP advertises a single summer program as twelve separate listings, one
    per discipline; AECOM does the same with six. Ungrouped that is eighteen
    emails carrying two decisions, and the marginal information in the
    fourteenth is zero. The urgent path exists to INTERRUPT, and something
    that interrupts eighteen times running is not an interruption -- it is
    the thing you make a filter for, which costs the alert that mattered.

    Keyed on `company_norm` so "WSP" and "WSP Australia" group; a row with no
    normalised company keys on its own id rather than joining a bucket of
    unrelated employers with blank names.
    """
    order: list[tuple[str, date | None]] = []
    groups: dict[tuple[str, date | None], UrgentAlert] = {}
    for job in jobs:
        key = (job.company_norm or f"\x00{job.id}", job.closing_date)
        if key not in groups:
            groups[key] = UrgentAlert(company=job.company, closing_date=job.closing_date)
            order.append(key)
        groups[key].jobs.append(job)
    return [groups[key] for key in order]


def _urgent_one(job: Job, note: str) -> tuple[str, str]:
    """The original three-line body (PLAN.md s9), unchanged."""
    text = "\n".join([
        f"{job.title}",
        f"{job.company or '?'} · {job.location or 'location unknown'} · {note}",
        job.url,
    ])
    html_body = (
        f'<div style="font-weight:600;font-size:16px">{_esc(job.title)}</div>'
        f'<div>{_esc(job.company or "?")} · {_esc(job.location or "location unknown")} · '
        f'<span style="color:#b00020;font-weight:600">{_esc(note)}</span></div>'
        f'<p><a href="{_esc(job.url)}" style="color:#0b57d0">{_esc(job.url)}</a></p>'
    )
    return text, html_body


def _urgent_many(alert: UrgentAlert, note: str) -> tuple[str, str]:
    """One employer, one deadline, several roles. Best-scoring first."""
    jobs = sorted(alert.jobs, key=lambda j: -j.score)
    company = alert.company or "?"

    lines = [f"{company} · {len(jobs)} roles · {note}", ""]
    for job in jobs:
        lines += [job.title, f"  {job.location or 'location unknown'}", f"  {job.url}", ""]

    html_parts = [
        f'<div style="font-weight:600;font-size:16px">{_esc(company)} — '
        f'{len(jobs)} roles</div>'
        f'<div style="color:#b00020;font-weight:600">{_esc(note)}</div>'
        '<ul style="padding-left:18px">'
    ]
    for job in jobs:
        html_parts.append(
            f'<li style="margin-bottom:10px">'
            f'<a href="{_esc(job.url)}" style="color:#0b57d0;font-weight:600">'
            f'{_esc(job.title)}</a>'
            f'<div style="color:#555">{_esc(job.location or "location unknown")}</div>'
            f'</li>'
        )
    html_parts.append("</ul>")
    return "\n".join(lines).rstrip() + "\n", "".join(html_parts)


def urgent_message(alert: UrgentAlert, today: date) -> Message:
    """Subject carries the whole point (PLAN.md s9)."""
    first = alert.jobs[0]
    note = _deadline_note(first, today)
    company = alert.company or "unknown"

    if len(alert.jobs) == 1:
        subject = f"[URGENT] {company} — {note}"
        text, body = _urgent_one(first, note)
    else:
        subject = f"[URGENT] {company} — {len(alert.jobs)} roles — {note}"
        text, body = _urgent_many(alert, note)

    html_body = (
        '<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,'
        f'sans-serif;font-size:15px">{body}</div>'
    )
    return Message(subject=subject, html=html_body, text=text)


def send_urgent(store: Store, jobs: list[Job], config, mailer, *,
                today: date | None = None) -> list[UrgentAlert]:
    """Fire urgent alerts for anything not already alerted.

    The cap counts EMAILS, not listings: it exists to protect attention, and
    an employer's twelve disciplines cost the reader one glance, not twelve.
    Grouping is what makes that distinction meaningful -- before it, a cap of
    five silently meant "five of WSP's twelve, then nothing else".
    """
    today = today or date.today()
    if not config.get("digest.urgent_enabled", True):
        return []
    already = store.already_alerted("urgent")
    limit = int(config.get("digest.caps.urgent_per_run", 5))

    candidates = urgent_candidates(jobs, config, today=today, already_sent=already)

    sent = []
    for alert in group_urgent(candidates)[:limit]:
        mailer.send(urgent_message(alert, today))
        # Only a real send counts. Recording a dry run would mark the deadline
        # as already-notified and permanently suppress the alert that matters.
        # Every job in the group is recorded, or the ones that shared an email
        # would each re-alert on their own next run.
        if not getattr(mailer, "dry_run", False):
            for job in alert.jobs:
                store.record_alert(job.id, today, "urgent")
        sent.append(alert)
    return sent
