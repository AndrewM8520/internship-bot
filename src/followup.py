"""Follow-up reminders: "you applied two weeks ago -- time to check in."

He asked for this on 2026-10-18: when he marks a listing `applied`, remind him
at the right time to follow up, with a contact address if there is one, and
without it "coming off the wrong way or too early". So the whole module is the
answer to one question -- WHEN -- and it is answered from what the listing
itself says:

  * A stated closing date wins. Nobody screens before applications close, so
    a follow-up before then reads as impatience. The reminder is set a week
    AFTER the close (two for a structured program), and never sooner than the
    ordinary wait after applying.
  * Casual and part-time work hires in days, not weeks: one week.
  * Structured programs -- graduate, vacation, cadetship, "internship
    program", and anything from the employer watchlist, Prosple or SEEK
    Grad -- run published timelines through an applicant portal. Three weeks,
    and the advice is to check the portal before writing.
  * Anything else: two weeks, i.e. ten business days, which is the common
    advice and the point at which a first screen has usually happened.

The numbers live in config.yaml (`followup`) with their reasons.

It is a reminder, not an automated email: he sends the follow-up himself. A
contact address is offered only when the listing printed one that looks like
a person or a recruitment inbox. The accessibility, privacy and no-reply
addresses that careers pages carry (Aurecon's "WorkplaceAdjustment@" on nine
listings) are the wrong door, and writing to them would be worse than not
writing at all.

Like the urgent alert it fires from the ingest, once per application
(alerts_sent kind 'followup', per round -- see kind_for -- and recorded only
on a real send), and carries interviewing / rejected links so the answer can
be marked from the email.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from html import escape
from urllib.parse import quote

from src import marks
from src.models import Job
from src.notify import Message
from src.surfacing import in_new_round
from src.watchlist import matches as watchlist_match
from src.watchlist import names as watchlist_names

KIND = "followup"

DEFAULTS = {
    "enabled": True,
    "days_after_applying": 14,
    "casual_days": 7,
    "program_days": 21,
    "days_after_close": 7,
    "program_days_after_close": 14,
    "late_limit_days": 21,
    "max_per_email": 10,
}

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
#: Addresses that are never the right place for a follow-up.
_WRONG_DOOR = re.compile(
    r"no-?reply|do-?not-?reply|privacy|adjustment|accessib|accommodat|"
    r"unsubscribe|feedback|complaint|support@|example\.com",
    re.IGNORECASE,
)
#: Job-board domains: an address there is the board, not the employer.
_BOARDS = ("seek.com", "indeed.com", "glassdoor.com", "prosple.com", "linkedin.com",
           "gradconnection.com", "adzuna.com", "careerhub")

#: The bare words cover the boards' own "casual and part-time listing" line
#: too (src/rolelevel.py); the international-students one needs naming.
_CASUAL = re.compile(
    r"\b(?:casual|part[- ]?time)\b|\bopen to international students listing\b",
    re.IGNORECASE,
)
_PROGRAM = re.compile(
    r"\b(?:graduate|vacation(?:er)?|cadet(?:ship)?s?|summer|"
    r"(?:internship|intern|student|early careers?) program(?:me)?)\b",
    re.IGNORECASE,
)
_PROGRAM_SOURCES = ("prosple", "gradconnection")


def kind_for(job: Job) -> str:
    """alerts_sent.kind for "he has been reminded about THIS application".

    Per round once there is more than one, exactly as digest.urgent_kind is:
    `applied` answers a round, so applying again when the position reopens is
    a second application with its own follow-up date. Keyed on the listing
    alone, the first round's reminder silenced every later one.
    """
    if job.round_started is None:
        return KIND
    return f"{KIND}-{job.round_started.isoformat()}"


def already_reminded(store, jobs: list[Job]) -> set[str]:
    sent = store.alerted_pairs(KIND)
    return {j.id for j in jobs if (j.id, kind_for(j)) in sent}


def settings(config) -> dict:
    out = dict(DEFAULTS)
    for key in DEFAULTS:
        value = config.get(f"followup.{key}", None)
        if value is not None:
            out[key] = value
    return out


def applied_on(job: Job) -> date | None:
    return job.applied_date or job.status_date


def kind_of(job: Job, config=None) -> str:
    """"casual", "program" or "standard" -- which clock this application runs on."""
    if _CASUAL.search(job.title or "") or _CASUAL.search(job.description or ""):
        return "casual"
    if (_PROGRAM.search(job.title or "") or job.source in _PROGRAM_SOURCES
            or "watchlist" in (job.all_sources or "").split(",")
            or (config is not None
                and watchlist_match(job.company_norm or "", watchlist_names(config)))):
        return "program"
    return "standard"


@dataclass
class Due:
    job: Job
    on: date
    kind: str
    reason: str
    contact: str


def due_date(job: Job, config=None) -> tuple[date, str, str] | None:
    """(when, kind, why) for an application, or None when there is nothing
    to follow up: not applied, no date, or the position has opened again
    since (the old application is history; the listing is offered afresh)."""
    if job.status != "applied" or in_new_round(job):
        return None
    applied = applied_on(job)
    if applied is None:
        return None
    s = settings(config) if config is not None else dict(DEFAULTS)
    kind = kind_of(job, config)
    wait = {"casual": s["casual_days"], "program": s["program_days"]}.get(
        kind, s["days_after_applying"])
    when = applied + timedelta(days=int(wait))
    why = f"{wait} days after you applied"
    if job.closing_date and job.closing_date >= applied:
        after = s["program_days_after_close"] if kind == "program" else s["days_after_close"]
        after_close = job.closing_date + timedelta(days=int(after))
        if after_close > when:
            when = after_close
            why = (f"applications closed {job.closing_date:%a %d %b}; "
                   f"{after} days on, screening is under way")
    return when, kind, why


def contact(job: Job) -> str:
    """The first address in the listing that could be a person or a
    recruitment inbox. "" when there is none, which is the usual case: 41 of
    3,561 stored listings printed any address at all (2026-10-18)."""
    for address in _EMAIL.findall(job.description or ""):
        domain = address.split("@")[-1].lower()
        if _WRONG_DOOR.search(address) or any(b in domain for b in _BOARDS):
            continue
        return address
    return ""


def candidates(jobs: list[Job], config, *, today: date,
               already: set[str] = frozenset()) -> list[Due]:
    """Due today or overdue, not yet reminded, and not absurdly late.

    `late_limit_days`: a reminder that would arrive more than three weeks
    after its date is dropped, not sent. That covers the first run after this
    shipped -- every old `applied` mark would otherwise fire at once -- and an
    ingest that was down for a month.
    """
    s = settings(config)
    out = []
    for job in jobs:
        if job.id in already:
            continue
        found = due_date(job, config)
        if not found:
            continue
        when, kind, why = found
        if when > today or (today - when).days > int(s["late_limit_days"]):
            continue
        out.append(Due(job, when, kind, why, contact(job)))
    return sorted(out, key=lambda d: (d.on, d.job.company or ""))


# -- the email -----------------------------------------------------------------

def _name(config) -> str:
    name = config.get("profile.name", None) if config is not None else None
    return str(name) if name else "[your name]"


def draft(due: Due, config=None) -> tuple[str, str]:
    """(subject, body) of a follow-up he can send as is. Short on purpose:
    a follow-up that needs reading is one that does not get read."""
    job = due.job
    applied = applied_on(job)
    subject = f"Following up on my application: {job.title}"
    body = (
        "Hi,\n\n"
        f"I applied for the {job.title} position"
        + (f" at {job.company}" if job.company else "")
        + (f" on {applied:%A} {applied.day} {applied:%B}" if applied else "")
        + " and wanted to follow up to check it was received and ask about the "
        "timeline for the next steps.\n\n"
        "I'm a first-year Mechatronics Engineering student and I'm very keen on "
        "this opportunity. I'm happy to send anything else that would help.\n\n"
        "Thank you for your time,\n"
        f"{_name(config)}"
    )
    return subject, body


def _advice(due: Due) -> str:
    if due.contact:
        return f"The listing names a contact: {due.contact}."
    if due.kind == "program":
        return ("Structured programs run fixed timelines: check the status in the "
                "application portal first. If there is no update, reply to the "
                "confirmation email you got when you applied.")
    return ("The listing gave no contact address. Best: reply to the confirmation "
            "email you got when you applied. Otherwise find the recruiter or "
            "hiring manager on LinkedIn.")


def _mailto(to: str, subject: str, body: str) -> str:
    return (f"mailto:{quote(to, safe='@')}?subject={quote(subject, safe='')}"
            f"&body={quote(body, safe='')}")


def message(dues: list[Due], today: date, *, mark_to: str = "", config=None) -> Message:
    if len(dues) == 1:
        job = dues[0].job
        subject = f"[follow up] {job.company or '?'} — {job.title}"
    else:
        subject = f"[follow up] {len(dues)} applications to follow up on"

    text = ["Time to follow up on these applications.", ""]
    html = ['<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,'
            'sans-serif;font-size:15px;line-height:1.45;color:#1a1a1a;max-width:680px">',
            '<p>Time to follow up on these applications.</p>']
    for due in dues:
        job = due.job
        applied = applied_on(job)
        d_subject, d_body = draft(due, config)
        when = f"applied {applied:%a %d %b}" if applied else "applied"
        text += [
            f"{job.title} — {job.company or '?'}",
            f"  {when} · now because {due.reason}",
            f"  {_advice(due)}",
            f"  {job.url}",
            "",
            "  Draft:",
            f"  Subject: {d_subject}",
            *("  " + line for line in d_body.split("\n")),
            "",
        ]
        if mark_to:
            text.append(f"  heard back? reply: interviewing {marks.short_id(job)} "
                        f"/ rejected {marks.short_id(job)}")
        text.append("")

        send = (f'<a href="{escape(_mailto(due.contact, d_subject, d_body))}" '
                f'style="color:#0b57d0;font-weight:600">Open this draft to '
                f'{escape(due.contact)}</a>' if due.contact else "")
        outcome = ""
        if mark_to:
            outcome = (
                '<div style="font-size:12px;margin-top:6px">Heard back: '
                + " · ".join(
                    f'<a href="{escape(marks.mailto(mark_to, action, [job]))}" '
                    f'style="color:#0b57d0;text-decoration:none">{action}</a>'
                    for action in ("interviewing", "rejected"))
                + "</div>")
        html.append(
            '<div style="padding:12px 0;border-top:1px solid #eee">'
            f'<div><a href="{escape(job.url)}" style="color:#0b57d0;text-decoration:none;'
            f'font-weight:600">{escape(job.title)}</a></div>'
            f'<div style="color:#333">{escape(job.company or "?")}'
            f'<span style="color:#888"> · {escape(when)}</span></div>'
            f'<div style="color:#666;font-size:13px">Now because {escape(due.reason)}.</div>'
            f'<div style="margin-top:6px">{escape(_advice(due))}</div>'
            + (f'<div style="margin-top:6px">{send}</div>' if send else "")
            + '<div style="margin-top:8px;padding:10px;background:#f6f7f9;'
              'border-radius:6px;font-size:14px;white-space:pre-wrap">'
            f'<b>{escape(d_subject)}</b>\n\n{escape(d_body)}</div>'
            + outcome + '</div>'
        )
    html.append("</div>")
    return Message(subject=subject, html="\n".join(html), text="\n".join(text).rstrip() + "\n")


def send(store, jobs: list[Job], config, mailer, *, today: date | None = None,
         mark_to: str = "") -> list[Due]:
    """One email for everything due this run. Recorded only on a real send,
    exactly as the urgent alert is: a dry run must not suppress the reminder
    it previews."""
    today = today or date.today()
    s = settings(config)
    if not s["enabled"]:
        return []
    dues = candidates(jobs, config, today=today,
                      already=already_reminded(store, jobs))
    dues = dues[: int(s["max_per_email"])]
    if not dues:
        return []
    mailer.send(message(dues, today, mark_to=mark_to, config=config))
    if not getattr(mailer, "dry_run", False):
        for due in dues:
            store.record_alert(due.job.id, today, kind_for(due.job))
    return dues
