# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

A personal job aggregator for a first-year Mechatronics student in Sydney. It
pulls listings from the Adzuna API, Gmail job-alert emails and employer careers
pages into SQLite, classifies and ranks them, projects them to a Google Sheet,
and emails a weekly digest.

`PLAN.md` is the original design and is treated as a **historical document, not
a spec** — several deliberate departures from it are recorded in `README.md`.
`README.md` is the human-facing reference and carries measured numbers, a
handoff section, and a "Decisions already made — do not silently reverse" list.
Read both before changing behaviour.

## Commands

```bash
./venv/bin/python -m pytest -q                     # 1566 tests, ~50s
./venv/bin/python -m pytest tests/test_score.py -q # one file
./venv/bin/python -m pytest -q -k relocation       # one topic
./venv/bin/python -m pytest -q -x -p no:cacheprovider   # stop at first failure

./venv/bin/python run_ingest.py                    # fetch, classify, rank, store
./venv/bin/python run_sheet.py --dry-run           # sheet diff, writes nothing
./venv/bin/python run_digest.py --dry-run          # print the digest, send nothing
./venv/bin/python tools/watchlist_probe.py --all   # what each careers page supports
./venv/bin/python tools/mark.py --find acoustics   # set status/notes by hand
./venv/bin/python run_ingest.py --sources marks --no-sheet --no-email  # read his email marks only
```

There is no linter or formatter configured, and no build step.

### Iterate offline, always

Every response is cached to disk *before* it is parsed, so the classifiers,
dedup, scoring and parsers can be re-run for free:

```bash
./venv/bin/python run_ingest.py --replay --replay-mail --replay-watchlist \
    --no-sheet --no-email
```

`--replay` reuses `data/raw/` (0 Adzuna calls), `--replay-mail` reuses
`data/mail/` (no IMAP), `--replay-watchlist` reuses `data/watchlist/` (0 HTTP).
Use these by default. A live Adzuna run spends an unmeasured trial quota, and a
live watchlist run hits ~10 third-party sites.

`--db <path>` points any entrypoint at a scratch database. Copy `data/jobs.db`
and work against the copy before touching the real store.

## Architecture

### The pipeline

`run_ingest.py` is the spine and the order in it is load-bearing:

1. **Fetch** — `src/ingest/{adzuna,gmail,watchlist}.py`, each returning
   `list[Job]` plus a stats dataclass. Every fetcher caches raw responses
   before parsing.
2. **Migrate/backfill** — `store.reclean_urls`, `reclean_titles`, `backfill_*`,
   `migrate_norms`.
   Runs first so matching compares like with like.
3. **Reclassify, if the rules changed** — `src/reclassify.py` fingerprints
   each classifier's `RULES_VERSION` plus the config they read; on a change
   all four re-run over the whole store and the transitions are printed.
   Bump `RULES_VERSION` when a classifier's code changes meaning.
4. **Dedupe** — `src/dedupe.py:reconcile` against the existing store. Where
   two stored rows compete for one listing, the older row wins; never let
   the choice fall to set iteration order, which changes with the hash seed.
5. **Classify** — four independent classifiers (below), for inserted/updated
   rows, via `reclassify.Classifiers.apply` (the same path step 3 uses).
6. **Score** — `src/score.py`, for the touched rows.
7. **Persist**, then `score.rescore_store` over the **whole** store (scores
   depend on today's date; scoring only touched rows froze `closing_urgency`
   for weeks), then his marks, urgent alerts, the new-listings email
   (`digest.send_fresh`: what went up this week and no email has shown;
   recorded as shown, skipped on Saturday), follow-ups, then the sheet sync.
   Emails before the sheet: they matter more than a spreadsheet refresh.

`run_digest.py` and `run_sheet.py` read the same store independently, so a
broken ingest cannot silently kill the digest.

