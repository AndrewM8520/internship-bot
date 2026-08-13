# internship-bot

Adzuna + Gmail alert mail → SQLite → Google Sheet → a weekly digest email,
with urgent alerts for anything closing inside five days.

See `PLAN.md` for the full design, and `src/eligibility.py`, `src/rolelevel.py`,
`src/dedupe.py`, `src/sheet.py` for where this build deliberately departs
from it.

## Setup

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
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
./venv/bin/python run_ingest.py --no-sheet         # skip the Google Sheet
./venv/bin/python run_ingest.py --limit 5 --json   # machine-readable
./venv/bin/python run_sheet.py --dry-run           # sheet diff, writes nothing
./venv/bin/python run_digest.py --dry-run          # print the digest, send nothing
./venv/bin/python run_digest.py                    # send it, record the watermark
./venv/bin/python -m pytest -q                     # 468 tests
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

`PLAN.md` §10: save fixtures from day one. When a parser breaks in four months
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

Measured on the live store: **704 stored → 656 pass eligibility → 309 also
pass role level → 235 also pass relevance.**

`relevance` has two escape hatches, because requiring a discipline keyword
drops real work. A **watchlist employer** is relevant by definition —
"Internship (Grid Solutions)" at Siemens names no discipline at all. And
**rejection requires the title**: scanning descriptions for negatives rejected
a genuine traineeship on the word "financial" in boilerplate, and a bare
`\bhr\b` matched "8 hr shifts".

The asymmetry is deliberate. Absence of a year requirement is not permission,
so eligibility stays agnostic. But an employer advertising student work says
so in the title — it is the entire point of the ad — so a "Software Engineer"
that never says intern, cadet, vacation, junior or assistant is not one.

The two errors are not symmetric either. Wrongly surfacing a professional role
costs attention every single week and teaches you to skim past the digest;
wrongly filing a student role costs one listing that is still in the sheet.

Measured on the live store: **389 rows passed the eligibility gate alone, 152
passed both.** Every one of the 237 filtered was checked by hand and was a
genuine full-time role. Nothing is deleted — `role_level` is a sheet column,
so filter on it there.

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

## The digest

Weekly, Saturday 9:00 AM. Sections in `PLAN.md` §9
order, which is deliberately **not** score order — a deadline outranks a
better role closing next month.

Two departures from §9, both forced by real data:

- §9 has "new and eligible" then "new but unclear". On live data those are
  ~1% and ~0%, so a digest built only from them would arrive empty every
  week while genuinely interesting jobs sat in the sheet. `unknown` gets its
  own ranked section, honestly labelled "year level not stated".
- Every section is capped in `config.yaml`. Uncapped, "year level not stated"
  runs to hundreds of rows — that is not a digest, it is the database with
  extra steps.

`penultimate_only` / `final_year` / `graduates_only` never appear. They stay
in the sheet as the 2028 reconnaissance calendar.

**Urgent alerts** fire from `run_ingest.py`, not on a schedule — a deadline
four days out cannot wait for Saturday. They scan the whole store rather than
just the current run, because a listing crosses into the window as time
passes, not only when it is found. `alerts_sent` guarantees each job alerts
once; a `--dry-run-email` preview deliberately does *not* record, so it cannot
suppress the real thing.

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
point. If this partition ends up rarely booted, `PLAN.md` §13's fallback
applies: move to an always-on host and the timers come along unchanged.

Ingest is deliberately not daily: at ~14 Adzuna calls a run, four runs a week
is ~240 calls a month against a trial quota that third parties put near 1,000
and that Adzuna does not publish.

## Marking a job

`status`, `applied_date` and `notes` are yours. The pipeline can never write
them — they are excluded from the SQL update allowlist in `src/store.py`. The
one sanctioned path is `store.set_user_columns()`, called only by the sheet
pull.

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

Both work, and they converge: the sheet wins for anything you have deliberately
typed, but a sheet cell reading `new` is treated as "no opinion" rather than as
an instruction to revert a `sqlite3` edit.

Statuses are `new` / `shortlisted` / `applied` / `interviewing` / `rejected` /
`not_interested`. Anything else typed into the sheet is rejected and reported,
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

Numbering follows `PLAN.md` §11.

- [x] **1** Adzuna → SQLite → console
- [x] **2** Eligibility classifier (built into Phase 1)
- [x] **3** Google Sheet — projection + user-column write-back
- [x] **4** Gmail ingest — SEEK Grad / GradConnection
- [~] **5** Remaining email parsers — Seek and LinkedIn done; **Prosple and
      Indeed are waiting on mail, not on code**
- [x] **6** Dedup (built into Phase 1)
- [x] **7** Digest + urgent alert — sent for real 2026-08-12
- [x] **8** systemd timers — installed and verified
- [ ] **9** Watchlist checker — **next phase, deliberately paused** until
      Indeed/Prosple alerts arrive
