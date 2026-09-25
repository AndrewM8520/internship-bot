"""Marking a listing from the digest email itself.

He reads the emails and nothing else (README "Marking a job"): the sheet and
tools/mark.py both exist, and neither is where he is when he decides "applied
to that one" -- he is on his phone, looking at the digest. So the digest
carries the decision back: every listing gets three mailto: links (applied ·
later · skip) whose subject is already filled in, and a reply with the same
words in the body works too. src/ingest/marks.py reads those messages back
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

import re
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import quote

from src.models import Job
from src.store import Store

#: What he can write, and the status it means. Short words for a phone; the
#: real status names are accepted too so the sheet vocabulary carries over.
ACTIONS: dict[str, str] = {
    "applied": "applied",
    "later": "shortlisted",
    "shortlist": "shortlisted",
    "shortlisted": "shortlisted",
    "skip": "not_interested",
    "not_interested": "not_interested",
    "interviewing": "interviewing",
    "rejected": "rejected",
    # A mis-tap needs a way back. Clears applied_date too.
    "undo": "new",
}

#: The three shown under every listing, in this order.
LINK_ACTIONS: tuple[str, ...] = ("applied", "later", "skip")

#: How many characters of the id the emails print. Eight is what tools/mark.py
#: prints, and no two of ~1000 uuid4 ids have collided on it.
SHORT_ID = 8

_ID = re.compile(r"^[0-9a-f]{6,32}$")
_WORD = re.compile(r"[0-9a-z_]+")
#: Where a reply stops being his words and starts being the quoted digest.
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
        # "not interested" is one word to the grammar.
        status: str | None = None
        for token in _WORD.findall(line.lower().replace("not interested", "not_interested")):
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
            continue
        if len(matches) > 1:
            result.ambiguous.append(mark.id_prefix)
            continue
        job = by_id[matches[0]]
        applied_date: str | date | None = None
        if mark.status == "applied":
            applied_date = when
        elif mark.status == "new":
            applied_date = ""            # undo clears the date it set
        store.set_user_columns(job.id, status=mark.status, applied_date=applied_date)
        result.applied.append(Applied(job, mark.status, job.status))

    if result.applied:
        store.conn.commit()
    return result


# -- the links the emails carry ---------------------------------------------

def short_id(job: Job) -> str:
    return job.id[:SHORT_ID]


def mailto(to: str, action: str, jobs: list[Job]) -> str:
    """A mailto: whose subject is the mark itself.

    The subject is what gets parsed ("applied 362e2ff7"); the body is for
    him, so the sent folder reads as "Arup — Vacation Program" and not as a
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