Each **live** fetch records a row per source in `source_runs` (`src/health.py`);
the digest turns those into a "source is down" box, a parser-rot alarm, or a
footer note for an employer that answers and lists nothing, or a mail source
that has received no email for 21 days. `store.ingest_dates()` (the days
with a live fetch) is also what `dedupe.starts_new_round` measures silence
against, so the bot's own downtime never starts a new round. A replay records
nothing. `run_ingest.py` exits 1 when a whole source is down — after storing
everything else — so systemd's `OnFailure=` mail can fire; one employer or a
Sheets 503 is not that.

### SQLite is the source of truth

The sheet sync is **off** (`sheets.enabled: false`, his call 2026-11-17: he
reads only the emails). Everything below still holds when it is turned on.

`PLAN.md` §7 made the Google Sheet the store; this build inverts that. The
sheet is a **projection** of `data/jobs.db`, with one exception: `status`,
`applied_date` and `notes` travel sheet → SQLite only. (`status_date`, the
fourth user column, is the day he said the status; it is not on the sheet.)

That inversion is structural, not a matter of care. `store.COMPUTED_COLUMNS`
excludes `USER_COLUMNS`, so no pipeline code path can write them.
`store.set_user_columns()` is the only write path, and its three callers all
carry something the user said: `src/sheet.py:pull()` (the sheet),
`src/marks.py:apply()` (an `applied` / `later` / `skip` he sent from the
digest email) and `tools/mark.py` (the terminal). **Do not widen that
allowlist.**

`src/sheet.py:sync()` is pull-then-push, deliberately. Push-then-pull would
overwrite an 8am phone edit with a stale computed row and then read it back as
if the user had typed it — silent and unrecoverable.

"The sheet wins" is qualified by the `sheet_mirror` table: push records the
user cells it wrote, and pull treats a cell still equal to that record as our
own echo, not an edit. Without it, a `later` then `applied` sent by email was
reverted by the next sync. A cell that differs from the record is his.

### Marks travel by email

Every digest row and urgent alert carries `applied · later · not yet · skip` mailto:
links back to the bot's own inbox (subject pre-filled: `applied 74175922`),
and a reply with the same words works. `src/ingest/marks.py` reads them on
each ingest — INBOX, searched server-side for `FROM` the digest recipient and
gated again in code — and applies them **before** the urgent alerts and the
sheet push. The grammar in `src/marks.py` reads only above the quoted reply
and binds an action word to ids on its own line, so the quoted digest can
never mark anything; the text digest prints `id <8 hex>` and an example with a
`<id>` placeholder for the same reason. Keep it that way.

`not yet` is "wrong year group", and is **not** `skip`: it hides a listing
for the calendar year it was sent in (`surfacing.is_held`, computed at read
time from `status_date`), then the digest offers it again once in an "open
again" section if it is live. `skip` is for good. Most of what he declines is
`not yet` — README ""Not yet" is not "skip"" has the measurement.
`applied` / `interviewing` / `rejected` answer a **round**: when the position
is opened again (`dedupe.starts_new_round` — silence then a sighting, stored
as `round_started`) the listing is offered again. A new deadline alone is not
a round; measured, that flagged 8 rolling-deadline listings, all wrong. Ask
`surfacing.is_answered`, never `status in (...)`. The digest
footer confirms marks received and reports any that matched nothing, because
he never sees the run report.

### Four classifiers, three gates

Each answers a different question, and each treats silence differently. That
asymmetry is the core design idea, not an inconsistency:

| Module | Question | Silence means |
|---|---|---|
| `eligibility.py` | what **year** does it want? | ignorance → `unknown`, never `open` |
| `rolelevel.py` | is it a **student role at all**? | absence → not a student role; trade `apprentice` is its own filed level; a full-time `junior` title is filed as `graduate` |
| `relevance.py` | is it **engineering**? | `unclear` → filed, not shown; placement `broker`s and admin/clinical titles filed too |
| `relocation.py` | will they **pay to get him there**? | penalised (see below) |

