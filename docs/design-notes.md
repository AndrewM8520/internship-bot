# Design notes

The long version of the README: every source, gate and decision, with the
measurements behind it, written up as the project went. Sections are dated
where the numbers are.

Adzuna + Gmail alert mail + employer careers pages → SQLite → Google Sheet →
a weekly digest email, with urgent alerts for anything closing inside five days.

See `plan.md` for the original design, and `src/eligibility.py`, `src/rolelevel.py`,
`src/dedupe.py`, `src/sheet.py`, `src/parsers/jobposting.py` for where this
build deliberately departs from it.

## Setup

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements-dev.txt   # runtime + pytest and ruff
cp .env.example .env        # then fill it in
```

`.env` is gitignored. `GMAIL_APP_PASSWORD` must be the 16-character app
password from https://myaccount.google.com/apppasswords — Gmail will not
accept the account password over IMAP.

For the sheet, the service account in `service-account.json` must be added to
the sheet as an **Editor**. The Drive API does *not* need to be enabled:
`open_by_key` talks only to the Sheets API.

## Running

```bash
./venv/bin/python run_ingest.py                    # everything, live
./venv/bin/python run_ingest.py --sources adzuna   # one source
./venv/bin/python run_ingest.py --replay           # cached Adzuna JSON, 0 API calls
./venv/bin/python run_ingest.py --replay-mail      # cached .eml, no mailbox connection
./venv/bin/python run_ingest.py --replay-watchlist # cached careers pages, 0 requests
./venv/bin/python run_ingest.py --no-watchlist     # skip the careers-page check
./venv/bin/python run_ingest.py --no-sheet         # skip the Google Sheet
./venv/bin/python run_ingest.py --limit 5 --json   # machine-readable
./venv/bin/python run_sheet.py --dry-run           # sheet diff, writes nothing
./venv/bin/python run_digest.py --dry-run          # print the digest, send nothing
./venv/bin/python run_digest.py                    # send it, record the watermark
./venv/bin/python -m pytest -q                     # 1566 tests, ~50s
```

Nothing sends unless you run it without `--dry-run`. `run_ingest.py` also takes
`--dry-run-email` (print urgent alerts) and `--no-email` (skip them).

Every Adzuna response is cached to `data/raw/<utc-timestamp>/` and every alert
email to `data/mail/<utc-timestamp>/<source>/`, **before** parsing. So
`--replay` and `--replay-mail` let you iterate on the classifier, dedup,
scoring and the email parsers for free. Use them. The Adzuna trial quota is not
officially published and a live run is the only thing that spends it.

The console report shows **this run's** listings, not the whole store. Query
`data/jobs.db` or read the sheet for everything.

## What the output is telling you

**Eligibility diagnostics** — Adzuna returns only a *snippet* of each
description, so the year-level language the classifier needs is usually not in
the payload. Expect most Adzuna rows to land in `unknown` at `low` confidence.
Alert emails do not fix this: they carry a teaser too, so
`description_is_complete` is `False` for every email source as well. A wall of
confident `open` would be the *bad* outcome — it would mean the classifier was
inferring eligibility from silence.

What email ingest *does* add is **closing dates**, which Adzuna never provides
at all. `closing_urgency` is the second-heaviest scoring weight and until
Phase 4 it had never once been applicable.

**The `empty` column in the mail summary** is the parser-rot early warning.
When an email template changes the parser does not raise — it silently finds
nothing. Messages arriving with no listings coming out is the only signal.

## Capturing email fixtures

```bash
./venv/bin/python tools/capture_mail.py --list
./venv/bin/python tools/capture_mail.py --label src/gradconnection --limit 10
```

Read-only against the mailbox (EXAMINE + `BODY.PEEK[]`; nothing is ever marked
as read). Messages are redacted before they hit disk — the inbox address,
delivery headers and per-send tracking tokens all go — and the tool verifies
its own output. Redaction preserves click-wrapper *shape*, so fixtures still
exercise `src/parsers/links.py`.

`plan.md` §10: save fixtures from day one. When a parser breaks in four months
they are the difference between a ten-minute fix and an afternoon.

## Three gates

A listing has to pass **all three** to reach the digest. Each one alone lets
the others through, which is how the sheet ended up holding senior hardware
engineers, a Senior Anthropologist and a Chef de Cuisine.

| | Question | Silence means |
|---|---|---|
| `eligibility` (`src/eligibility.py`) | what **year** does it want? | ignorance — `unknown`, never `open` |
| `role_level` (`src/rolelevel.py`) | is it a **student role at all**? | absence — not a student role |
| `relevance` (`src/relevance.py`) | is it **engineering**? | `unclear` — filed, not shown |

Measured on the live store (2026-09-19, 3,055 rows): **3,055 stored → 2,838
pass eligibility → 874 also pass role level → 539 also pass relevance**
(551 after the eligibility fixes below: 3,055 → 2,865 → 899 → 551). Five
weeks earlier, at 876 rows, the same chain read 876 → 813 → 374 → 294. These are
a snapshot, not a constant: they move with every ingest, and with every
lexicon correction — tightening the relevance gate and the role-level
description rescue moved the last figure from 304 to 294, and widening
`assistant` to `assistants?` gave 6 of those back.

### What the first five weeks of real data filed (2026-09-19)

The store tripled and the surfaced list became mostly noise: **1,053 surfaced,
of which about 75 were unexpired engineering internships in NSW.** Three
rules, each one my decision, took it to **539**:

| rule | rows it files | how |
|---|---|---|
| **Trade apprenticeships** | 421 surfaced (467 stored) | `role_level = apprentice`, a new level outside `SURFACED_LEVELS`. `apprentice` had been a STUDENT marker. A title that *also* says cadet, trainee or intern still passes on that word — "2027 Cadets, Apprentices, Trainees Intake" is a council cadetship — and the description rescue no longer trusts the word at all: it had promoted "Boilermaker" and "Workshop Leading Hand" because the ad mentioned supervising apprentices. |
| **Pay-to-intern brokers** | 46 surfaced (68 stored) | `relevance = broker`, from `brokers.names` in `config.yaml`, matched whole-word on `company_norm`. They sell placements and title each like a vacancy, so they passed every gate: five of the thirty best-scoring rows were theirs. |
| **Titles naming another job** | 37 surfaced | `_TITLE_VETO` in `src/relevance.py`: administration, receptionist, payroll, pathology, phlebotomy, dental, teacher, assessor… filed `off_topic` *before* the include pass and the watchlist hatch. "Junior Administration Assistant" had passed on `mechanical` — from the employer's name, *Air Dinkum Mechanical Services*, repeated in the snippet. |

All 514 rows that stopped surfacing were read, not sampled; none is an
engineering internship, and no row filed as an apprenticeship carries an
intern/cadet/trainee word. The largest tie in the ranking went from **233
rows at 17.8** — interstate apprenticeships indistinguishable from one
another — to 35.

A description-hit threshold was tried before the title veto and was worse:
"two or more distinct discipline hits" filed *AEMO Internship Pool 2026/27*
and *GHD Summer Internship Program* while keeping the admin assistants, whose
snippets say electrical, mechanic **and** mechanical.

Deliberately **not** vetoed: `administrator` (IT roles stay in, decided
2026-08-12), and the trade/workshop/lab-assistant family — `plan.md` §2.2's
informal market, which the `workshop-lab-assistant` query exists to find.

**And what eligibility was wrongly filing.** After those three rules, 42
student-level engineering rows were being held back by the eligibility gate
alone. 28 were right (Arup's "tailored for students in their penultimate
year", PhD internships, final-year programs). 14 were not, and each was a
different narrow misreading:

| it read | as | the listing |
|---|---|---|
| "…the Association of **Graduate** Employers for **2025**" | a 2025 graduation requirement | **nbn Summer Internship 2026 — Mechatronics Engineering**, the best-matched listing in the store |
| "Graduates / Vacation Applications close 31 Jan **2027**" | a graduation year | Thiess Vacation Program |
| "Under**graduate Program**" | a graduate program | John Holland NWPA, ELMO — no left word boundary, again |
| "Undergraduate/**Graduate Engineer**" | graduates only | Toowoomba Council ×2, Waverley "Cadet/Graduate Engineer" |
| "ideal for a student **or recent graduate**" | graduates only | Downer, Senversa |
| "just starting your degree, nearing graduation, or have recently graduated" | graduates only | Shadforth — it invites a first-year *by name* |
| "offered ongoing casual positions while completing their **final year**" | a final-year requirement | RPMGlobal: that is what happens *after* the internship |
| "and **ideally** in your second-to-last year" | penultimate only | Aurecon, full description |

The fixes are narrow on purpose. The year extractor decided 58 rows and 52
were right ("Graduate Engineer 2027", "2027 Start (BS/MS)"), so it keeps its
trigger and gains a stop-list that cuts the tail at *employers, applications
close, intern…*, plus the left boundary it never had. A graduates-only phrase
directly after "or", "/" or "&" is **dropped, not inverted**: "students or
graduates" says nothing about which students, so the answer is `unknown`,
never `open`. Two new config lexicons share the negators' sentence-scoped
window: `eligibility.dismissers` drop a match (a negator would have inverted
RPMGlobal's into `open`, which it is not either), and `eligibility.softeners`
turn a *penultimate* requirement into `soft_penultimate` when nothing strong
also restricts the ad.

Every case above is in `tests/fixtures/eligibility/corpus.yaml` verbatim,
with controls that must stay filed beside them. Corpus precision on surfaced
verdicts stayed 100% (25/25) and the recall gate held. Store-wide: **14 rows
gained, all read; 2 lost, both correct** (below).

**The watchlist hatch is for silent titles.** "Internship (Grid Solutions)"
at Siemens names no field, and the employer supplies one. "Finance Intern" at
Boeing does name a field. A title with an off-topic word and no discipline
word is now `off_topic` even at a watchlist employer — 7 live rows: Legal
Counsel, Consumer Marketing, Customer Service ×2, Finance Intern ×2, and
Cochlear's *Clinical Trial Assistant*, which at 65.8 had been the
best-scoring listing in the store. This reverses a previously tested
behaviour ("Marketing Intern at Cochlear is relevant"); it can come back if I
want it.

**Rule changes reach stored rows.** The classifiers only ever ran on rows an
ingest touched, so a fix reached a few hundred listings and left the rest
under the old rules. `src/reclassify.py` fingerprints each classifier's
`RULES_VERSION` *and* the config subtrees they read; when that changes,
`run_ingest.py` re-runs all four over the whole store and prints every
transition and every listing whose surfaced state flipped. Against a copy
(`--db`), that printout is the before/after measurement. `--reclassify`
forces it.

`relevance` has two escape hatches, because requiring a discipline keyword
drops real work. A **watchlist employer** is relevant by definition —
"Internship (Grid Solutions)" at Siemens names no discipline at all. And
**rejection requires the title**: scanning descriptions for negatives rejected
a genuine traineeship on the word "financial" in boilerplate, and a bare
`\bhr\b` matched "8 hr shifts".

Both the keyword lexicon and the watchlist are matched through
`src/textmatch.py` and `src/watchlist.py:matches()`, because **sharing a list
is not the same as sharing a matcher**. `score.py` wrapped the config's
`keywords.discipline` terms in word boundaries and this gate compiled the same
terms as bare substrings, so "cad" matched *Academic*, *Arcade* and *Circadian*,
"fea" matched *Feasibility* and "inventor" matched *Inventory* — 14 live rows
were `relevant` on a match inside another word (2026-08-14), 3 of them fully
surfaced. The watchlist half had the same shape: raw containment made `abb`
match "abbott", relevant by definition and gate bypassed, while `score.py`
disagreed and paid it no watchlist bonus.

The asymmetry is deliberate. Absence of a year requirement is not permission,
so eligibility stays agnostic. But an employer advertising student work says
so in the title — it is the entire point of the ad — so a "Software Engineer"
that never says intern, cadet, vacation, junior or assistant is not one.

The two errors are not symmetric either. Wrongly surfacing a professional role
costs attention every single week and teaches you to skim past the digest;
wrongly filing a student role costs one listing that is still in the sheet.

Measured on the live store (2026-08-14): **813 rows passed the eligibility
gate alone, 374 passed both.** When this gate was built, all 237 rows it
filtered from a 704-row store were checked by hand and every one was a genuine
full-time role. Nothing is deleted — `role_level` is a sheet column, so filter
on it there.

### Query precision, measured

The other half of the fix. Share of Adzuna results that are student or
entry-level, per query:

| | before | after |
|---|---|---|
| `mechatronics-robotics` → `mechatronics-intern` | 8% | 95% |
| `undergraduate-engineer` | 33% | 92% |
| `engineering-cadet` | 44% | 98% |
| **all queries** | **27%** | **79%** |

`what_or` alone matches *any* of its words, so `mechatronics robotics
automation` returned every automation job in Australia. Each query now pairs
a discipline with a role constraint.

`what_exclude` is deliberately just `senior principal chief director`. Adzuna
matches it against the description too, so a first attempt that also excluded
`lead manager head specialist consultant` cut `engineering-intern` from 67
results to 10 — internship ads say "work with our specialist team" all the
time. The minimal list scored better on **both** recall and precision.

## Can I afford to be there?

`plan.md` §12 records "interstate relocation: yes". That was about
**willingness**. Affordability is a different question, and it turns out to be
the bigger one: **659 of 876 rows are outside commuting range**
(2026-08-14). An unpaid
interstate internship is a bill, not an opportunity — unless the employer pays
flights and accommodation, which mining, defence and FIFO roles routinely do.

So `src/relocation.py` asks one narrow factual question of every listing:
does the ad **state** that it provides flights, accommodation, a
living-away-from-home allowance, relocation assistance or visa sponsorship?

| Verdict | Meaning | Score effect |
|---|---|---|
| `provided` | it says so, and the phrase is kept as evidence | +4 |
| `refused` | "at your own expense", "no relocation assistance" | −15 |
| `unclear` | it says nothing | −9 |
| — | Sydney or NSW regional | **not applicable**, exactly 0 |

Measured on the store: an otherwise-identical listing scores **40.8 in Sydney,
38.0 interstate with support, 25.3 silent, 19.3 refused.**

**Penalising silence is a deliberate departure** from how everything else here
treats missing data — an absent closing date costs nothing, an unstated year
level stays `unknown`. It was chosen with the trade-off on the table: only 16
of 876 rows mention relocation at all, and not one of those had a complete
description, so silence usually means the snippet ran out rather than that the
employer won't pay. The cost is that a real interstate opportunity which simply
didn't say so ranks low.

What keeps it honest is that it is a **score, not a filter**. Nothing is hidden
and nothing is deleted, and `score_reason` names the penalty:

```
outside Sydney, no relocation support stated (-9); eligibility unknown/low
(+22); location other_state (+3); source adzuna (+1)
```

Two design notes worth not undoing:

- **It is its own BONUS factor, not an adjustment inside `location`.** Folded
  into `location` at that factor's 0.10 weight and renormalised, the entire
  effect came to under 5 points — not enough to change any decision.
- **`supported_value` is small on purpose.** Stated support removes the
  affordability objection; it does not make Perth better than home. At 1.0 a
  FIFO role outscored the identical Sydney one, which is the wrong answer.

Word boundaries in the lexicon are load-bearing: a first pass matched
"housing" inside "Automated Warehousing" and "camp" inside "campaign". A false
`provided` promotes a role I cannot actually afford to take, which is the
exact error the module exists to prevent.

**A refusal the negators miss becomes a false `provided`, not an `unclear`** —
it falls through to the signal list, where the positive words it contains by
construction match. Three live rows read that way (2026-08-14): UNSW's *"Visa
sponsorship **is not available** for this role"* and DSP Mechanical's *"This is
**not a** FIFO role"*, each scored +4 instead of −15. So the negator list now
covers the ordinary Australian shapes ("does not offer…", "cannot sponsor…",
"non-FIFO"), and `visa sponsorship` is no longer a signal as a **bare noun** —
it is the phrase an ad uses to say both things, so it now needs the positive
word ("available", "offered", "we offer…") the accommodation and flights
signals always required. That trades misses, which are cheap, for false
`provided`, which is not. Silence handling is untouched.

### When the listing contradicts its own location (2026-09-19)

Two cases, both live, both now handled by `normalise.resolve_location`:

- **Adzuna guesses the state of a bare suburb, and guesses wrong.** "Epping"
  came back as Epping NSW for a job whose text opens *"Primary Location VIC -
  Epping"*. It scored **60.3 as `sydney_metro` — third in the whole store** —
  and because dedupe requires compatible buckets it could never merge with
  its two correctly-located copies. A state stated at the very start of the ad
  now overrules a *different* state from the source. Anchored on purpose: a
  bare WA / SA / NT anywhere in prose was wrong on 9 of the 11 rows a looser
  rule hit. After the migration the three Service Stream copies are one row.
- **An employer named for another country, with no location given.** "GHD New
  Zealand" via Prosple headed the digest's closing section. It is now
  `location_bucket = offshore`: stored, filed, not surfaced. Only when the
  source's own location is `unknown` — *TeamViewer Germany GmbH* hires in
  Adelaide and *Barminco USA* recruits from Perth, and both arrive with an
  Australian location that should be believed — and never when the name also
  says Australia: *Babcock Australia & New Zealand* is an Australian employer.

Not handled: Adzuna also files Florida jobs under "Palm Beach, Pittwater
Area" (8 rows, 2 surfaced). Nothing in their text reliably says "United
States", so there is no rule that would not be a guess. They state no
deadline, so aging retires them.

**An unparseable location is not "outside Sydney".** `needs_relocation` said
it was, so 19 surfaced rows — 18 of them Prosple listings that state no
location — paid the 9-point silence penalty under a `score_reason` reading
"outside Sydney, no relocation support stated". That asserted something nobody
knew. The factor is now inapplicable for `unknown`, with the reason "location
not stated; relocation not assessed". The decision to penalise silence about
relocation is untouched: that is about a role *known* to be out of range.

**The ranking did not need new signals after all.** The plan had a
title-pair keyword bonus pencilled in to break up the 233-row tie at 17.8.
Filing the apprenticeships and aging the undated rows did it: the largest
tie among surfaced rows is now **36**, and the live top of the ranking reads
AECOM, SMEC, Aurecon, Anduril, Arup, Sydney Water, Siemens, KBR. Nothing was
added to `keywords`. Retune it against that list, not against a number.

## The digest

Weekly, Saturday 9:00 AM. **New listings first, since 2026-11-13** — see
"New first" below. Until then the sections ran in `plan.md` §9 order,
deadlines at the top, on the reasoning that a deadline outranks a better role
closing next month. Six weeks of my marks said otherwise.

Two departures from §9, both forced by real data:

- §9 has "new and eligible" then "new but unclear". On live data those are
  ~1% and ~0%, so a digest built only from them would arrive empty every
  week while genuinely interesting jobs sat in the sheet. `unknown` gets its
  own ranked section, honestly labelled "year level not stated".
- Every section is capped in `config.yaml`. Uncapped, "year level not stated"
  runs to hundreds of rows — that is not a digest, it is the database with
  extra steps.

A row never repeats its section's heading (2026-12-19, issue #3). In the 12
December digest "year level not stated" was on every row of the internships
part, so it told me nothing, and under the heading "New, year level not
stated" it only echoed it. Now the rows in the four "new" sections that each
hold one verdict (open, read in full, penultimate preferred, not stated)
carry no year label. In the sections that mix verdicts (closing, earlier,
open again, shortlisted) the label stays because it tells the rows apart, and
the not-stated one is shortened to "year not stated" there
(`digest.row_verdict_label`; the text and HTML emails match).

Each row says why it scored what it did (2026-12-19, issue #4): "score 56"
became "score 56: new, Sydney", or "score 46: no paid move -9, intern,
closes 3 Oct". It is every penalty, first and with its points, then the two
biggest helps, in plain words (`score.Scorer.brief`). Eligibility is left out:
on the 35 rows of the 26 September digest it was the biggest factor every
time, at the same +22.5, and the section heading or year label already says
it. A keyword fit names a field word ("mechanical") before a role word
("intern"). Worked out when the email is built, not stored, since "closes
Fri" is only true this week. `score_reason` stays the full account.

`penultimate_only` / `final_year` / `graduates_only` never appear. They stay
in the sheet as the 2028 reconnaissance calendar.

### Dark mode (2026-12-19, issue #6)

Mail clients recolour an email themselves in dark mode, and not all the same
way: Gmail on Android darkens only the light parts, Gmail on iOS inverts the
whole thing, and Apple Mail depends on what the email declares. So every
colour has to survive both kinds of inversion. I checked the digest and the
new-listings email, rendered from the NAS store, in headless Chrome three
ways: as sent, with Chrome's automatic dark mode (close to Android's partial
recolouring) and fully inverted (close to iOS). These are approximations of
those clients, not the clients.

Nearly everything held up. Two changes:

- **The section bar** ("Internships and student programs") was #1a1a1a. Under
  partial recolouring the page around it went dark too and the bar vanished,
  so the split between the two parts was lost. It is now #3c4043: still dark
  under white text, distinct from a dark page, and a light bar with dark text
  when inverted.
- **Grey text** was #888, 3.5:1 on white, under the usual 4.5:1 for small
  text, even in light mode. It is now #757575 (4.6:1). `tests/test_digest.py`
  checks every text colour in the rendered email against that.

There is deliberately no `color-scheme` meta tag. Declaring `light dark`
without dark styles of our own would tell Apple Mail the email handles dark
mode, and it would then put this dark text on a dark background. Dark styles
need a `<style>` block with a media query, which Gmail ignores, so they would
help Apple Mail only.

### Only what is still open, and only once

Measured 2026-09-19, five weeks in (3,055 rows, 1,053 surfaced):

| | before | after |
|---|---|---|
| closed listings among the 50 best-scoring surfaced rows | **34** | 1 (and filtered from every view) |
| rows still scored "closes in 0–7d (+20)" after the deadline | **76** | 0 |
| `top` tab rows that were already closed | **60 of 60** | 0 |
| largest tie among surfaced scores | 233 rows at 17.8 | 93 |

Three causes, one per row of that table's top half:

- **Scores froze.** `run_ingest.py` scored only the rows a run touched, so
  `closing_urgency` kept whatever "today" was when a row was last matched.
  `score.rescore_store` now re-scores the whole store — in the ingest, and
  again at the top of `run_digest.py` and `run_sheet.py`, so a broken ingest
  cannot leave Saturday's email ranking on last week's dates. It writes only
  rows that changed, through `Store.update_scores`, which can touch `score`
  and `score_reason` and nothing else.
- **Nothing asked whether a listing was still open.** `src/surfacing.py` now
  owns two predicates: `is_surfaced` (passes the three gates — stored) and
  `is_live` (also not expired and not stale — **computed when asked, never
  stored**, because the last date-dependent thing that was stored is the bug
  above). The digest, the urgent alert and the `top` tab all ask there.
- **Nothing aged.** 95% of rows state no deadline, so "has it closed?" is
  unanswerable for them; the only signal is how long since any source saw
  it. A `freshness` BONUS factor costs an undated listing 3/6/9/12 points at
  21/28/35/45 days unseen, and past 45 it is left out of the emails. It is
  not "absent from this run": `adzuna.max_days_old` is 7, so an open listing
  legitimately goes quiet for a week — 14 days are free. A listing that
  states a deadline is never aged, so stating one never costs rank. Stepped
  rather than smooth so scores hold still between steps.

**"New" means new to me, not new to the store.** I read only these emails
and never mark the sheet (2026-09-19), so `status` cannot say what I have
seen. Every listing a *sent* digest shows is recorded in `alerts_sent` under
`kind='digest'` — never on a dry run — and:

- "new" is `first_seen >= last digest` and not already shown. It was a strict
  `>`, which lost a listing forever if it was ingested on a digest day after
  the digest had run (a catch-up boot starts both timers together).
- **"Still open from earlier weeks, not shown before"** is a new section: live,
  never shown, best first, capped at 10. Each "new" section is capped at ten,
  so in a busy week most new listings were never shown at all, and a listing
  that starts passing a gate after a rule change arrives with an old
  `first_seen`. With the sheet unread this is their only way in. It starts
  with a backlog of several hundred and works through it ten a week, best
  first, while aging retires the rest.
- The closing section, the only one that repeats a listing week to week, tags
  each entry `[NEW]` or `[seen before]`.

**One program is one entry.** Three or more listings from one employer sharing
one *stated* deadline render as a single entry with every link kept, and the
caps count entries — the urgent alert's rule, for the urgent alert's reason.
Undated listings are never grouped: without a shared deadline, one employer's
roles are just roles.

The footer counts one population (live listings) throughout. `filed_for_2028`
was labelled "penultimate/graduate-only" but counted every unsurfaced row; it
is now `filed_year` and `filed_other`, plus how many were left out as closed
or stale.

**Urgent alerts** fire from `run_ingest.py`, not on a schedule — a deadline
four days out cannot wait for Saturday. They scan the whole store rather than
just the current run, because a listing crosses into the window as time
passes, not only when it is found. `alerts_sent` guarantees each job alerts
once; a `--dry-run-email` preview deliberately does *not* record, so it cannot
suppress the real thing.

**One email per employer per deadline.** Prosple made this necessary the day
it landed: WSP advertises one summer program as **twelve** discipline-specific
listings and AECOM as six, so 21 queued alerts were only **4 decisions**.

```
21 queued listings -> 4 emails
    12 role(s)  WSP Australia      closes 2026-08-16
     6 role(s)  AECOM Australia    closes 2026-08-16
     2 role(s)  Rheinmetall        closes 2026-08-16
     1 role(s)  Arup Australia     closes 2026-08-16
