# internship-bot

[![CI](https://github.com/AndrewM8520/internship-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/AndrewM8520/internship-bot/actions/workflows/ci.yml)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)

A Python bot that collects engineering internships from a job API, job-alert
emails and company careers pages, files away the ones a first-year student
can't apply for, and emails me what's left. It runs in Docker on my home NAS.

![The Saturday digest: new internships, then anything closing this week](docs/images/digest-internships.png)

## Why

Looking for internships meant checking Seek, LinkedIn, Indeed, Prosple and a
few company careers pages, usually on my phone on public transport. I'd end up
with 15 tabs open, most of the listings would want a final-year student or
wouldn't be engineering at all, and I'd send one or two applications for 30
to 60 minutes of searching, every couple of days. I wanted one email that had already done the filtering, and a way to
keep track of what I'd applied to.

## How it works

```mermaid
flowchart LR
    A[Adzuna API] --> F[Fetch, and save the raw response]
    G[Job-alert emails<br/>Seek, LinkedIn, Indeed,<br/>Glassdoor, Prosple, uni newsletter] --> F
    W[Careers pages of 7 companies<br/>Workday, Greenhouse, Lever,<br/>SmartRecruiters] --> F
    F --> D[Normalise and merge duplicates]
    D --> C[Classify and score]
    C --> DB[(SQLite)]
    DB --> E[New-listings email mid-week,<br/>digest on Saturday]
    E -- "reply: applied / later / not yet / skip" --> M[Read marks]
    M --> DB
```

Each source has its own fetcher in `src/ingest/`, and each email source has its
own parser in `src/parsers/`. Four classifiers then each answer one question:

| Module | Question |
|---|---|
| `src/eligibility.py` | What year level does it want? |
| `src/rolelevel.py` | Is it a student role at all? |
| `src/relevance.py` | Is it in my field (mechanical, electrical, software)? |
| `src/relocation.py` | If it's interstate, will they pay for the move? |

A listing has to pass the first three to reach an email. One that fails is kept
in the database with the reason, never deleted. `src/score.py` ranks what's
left: newly listed roles first, then fit, location and deadline. A missing
salary or closing date costs nothing. It fetches on Monday, Wednesday, Friday
and Saturday mornings; weekday runs email anything new, and Saturday's digest
has the full list.

## Getting started

You need Python 3.12. The tests and a dry run of the digest work straight from a
clone, with no accounts and no network:

```bash
git clone https://github.com/AndrewM8520/internship-bot.git
cd internship-bot
python3 -m venv venv
./venv/bin/pip install -r requirements-dev.txt
./venv/bin/python -m pytest -q              # 1614 tests, about 50 seconds
./venv/bin/python run_digest.py --dry-run   # prints an empty digest, sends nothing
```

On Windows, create the environment with `py -3.12 -m venv venv` and use
`venv\Scripts\python` in place of `./venv/bin/python`.

A live run needs an Adzuna app id and key (free trial at developer.adzuna.com),
a Gmail account for the bot with an app password, and job alerts sent to it.
`.env.example` says where each value comes from:

```bash
cp .env.example .env                        # then fill it in
./venv/bin/python run_ingest.py --no-email  # fetch, classify and store
./venv/bin/python run_digest.py --dry-run   # see what Saturday's email would say
```

Queries, labels, word lists and weights are all in `config.yaml`. For a
schedule, use `deploy/install.sh` (systemd) or the `Dockerfile`: see
"Scheduling" in [docs/design-notes.md](docs/design-notes.md).

## Design decisions

**Marking a job from the email.** Every listing has four links under it:
applied, later, not yet and skip. Each one opens an email back to the bot with
the subject filled in (`applied 74175922`), and the next run reads it and stops
showing that listing. Before this I couldn't keep track of what I'd already
applied to. The original plan was a Google Sheet with a status column, but after
five weeks all 3,055 rows still said `new`. That surprised me, but I never
needed to open it: on my phone the emails were enough, and the sheet was a
hassle. I also thought about tracking applications through each company's
own site, but every company uses a different system and most can't be read from
outside. `not yet` is separate from `skip` because most of what I turned down
wanted a later year group, so `not yet` brings a listing back the next year. The
reader only looks above the quoted part of a reply, so replying to a whole
digest can't mark everything in it (`src/marks.py`).

**"Not stated" means unknown, not eligible.** Most listings never say what year
they want, and Adzuna and alert emails only include a short snippet of the ad.
`eligibility.py` returns `unknown` instead of guessing, and the email says "year
level not stated". Treating silence as "open" would have shown final-year roles
with the same label as ones that actually invite first-years.

**Save every response before parsing it.** Every API response, email and
careers page is written to `data/` before anything reads it. When a parser
breaks, the fix is checked by re-running the whole pipeline offline
(`--replay --replay-mail --replay-watchlist`), and the parser tests run on
real, redacted emails. An early parser built against a made-up email found
zero jobs in a real one. Parsing straight from the inbox would save disk space (the cache is about
235 MB), but a parser bug would lose that run's listings for good.

## Results

- **Time:** 30 to 60 minutes of searching every couple of days before, about
  5 to 10 minutes a week now (my estimate).
- **Filtering:** the digest of 12 December had **199** listings worth looking
  at, 9 of them new that week. It had filed **6,722** as not a student or
  engineering role and **357** as wanting a later year: the noise I used to
  scroll through.
- **Applications:** 10 tracked with the mark buttons between 26 September and
  6 November.

![The digest's second part, casual and junior work, and its footer](docs/images/digest-other-work.png)

8 of those 10 had gone to listings I first saw as new, so new listings now come
before ones about to close, and the
[new-listings email](docs/images/new-listings-email.png) came out of that.

## Limitations and next steps

- Most listings don't state a year level, because Adzuna and the alert emails
  send only a snippet. Only the careers pages and LinkedIn give the full ad, so
  most of the digest sits under "year level not stated".
- The same job from two sources isn't always merged when the company name
  differs. AGL and AGL Energy both appear in the digest above; those two are
  merged now, but each pair of names has to be added by hand.
- Job boards change their email layouts without warning. 20 of the 74 commits
  touch the parsers; Prosple's template change on 15 November left every
  listing without a deadline until the parser caught up. The digest reports a source
  that goes quiet, but the fix is still by hand.
- Some careers pages refuse scripts (Boeing, Cochlear, SMEC and Thales in the
  footer above).
- For LinkedIn listings it reads the full public job page, which LinkedIn's
  robots.txt and terms don't allow. It's capped at 8 pages a run and one setting
  in `config.yaml` turns it off.
- It's built for one person: `config.yaml` has my year, degree and preferences.
- The emails are plain, and the four mark links are small to tap on a phone.

## How I built it

Claude (through Claude Code) wrote the code. I decided what it should do and
what to change, from using its emails every week. I set up the alert searches,
the Gmail filters, the rule that forwards my uni's job newsletter to the bot
and the NAS, and tested the mark buttons from my phone. Those decisions and the measurements behind them are
dated in [docs/design-notes.md](docs/design-notes.md).

## Licence

MIT. See [LICENSE](LICENSE).