The first three are **gates**: a listing must pass all three to reach the
digest (`src/surfacing.py:is_surfaced`). What is actually shown is
`surfacing.is_live` — surfaced, deadline not passed, and seen by some source
recently — which the digest, the urgent alert and the `top` tab all share. `relocation` is not a gate
of its own and feeds scoring for roles outside Sydney/NSW — with one exception
since 2026-11-17, his call: a role in **another state** is filed unless the
listing says it pays for the move (`surfacing.needs_unpaid_move`). `national`
and `unknown` locations are not filed by it.

`relocation` penalising silence contradicts the rule the other three follow.
That was a deliberate, user-approved decision (2026-08-13) with the trade-off
stated; see README "Can he afford to be there?". Do not "fix" the
inconsistency.

### Scoring: core vs bonus

`src/score.py` splits factors into two halves and the distinction is what stops
missing data from distorting rankings:

- **CORE** (eligibility, keyword_fit, location, source) — a weighted average
  renormalised over whichever factors are *applicable*. A missing one is
  dropped from numerator and denominator, not scored as zero.
- **BONUS** (recency, closing_urgency, relocation, freshness, watchlist,
  salary) — additive, and may be negative. Absent data contributes exactly
  nothing.

New listings lead (decided 2026-11-13, README "New first"): `recency` is the
heaviest bonus with relocation, `closing_urgency` was halved, and the digest
runs new sections before the closing one. `recency` is dated by
`surfacing.listed_on` — the earlier of posted date and first sight, since an
alert email's posted date is its send date and moves with every repeat.