- [ ] **10** *(optional)* LLM scoring pass

Plus one addition not in `PLAN.md`: the **role-level gate** (`src/rolelevel.py`),
added after the sheet filled with senior engineers. See "Two gates, not one".

## Handoff — where to pick up

**Live state (2026-08-12):** 704 rows, 309 pass both gates, sheet synced,
468 tests green, timers installed and firing Mon/Wed/Fri/Sat 07:30 + Sat 09:00.

### Waiting on the user

- [ ] `sudo loginctl enable-linger aj` — **without this the timers do not run
      unless he is logged in.** The single most important outstanding item.
- [ ] Indeed alerts were created 2026-08-12 but no mail had arrived yet.
      When `src/indeed` has a real alert: capture fixtures, write
      `src/parsers/indeed.py`, register it in `src/parsers/__init__._MODULES`.
- [ ] Prosple has never sent a job alert — only account and marketing mail.
      Prosple's alerts are profile-based rather than saved-search, so this may
      never produce anything. Do not spend effort until an alert exists.

### Candidate sources, ranked — do not add these in this order by accident

More aggregators do not fix either real gap: they carry no year-level signal
(0 `open` verdicts in 704 rows), and they miss the programs that fill before
they are posted. Ranked by actual value to a first-year:

1. **Macquarie careers portal** (`PLAN.md` §5). The best untapped source in
   the whole plan — uni-exclusive listings never reach an aggregator, and are
   open to all year levels far more often than external programs. Manual check
   plus a light scrape; there is no alert email to parse.
2. **Employer watchlist** (Phase 9, §6). The roles he actually wants.
3. **Engineers Australia jobs board** (§5). Check for an RSS feed *first* —
   if one exists this is cheap and stable, unlike an email parser.
4. **Glassdoor** — *he asked about this on 2026-08-13; the answer was "test it
   before building it".* Same parent company as Indeed (Recruit Holdings) and
   its listings draw largely on Indeed's pool, so expect heavy duplication
   with a source he already has. Its self-serve API is long closed, so it
   would be another email parser to maintain.
   **Before writing `src/parsers/glassdoor.py`:** capture fixtures, then
   measure what share of its listings already exist in the store from
   Indeed/Seek/LinkedIn. Build only if the new-listing rate justifies another
   template that will eventually break. He has been told to set up the alert
   and the `src/glassdoor` Gmail label so the data exists to decide on.
5. **GradAustralia** — student-specific and Australian, so structurally closer
   to SEEK Grad than Glassdoor is. Worth a look before Glassdoor if he wants
   another aggregator at all.

### Next phase when he says go

**Phase 9, the employer watchlist.** `config.yaml` already lists ~19 employers
in three tiers, used only for a scoring bonus today. `PLAN.md` §6 wants
careers-page hash change detection ("something changed at Cochlear, go look"),
plus Engineers Australia (check for RSS first) and the Macquarie careers portal
from §5. He is keen on this one: the big vacation programs open on fixed annual
cycles and are often filled before they reach an aggregator.

### Known limits, do not treat as bugs

- **Zero `open` eligibility verdicts across the entire store.** Adzuna returns
  a description *snippet*, so year-level language is almost never present, and
  the classifier refuses to infer `open` from silence. This is correct
  behaviour, measured, and not fixable in code — only richer sources fix it.
- **4 of 704 rows have a closing date**, all from SEEK Grad email. Adzuna has
  no expiry field at all.
- The Adzuna trial quota is still unmeasured; the API returns no rate-limit
  headers, so the only evidence will be a run that starts failing.

### Decisions already made — do not silently reverse

- **Software / IT / data internships stay in** (2026-08-12). They pass the
  relevance gate on the word "engineer" — TikTok ML, Apple Information
  Systems, Data Analyst Intern — and he was asked directly and said keep
  them: a mechatronics degree overlaps with software. Do not add web/ML/data
  terms to `relevance.exclude`.
- **Prosple is not worth more effort** until an actual job alert arrives; its
  alerts are profile-based, not saved-search, so it may never send one.
- **Ingest is not daily.** Four runs a week is a quota decision, not an
  oversight.

### Conventions worth not breaking

- Nothing is ever deleted. Failing a gate files a row, it does not remove it.
- `status` / `applied_date` / `notes` are the user's. The pipeline cannot
  write them; `store.set_user_columns()` is the only sanctioned path and only
  the sheet pull calls it.
- Every parser is written against **real captured mail**, never a
  reconstruction — an earlier synthetic fixture produced a parser that found
  zero jobs in the real thing.
- Fixtures are redacted and `tests/test_redact.py` checks every `.eml` on
  disk. Add captures freely; the invariant tests pick them up automatically.
- The test suite never touches the network — `tests/conftest.py` strips
  credentials for the session.
