"""Marking a listing from the digest email itself.

I read the emails and nothing else (docs/design-notes.md "Marking a job"): the sheet and
tools/mark.py both exist, and neither is where I am when I decide "applied
to that one" -- I am on my phone, looking at the digest. So the digest
carries the decision back: every listing gets four mailto: links (applied ·
later · not yet · skip) whose subject is already filled in, and a reply with
the same words in the body works too. src/ingest/marks.py reads those messages back
out of the bot's own inbox; this module is the grammar and the write.

The grammar is deliberately narrow, because the thing most likely to be
parsed here is a REPLY, and a reply quotes the whole digest -- ids, the
footer's "3 applied", all of it:

  * an action word only claims the ids ON ITS OWN LINE. The footer's
    "applied" cannot reach into the next row's id.
  * reading stops at the first line that looks like quoted mail ("On ...
    wrote:", "> ", "-----Original Message-----", a "From:" header).
  * an id is a run of hex; the digest prints the first eight characters and
    any unambiguous prefix of a stored id resolves.

No caller in the pipeline writes user columns. Marks go through
store.set_user_columns(), the same door the sheet pull uses, so the status
enum is validated and the "pipeline cannot touch these" guarantee in
tests/test_store.py holds unchanged.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from html import escape
from urllib.parse import quote

from src.models import Job
from src.store import Store

#: What I can write, and the status it means. Short words for a phone; the
#: real status names are accepted too so the sheet vocabulary carries over.
ACTIONS: dict[str, str] = {
    "applied": "applied",
    "later": "shortlisted",
    "shortlist": "shortlisted",
    "shortlisted": "shortlisted",
    # "Not for my year group yet." Most of what I decline is this, not
    # disinterest: the listing never stated a year, so the classifier said
    # `unknown` and showed it. `skip` would bury next year's round of the same
    # program with it; this hides the listing for the calendar year and then
    # offers it again (src/surfacing.py:is_held).
    "notyet": "not_yet",
    "not_yet": "not_yet",
    "skip": "not_interested",
    "not_interested": "not_interested",
    "interviewing": "interviewing",
    "rejected": "rejected",
    # A mis-tap needs a way back. Clears applied_date too.
    "undo": "new",
}

#: The links shown under every listing, in this order. The word is what the
#: subject carries and the grammar reads; LINK_LABELS is what I see.
LINK_ACTIONS: tuple[str, ...] = ("applied", "later", "notyet", "skip")
LINK_LABELS: dict[str, str] = {"notyet": "not yet"}

#: Two-word spellings I might type in a reply, as the one word the grammar
#: knows. Matched on word boundaries: "cannot yet" must not become a mark.
_PHRASES = (
    (re.compile(r"\bnot[ -]interested\b"), "not_interested"),
    (re.compile(r"\bnot[ -]yet\b"), "not_yet"),
)


def label(action: str) -> str:
    return LINK_LABELS.get(action, action)


def word_for(status: str) -> str:
    """The word I would have used for a status: `not_interested` -> "skip"."""
    for action in (*LINK_ACTIONS, "undo"):
        if ACTIONS[action] == status:
            return label(action)
    return status


#: meta key: marks that matched nothing, for the digest to report. A small
#: rolling list rather than a table -- there should almost never be one.
UNMATCHED_KEY = "marks.unmatched"
UNMATCHED_KEPT = 20


def note_unmatched(store: Store, unmatched: list[Mark], when: date) -> None:
    """Remember marks that went nowhere, so the digest can say so.

    The run report prints them, and I never read the run report. Idempotent
    on (mark, date): a replayed cache adds nothing.
    """
    if not unmatched:
        return
    entries = _unmatched_entries(store)
    for mark in unmatched:
        entry = {"mark": f"{word_for(mark.status)} {mark.id_prefix}",
                 "sent": when.isoformat()}
        if entry not in entries:
            entries.append(entry)
    store.set_meta(UNMATCHED_KEY, json.dumps(entries[-UNMATCHED_KEPT:]))


def _unmatched_entries(store: Store) -> list[dict]:
    try:
        entries = json.loads(store.get_meta(UNMATCHED_KEY) or "[]")
    except ValueError:
        return []
    return [e for e in entries if isinstance(e, dict) and "mark" in e and "sent" in e]


def unmatched_since(store: Store, since: date | None) -> list[str]:
    """"skip 1234abcd (sent 26 Sep)" for each one sent since the last digest."""
    out = []
    for entry in _unmatched_entries(store):
        try:
            sent = date.fromisoformat(entry["sent"])
        except ValueError:
            continue
        if since is None or sent >= since:
            out.append(f"{entry['mark']}  (sent {sent:%d %b})")
    return out

#: How many characters of the id the emails print. Eight is what tools/mark.py
#: prints, and no two of ~1000 uuid4 ids have collided on it.
SHORT_ID = 8

_ID = re.compile(r"^[0-9a-f]{6,32}$")
_WORD = re.compile(r"[0-9a-z_]+")
#: Where a reply stops being my words and starts being the quoted digest.
_QUOTE_START = re.compile(
    r"^(>|On .{0,120} wrote:|-{2,}\s*Original Message|From:|Sent from my|_{5,})",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Mark:
    status: str
    id_prefix: str


def parse(text: str) -> list[Mark]:
    """Marks in a subject or body, in reading order, de-duplicated.

    Only the part before any quoted mail is read. Tokens that are neither an
    action word nor an id are ignored, so "applied 362e2ff7 (the Arup one)"
    parses the same as "applied 362e2ff7".
    """
    marks: list[Mark] = []
    seen: set[Mark] = set()
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _QUOTE_START.match(line):
            break
        # "not interested" and "not yet" are one word each to the grammar.
        lowered = line.lower()
        for pattern, word in _PHRASES:
            lowered = pattern.sub(word, lowered)
        status: str | None = None
        for token in _WORD.findall(lowered):
            if token in ACTIONS:
                status = ACTIONS[token]
            elif status and _ID.match(token):
                mark = Mark(status, token)
                if mark not in seen:
                    seen.add(mark)
                    marks.append(mark)
    return marks


# -- applying ----------------------------------------------------------------

@dataclass
class Applied:
    job: Job
    status: str
    previous: str


@dataclass
class ApplyResult:
    applied: list[Applied] = field(default_factory=list)
    #: Prefixes that matched no stored id. A hex-looking word in a reply
    #: ("decade") lands here; harmless, but reported so a mis-typed id is not
    #: silently dropped.
    unknown: list[str] = field(default_factory=list)
    #: Prefixes that matched more than one id -- the digest would have to
    #: print a longer one. Not expected at SHORT_ID.
    ambiguous: list[str] = field(default_factory=list)
    #: The same two, as the marks themselves, so the digest can tell me what
    #: I wrote ("skip 1234abcd") rather than only the id that went nowhere.
    unmatched: list[Mark] = field(default_factory=list)


def resolve(prefix: str, ids: list[str]) -> list[str]:
    return [i for i in ids if i.startswith(prefix)]


def apply(store: Store, marks: list[Mark], *, when: date | None = None) -> ApplyResult:
    """Write each mark through store.set_user_columns(). Commits once.

    `when` is the date the mark was SENT, which is the applied date; the
    ingest that reads it may run days later.

    A mark that repeats the stored status is still counted as applied -- a
    re-read of a cached message must be a no-op, not an error.
    """
    when = when or date.today()
    result = ApplyResult()
    jobs = store.all_jobs()
    ids = [j.id for j in jobs]
    by_id = {j.id: j for j in jobs}

    for mark in marks:
        matches = resolve(mark.id_prefix, ids)
        if not matches:
            result.unknown.append(mark.id_prefix)
            result.unmatched.append(mark)
            continue
        if len(matches) > 1:
            result.ambiguous.append(mark.id_prefix)
            result.unmatched.append(mark)
            continue
        job = by_id[matches[0]]
        applied_date: str | date | None = None
        if mark.status == "applied":
            applied_date = when
        elif mark.status == "new":
            applied_date = ""            # undo clears the date it set
        store.set_user_columns(job.id, status=mark.status,
                               applied_date=applied_date, when=when)
        result.applied.append(Applied(job, mark.status, job.status))
        # Two marks for one listing in one message apply in reading order.
        job.status, job.status_date = mark.status, when

    if result.applied:
        store.conn.commit()
    return result


# -- the links the emails carry ---------------------------------------------

def short_id(job: Job) -> str:
    return job.id[:SHORT_ID]


def mailto(to: str, action: str, jobs: list[Job]) -> str:
    """A mailto: whose subject is the mark itself.

    The subject is what gets parsed ("applied 362e2ff7"); the body is for
    me, so the sent folder reads as "Arup — Vacation Program" and not as a
    hash. Every job in an employer group goes in one link, one subject.
    """
    ids = " ".join(short_id(j) for j in jobs)
    subject = f"{action} {ids}"
    lead = jobs[0]
    if len(jobs) == 1:
        body = f"{lead.company or '?'} — {lead.title}"
    else:
        body = f"{lead.company or '?'} — {len(jobs)} roles\n" + "\n".join(
            f"- {j.title}" for j in jobs
        )
    return (
        f"mailto:{quote(to, safe='@')}"
        f"?subject={quote(subject, safe='')}&body={quote(body, safe='')}"
    )


#: The marks whose button is drawn quieter and set further apart: the ones
#: that hide a listing for good, where a slipped thumb costs the most.
FINAL_ACTIONS = frozenset({"skip"})

#: A mark link drawn as a button. It is all inline style because most mail
#: clients drop a <style> block. The 12px text links this replaced, a dot
#: apart, were easy to miss on a phone, and the miss could be a `skip`.
#: About 36px tall with 8px between buttons; inline-block, so a narrow
#: screen wraps them onto a second row and the bottom margin keeps the rows
#: apart. No background fill, so a client's dark mode has only a border and
#: text to recolour.
_BUTTON = ("display:inline-block;padding:8px 14px;margin:0 8px 8px 0;"
           "border:1px solid {border};border-radius:18px;color:{color};"
           "font-size:14px;line-height:18px;text-decoration:none;"
           "white-space:nowrap")
_BUTTON_COLOURS = {False: ("#0b57d0", "#0b57d0"), True: ("#999", "#555")}
#: Room to the left of a final mark: 20px, where the others have 8px.
_FINAL_GAP = ";margin-left:20px"


def button_html(to: str, action: str, jobs: list[Job]) -> str:
    """One mark as a tappable button: a mailto: with the mark pre-filled."""
    final = action in FINAL_ACTIONS
    border, color = _BUTTON_COLOURS[final]
    # The gap goes AFTER the style: its `margin:` shorthand would reset an
    # earlier margin-left to 0.
    style = _BUTTON.format(border=border, color=color) + (_FINAL_GAP if final else "")
    return (f'<a href="{escape(mailto(to, action, jobs))}" '
            f'style="{style}">{escape(label(action))}</a>')