```

`digest.caps.urgent_per_run` therefore counts **emails, not listings** — which
is what it always meant, and what makes the cap coherent. Before grouping, a
cap of 5 against WSP's twelve meant "five of WSP's disciplines, then nothing
else": every other employer's deadline was silently starved by whichever
employer posted the most rows. **Raising the cap was never the fix**; it would
have sent 21 emails carrying 4 decisions, and an alert that interrupts 21 times
running is one you build a filter for.

Two details that are load-bearing. Grouping keys on `company_norm`, so "WSP"
and "WSP Australia" are one employer while a row with **no** normalised company
keys on its own id rather than joining a bucket of unrelated nameless
employers. And **every** job in a group is written to `alerts_sent`, not just
the one that named the email — otherwise the other eleven each re-alert
individually on the next run, reintroducing the flood one run later.

A different deadline is a different alert, even for the same employer: two
programs closing on different days are two decisions, and one is more urgent.

## The employer watchlist

Phase 9. `plan.md` §6 asked for a hash per careers page — "something changed at
Cochlear, go look". This does that *and* extracts listings where it can,
because the extraction turned out to be the more valuable half.

**This is the only source that returns a full job description.** Adzuna returns
a snippet and every alert email carries a teaser, which is why 704 stored rows
contained **zero** `open` eligibility verdicts. The classifier was never wrong;
it just never had the text. Careers pages have it:

| | before | after (Phase 9) | live 2026-08-14 |
|---|---|---|---|
| `open` eligibility verdicts | 0 / 704 | **2** | **3** |
| rows with a complete description | 0 | **27 of 27** watchlist rows | **28 of 28** |
| rows with a closing date | 4 (all SEEK Grad) | **20** | 55 (Prosple carries most) |

Small numbers, and they should be: 28 Australian listings across 10 employers,
of which a handful pass all three gates. The point is that the count is no
longer structurally zero — it was not a tuning problem, it was a missing-data
one.

### The ladder

Tried in order per employer, and **every rung is generic** — §6 warns against
writing ~19 bespoke page parsers and it is right, so no employer has one.

1. **`api`** — the page is a known ATS with a public JSON endpoint. One adapter
   per ATS *family* (Workday, Greenhouse, Lever, SmartRecruiters) covers every
   employer on it, including ones added later.
2. **`jsonld`** — the page emits `schema.org/JobPosting`. Google requires it for
   Google Jobs, so a lot of career sites do.
3. **`hash`** — neither worked. Falls back to exactly what §6 asked for.

`skip` for a page that is JavaScript-only or whose hash will not sit still.

### Finding a careers URL

**Do not guess hostnames.** Every `*.myworkdayjobs.com` name resolves and
answers `422` whether the tenant exists or not, so a plausible URL proves
nothing. Twenty guesses returned twenty 422s.

What works is following the employer's real careers page to whatever ATS serves
it, then calling that ATS:

```bash
./venv/bin/python tools/watchlist_probe.py --url https://... --name cochlear
./venv/bin/python tools/watchlist_probe.py --all --stability
```

The probe reports the ATS, JSON-LD count, sample titles and — with
`--stability` — whether the hash survives two identical requests thirty seconds
apart. It prints the `config.yaml` block to paste in. It writes nothing.

**10 of 19 employers are wired up.** Every URL below was confirmed by calling
the ATS, not by trusting a search result:

| Employer | Serves via | Mode |
|---|---|---|
| Cochlear, ResMed, Thales, Boeing, ABB, Aurecon, SMEC | Workday | `api` |
| Bosch, BAE Systems | SmartRecruiters | `hash` — robots blocks the API |
| Arup | Taleo | `hash` — real listings page, no adapter |

The other nine are blocked rather than pending, and each for a stated reason:

- **WSP, Jacobs** — answer scripted requests with a bot wall (403 / empty 202).
- **Ausgrid** — SuccessFactors, rendered client-side: the served HTML is 307
  characters reading "Loading...". Nothing to hash, nothing to parse.
- **TfNSW, Sydney Trains** — advertise through `iworkfor.nsw.gov.au`, also
  behind a bot wall.
- **Siemens, GHD, Downer, Sydney Water** — no listings page found that answers
  a plain request. GHD's own careers page tells you to search SEEK or LinkedIn,
  which the pipeline already covers.

`plan.md` §3 is explicit that fighting bot detection is not what this project
does, so the walled ones stay unfetched rather than being worked around.

### Three things learned the hard way

- **`api.smartrecruiters.com/robots.txt` is `Disallow: /`**, with an explicit
  `Allow` only for LinkedInBot. The adapter works — it was verified against
  Bosch's board before robots was read — but robots is honoured, so Bosch runs
  in `hash` mode. The adapter stays for any employer whose ATS host allows it.
- **Workday's `searchText` is full-text, not a title filter.** Asking Aurecon
  for "intern" returns 129 hits, most of them senior engineers whose ads say
  "internal" or "international". The three gates handle it, but the *detail*
  budget shouldn't be wasted on them, so `src/rolelevel.py` picks which
  listings get a description fetch — the same classifier that will judge them
  later, run offline first.
- **Australian state abbreviations are not unique.** "USA - Everett, WA" parses
  as Western Australia, and a Boeing internship in Washington State reached the
  digest. `watchlist_check.australia_only` now checks for a country name as
  well as the location bucket.

### Half of it was returning nothing, silently (2026-09-19)

Five of the ten wired employers had yielded **zero listings in five weeks
while returning HTTP 200 and zero errors**. The cost was concrete: Arup's
vacation scheme reached the store only through Adzuna's 500-character snippet
and was classified from that. Five employers, three different causes:

| employer | what was actually wrong | status |
|---|---|---|
| **ABB, Thales** | Workday returns the newest 20 of however many match, *worldwide*, and the Australia filter then dropped all 20. Thales had **41** Australian roles behind a 2,000-result "intern" search; ABB 3 behind 1,069. | **fixed in code** — below |
| **BAE Systems** | `careers.smartrecruiters.com/BAESystems3` is BAE Systems **Inc.**, the US company. The cached page lists TS/SCI roles in Virginia and says "Australia" zero times. The hash was tracking the wrong company. | **`skip`** — probed: no Australian SmartRecruiters board exists, and `baesystems.com/en-aus` is behind an Incapsula bot wall (403) |
| **Bosch** | the URL is the global landing page: 11 links, none of them jobs, so its hash never moves. The page itself names an Australian entry point (`?country=au`). | **`skip`** — probed: `jobs.bosch.com/robots.txt` disallows that path |
| **Arup** | `jobs.arup.com/latest-jobs` is page 1 of a global newest-first feed — 508 results, ten shown, all Americas — so "Arup changed" fired whenever anyone posted anywhere. | **`skip`** — probed: `?keywords=` is ignored, the sitemap has no locations, job pages carry no `JobPosting` JSON-LD, and the location filter is filled in by script |

Those three were probed live on 2026-09-19 and the reasons are in
`config.yaml` beside each entry. They stay on the watchlist for scoring and
relevance; their roles keep arriving through the aggregators, as snippets.
**Arup is the loss that matters**: it is why "tailored for students in their
penultimate year" is all the classifier ever gets to read of Arup's ads.

**The Workday fix.** A search response carries its own filter vocabulary, so
`jobposting.workday_country_facet` reads the `locationCountry` id for
Australia out of the first response (it sits nested inside
`locationMainGroup`), and when the count is above zero the search is
re-issued with that facet applied, paged up to
`watchlist_check.max_local_results`. One extra request per search term that
has local matches, none otherwise. The id was identical on all seven tenants
measured, and is read rather than hardcoded all the same. It helps the
employers that *were* yielding too: SMEC had 25 Australian results of 127 and
was only ever shown the first 20 of the 127. Rows the ATS itself placed in
Australia skip our reading of the location string — Workday shows some as a
bare site name. Old cached runs have no filtered responses, so
`--replay-watchlist` of one shows no change; **the first live run is the
measurement.**

Tested against the real ABB payloads (`tests/fixtures/watchlist/workday-abb-*`).

**Not yet confirmed live.** Both live attempts on 2026-09-19 landed in a
Workday-wide outage: every tenant answered its search API with HTTP 200 and an
HTML page, "Workday is currently unavailable". The first attempt is how the
next fault was found — the checker hashed the outage page, stored it as each
employer's content and reported ABB and Thales as *changed*, with a second
false "changed" queued for when the real page returned. A JSON endpoint that
answers with a web page is now an **errored check**, which leaves the stored
hash alone (`workday-outage.html` is that real response). Check the first
scheduled run after that date: ABB and Thales should list Australian roles,
and `data/watchlist/<run>/` should contain `*.au0.json` files.

### Why it is country-filtered

These are multinationals: Boeing lists 730 roles worldwide, ABB 2000, Bosch
4800. An unfiltered pass put **172 of 190** new rows in Pretoria, Petaling Jaya
and Beijing and buried the one in Sydney. Every other source here is already
country-scoped — Adzuna's AU endpoint, Australian saved searches — so this one
is too. `plan.md` §12's "relocation: yes" means Perth, not Pretoria.

Offshore listings are declined at the door rather than stored and filtered,
exactly as Adzuna's non-AU results are never fetched. Set
`watchlist_check.australia_only: false` to keep them.

### Being a good citizen

`plan.md` §3 makes this the one component allowed to fetch a web page. It stays
narrow: `robots.txt` honoured, an identifying User-Agent, a delay between
employers, a per-request timeout and a wall-clock cap on the whole pass. A
partial pass is a normal outcome — unchecked employers keep their previous hash
and are picked up next run.

Every response is cached to `data/watchlist/<utc-timestamp>/` **before** it is
parsed, so `--replay-watchlist` re-runs extraction in half a second with zero
requests.

## Prosple and Indeed

Phase 5's last two sources, built 2026-08-14. Both had real mail sitting in the
mailbox; the reason neither had been built is recorded below, and in Prosple's
case it was wrong.

*Since 15 Nov 2026 Prosple sends a different template: "Apply by …" deadlines,
no location, and about half its listings undated. See "Sweep of 2026-12-19".*

### Prosple was never silent — it was misread

These notes used to say Prosple "has never sent a job alert — only account and
marketing mail". It had sent four. The mistake is worth keeping on the record
because it is what the parser is shaped around: **Prosple sends listings under
marketing subject lines, from a marketing sender.**

| Subject | From | Listings |
|---|---|---|
| "Hey Andrew, ready to land your dream role?" | `richard.mckeon@` | **10** |
| "Are you forgetting something?" | `richard.mckeon@` | **2** |
| "New Internship recommendations from Prosple" | `richard.mckeon@` | **11** |
| "Hey Andrew, Get started with employers!" | `richard.mckeon@` | 0 |

So neither discriminator the other parsers use is available. `seek.py` and
`linkedin.py` gate on **sender** — useless here, it is the same address on both
sides. `base.is_job_alert` falls back to **subject** — worse than useless, the
subject lines that sound most like alerts are the ones with no jobs in them.

The gate is structural instead, the way `gradconnection.py` hangs off
`<tr class="each-campaign">`: a message is an alert if it links to
`au.prosple.com/graduate-employers/<employer>/jobs-internships/<slug>`. That is
a fact about the message rather than a claim by its sender. Across all eight
real messages it selects exactly the four with listings, and a template change
shows up in the `empty` column rather than inventing listings out of the footer.

One committed fixture was misfiled as a result: `marketing-dream-role.eml` sat
under `not-alerts/` while containing ten jobs.

### What it was worth

**This is the only source that states a closing date on every listing.**

| | before | after |
|---|---|---|
| rows with a closing date | 23 | **54** |
| digest "closing within 7 days" | 2 | **28** |
| store total | 842 | 874 |

`closing_urgency` is the second-heaviest scoring weight and it had been
applicable on 3% of rows. Prosple also reaches **WSP**, a watchlist employer
whose careers page answers Phase 9 with a bot wall — its listings arrive here
anyway.

Every Prosple link is a customer.io wrapper whose base64 payload is JSON rather
than a URL, so `links._try_base64` rejected it and the stored URL would have
been the wrapper — `email_id`, the subscriber's id, and all. `links.py` grew a
JSON rung for it.

That fix exposed an older one: `_looks_like_wrapper` matched the substring
`"e."`, which is present in `au.prospl(e.)com`. Every unwrapped Prosple
destination was being classified as a tracker, so the prosple rule in
`_ID_PATTERNS` had **never once fired**. Short hints now have to match the
host's first label exactly.

### Three parser faults the live store showed (2026-09-19)

None of these raised, and none failed a test, because no fixture had the
shape. Each now has a real, redacted fixture of the mail that did it.

- **LinkedIn, the whole card in one link.** "X is hiring" recommendation mail
  wraps the card in a single anchor, so the anchor text is
  `"Title\n\nCompany · Location\n\nEasy Apply"` — and that was taken as the
  title. 27 stored rows, none able to merge with the same job from another
  source, one filed under the employer "Graduate Engineer". The title is now
  the first line; `Store.reclean_titles` fixes rows already stored, and 6 more
  duplicates merged once it had. (`hiring-card-1.eml`)
- **LinkedIn, the footer as a listing.** The `new` badge pattern was anchored
  only at the start of the line, so it also dropped the *company* line "New
  Economy Minerals Jobs · Greater Perth Area". The scan ran on into the
  footer and stored a job at the employer **"Manage job alerts"**, located in
  "Unsubscribe · Help" — which was surfaced. One-word badges must now be the
  whole line, and a card ends at "See all jobs". (`alert-footer-1.eml`)
- **Prosple, promoted cards.** A sponsored card links its title separately
  and puts the details under a fourth link whose block opens "( Promoted)".
  Woodside's *2027 Engineering Internship Program* was stored, and shown, as
  a job called **"( Promoted)"**. (`promoted-card-1.eml`)

Smaller, same pass: `parse_closing_date` fell out on the first *impossible*
date ("9/30/2026" is day 9 of month 30) instead of trying the next strategy;
SEEK's "Posted on 3 Aug" rolled forward a year, as a deadline should and a
posted date should not (`parse_posted_date`); ATS deadlines were truncated in
the sender's offset, so `2026-09-30T14:00:00Z` stored as the 30th when in
Sydney it is the 1st; and Adzuna's per-fetch `se` / `v` params were surviving
into 226 stored urls and into the digest (stripped for that host only — `v`
is an id elsewhere).

### Indeed sends two templates

Both carry listings and both are parsed.

- **The daily alert** (`Subject: <title> at <company>`) links each job as
  `au.indeed.com/rc/clk/dl?jk=<id>`, so these get a real Indeed job id and
  match on dedup stage 1. The stored URL is **rebuilt** from that id rather
  than cleaned — `qd` and `rd` survive `links.clean()`, and the message itself
  says "This email contains secure links that are personalised to you". Same
  argument, and same fix, as LinkedIn's `savedSearchAuthToken`.
- **The alert-activation mail** ("your job alert is now active") contains a
  listing too, but every link in it is an opaque `engage.indeed.com` wrapper.
  It is segmented on its "N new … in <location>" heading and falls back to a
  content hash, which leaves the row with no URL until it merges with the same
  job from a daily alert — `dedupe.py` fills an empty url from the row it
  merges in.

**Indeed states no closing date, ever**, so `closing_date` is set to None
explicitly rather than by omission: the block contains `Posted on 11/8/2026`,
and `base.parse_closing_date` would read that posting date as a deadline.

### Two things the capture turned up

- **`X-Mailgun-Sid` is base64 of the inbox address.** `find_leaks` checked for
  the literal address, so an encoded one went straight past it — and had
  already reached a committed fixture. It now decodes base64 runs before
  checking. Prosple also ships the reader's **profile** in custom headers
  (`Filters`, `Work_rights_text`, `Recommendation_job_ids`); all are dropped.
- **Redaction used to run its URL pass over the whole message a second time,
  after `_redact_parts`.** On a quoted-printable body a soft line break splits
  a long URL, so the regex matched a *fragment*, the fragment did not decode,
  and the generic token rule replaced it with a placeholder. On one real
  Prosple alert that destroyed 9 of its 11 job links — fixtures that would have
  passed while the real parser failed. That pass is now header-only; the bodies
  were already handled from their decoded form.

## Macquarie (2026-09-25)

`plan.md` §5 ranked the uni careers portal above every aggregator, and the
first two editions bear that out on one axis at least: **every listing states
a closing date** — 91 and 92 of them — where the whole store had 54.

It arrives **forwarded**. The "MQ Student Employment | Jobs of the Week"
newsletter goes to my university Outlook, which the bot cannot read (SSO,
and password IMAP is gone); an Outlook rule forwards a copy to the bot's
Gmail. `src/parsers/macquarie.py` is written against that forwarded form —
Outlook's `From: / Sent: / To:` preamble, its re-wrapped HTML, the works —
because that is the only form it will ever see. The fixtures are the two
real forwards, with my name and uni address scrubbed on top of the usual
redaction (`tests/fixtures/email/macquarie/`).

The layout: a heading, then one bullet per listing —
`<a href=tracker>Title</a> | Employer | Suburb | Closes 23 Oct` — in five
sections: *Casual and Part-time*, *Full-time*, *Jobs open to International
Students*, *Featured Graduate Programs*, *Featured Internships*. The
tracker link (`et.careerhub.com.au/Link/v1/<guid>/<token>?url=…`) carries
the real CareerHub URL in its query, which `links.unwrap()` already followed;
the numeric `/students/jobs/<id>` is the native id.

Three things the real data taught, each with a test:

- **Outlook re-wraps the anchor text.** "Paralegal\n/ Legal Secretary" on
  the wire. Reading the bullet's first *line* gave a title of "Paralegal" and
  an employer of "Paralegal". Whitespace is collapsed over the whole `<li>`.
- **Editors paste.** One title was pasted twice into one bullet; one bullet
  had a second "Apply Now" link mid-line pointing at a *different* job id;
  the spotlight blurbs have "Apply now" buttons. "Apply now" anchors are
  never titles, and a doubled title is undoubled.
- **Redaction was blanking the destination.** The URL pass kept only
  id-shaped query values, so `?url=https://www.careerhub…` became
  `?url=REDACTED` and the fixture's 91 job links unwrapped to nothing — a
  fixture that would have passed a "produces zero" parser. A query value
  that is itself a URL is now kept (and redacted in its own right).

