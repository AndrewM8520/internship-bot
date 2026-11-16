"""What is worth showing, and what is still worth showing TODAY.

Two questions, kept apart on purpose:

  is_surfaced -- does it pass the three gates? A property of the listing,
                 decided by the classifiers and stored with the row.
  is_live     -- is it also still open, as far as anyone can tell? A property
                 of the listing AND the date, so it is computed when asked and
                 never stored.

The second one is not stored because the first thing that was -- the
closing_urgency points inside `score` -- froze. A row scored "closes in 3d
(+20)" kept the bonus for five weeks after the deadline, and on 2026-09-19
the `top` tab was 60 expired listings out of 60. A stored "hidden" flag would
rot the same way, and would also need something to un-set it; computed from
`last_seen`, a listing that a source sees again simply comes back.

Everything that shows listings to the reader (the digest, the urgent alert,
the `top` tab) asks here, so they cannot drift apart.
"""

from __future__ import annotations

from datetime import date

from src.models import SURFACED_VERDICTS, Job
from src.normalise import OFFSHORE
from src.relevance import SURFACED_RELEVANCE
from src.relocation import PROVIDED
from src.rolelevel import STUDENT, SURFACED_LEVELS

DEFAULT_HIDE_AFTER_DAYS = 45

#: normalise's bucket for a role in another state.
OTHER_STATE = "other_state"


def needs_unpaid_move(job: Job) -> bool:
    """In another state, and the listing does not say they pay to get him
    there (DECIDED 2026-11-17, his call: "only if they pay relocation").

    Until then relocation only moved the score (README "Can he afford to be
    there?"); it now also files. Measured on the mail to 2026-11-13: 33 of
    the 119 current listings were interstate, none stated support, and every
    application of his that could be traced was in Sydney.

    `other_state` only. `national` (several cities, usually Sydney among
    them) and `unknown` are not a move he has to pay for as far as anyone
    can tell, and silence about a location is not evidence of one.
    """
    return job.location_bucket == OTHER_STATE and job.relocation_support != PROVIDED


def is_internship(job: Job) -> bool:
    """An internship or other student program, as against the rest of what is
    surfaced: casual, part-time and junior work (role level `entry`).

    The role-level classifier already draws this line -- `student` is a title
    that says intern, vacation, cadet, trainee, undergraduate, placement --
    so the emails split on it rather than on a second, drifting definition.
    """
    return job.role_level == STUDENT


def age_stretch(config) -> float:
    """How much longer an internship counts as new, and stays shown, than
    other work (DECIDED 2026-11-17, config.yaml `internships.age_stretch`).
    1.0 is no difference; anything unusable reads as 1.0."""
    try:
        value = float(config.get("internships.age_stretch", 1.0))
    except (TypeError, ValueError):
        return 1.0
    return value if value > 0 else 1.0


def aged(days: float, job: Job, stretch: float) -> float:
    """A day-count threshold as it applies to THIS listing: `stretch` times
    longer for an internship, unchanged for anything else. The one place the
    slower clock is applied, so score and visibility cannot disagree."""
    return days * stretch if is_internship(job) else days


def is_surfaced(job: Job) -> bool:
    """Worth showing a first-year at all.

    Three gates, because there are three independent ways a listing can be
    wrong for this reader, and each one alone lets the others through:

      * eligibility -- what year the listing wants. Filters graduate programs
        and penultimate-only vacation schemes.
      * role level  -- whether it is a student role in the first place.
        Filters "Senior Anthropologist", "Software Engineer", "Maintenance
        Fitter": full-time positions that never mention a year level, so
        eligibility correctly returns `unknown` and, before this gate
        existed, they were shown.
      * relevance   -- whether it is engineering. Filters "Chef de Cuisine"
        and a JPMorgan finance traineeship: real student roles, wrong field.

    A fourth test since 2026-11-17 is not a classifier's verdict but his
    decision about one: an interstate role is shown only when it says it
    pays for the move (needs_unpaid_move).

    Nothing is deleted by failing a gate. It stays in the sheet.
    """
    return (
        job.eligibility_verdict in SURFACED_VERDICTS
        and job.role_level in SURFACED_LEVELS
        and job.relevance in SURFACED_RELEVANCE
        # Not a fourth classifier, a fact about the row: it is not in
        # Australia. The watchlist declines these at the door; the other
        # sources cannot, so they are stored and filed here instead.
        and job.location_bucket != OFFSHORE
        and not needs_unpaid_move(job)
    )


def is_expired(job: Job, today: date) -> bool:
    """The stated deadline has passed. Closing today is not expired."""
    return job.closing_date is not None and job.closing_date < today