Internships first, and for longer (decided 2026-11-17, README "Internships
first, and for longer"): every email is in two parts (`digest.PARTS`),
internships (`surfacing.is_internship`, role level `student`) then other work
(`entry`), each running the same sections, so two sections share each `key`
and differ in `part`. `internships.age_stretch` makes every ageing day-count
1.5x longer for an internship, through `surfacing.aged` only: recency,
freshness, `is_stale`, and the new-listings window.

Pure renormalisation misbehaves on bonus-shaped data: adding an applicable
factor below the running average *lowers* the total, so a listing that stated
its salary would rank below an identical one that stated nothing. Volunteering
information must never cost a job rank.

Before folding a new signal into an existing factor, check the magnitude.
`relocation` was first written inside `location`; at that factor's 0.10 weight,
renormalised, the entire effect was under 5 points. As its own bonus factor it
is worth 10–15.

`score_reason` must name every penalty, not just what helped — a low score with
no stated cause cannot be argued with.

### Sources

**Adzuna** (`src/ingest/adzuna.py`) — the only real API. Returns a description
*snippet* and no closing date at all, so `description_is_complete=False` always.

**Gmail** (`src/ingest/gmail.py` + `src/parsers/`) — queried by **label**, not
sender. One module per source, registered in `src/parsers/__init__._MODULES`; a
source with no registered parser is never fetched. GradConnection closed in
November 2026 (moved into SEEK); its label is retired, and `health.py` does
not report a source whose label is gone. Adding a source is: write
the module, add to `_MODULES`, add the label to `config.yaml`.

**Prosple states a closing date on most listings** — it took the store from
23 rows with a deadline to 54, and the digest's "closing within 7 days"
section from 2 to 28. Since 15 Nov 2026 its template says "Apply by …"
instead of "Applications close …", states no location, and leaves about half
its listings undated; most of its cards are now brokers (README "Sweep of
2026-12-19"). It is also the one
source that **cannot be gated on sender or subject**: the listings and the
marketing share one From address, and the most alert-sounding subjects carry no
jobs. `src/parsers/prosple.py` gates on structure instead (a link to a
`/jobs-internships/` page). Do not "simplify" that to an `is_job_alert` call —
see README "Prosple and Indeed" for the table of what that would have missed.

**Macquarie** (`src/parsers/macquarie.py`) — the uni newsletter, **forwarded**
from his Outlook by a rule; the parser is written against the forwarded form.
~90 listings per edition, every one with a deadline. The email's *section*
("Casual and part-time", "Internships"…) is written into the description and
`rolelevel.py` trusts the phrase `casual/part-time listing` from there — the
only way a casual job titled "Production Operators" can pass the role gate.
Only a KNOWN section name is ever written; an unrecognised heading ends the
section and writes nothing. Since 29 Oct 2026 an asterisk after the date
marks "open to international students" on any listing, Full-time included,
and is deliberately not turned into the trusted phrase.
Do not widen that phrase to prose (`part-time role`): measured, it promotes
senior work. Its mirror, `full-time listing`, files an entry-worded title
from the Full-time section ("Junior Project Engineer").

`relevance.include_title` is matched against titles only: software / data /
AI / IT words name the job in a title and are boilerplate in a description.
Do not move those terms into `include`.

**Glassdoor** (`src/parsers/glassdoor.py`) — one anchor per card keyed by
`jobListingId`; the URL is rebuilt from the id (the partner link carries
per-recipient ids). Matches loosely; the gates do the work.

**Seek casual searches** — `seek.casual_searches` names saved searches set to
casual / part-time; their listings get the "casual and part-time listing"
note. The search's *name* is never written into a description.

`relevance.other_disciplines` files the civil family (his field is mechanical,
electrical / electronic, software). Disciplines only, never industries: he
wants mining and energy roles. See README "October review".

**LinkedIn full text** (`src/ingest/details.py`, decided 2026-11-17) — after
the first classification, the LinkedIn rows that pass the classifier gates get
their snippet replaced by the full description from LinkedIn's logged-out job
page, then are classified again. It is the second thing allowed to fetch a
page, and it does not honour robots.txt (LinkedIn's forbids everything): 8
requests a run, 6 seconds apart, the first 401/403/429/999 ends the pass.
Pages are cached one file per listing in `data/details/linkedin/` and never
requested twice; `--replay-mail` reads that cache only. Each live pass that
asks LinkedIn anything records a `details:linkedin` row in `source_runs`; three
failed in a row is a digest footer note, never an alarm or an exit 1. Every other board was
probed and refuses a script — the module docstring has the table. Do not point
it at Seek or GradConnection links: they are per-recipient tracking links.

An `open` verdict with `low` confidence is one **inferred** from a fully-read
listing that names no year (`digest.inferred_open`). The emails show those in
their own section ("read in full: no year requirement"), never as "open to
your year level".

**Watchlist** (`src/ingest/watchlist.py` + `src/parsers/jobposting.py`) — the
only component allowed to fetch a web page (`PLAN.md` §3), and the only source
returning **full** descriptions. Extraction is a generic ladder — ATS JSON API
(Workday/Greenhouse/Lever/SmartRecruiters) → `schema.org/JobPosting` → hash-only
change detection. One adapter per ATS *family*; no employer gets its own parser.
Employers are read through `src/watchlist.py`, which `score.py` and
`relevance.py` also use so the list cannot drift.

### Follow-up reminders

`src/followup.py` fires from the ingest after the urgent alerts: one email
listing every `applied` mark whose follow-up date has come (`alerts_sent`
kind `followup`, per round like the urgent alert, recorded only on a real
send). The date comes from the listing — never before applications close —
and the numbers live in `config.yaml` `followup`. It suggests; it never sends
anything to an employer.

## Invariants worth not breaking

- **A description is classifier input.** Never write a parser's own context
  into it — an alert's name, a saved search's keywords. "Job alert:
  Engineering Internship" made every Glassdoor card a student role, and
  "…assembler electronics" made every Seek casual listing relevant. The one
  sanctioned exception is the board's own arrangement ("casual and part-time
  listing", "open to international students listing"), written in the exact
  form rolelevel trusts.

- **The reader uses the emails only, never the sheet.** Improvements and
  health signals go in the digest or an alert. "Has he seen this?" comes from
  `alerts_sent` (`kind='digest'`, recorded only on a real send), not `status`.
- **Anything that depends on today's date is computed at read time, not
  stored.** `is_live` is a predicate, not a column. `score` is stored, so
  every reader calls `rescore_store` first. `Store.update_scores` writes
  score columns only — a rescore must never be able to move `last_seen`,
  which aging is keyed on.
- **A replay stamps the cached run's date** (`src/ingest/__init__.py:run_date`),
  so `--replay` against the real store cannot make old listings look fresh.

- **Nothing is ever deleted.** Failing a gate files a row; it does not remove
  it. `Store.merge` is the one caller of `Store.delete`: it removes the
  duplicate half of two stored rows that are one job, after folding the
  listing, his marks and `alerts_sent` onto the survivor (`dedupe.absorb`).
  Offshore watchlist listings are declined at the door (never stored), which
  is source scoping, not deletion.
- **Never claim `description_is_complete` for text you did not retrieve.** That
  flag is the only thing between the eligibility classifier and inferring
  `open` from silence. Workday's list call carries no description; only the
  per-listing detail call may set it.
- **The `jobs` sheet tab is never re-sorted** — a row that moves between runs
  is a row the user types the wrong status into. Ranking lives on the separate
  read-only `top` tab, which is safe to re-sort precisely because nothing is
  ever read back off it.
- **Tests never touch the network.** `tests/conftest.py` strips credentials
  *and* blocks the HTTP transport adapter. Stripping alone was insufficient
  once the watchlist landed — it needs no credential, so pipeline tests started
  calling Boeing for real. Inject a fake session; do not unblock the adapter.
- **Parsers are written against real captured payloads**, never a
  reconstruction — an earlier synthetic fixture produced a parser that found
  zero jobs in the real thing. `tests/fixtures/watchlist/` holds real ATS
  responses; email fixtures are redacted and `tests/test_redact.py` checks
  every `.eml` on disk.
- **Word boundaries in the keyword lexicons are load-bearing.** "housing"
  matched inside "Automated Warehousing"; `\bhr\b` matched "8 hr shifts". The
  same trap bit `links._looks_like_wrapper`, where the hint `"e."` matched
  `au.prospl(e.)com` and silently disabled id extraction for a whole source.
- **A norm migration may improve a value but never destroy one.**
  `store.migrate_norms` re-derives the location from the stored `location`
  text, but `adzuna.py` normalises from the structured area array and stores
  the display name — so an `unknown` result means "could not recompute", not
  "no location". Unguarded, a `NORM_VERSION` bump moved 180 rows to `unknown`.
- **Redaction's URL pass is header-only, deliberately.** Run over a
  quoted-printable body it matches URL *fragments* split by soft line breaks,
  fails to decode them, and replaces them with placeholders — which destroyed
  9 of 11 job links in a real Prosple fixture. Bodies are handled by
  `redact._redact_parts` from their decoded form, which is the only form where
  the rules apply correctly.

## Configuration

`config.yaml` holds every tunable: Adzuna queries and call budget, Gmail labels,
classifier lexicons, scoring weights, the employer watchlist and its careers
URLs. Retuning should not need a code change. Its comments carry the *reasons*
and measured before/after numbers — keep that convention when editing it.

Secrets live in `.env` (gitignored) and are read via `Config.secret()`.
`service-account.json` is the Google service-account key. Neither is ever
committed.

Scheduling is user systemd units in `deploy/`, installed by `deploy/install.sh`,
with `Persistent=true` so a run missed while the machine was off fires after
the next boot.
The same schedule runs as a Docker app on the NAS: `Dockerfile` (source is
bind-mounted at `/app`, never copied in), `deploy/crontab` (supercronic) and
`deploy/container-run.sh` (timeouts, `data/logs/<unit>.log`, the failure mail
via `INTERNSHIP_LOG_FILE`). Only one host may run the schedule — README
"Running on the NAS".