**The section is listing data.** The parser writes it into the description:
"Casual and part-time listing from MQ Student Employment". That is the
board's own statement of the arrangement, and it is the only way "Production
Operators" can ever pass the role-level gate — the title says nothing. So
`src/rolelevel.py` (`RULES_VERSION` 3) trusts exactly that phrase,
`(casual|part-time) listing`, as an `entry` signal from the description.
The wider form — `casual/part-time (position|role|job)` — was tried first and
promoted a clinical nurse, a TAFE lecturer and an RPEQ engineer on prose about
part-time *senior* work (3 noise rows of 4); the narrow one moves **0** of
3,378 stored rows. I asked for the casual section specifically — "any
engineering kind of related job that I can make money from" — and with the
role gate satisfied by the section, relevance alone decides, which is the
right shape for that question.

**Measured on the two editions (114 distinct listings): 6 surface.** The
five engineering internships (BT Imaging electrical, CSIRO mechanical,
Martens civil design, Jane Street Linux, Square by Square full-stack) and one
Junior Project Engineer (UEA, full-time). The casual section this fortnight
was law, accounting, tutoring, marketing, allied health and coaching; the one
borderline row was *Production Operators* at HUBER+SUHNER (an RF-connector
manufacturer, Frenchs Forest), filed `unclear` on relevance because the
title names no discipline.