def days_unseen(job: Job, today: date) -> int | None:
    """Days since any source last reported this listing."""
    seen = job.last_seen or job.first_seen
    if seen is None:
        return None
    return (today - seen).days


def listed_on(job: Job) -> date | None:
    """The day this listing went up, as nearly as the data can say.

    The EARLIER of the posted date and the day it was first seen. A posted
    date older than first sight is the truth (Seek's "Posted on 3 Aug" in a
    "jobs you may have missed" block, Adzuna's `created`). One NEWER than
    first sight is not: for an alert email the posted date is the day the
    alert was sent, and it moves forward every time the same listing is
    alerted on again -- read alone, a month-old listing would look new every
    week. A position that has been opened again (`round_started`) is as new
    as that round.

    Computed when asked, like everything else here that depends on the date.
    """
    known = [d for d in (job.posted_date, job.first_seen) if d is not None]
    listed = min(known) if known else None
    if job.round_started is not None and (listed is None or job.round_started > listed):
        listed = job.round_started
    return listed


def hide_after_days(config) -> int:
    return int(config.get("digest.hide_after_days_unseen", DEFAULT_HIDE_AFTER_DAYS))


def is_stale(job: Job, today: date, hide_after: int, stretch: float = 1.0) -> bool:
    """No deadline, and nothing has seen it for longer than `hide_after` days.

    Only an undated listing can be stale. One that states a deadline answers
    the question itself: a future date says it is open, a past date is
    `is_expired`. 0 or less disables aging.

    "Not in this run" is deliberately not the test. adzuna.max_days_old is 7,
    so an open listing legitimately stops appearing in query results after a
    week; silence only means something once it has gone on for a while.

    `stretch` (age_stretch) keeps an internship that much longer.
    """
    if hide_after <= 0 or job.closing_date is not None:
        return False
    unseen = days_unseen(job, today)
    return unseen is not None and unseen > aged(hide_after, job, stretch)


#: The status the `not yet` mark writes (src/marks.py).
NOT_YET = "not_yet"


def is_held(job: Job, today: date) -> bool:
    """He said "not yet" and the year he said it in is not over.

    `not yet` means "not for my year group": most of what he declines is a
    listing that never stated a year, shown because silence is `unknown`. His
    year group changes with the calendar year, so that is how long the answer
    is good for. From 1 January the listing is offered again IF it is live --
    which for nearly all of them means next year's round has been advertised.

    A calendar year rather than a day count on purpose. A fixed hold long
    enough to cover the rest of a recruiting season (marked in March, the
    same ad still running in August) would also swallow the start of the next
    one for anything marked late in the year, and a missed round costs more
    than a second tap.

    Computed when asked, never stored: it depends on today's date.
    """
    if job.status != NOT_YET:
        return False
    return job.status_date is None or job.status_date.year >= today.year


#: Statuses that answer ONE ROUND of a listing, not the listing. "I applied"
#: is about the applications that were open when he said it; if the employer
#: opens the position again he wants to hear, whether that is six weeks or a
#: year on. `not_interested` is not here: skip is for good.
ROUND_STATUSES = frozenset({"applied", "interviewing", "rejected"})


def in_new_round(job: Job) -> bool:
    """The position has been opened again since he last said anything.

    A row marked before `status_date` existed has only `applied_date`, or
    nothing; with no date at all, any new round is newer than what he said.
    Same day is NOT newer: he can only have marked what he had been shown.
    """
    if job.round_started is None:
        return False
    said = job.status_date or job.applied_date
    return said is None or job.round_started > said


def is_answered(job: Job, today: date) -> bool:
    """He has said something that rules this listing out TODAY.

    skip: always. applied / interviewing / rejected: for the round he said
    it in. not yet: for the calendar year he said it in.
    """
    if job.status == "not_interested":
        return True
    if job.status in ROUND_STATUSES:
        return not in_new_round(job)
    return is_held(job, today)


def is_back(job: Job, today: date) -> bool:
    """He answered it once, and the answer has run out: `not yet` from an
    earlier year, or applied / rejected and the position is open again."""
    if job.status == NOT_YET:
        return not is_held(job, today)
    return job.status in ROUND_STATUSES and in_new_round(job)


def is_live(job: Job, today: date, hide_after: int = DEFAULT_HIDE_AFTER_DAYS,
            stretch: float = 1.0) -> bool:
    """Passes the gates and is, as far as the data can say, still open."""
    return (
        is_surfaced(job)
        and not is_expired(job, today)
        and not is_stale(job, today, hide_after, stretch)
    )