**DECIDED 2026-09-25, my words: that one is "perfect".** The ad (behind
the CareerHub login, so the bot never sees it) says ideal for mechatronics
students — hands-on assembling and testing of cable and fibre-optic products
for defence, aerospace and communications. That is exactly the paid,
degree-adjacent casual work I meant. So `relevance.include` now names the
title shapes: `production (operator|worker|technician)` and `assembl`. Not a
bare `operator` (forklift, call centre) and not `production assistant`
(media). Measured on the store: 2 of 3,378 rows move `unclear → relevant`
(a Production Operator at Synergie, a Valve Assembly Operator at Emerson)
and **0 newly surface** — both are full-time ads with no student signal, so
the role gate files them, which is the rule working. The MQ row surfaces
because its section says casual. 7 of 114 MQ listings now surface.

### The 2 Oct edition, read by hand (2026-10-05)

The first edition to arrive by the Outlook rule rather than a manual forward
-- a different MIME shape, half the size -- parsed without a change: 80 job
links, 80 listings, every one with employer, deadline and section. All 80
verdicts were then checked by eye. The parser was right; two filter rules
were not, and both are **decided**:

- **Tech internships no longer need the word "engineer".** The 2026-08-12
  decision keeps software / IT / data internships, but they only ever passed
  on `\bengineer`: "Machine Learning & Data Science Internship", "IT
  Intern" and "Data Analyst Internship" were filed. `relevance.include_title`
  (title only -- these words are boilerplate in descriptions) fixes that.
  Store-wide: 42 rows become relevant, **28 newly surface** (CBA, Amazon,
  IMC, TikTok, Origin, Powerlink, Munich Re, CSIRO); about 4 are noise.
- **The Full-time section is filed.** "Junior Project Engineer" (UEA) is a
  permanent job and was shown in every edition on the word "junior".
  `rolelevel.py` now lets the board's own "Full-time listing" outrank a weak
  entry word; a student title in that section ("Student Urban Planner") is
  untouched. 3 rows move, 1 leaves the digest.

The casual section that week (17 listings: tutors, bookkeepers, paralegals,
allied health) held nothing for me, and all 17 were filed correctly.

### Looking for that work elsewhere (2026-10-05)

I set up casual/part-time saved searches on Seek and Indeed the same day
(production operator, assembler, workshop assistant, lab technician; near
Macquarie Park). The first alerts arrived 5-6 Oct; see "October review"
below for what they held and what was built against them.

Adzuna got two Sydney-only `title_only` queries (`config.yaml` has the probe
numbers): 44 distinct listings in a fortnight, 4 surfacing. Adzuna's
`contract_time: part_time` was measured as a way to rescue the other 32 and
rejected -- it is set on 21% of all results, senior roles included.

## October review: Seek, Indeed, Glassdoor, Macquarie (2026-10-18)

I asked for every mail source to be checked against what had actually
arrived since the casual searches went live. Measured on everything in the
four labels since 1 Sep: Seek 89 messages, Indeed 57, Glassdoor 84,
Macquarie 5. Each parser was run over all of it and every verdict read.

### Seek: four parser faults

- **Employer and location swapped** when the employer's name contains a
  place. The employer was found by elimination (whatever did not resolve as
  a location), so "GWA Consultants **Australia**", "EQUINIX **AUSTRALIA**",
  "People2people - **Parramatta**" became locations and "Sydney NSW" became
  the employer: 14 of 264 listings. The employer is now the first line, by
  position; only the location is found by resolving it.
- **The "New" badge is glued to the title** ("2026 Electrical Engineer
  Intern**New**"), which hid `intern` from the role gate and filed Anduril's
  internship. Cut when it is flush against a lower-case letter.
- **The badges were matched as prefixes**, so the employer "**New** Venture
  Recruitment" was thrown away as a badge, and the listing with it.
- **A "Save your search" promo** from the alert sender parsed to "View
  latest jobs" at "Was this email useful?". Gated on its subject. Fixing the
  employer lookup also removed what had been hiding a fourth fault: every
  Recommendations email ("+ 11 new jobs") parsed to 16 listings, 4 of them
  footer links. Now exactly 12, in all 47.

**SEEK Recommendations are worth having**: 238 distinct listings, 17
surfacing, including council cadetships and Resmed's student roles. They are
Seek's guesses from my activity, not a saved search.

**My casual search vouches for its listings** (DECIDED 2026-10-18). I set
"production operator assembler electronics" to Casual / Part-time /
Vacation. Seek prints no work type per listing, so the parser writes the
search's arrangement into the description, in the one form rolelevel trusts
-- "casual and part-time listing" -- and `seek.casual_searches` names which
searches qualify. Electrical Production Assembler (Mascot), Production
Workers/Assemblers - Electronics (Alexandria) and Assembly Operator (Mascot)
now surface. My caveat, kept here: an employer sometimes files full-time
work as casual. **The search's NAME is not written**: it contains
"electronics", which relevance then read into every listing ("Machine
Operator" at Dari's Kitchen surfaced).

### Indeed: no parser change, one filter decision

Both templates parse. My casual search cannot be trusted the way Seek's
is: Indeed alerts carry no job-type filter, and the results included a
$120k Navy role and "Temp to Perm" plant work. It also caught furniture
assembly, flat-pack installers and pharmaceutical packing, which passed on
`assembl` / `production operator`. **DECIDED: technical production only**
-- furniture, cabinet making, IKEA/flat-pack, handyman, packing, food,
bakery, meat and hygiene titles are vetoed. "Packaging" is not "packing".

### Glassdoor: parsed at last

The 2026-08-20 verdict ("do not build") was against an "Audio Engineer
Intern" search. I re-scoped it to "Engineering Intern" and "Engineering
Internship". `src/parsers/glassdoor.py`: 84 messages, 701 listings, 90
distinct, 0 empty messages, **7 surfacing** (Anduril, Resmed, Zimmer Biomet
Data & AI intern, Munich Re data science...). Glassdoor still matches
loosely, so most of each alert is senior IT/AV work the gates file, and it
overlaps heavily with Indeed (same parent company). The URL is rebuilt from
`jobListingId` as `glassdoor.com.au/job-listing/j?jl=<id>`; Glassdoor
answers 403 to scripts, so that form is **unverified** -- if a link from the
digest fails, that is the first thing to look at. Only "Employer Est."
salaries are stored; "Glassdoor Est." is a prediction.

Two redaction faults turned up building its fixtures, both fixed: the
inbox address split by a quoted-printable soft break survived as
"bot-inbox" + placeholder (it is now also replaced in the decoded text),
and `&amp;jobListingId=` never matched the keep-list because the split left
"amp;" on the key, so every id was blanked and the fixture parsed to 0.

### Macquarie: three editions, two small parser changes

8 and 15 Oct: 84 of 84 and 100 of 100 job links parsed. An editor's
"**Closed** 14 Nov" (for "Closes") was read as the location; fixed. A new
"Responsible volunteering" section (unpaid, mostly abroad -- "Human Rights
Advocacy Internship, Art in Tanzania") is declined at the door.

**The international-students section is student work** (DECIDED). It is the
student job board's part-time work and does not say "casual", so
"**Electronics Tester and Assembler**" at FlameStop (Lane Cove) -- exactly
what I am looking for -- was filed. rolelevel now trusts "open to
international students listing" as an entry signal; title signals still win
("Graduate Trader", "Account executive").

### Two filter changes from my answers

- **Casual technicians are student work.** "Casual Laboratory Technician",
  "Laboratory Technician, Part-Time", "Service Technician (Casual)" were
  `professional` on the word technician (8 rows). A casual title now
  outranks `technician` alone -- not a licensed trade (electrician, fitter,
  mechanic), and not any seniority word.
- **Fewer civil roles** (DECIDED, my words: "mechanical, electrical /
  electronic and software / computer science"). A title naming the civil
  family -- civil, structural, geotechnical, environmental, surveying, roads,
  traffic, water resources, construction -- is filed unless it also names
  one of mine. Measured: **79 of 616 surfaced rows leave the digest**, every
  one read. **Disciplines, never industries**: I clarified "I'd still like
  roles in mining or energy... that's more the industry than the role", so
  mining, energy, chemical and petroleum are not on the list, and neither
  are `hydraulic` or `rail` (both are mechanical as often as not). A
  discipline-silent "Student Engineer" / "Cadet Engineer" at a council or
  shire is treated as civil (9 rows); that one is an inference, and
  `relevance.civil_employers: []` turns it off.

## Following up on an application (added 2026-10-18)

When I mark a listing `applied`, `src/followup.py` reminds me to follow
up at the right time, as its own email from the morning ingest (one email
for everything due, sent once per application -- applying again when the
position reopens is a second application, with its own reminder). I asked
that it not be
"too early" and that it use the closing date when there is one, so the date
comes from the listing:

| The listing | Reminder |
|---|---|
| states a closing date | 7 days after the close (14 for a program), never sooner than the rows below |
| casual / part-time | 7 days after applying |
| a structured program (graduate, vacation, cadetship, "internship program", watchlist employer, Prosple, SEEK Grad) | 21 days after applying, and the advice is to check the portal first |
| anything else | 14 days (ten business days) after applying |

Nobody screens before applications close, so a follow-up then reads as not
having read the ad. Each entry carries a short draft I can copy, the
listing's contact address when it printed a real one (41 of 3,561 do; the
"WorkplaceAdjustment@" accessibility inboxes on Aurecon's pages are
deliberately skipped), and interviewing / rejected mark links. Without an
address the advice is to reply to the application's confirmation email. The
draft signs off "[your name]" unless `profile.name` is set. A reminder that
would land more than 21 days late is dropped, so the first run after this
shipped does not fire every old mark at once. Timings live in
`config.yaml` (`followup`).

## Source health, in the digest

I read the emails and nothing else, so that is where a broken source has to
be reported. It was not reported anywhere. Every partial failure in the
ingest is caught so one broken source cannot cost the others — an IMAP login
failure, an Adzuna 401, a parser raising on every message — and then the
process exited 0, so `OnFailure=` could never fire. The digest's one check
took `max(last_seen)` over *all* listings; Adzuna is four rows in five, so
while it worked, the mailbox could have been dead for months.

Each **live** fetch now leaves a row per source in `source_runs`
(`src/health.py`); a replay leaves none, because it says nothing about whether
a source works. The digest reports three things, and only when wrong:

- **A source is down** — its last two or more fetches failed, or one failed
  and nothing has worked for `digest.stale_after_days`. Red box, first thing
  in the email, with the error. One bad run is weather and says nothing. A
  digest whose *only* news is this still sends: that is the week it matters.
- **A parser has rotted** — alert emails arrived and *all* parsed to zero
  listings. Rot does not raise; it quietly finds nothing. Some empties are
  normal (LinkedIn files marketing under the alert label: 2 of 7 every run),
  so only all-of-them is the signal.
- **An employer answers and lists nothing** — `zero_streak_warn` runs running,
  for api-mode employers only. A footer note, not an alarm: it may be true.
  This is what ABB and Thales did for five weeks.

A healthy week is one grey line: `sources: all 7 sources fetched without
error`.

`run_ingest.py` also now **exits 1 when a whole source is down** — after
storing and alerting on everything the working sources found — so the
`OnFailure=` mail fires. Deliberately narrow: one employer's careers page or
a Sheets 503 stays exit 0 and goes in the digest, because paging on those four
times a week is how a failure mail gets filtered to a folder.

## Scheduling

```bash
./deploy/install.sh            # install + enable the user timers
sudo loginctl enable-linger $USER   # the one privileged step — see below
./deploy/install.sh --status  # when things next run
./deploy/install.sh --remove  # undo
journalctl --user -u internship-ingest -n 40   # what the last run did
```

| Unit | When |
|---|---|
| `internship-ingest.timer` | Mon/Wed/Fri/**Sat** 07:30 |
| `internship-digest.timer` | Sat 09:00 |

Saturday appears in both: the 07:30 ingest is 90 minutes before the digest, so
Saturday's email is built on fresh data rather than Friday's.

**A failed run says so, twice.** Both units carry
`OnFailure=internship-failure@%n.service`, which mails you the unit name and
the last 25 journal lines through the same `Mailer` the digest uses — no new
credential. And because that mail can fail too (an expired app password breaks
both the ingest and the notice), the digest itself prints how long it has been
since anything was ingested, once that passes `digest.stale_after_days`.
Without either, a three-week outage looked exactly like three quiet weeks: the
digest kept arriving from the stale store and `0 new` was the only tell.

**You do not need the machine on at those times.** Both timers set
`Persistent=true`, so a run missed while the PC was off fires shortly after
the next boot instead of being silently skipped. Boot it Friday night or
Saturday morning and everything catches up.

**You do not need to be logged in either — once lingering is enabled.** User
systemd units die with your login session by default; `loginctl enable-linger`
keeps your user manager alive so the timers run whenever the machine is
booted, even sitting at the login screen. Without it, nothing runs until you
log in.

What you *do* need is the machine powered on and booted into **Linux** at some
point. If this partition ends up rarely booted, `plan.md` §13's fallback
applies: move to an always-on host and the timers come along unchanged.

Ingest is deliberately not daily: at ~14 Adzuna calls a run, four runs a week
is ~240 calls a month against a trial quota that third parties put near 1,000
and that Adzuna does not publish.

### Running on the NAS

The same schedule as a Docker app on the TrueNAS box, with
[supercronic](https://github.com/aptible/supercronic) in place of the timers.
The systemd units stay in `deploy/` for a machine without Docker; nothing
below replaces them in the repo, only on the host.

```bash
docker build -t internship-bot:local .          # once, and again only when requirements.txt changes
docker run -d --name internship-bot --restart unless-stopped \
    --user "$(id -u):$(id -g)" \
    -v /path/to/internship-bot:/app \
    internship-bot:local
```

In the TrueNAS Apps UI that is a custom app with image `internship-bot:local`,
one host-path storage entry mapping the checkout to `/app`, and the run-as
user set to whoever owns the checkout. Without `--user` the container runs as
root and `jobs.db`, `data/raw/` and the logs come out root-owned on the host.

**The image has no source in it.** The checkout is bind-mounted at `/app`, so
`.env`, `service-account.json`, `config.yaml` and `data/` are read straight
from the host and a `git pull` there changes what runs next morning with no
rebuild. `venv/` in the checkout is ignored: the container uses the pip
install baked into the image, which is why a `requirements.txt` change is the
one thing that does need `docker build`.

| File | Role |
|---|---|
| `Dockerfile` | python:3.12-slim + tzdata + supercronic (pinned, SHA256-checked) + `pip install` |
| `deploy/crontab` | the two schedules, Sydney time (`TZ` is set in the image) |
| `deploy/container-run.sh` | per-run timeout, timestamped log, failure mail — one script doing `TimeoutStartSec=`, `StandardOutput=` and `OnFailure=` |

**Where the logs are.** Each run appends timestamped output to
`data/logs/<unit>.log` in the checkout — `internship-ingest.log` and
`internship-digest.log` — and the same lines go to `docker logs
internship-bot`. The file is the durable one; `docker logs` is lost when the
container is recreated. A run is bracketed by `=== <unit> start` and
`=== <unit> exit <status>` lines, so `grep '=== ' data/logs/internship-ingest.log`
is the run history.

**A failed run still mails you.** On a non-zero exit the runner calls
`tools/report_failure.py` with `INTERNSHIP_LOG_FILE` pointing at that log, and
the notice carries the last 25 lines from the file instead of the journal,
with `tail -n 100 <log>` as the how-to-look line. The digest's own "stale
data" and "source is down" boxes do the same: the runner exports
`INTERNSHIP_LOG_DIR`, and with it set they print `tail -n 40
data/logs/internship-ingest.log` instead of a `journalctl` command. Exit `124` in the notice
means the run hit its timeout (20 min ingest, 45 min digest, the same as the
units).

**Two things the timers did that the container does not.** There is no
`Persistent=`: a run missed while the container is down is skipped, not
replayed, and the next one is at most two days away. And there is no random
delay on the ingest or 15-minute sleep before the digest — both existed for a
machine that boots into both timers at once, and an always-on host has
Saturday's 07:30 ingest finished long before 09:00.

**Only ONE host may run the schedule at a time.** Remove the Mint timers
*before* the container's first scheduled run:

```bash
./deploy/install.sh --remove      # on Mint
```

Two hosts on the schedule is not a redundancy, it is a fault: every run
spends Adzuna quota twice, Saturday sends two digests with different ids in
their mark links, and the two checkouts each have their own `data/jobs.db`
that diverge from the first run onward — marks applied on one never reach the
other, and there is no merge. Move the store (`data/`, `.env`,
`service-account.json`) once, with the timers already gone, and run only from
there. The same rule applies in reverse if the container ever comes back to
Mint: stop the container first.

## The sheet has two tabs

| Tab | What it is |
|---|---|
| `jobs` | Everything, 31 columns, **never re-sorted**. The one you edit. |
| `top` | The best 60, ranked, 10 columns. **Read only** — rebuilt every sync. |

`jobs` never re-sorts on purpose. A row that moves between runs is a row you
start typing a status into on a phone and get the wrong job — so it stays in
`first_seen` order forever, which makes it safe to edit and horrible to read,
because the interesting listing is at row 600.

Rather than trade one against the other, ranking lives on its own tab. `top`
is a pure projection — nothing is ever read back off it — which is precisely
what makes it free to re-sort. It holds only rows that are **live** — passed
all three gates, deadline not passed, seen recently (`surfacing.is_live`) —
minus anything marked `rejected` or `not_interested`, ordered by **closing date
first, then score**: the digest's order, for the digest's reason.

Read on `top`, edit on `jobs` (match on `id`) or with `tools/mark.py`. Typing
into `top` is harmless but pointless — the next sync overwrites it, and the
first row of the tab says so.

## Marking a job

`status`, `applied_date` and `notes` are yours. The pipeline can never write
them — they are excluded from the SQL update allowlist in `src/store.py`. The
one sanctioned path is `store.set_user_columns()`, and it has three callers,
each carrying something *you* said: the digest email, the sheet, the
terminal.

### From the email (added 2026-09-25)

You read the emails and nothing else, so the emails carry the decision back.
Under every listing in the digest, and in every urgent alert, there are four
links:

    applied · later · not yet · skip

Each is a `mailto:` to the bot's own inbox with the subject already filled in
(`applied 74175922`). Tap one, send the email it opens, done. `applied` also
records the date you sent it; `later` puts the listing on the "shortlisted,
still not applied" nag list; `skip` (`not_interested`) hides it for good;
`undo` reverses a mis-tap. Any of them drops the listing from the "closing
soon" and "new" sections — the only sections that could otherwise show it
again.

Since 2026-12-19 (issue #2) they are drawn as buttons, not 12px text links
a dot apart: on my phone it was easy to hit the wrong one. Each is about
36px tall with 8px between them, styled inline (mail clients drop `<style>`
blocks), and `skip` is grey and sits 20px from `not yet`, because a mis-tap
there hides a listing for good. Four fit on one row at 360px. The follow-up
reminder's `interviewing` / `rejected` use the same button
(`marks.button_html`).

Replying works too. The text version prints `id 74175922` under each listing;
write `applied 74175922`, `later 74175922, 5724ebe7`, `skip 0168fdad` — one
action word per line, ids after it — and send. The grammar (`src/marks.py`)
only reads what is *above* the quoted digest, and an action word only claims
the ids on its own line, so the quoted digest — with its own ids and its
"3 applied" footer — cannot mark anything.

The next ingest (Mon/Wed/Fri/Sat 07:30) reads them: `src/ingest/marks.py`
searches the bot's INBOX server-side for mail **from your address** (`DIGEST_TO`,
or `marks.senders` in `config.yaml`) and checks the `From` header again in
code. Nobody else can mark. Same read-only IMAP discipline as the alerts
(EXAMINE, PEEK, cache to `data/marks/` before parsing, UID watermark), and the
run report prints what was written:

    MARKS FROM EMAIL
    messages          2, 3 mark(s), 3 written
        Arup — Engineering Vacation Program: new → applied
        WSP — Summer Program - Mechanical: new → not_interested

Marks are applied *before* the urgent alerts and the sheet push in the same
run, so an `applied` sent on Tuesday silences Wednesday's urgent alert for
that deadline.

**The sheet no longer blindly wins.** The sheet sync used to treat any
non-`new` status cell as your deliberate edit. With marks arriving by email
that was a bug: `later` pushed `shortlisted` to the sheet, `applied` a week
later set SQLite to `applied`, and the next sync read the sheet's stale
`shortlisted` back as if you had typed it. The push now records what it
wrote (`sheet_mirror` table) and the pull treats a cell equal to that record
as our own echo, not your opinion. A cell that *differs* from what we wrote is
still yours and still wins.

### "Not yet" is not "skip" (added 2026-09-29)

The first week of marks, read back from the inbox:

| | |
|---|---|
| marks sent | 5 — all read, all matched a listing |
| of which `skip` | 4 |
| eligibility verdict on all 5 | `unknown`, from an incomplete description |

I was skipping listings because they wanted a later year, not because I did
not want them. The classifier cannot see a year requirement in a teaser, so
silence is `unknown` and `unknown` is shown. And `skip` hides a listing **for
good** — including next year's round of the same program, because the same
employer and title match the stored row.

`not yet` (`notyet <id>` in a subject, `not yet <id>` in a reply) means "wrong
year group":

- **Hidden for the calendar year it was sent in**, from the digest, the urgent
  alerts and the `top` tab. My year group changes with the calendar year, so
  that is how long the answer is good for. It is a year and not a day count
  because a hold long enough to cover the rest of one recruiting season also
  swallows the start of the next for anything marked late in the year.
- **From 1 January it is offered again, if it is live** — in its own digest
  section, "Open again: you said "not yet"", once per year. After that it
  appears in "closing within 7 days" like anything unanswered. Answer `not
  yet` again and it is held for that year too.
- The hold ending is not news; the listing being advertised is. A row nothing
  has seen since stays hidden by the ordinary expiry and aging rules.

Three things had to change for that to work:

- **`status_date`**, a fourth user column: the day I said the status (the
  mark's sent date). Written only by `store.set_user_columns()`, excluded
  from `COMPUTED_COLUMNS` like the other three, not projected to the sheet.
  For an unchanged status it only moves forward, so re-reading a cached mark
  cannot restart or shorten a hold. Existing stores gain the column on open.
- **A later deadline now replaces the stored one on a merge**
  (`dedupe._merge_onto_existing`). The row used to keep its first deadline
  for ever, so a recurring program that matched its own row from last year
  stayed expired and could never be shown twice. An earlier date never
  overwrites, and an absent one never erases.
- **"Have I seen it?" is per year for these.** I mark a listing *from* a
  digest, so it is already in `alerts_sent` as shown. The "open again"
  section records its own kind, `back-<year>`.

`skip` still means never. The four skips already sent are my decision and
were left as they are; sending `not yet <id>` for one converts it.

**"Applied" answers a round, not a listing (added 2026-09-29).** I apply,
do not get it, and the employer opens the same position again — same
employer, same title, so it lands on the row I marked, and `applied` used to
hide that row for good. Now `applied`, `interviewing` and `rejected` answer
the round that was open when I said it:

- No reminder for the round I applied to: not in the digest, not as an
  urgent alert.
- When the position opens again, it is offered once in the "Open again"
  section, tagged `[you applied 26 Sep 2026]`, and its new deadline gets its
  own urgent alert. Tapping `applied` again answers the new round and moves
  the applied date.
- `skip` is still for good, and `not yet` is still timed by the calendar year.

A new round is **silence, then a sighting** (`dedupe.starts_new_round`): no
source reported the listing for `dedupe.new_round_gap_days` (21), then one
did. When the stored deadline has passed and the fresh listing states a later
one still ahead, `new_round_gap_days_dated` (10) is enough. The day it was
seen again is stored in `round_started`, a pipeline column, and compared with
`status_date` at read time.

A new deadline alone is deliberately **not** a round. The first version used
it, and a replay against the store flagged 8 listings, all wrong: each had
been advertised without a break while its deadline rolled forward (EY's
vacationer program, 17 Aug to 16 Oct). Requiring silence took that to 0, and
those rows still pick up their later deadline and stay live.

| Known limit | |
|---|---|
| A reopening inside the silence window | not detected; 10 days with deadlines, 21 without |
| Next year's ad under a different title | a new row, shown as new, with no "you applied" tag |
| I apply before the bot first sees the new round | offered once anyway; tap `applied` again |

**The digest now confirms marks.** A mark goes to a mailbox nothing replies
from, and the run report that lists what was written is something I never
read. The footer carries `marks received since the last digest: 1 applied ·
4 skip`, and a mark whose id matched no listing gets a box at the top saying
so, with the mark as I wrote it.

### From the sheet or the terminal

Either edit the `status` cell in the sheet from your phone, or, in the
terminal:

```bash
./venv/bin/python tools/mark.py --find acoustics        # get the id
./venv/bin/python tools/mark.py 362e2ff7 --status applied --date today \
    --note "referred by Sam"
./venv/bin/python run_sheet.py                          # mirror it to the sheet
```

(The `sqlite3` CLI is not installed on this machine, which is why `mark.py`
exists. `sudo apt install sqlite3` if you want raw SQL as well.)

All three converge: the sheet wins for anything you have deliberately typed
there, but a cell reading `new`, or still reading whatever the last push put
in it, is "no opinion" rather than an instruction to revert an email mark or
a `mark.py` edit.

Statuses are `new` / `shortlisted` / `applied` / `interviewing` / `rejected` /
`not_interested` / `not_yet`. Anything else typed into the sheet is rejected and reported,
leaving both sides untouched.

## Tuning

Everything lives in `config.yaml`: Adzuna queries and call budget, Gmail labels
and lookback, the eligibility signal lexicon and negators, scoring weights,
keyword lists and the employer watchlist. No code changes needed to retune any
of it.

Adding a new eligibility phrase means adding one line to `eligibility.signals`
plus a case to `tests/fixtures/eligibility/corpus.yaml`.

Adding a new email source means a module in `src/parsers/`, one line in
`src/parsers/__init__._MODULES`, and one label in `config.yaml`.

## Phase status

Numbering follows `plan.md` §11.

- [x] **1** Adzuna → SQLite → console
- [x] **2** Eligibility classifier (built into Phase 1)
- [x] **3** Google Sheet — projection + user-column write-back
- [x] **4** Gmail ingest — SEEK Grad / GradConnection
- [x] **5** Remaining email parsers — Seek, LinkedIn, **Prosple and Indeed
      (2026-08-14)**, the forwarded **Macquarie** newsletter (2026-09-25) and
      **Glassdoor** (2026-10-18, once its saved search was re-scoped).
- [x] **6** Dedup (built into Phase 1)
- [x] **7** Digest + urgent alert — sent for real 2026-08-12
- [x] **8** systemd timers — installed and verified; lingering enabled 2026-08-13
- [~] **9** Watchlist checker — built 2026-08-13. **10 of 19 employers wired
      up**; the other 9 are blocked for stated reasons, not unexamined. This
      is the phase that produced the project's first `open` verdicts.
- [ ] **10** *(optional)* LLM scoring pass — needs `profile.md`, still unwritten

Plus one addition not in `plan.md`: the **role-level gate** (`src/rolelevel.py`),
added after the sheet filled with senior engineers. See "Three gates".

## Status and history

**Where it runs:** the NAS container is the live host ("Running on the
NAS"); a checkout anywhere else holds an older copy of `data/jobs.db`.

**Live state (2026-09-19):** 3,043 rows after merges, **545 surfaced, 487
live** (surfaced, deadline not passed, seen recently), 1,050 tests green.
Measured on a copy of the live store with `--replay --replay-mail
--replay-watchlist`; a second run over the result changes nothing. Timers
Mon/Wed/Fri/Sat 07:30 + Sat 09:00, lingering enabled. These notes' older
figures are dated where they appear, and so is this paragraph: the sections
dated after it (Macquarie, the October review, follow-ups, the 2026-11-13
maintenance pass below) are newer.

### New first (2026-11-13)

My words: *"getting the notification about ones that are about to end
doesn't work too great as by then the positions are usually filled so it's
better to apply when they just come out."* Checked against the bot's own
sent mail and the 61 marks I had sent since 26 September:

| | |
|---|---|
| urgent alerts sent (a deadline inside 5 days) | 20 |
| of those, applied to | **2** (HUBER+SUHNER, STEMLOOK) |
| skipped, "not yet" or "later" | 16 (2 not answered yet) |
| applications in total | 10, eight of them first shown in a digest's "new" sections |
| marks that matched no listing, or failed to parse | 0 |
| listings shown again after I had answered them | 0 |

So the ranking and the digest now lead with what is new:

- **`recency`, a BONUS scoring factor** worth up to 15 points: listed within
  3 days +15, a week +10.5, a fortnight +6, three weeks +2, then nothing.
  Dated by `surfacing.listed_on` — the **earlier** of the posted date and
  the day the listing was first seen, because an alert email's "posted" date
  is the day the alert was sent and moves forward every time the listing is
  re-alerted. A reopened position is as new as its round.
- **`closing_urgency` is halved**, 0.20 → 0.10. A deadline this week still
  earns 10 points; it no longer outranks a listing found this week.
- **The digest's sections run new → open again → closing → backlog →
  shortlisted**, the subject reads "41 new · 1 closing soon", and each row
  says "listed 2d ago" while that is under three weeks.

**The urgent alert is switched off** (`digest.urgent_enabled: false`, my
call the same day). The code is untouched; a deadline inside seven days
still shows in Saturday's "closing" section.

**And each ingest now emails what it found** (my answer the same day:
"recency is very important for applications with such high competition").
The weekly digest made a listing found on Monday wait until Saturday.
`digest.build_fresh` sends one email per ingest — Mon/Wed/Fri, not Saturday,
when the digest itself goes out 90 minutes later — with the listings that
went up in the last 7 days and that no email has shown: live, unanswered,
best first, capped at 10 entries, same mark links. What it shows is recorded
as shown, so Saturday's digest carries on from there instead of repeating
it. Nothing new means no email. `digest.fresh` in `config.yaml` holds the
numbers and the off switch.

**The same pass, from the mail that had arrived since 26 September**
(455 messages, read-only, into a copy of the store):

- **Macquarie re-laid-out its newsletter** over three editions. A plain
  "Volunteer" section was being stored as jobs; "Close 26 Nov" (for
  "Closes") cost four listings their deadline; and an unrecognised heading's
  text was being written into the description, which is classifier input.
  All three fixed, against two new real fixtures (29 Oct, 5 Nov). The
  "Jobs open to International Students" section is gone, replaced by an
  asterisk after the date — which also sits on Full-time listings, so it is
  **not** read as the trusted "open to international students listing".
  The newsletter itself has shrunk from 91 listings to 24.
- **A named state now outranks a suburb that shares a name** (`NORM_VERSION`
  4). Adzuna's "Australia, Tasmania, Central Coast, Ulverstone" resolved to
  the NSW Central Coast, and a casual job in Ulverstone was in the 7 Nov
  digest as commutable.
- **Regional tails no longer split an employer**: "EQUANS ANZ" / "Equans",
  "Anduril Industries" / "Anduril", "Cummins Asia Pacific" / "Cummins Inc."
  were separate rows taking separate digest slots. 57 rows renamed, 20
  pairs merged on the copy, every one read.
- **Four narrow relevance rules** (`RULES_VERSION` 6): `lawyers`,
  `facilitator` / `mental health` (a workshop you run is not one you work
  in), and the civil family's `soil`, `CMT` and `building design` titles.
  Store-wide on the copy: 35 rows change, **3 of 676 leave the surfaced
  set**, all read.

Not changed, though I skipped them: on-field listings that arrived as
urgent alerts (BT Imaging's electrical internship, Resmed's Student
Mechanical Engineer). Those say the alert was late, not that the filter was
wrong. **Ace Talent Recruitment** posts a generic internship in every
discipline and city (8 surfaced), the shape of the pay-to-intern brokers. It
could not be confirmed from outside; I confirmed it ("it is a broker and
I'm pretty sure they charge candidates"), so it is on `brokers.names`.

### One job under two names (2026-12-19, issue #5)

Two listings in my December emails were each shown twice:

- **AGL.** "IWE - Engineering Intern" from AGL and from AGL Energy, and
  "Industrial Work Experience - Engineering Internship" from AGL Energy
  Limited. "agl" and "agl energy" never met in dedupe's company blocking.
  Fixed with a hand-kept alias list (`_COMPANY_ALIASES`, "agl energy" →
  "agl") and a title phrase list (`_TITLE_PHRASES`, "industrial work
  experience" → "iwe"). The aliases live in `src/normalise.py`, not
  `config.yaml`, because only a `NORM_VERSION` bump re-derives the stored
  rows and merges what that reveals. They are listed by hand, never a rule:
  dropping "energy" in general would merge employers that really differ.
- **Airbus.** Same title, same normalised company, but "Richmond, NSW"
  (LinkedIn) was `nsw_regional`, because Richmond was in no suburb list and
  the state rule filed it regional. Adzuna's area array puts "Richmond,
  Hawkesbury Area" under Sydney. Dedupe never merges Sydney with regional
  NSW.

The Airbus cause was wider than Airbus. In the NAS store that day 129 rows
were filed regional by the state rule. 60 say only "New South Wales,
Australia" and regional stays the honest guess for them, but 25 of the
place names are Greater Sydney. They are now `_SYDNEY_IF_NSW`, which counts
as Sydney only when the listing also names NSW: Richmond, Fairfield,
Leichhardt, Newington and Moore Park all exist in other states too.

Measured on a copy of the NAS store (7,800 rows), `NORM_VERSION` 5:

| | rows |
|---|---|
| norms changed (AGL) | 2 |
| moved from `nsw_regional` to `sydney_metro` | 36, 9 of them shown |
| new duplicate pairs merged | 10: AGL ×2, Airbus, and 7 Adzuna/LinkedIn twins the suburbs uncovered (SunDrive ×2, SG Fleet, Redox, Vertiv, DroneShield, Amazon) |
| older pairs the bump also merges | 12, none marked, 1 shown |

The 12 older pairs built up since the v4 bump in November, and any bump
would merge them. Two of them pair a senior and a non-senior Amazon
software role (see "Known limits").

### Sweep of 2026-12-19: three sources had drifted

I asked for a sweep for parsers that no longer work and filters that new
data could improve. Few marks came in over this stretch (3 between 7 Nov and
19 Dec) for reasons that have nothing to do with the filters, so sparse marks
are not read as a verdict on them here.

**How it was measured.** The NAS copy at `data/jobs-nas.db` (16 Nov) plus a
read-only fetch of every alert email since then: 313 messages, about 1,600
listings, cached at `data/mail/20261219T020022Z/`. Each parser was scored on
how often it left a field empty, against the October and November caches.

| Source | What had happened | Fix |
|---|---|---|
| GradConnection | **Closed.** Last listings 9 Nov; on 27 Nov: "Grad opportunities have moved to SEEK!" Its notice then raised a false "parser has probably rotted" alarm in every digest. | Label retired in `config.yaml`; the parser and rows stay |
| Prosple | **Template changed 15 Nov.** "Applications close …" became "Apply by 31 December 2026" and cards dropped their location. 0 of 138 listings had a deadline (97% in November), and the deadline line was stored as the location. | `_CLOSING_LINE` takes both wordings; the employer line is no longer read as a location |
| Indeed | The casual alert sent only **sponsored** cards from 16 to 29 Nov (`/pagead/clk`, no `jk`): 10 messages parsed to zero. | Sponsored cards are grouped by `camk`, identified by content hash, linked to an Indeed search |
| Adzuna | 11 runs from 30 Sep to 14 Nov hit a 503 page after the first query and lost the rest of the run (31 listings kept of ~470 on 14 Nov). | Two retries per page with backoff, six a run, not charged to the budget |

Prosple no longer dates every listing: in December about half state no
deadline, and most of what it sends is from the brokers already filed
(Readygrad, Gradability, Premium Graduate Placements). The "only source with
a deadline on every listing" claim elsewhere in these notes is history now.

**Robustness, found along the way:**

- **The bot's downtime was read as a listing's silence.** A new round is
  "silence, then a sighting"; with the store a month behind, 148 listings
  came back as new rounds. Silence now leaves out any gap in the bot's own
  runs beyond `dedupe.OUTAGE_GRACE_DAYS` (7), from `store.ingest_dates()`.
  The same replay gives 68, each one absent for weeks while the bot ran.
- **A mail source that stops receiving mail was invisible.** Nothing fails
  and nothing is left to parse. `health.report` now adds a footer note after
  `digest.mail_silent_after_days` (21) without mail, and ignores a source
  whose label is retired.
- **A norm migration moved interstate Adzuna rows into NSW.** Adzuna stores
  the display text without the state its area array gave; "Ulverstone,
  Central Coast" (Tasmania) became the NSW Central Coast in the v4 migration
  and reached the digest. 4 of 662 display names do this. A migration no
  longer changes an Adzuna row's state; a fresh fetch still corrects it.
- **Year-less deadlines are read against the send date** (Prosple,
  Macquarie). Read a month late, "Closes 27 Nov" became 27 Nov 2027.
- `links.clean()` re-encodes the query values it decodes (no stored URL
  changes). The digest no longer links to the Google Sheet while the sync is
  off. "Future student" and communications-coordinator titles are filed
  (relevance rules v7); ambassador roles are not, because MathWorks' "MATLAB
  Student Ambassador" is engineering work.

**Checked and left alone:** Seek, LinkedIn, Glassdoor and Macquarie parse as
before. Seek's stored links are still raw `email.s.seek.com.au` trackers;
the real job id never appears in the mail, and resolving the redirect would
be a fetch this project does not make. A LinkedIn listing whose own location
field contradicts its title ("Laboratory Assistant – Mackay", location "New
South Wales") is not caught; it is rare. The LinkedIn full-text pass got a
429 on its 4th request from the laptop; the NAS's `details:linkedin` rows
will say how it fares there, and the footer note fires after 3 failed runs.

### Review of 2026-11-17: four decisions and one new reader

I asked what would make the app better. The local store was last written on
2026-09-26, so the measurements below are from a copy of it with the cached
mail to 2026-11-13 replayed in; the NAS holds the real one, and my marks
could only be matched to 18 of 41 listings there.

What the data said: 119 listings were live and seen in the last three weeks.
My 41 marks were 17 `not yet`, 17 `skip`, 7 `applied`. All 119 had the year
verdict `unknown`, because every source but the watchlist ships a snippet.

1. **Full-time junior roles are filed** (`src/rolelevel.py`, rules v6).
   "Junior Network Engineer", "Graduate / Junior Embedded Software Engineer":
   20 of the 30 live `entry` rows, and both I had answered were `not yet`.
   Filed as `graduate`. A junior title that also says assistant, drafter,
   casual or part-time, or that a board vouches for as casual, is untouched.
   Store-wide: 95 rows changed level, 48 left the surfaced set.
2. **Interstate only if they pay for the move** (`surfacing.needs_unpaid_move`).
   33 of the 119 were in another state, none stated support, and every
   application that could be traced was in Sydney. This makes relocation a
   gate for `other_state`, which "Can I afford to be there?" had left as a
   score penalty; `national` and `unknown` are not touched.
3. **The sheet sync is off** (`sheets.enabled: false`). I never open it.
4. **LinkedIn listings are read in full** (`src/ingest/details.py`). Eight
   sites were probed with one request each; only LinkedIn's logged-out page
   answers a script (Prosple 403, Indeed 401, Adzuna 403, Glassdoor 403,
   CareerHub wants the university login; Seek and GradConnection links are
   per-recipient tracking links and were not followed). The cost is stated in
   the module docstring: it departs from `plan.md` §3 and from robots.txt, no
   account is used, and the risk is the NAS's address being throttled.
   LinkedIn answered 429 on the ninth request at 2 seconds apart, so the pass
   is 8 a run, 6 seconds apart, and stops at the first refusal.

   First 8 read: 2 stated a year floor and are now filed (Baker Hughes
   "final or penultimate year", Cook Medical "at least third year"), 6 named
   no year at all. Two lexicon misreads surfaced and were fixed in
   `config.yaml`: "Whether you are a school leaver, recently graduated…" was
   read as graduates-only, and "at least third year" was not read at all.

   Those 6 are `open` by inference from silence, with `low` confidence. One of
   them (TikTok ML intern) is a listing I had marked `not yet`, so the
   inference is not proof. The emails therefore show them under **"read in
   full: no year requirement"** and keep "open to your year level" for
   listings that say so (`digest.inferred_open`).

Together: 119 current listings become 70 (60 internships, 10 other work).

**Checked against the NAS store the same day** (a read-only copy, 6,272
rows, last seen 2026-11-16, 55 marked rows, 186 listings shown in emails).
The four classifiers were re-run in memory under the new rules:

| | kept | now filed |
|---|---|---|
| applied / rejected / shortlisted (12) | 12 | 0 |
| `not yet` (22) | 17 | 5 |
| `skip` (21) | 13 | 8 |
| every listing an email had shown (186) | 131 | 55, none of which I applied to |

Listings seen in the last three weeks go from 201 to 83. All 10 applications
were in Sydney. By source, Adzuna drew 2 applications against 17 declines;
Macquarie 2 applied, 2 shortlisted and 1 rejected against 8; LinkedIn 3
against 6; Seek 2 against 1. That is too few to retune a source weight on,
and it is where to look next.

If LinkedIn refuses the pass, or its pages stop containing a description,
for 3 runs in a row, the Saturday digest's footer says so
(`health.DETAILS_SOURCE`, `details.linkedin.warn_after_runs`). A note and
never an alarm or a failed unit: nothing is missed, the listings only go back
to snippets.

Not done, and why: the pass only reads rows touched by the current run, so the
backlog is read as alerts repeat. Eight is a small sample for a lexicon.

### Internships first, and for longer (2026-11-17)

My request: "sort the digest email into internships and non internships, and
add some slight priority to the internships (they could stay longer or
something like that)".

**The split.** Every email (the Saturday digest and the new-listings one) is
in two parts: *Internships and student programs*, then *Other work: casual,
part-time and junior roles*. Each part runs the same sections in the same
order. The line is the role-level classifier's own, `student` against `entry`
(`surfacing.is_internship`), so nothing is classified a second time. On the
local store as of its last ingest (2026-09-26) that is 319 live internships
and 236 other.

Caps apply in full to the internships part; the other part gets
`internships.other_cap_share` (0.5) of each, never under one. That is a floor
the other work did not have: the two used to compete for one cap. On the same
store the digest shows 21 internship entries and 12 other, and the
new-listings email 10 and 5.

**The priority** is a slower clock, `internships.age_stretch: 1.5`, applied to
every day-count that ages a listing (`surfacing.aged`, the one place):

| | other work | internship |
|---|---|---|
| `recency` bonus steps | 3 / 7 / 14 / 21 days | 4.5 / 10.5 / 21 / 31.5 |
| `freshness` grace, then steps | 14, then 21 to 45 | 21, then 31.5 to 67.5 |
| hidden when undated and unseen for | 45 days | 67.5 |
| "new" in the new-listings email | 7 days | 10.5 |

Age and not a flat bonus, because a program takes applications for weeks
where a casual job is filled in days, and because `keyword_fit` already
rewards "intern" in a title. `score_reason` says "internships stay new longer"
whenever the stretch is what earned the points. The 1.5 is a judgement, not a
measurement; 1.0 switches it off. Tests: `tests/test_internships.py`.

### Maintenance pass (2026-11-13)

A read of the whole codebase rather than a feature. No rule, lexicon or
weight changed -- `RULES_VERSION` and `NORM_VERSION` are where they were --
but six things behaved wrongly and now do not:

- **A merge of two stored rows lost what I had said and seen.**
  `Store.merge` carried a status across without its `status_date`, so a
  merged `not yet` was held for ever and a merged `applied` could not be
  told from an answer to a later round. It left the dropped row's
  `alerts_sent` records behind, so a listing a digest had already shown came
  back as never seen. And it kept the older row's `last_seen`, description
  and deadline, so the survivor looked as stale as its older half. It now
  folds the two rows exactly as a fresh sighting is folded
  (`dedupe.absorb`).
- **A second application never got a follow-up.** The reminder was recorded
  once per listing; `applied` answers a round. It is per round now
  (`followup.kind_for`), the way the urgent alert already was.
- **Which stored row a listing matched depended on Python's hash seed.**
  When an incoming listing's ids pointed at two different stored rows,
  `dedupe.reconcile` took whichever id a set yielded first. Replaying one
  cache under different seeds stored different rows. The oldest row wins
  now. The same randomness set `location_city` for "Botany, Sydney NSW"
  (botany one run, sydney the next); the bucket was never affected.
- **A watchlist replay stamped today's date** into `watchlist_state`, which
  the digest's "careers pages that changed" reads -- the one place the
  replay-date rule had not reached.
- **The detail budget treated merged rows as never seen.** Stored
  `source_ids` are comma-joined once a row has merged across sources, and
  they were compared whole, so those rows competed with new listings for
  the per-employer detail fetches.
- **The `top` tab hid a `rejected` listing for good**, where the emails
  offer it again when the position reopens. It asks
  `surfacing.is_answered` now, like everything else.

Smaller: Glassdoor's "30d+" cards were dated to the day the alert was sent;
Lever's posted date depended on the host's time zone; the sheet summary's
list of valid statuses predated `not_yet`.

Known and left alone: when an incoming listing bridges two stored rows (one
case in 3,881), it lands on the older and the two rows stay separate,
sharing an id. Merging them there is the real fix and wants its own
measurement against a copy of the store.

### Open questions

- [ ] **A Seek search for what GradConnection carried** (2026-12-19). Grad
      programs and internships moved to seek.com.au when GradConnection
      closed. The existing Seek saved searches may already cover them; if
      not, a saved search for engineering internships / graduate programs in
      Sydney, emailed daily to the bot inbox, lands under `src/seek` with no
      code change.
- [ ] **Prosple's recommendations are mostly brokers now** (2026-12-19).
      Its "based on your profile" mails are Readygrad / Gradability /
      Premium Graduate Placements four cards in five. Updating the Prosple
      profile's study area and locations may bring back the employer
      programs it used to send.
- [x] ~~`sudo loginctl enable-linger aj`~~ — **done.** `Linger=yes`; the timers
      no longer need a login session.
- [x] ~~**Macquarie: the Gmail side.**~~ — **done.** The `src/macquarie`
      label and its filter (`from:(students.mq.edu.au) subject:("Jobs of the
      Week")`) exist, and the Outlook rule forwards each edition; the 2 Oct
      edition was the first to arrive that way. See "Macquarie".
- [ ] Careers URLs for the 9 unwired watchlist employers, if any become
      reachable. All nine are currently blocked for a stated reason, so this
      is not a matter of looking harder — see "The employer watchlist".
- [x] ~~Indeed and Prosple parsers~~ — **done 2026-08-14.** Both had real mail
      waiting. See "Prosple and Indeed" below.
- [x] ~~**Glassdoor: fix the saved search, then re-measure.**~~ — **done
      2026-10-18.** I re-scoped it to "Engineering Intern(ship)"; the parser
      is built. See "October review". Still loose (senior IT/AV dominates),
      but 7 student roles surface that nothing else carried.
- [ ] **Tap one Glassdoor link from the digest.** The rebuilt URL form could
      not be checked from a script (403).

### Candidate sources, ranked

More aggregators do not fix either real gap: they carry no year-level signal
(0 `open` verdicts in 704 rows), and they miss the programs that fill before
they are posted. Ranked by actual value to a first-year:

1. ~~**Macquarie careers portal** (`plan.md` §5).~~ **Done 2026-09-25**, by
   the route that needs no login: the weekly newsletter, forwarded from my
   Outlook. See "Macquarie". The portal itself is still not scraped.
2. **Employer watchlist** (Phase 9, §6). The roles I actually want.
3. **Engineers Australia jobs board** (§5). Check for an RSS feed *first* —
   if one exists this is cheap and stable, unlike an email parser.
4. ~~**Glassdoor**~~ — **built 2026-10-18** ("October review"); what follows
   is the record of why it waited. *I asked about this on 2026-08-13; the
   answer was "test it before building it".* Same parent company as Indeed (Recruit Holdings) and
   its listings draw largely on Indeed's pool, so expect heavy duplication
   with a source I already have. Its self-serve API is long closed, so it
   would be another email parser to maintain.
   **Before writing `src/parsers/glassdoor.py`:** capture fixtures, then
   measure what share of its listings already exist in the store from
   Indeed/Seek/LinkedIn. Build only if the new-listing rate justifies another
   template that will eventually break. I still need to set up the alert
   and the `src/glassdoor` Gmail label so the data exists to decide on.

   **Measured 2026-08-20 — the answer is "not yet", and the duplication test
   was not what decided it.** 6 real alerts had arrived; 65 listing links
   collapse to 17 distinct jobs, and **0 of the 17 already existed in the
   store** — the new-listing rate is as high as it could be. It still fails,
   because the roles are wrong: 16 of 17 are senior/principal/desktop-support
   positions and the one student-level hit is a 2027 graduate program. The
   cause is upstream — **the saved search is "Audio Engineer Intern"**, which
   Glassdoor matches on "Engineer" while ignoring "Intern", so it returns AV
   and IT work in Sydney. Re-scope the alert before re-testing; a parser
   written against this feed would be a correct parser for the wrong data.

   Mechanics, if it is ever built: the alerts are cleanly separable from the
   marketing (`noreply@glassdoor.com` vs `info@glassdoor.com`), and each
   listing is a `glassdoor.com.au/partner/jobListing.htm?...jobListingId=<id>`
   link — so `anchor_blocks` keyed on `jobListingId` works exactly as it does
   in `indeed.py`. The URL must be **rebuilt** from that id, never cleaned:
   these carry `uido`, `guid` and `ja` per-recipient identifiers. Glassdoor
   also repeats the same jobs day after day (65 links → 17 jobs over 6 days)
   and re-issues a job under a *new* `jobListingId` (LAB3's "Engineer —
   Modern Workplace" appears as both `1010219034084` and `1010219034085`), so
   the id alone will not dedupe it — content matching has to carry that.
5. **GradAustralia** — student-specific and Australian, so structurally closer
   to SEEK Grad than Glassdoor is. Worth a look before Glassdoor if I want
   another aggregator at all.

### Next phase

**Engineers Australia** — the last untouched §5 source. Check for an RSS feed
*first*; a feed is cheap and stable where an email parser is neither.

After that, the honest answer is that the ingest side is close to done and the
remaining wins are in **tuning against real data**: the relocation lexicon will
miss phrasings until real FIFO and vacation-program ads come through, and the
`role_level` gate is what decides whether the watchlist's full descriptions
turn into anything I actually apply to.

One concrete follow-up from Phase 5: **the relocation classifier now has
something to chew on.** Prosple's 31 listings are the first batch that is
mostly `national` rather than `other_state`, and none of them state relocation
support, so they all take the −9 silence penalty. If that turns out to bury
genuinely national programs I can actually do from Sydney, the fix is in
`src/relocation.py`'s treatment of `national` — not in re-litigating the
silence decision for `other_state`.

**Do not automate Macquarie by scraping CareerHub.** It redirects to MQ's SAML
SSO, and those credentials unlock my entire student account — email,
enrolment, results. It also breaks the project's founding decision (§3:
aggregate alerts, never scrape behind a login). I am subscribed to CareerHub
alerts, they go to my uni address, and I check them by hand. If that ever
needs automating, the route is a forwarding rule into the bot inbox, not a
credential in `.env`.

### Known limits

- **Almost no `open` eligibility verdicts.** Adzuna returns a description
  *snippet* and alert emails carry a teaser, so year-level language is usually
  absent and the classifier refuses to infer `open` from silence. Phase 9
  broke the 0/704 deadlock — careers pages carry the full ad — but only for
  the handful of employers with a known careers URL. More URLs is the fix;
  more aggregators is not.
- **55 rows have a closing date** — 31 from Prosple, the rest from SEEK Grad
  and the watchlist. Adzuna has no expiry field at all, Workday's `endDate` is
  optional, and Indeed states none ever, so outside Prosple this stays sparse.
- The Adzuna trial quota is still unmeasured; the API returns no rate-limit
  headers, so the only evidence will be a run that starts failing.
- **A long title can merge across seniority.** "Sr. Software Dev Engineer,
  Amazon Leo Customer Terminal Software" and the same title without "Sr."
  share 7 of 8 tokens, over the 0.85 threshold. Seen twice, on rows never
  shown (2026-12-19). A seniority word differing could veto a merge; not
  done yet.

### Decisions

- **A row never repeats its section's heading** (2026-12-19, my call on
  issue #3). Mixed sections say "year not stated" in short.
- **Each row says why it scored what it did** (2026-12-19, issue #4): every
  penalty, then the two biggest helps. Eligibility is not named.
- **An interstate role is filed unless it says it pays for the move**
  (2026-11-17, my call). Not a score penalty alone.
- **Full-time junior titles are filed as graduate work** (2026-11-17).
- **LinkedIn's full text is fetched, 8 a run, and nothing else is** (2026-11-17,
  my call, with the terms-of-use cost understood). No faster pace and no
  other board without probing it first.
- **The sheet sync is off** (2026-11-17). SQLite was always the store.
- **Emails are split into internships, then other work, and internships age
  1.5x slower** (2026-11-17, my request). The parts stay separate, and the
  stretch is not a flat score bonus. See "Internships first, and for
  longer".
- **New listings rank and read before closing ones** (2026-11-13, my
  request, on my marks). Not deadline-first ordering, and not the old 0.20
  `closing_urgency` weight. See "New first".
- **Each ingest emails its new listings** (2026-11-13), and what that email
  shows counts as shown. Do not fold it back into the weekly digest.
- **`recency` is dated from the earlier of posted date and first sight.**
  An alert's posted date is its send date; trusting it makes every
  re-alerted listing new again.
- **Macquarie's international-students asterisk is not the old section**
  and must not be written as "open to international students listing".

- **My field is mechanical, electrical / electronic and software; the
  civil family is filed — but industries are never disciplines**
  (2026-10-18). Mining, energy, resources, chemical, petroleum, hydraulic
  and rail must not be added to `relevance.other_disciplines`. See "October
  review".
- **Production / assembly work counts only when technical** (2026-10-18):
  furniture, flat-pack, packing and food titles are vetoed.
- **A casual-only saved search vouches for its listings** (Seek's,
  2026-10-18), but its name is never written into the description. Indeed's
  search is not casual-only and is not trusted that way.

- **Software / IT / data internships stay in** (2026-08-12). They pass the
  relevance gate on the word "engineer" — TikTok ML, Apple Information
  Systems, Data Analyst Intern — and I chose to keep
  them: a mechatronics degree overlaps with software. Do not add web/ML/data
  terms to `relevance.exclude`.
- ~~**Prosple is not worth more effort** until an actual job alert arrives.~~
  **Superseded 2026-08-14.** The condition was met — and had been met the whole
  time. The alerts *are* profile-based rather than saved-search, which is why
  they arrive under marketing subject lines from a marketing sender and were
  read as marketing. They are now the project's best source of closing dates.
  See "Prosple and Indeed". The lesson worth keeping: **a source was judged on
  its envelope rather than its contents.** Glassdoor is the remaining source in
  that position — check what is actually in the body before concluding it has
  sent nothing.
  **Checked 2026-08-20, and the bodies were read this time.** Glassdoor had in
  fact started sending real alerts on 2026-08-14 under subjects
  ("…and others are hiring in Sydney") that read as marketing — the same trap
  Prosple set. The contents were the deciding evidence in both cases; here they
  argued *against* building, because the alert's own footer names its saved
  search as "Audio Engineer Intern". See "Candidate sources". The rule
  generalises: **read the body, then judge — the body can as easily say "no"
  as "yes".**
- **An hourly rate is stored but not scored** (2026-08-14). Prosple states some
  pay as "AUD 38 / hourly". Scored on the annual 0–100k scale that is
  `38/100_000` — a good rate ranking as though nothing was said, i.e. the
  listing punished for being specific. Annualising it would invent hours the
  employer never stated. So `salary_period` records what the figure is *per*,
  the number still reaches the sheet, and `score.py` marks the factor
  not-applicable — which for a BONUS factor contributes exactly zero.
- **A location naming three or more states is `national`** (2026-08-14).
  "SA, WA, NSW, QLD, VIC" is Prosple's commonest location string and used to
  come back `nsw_regional` (0.60) because the scan took the first state it
  recognised. NSW being on the list does not make it a Sydney role — the NSW
  site may be Newcastle — and `national` keeps `relocation` applicable where
  `sydney_metro` would switch it off. Moved 27 rows; nothing else changed.
- **A norm migration may improve a value but never destroy one** (2026-08-14).
  `migrate_norms` re-derives the location from the stored `location` text, but
  `adzuna.py` normalises from the *structured area array* and stores the
  display name — so "South Yarra, Stonnington Area" re-derives to `unknown`.
  Unguarded, the `NORM_VERSION` bump moved **180 rows** from `other_state` to
  `unknown`, changing their location score and their dedup compatibility with
  no listing having changed. An `unknown` result is now read as "could not
  recompute" and the existing bucket stands.
- **Macquarie CareerHub is not scraped** (2026-08-13). It sits behind MQ's
  SAML SSO, and those credentials unlock my whole student account. An email
  alert into a `src/macquarie` label is the sanctioned route. Do not put
  university credentials in `.env`.
- **The `top` sheet tab is read-only and `jobs` is never re-sorted.** Two
  tabs exist precisely so ranking and editing do not have to fight. Do not
  "improve" this by sorting `jobs`.
- **Silence about relocation is penalised** (2026-08-13). This contradicts
  the "absence is not evidence" rule the rest of the project follows, and it
  was chosen deliberately with that stated. See "Can I afford to be there?".
- **The digest waits for the ingest, but does not start one.**
  `internship-digest.service` has `After=internship-ingest.service` plus a
  15-minute `ExecStartPre` sleep, because after a catch-up boot both
  `Persistent` timers fire together and the ingest timer has up to 10 minutes
  of random delay. Not `Wants=`: that would run a second Saturday ingest.
  Both units pin `TZ=Australia/Sydney`.
- **The store is in WAL mode.** `data/jobs.db-wal` and `-shm` now sit beside
  `jobs.db`. Back up with `sqlite3 jobs.db ".backup x.db"` / `VACUUM INTO`, or
  copy all three files — copying `jobs.db` alone while a run is in progress
  can miss recent writes.
- **Ingest is not daily.** Four runs a week is a quota decision, not an
  oversight.
- **Trade apprenticeships are filed** (2026-09-19), as `role_level =
  apprentice`. Cadets and trainees are untouched, and a title naming both
  passes on the cadet/trainee word. Do not add `apprentice` to Adzuna's
  `what_exclude`: it applies to descriptions, and council cadetship ads say
  "cadets, apprentices, trainees".
- **"Tailored for students in their penultimate year" stays a hard
  `penultimate_only`** (2026-09-19). That is Arup naming its cohort, and
  surfacing its twelve sibling listings wrongly costs attention every week;
  filing them costs nothing. It is pinned as a control in the corpus. The
  real fix is Arup's full ad text, which needs the watchlist to fetch it.
- **Pay-to-intern brokers are filed** (2026-09-19), as `relevance = broker`,
  from `brokers.names`. Gradability is on the list on the same evidence as
  the others; remove it there if it turns out to be a real employer.
- **I read the emails, not the sheet** (2026-09-19). All 3,055 rows were
  still `status = new` after five weeks. Every user-visible improvement and
  every health signal has to land in the digest or an alert; nothing may
  depend on `status`, `applied_date` or `notes` being filled in.
- **Listings age** (2026-09-19). Undated listings lose points from 21 days
  unseen and leave the emails and `top` at 45; they are never deleted and
  return the moment a source sees them again. A stated deadline exempts a
  listing entirely. See "Only what is still open, and only once".
- **`is_live` is computed at read time and never stored.** Anything that
  depends on today's date and is written down goes stale; that is what
  happened to `closing_urgency`.
- **A replay stamps the cached run's date, not today** (`ingest.run_date`).
  Otherwise replaying an old cache against the real store resets the age of
  every row in it.

### Conventions worth not breaking

- Nothing is ever deleted. Failing a gate files a row, it does not remove it.
  (`Store.merge` removes the duplicate half of two rows that are one job,
  after folding everything on it into the survivor.)
- `status` / `applied_date` / `notes` / `status_date` are mine. The
  pipeline cannot write them; `store.set_user_columns()` is the only
  sanctioned path, and its three callers each carry something I said: the
  sheet pull, a mark sent from an email, `tools/mark.py`.
- Every parser is written against **real captured mail**, never a
  reconstruction — an earlier synthetic fixture produced a parser that found
  zero jobs in the real thing.
- Fixtures are redacted and `tests/test_redact.py` checks every `.eml` on
  disk. Add captures freely; the invariant tests pick them up automatically.
- The test suite never touches the network. `tests/conftest.py` strips
  credentials **and blocks the HTTP transport outright** — the watchlist needs
  no credential, so stripping alone stopped being enough the moment it landed,
  and the pipeline tests started calling Boeing for real. Tests that need HTTP
  inject a fake session.
- **Nothing in the pipeline may claim `description_is_complete` for a
  description it did not actually retrieve.** That flag is the only thing
  standing between the eligibility classifier and inferring `open` from
  silence. Workday's list call carries no description at all; only the
  per-listing detail call may set it.
