# Internship Aggregator — Project Plan

**Owner:** Andrew
**Target:** Mechatronics / mechanical engineering internships and student roles, Sydney + Australia-wide
**Built with:** Claude Code (Opus 5, Claude Pro subscription), Python, Linux Mint
**Status:** Pre-build. Feed this to Claude Code in plan mode before writing any code.

---

## 1. Goal

A low-maintenance system that surfaces engineering internships and student-level roles every couple of days, filters them by whether I'm actually eligible, ranks the rest, and lets me track what I've applied to — with a digest email every Saturday morning.

### Non-goals

- Auto-applying to jobs
- Real-time or hourly checking
- Scraping LinkedIn (account risk isn't worth it)
- A polished web app
- Covering every job board in Australia

---

## 2. The eligibility problem — read this before designing anything else

I am in **first year, second semester**. I finish end of 2029, so my **penultimate year is 2028**.

Almost every flagship engineering vacation program in Australia — Arup, KBR, Jacobs, Deloitte, the Big Four, most tier-1 consultancies — restricts applications to penultimate-year students. Applications for those don't become relevant to me until early-to-mid 2028.

**This does not make the project pointless, but it changes what it optimises for:**

1. **Find the minority that accept all year levels.** Arup, for example, explicitly welcomes applications from all students currently studying a relevant degree, even while targeting penultimate-year. That language appears in more listings than you'd expect, and finding it is exactly what a filter is good at.
2. **Find the informal market.** Small consultancies, fabrication shops, robotics/automation startups and prototyping labs hire first and second years as casual CAD, workshop, and test assistants — and almost never use the word "internship." Different search terms entirely.
3. **Reconnaissance for 2028.** Running this for two years builds a dated map of who opens applications when. In 2028 I'll already know the calendar instead of discovering deadlines the week they close.

**Design consequence:** year-eligibility classification is the heaviest single scoring factor. Heavier than salary, heavier than location. See §8.

---

## 3. Core design decision

**This is an aggregator, not a scraper.** Job data comes from email alerts and one real API. No headless browser anywhere except the optional employer watchlist checker.

No bot detection, no Cloudflare, no proxies, no breakage when Seek redesigns their site, no ToS problems, no risk to my LinkedIn account. Email templates change far less often than page DOMs, and when they do the fix is a small parser tweak.

---

## 4. Data flow

```
  Job alert emails ─┐
  (Seek, SEEK Grad, │
   Prosple, Indeed, ├──> [ingest] ─> [parse] ─> [dedupe] ─> [classify] ─> [score] ─> Google Sheet
   LinkedIn)        │                                        eligibility              │
                    │                                            │                    │
  Adzuna API ───────┤                                            │                    v
                    │                                            │        [digest] ─> my inbox
  Employer          │                                            │             ^   (Sat 9am)
  watchlist ────────┘                                            │             │
                                                                 v
                                                    closing < 5 days? ─> urgent email now
```

- **Ingest** — every 2 days
- **Digest** — Saturdays, 9:00 AM (so I can apply Sunday)
- **Urgent alert** — fires from within ingest, not on a schedule. Short email, just title/company/deadline/link.

Ingest and digest are separate systemd units. Decoupling means a broken ingest doesn't silently kill the digest.

---

## 5. Data sources

| Source | Method | Notes |
|---|---|---|
| **Adzuna** | REST API | Credentials in `.env` as `ADZUNA_APP_ID` / `ADZUNA_APP_KEY`. Account is on **Trial Access** — check actual rate limits before assuming 1,000 calls/month. Returns structured salary but check `salary_is_predicted`; never rank estimated salary as if stated. |
| **SEEK Grad** (formerly GradConnection) | Email alerts | **Highest-value source for me.** Profile-based filtering (degree + expected grad year) does work I'd otherwise have to code. |
| **Prosple** | Email alerts | Small, high signal, student-specific. |
| **Seek** | Email alerts | 4–5 narrow alerts, not one broad one. Narrow alerts parse cleanly; broad ones produce noise. |
| **Indeed** | Email alerts | Publisher API deprecated 2023, no self-serve replacement. Partly duplicated by Adzuna. |
| **LinkedIn** | Email alerts (weekly) | Alerts only. Never scrape with my own account. |
| **Engineers Australia jobs board** | RSS if available, else light scrape | Check for a feed first. |
| **Macquarie careers portal** | Manual check + light scrape | Uni-exclusive listings never hit aggregators. Best signal-to-noise of any source here, and open to all year levels far more often than external programs. |
| **Employer watchlist** | Careers-page change detection | See §6. |

### Alert inbox

`bot-inbox@gmail.com`, dedicated to this. Requires 2FA on plus a **generated app password** — Gmail will not accept the account password for IMAP. App password goes in `.env` as `GMAIL_APP_PASSWORD`. Never commit it.

Gmail-side filters label each source. The script queries **by label**, not by sender address — more robust when senders change.

| Gmail label | Filter (From) |
|---|---|
| `src/seek` | `seek.com.au` |
| `src/gradconnection` | `gradconnection.com OR seekgrad.com.au` |
| `src/prosple` | `prosple.com` |
| `src/indeed` | `indeed.com` |
| `src/linkedin` | `linkedin.com` |

All filters have **Never send it to Spam** enabled — without it, bulk alert mail gets spam-filtered and the pipeline silently starves.

**Maintenance check:** periodically look for alert emails sitting in the inbox with no `src/` label. If found, use "Show original" to get the real sender and add a filter. This is the only routine maintenance the ingest layer needs.

---

## 6. Employer watchlist

Large programs open on fixed annual cycles. A hardcoded list of careers pages checked every few days out-performs aggregators for the roles worth having.

**Tier 1 — mechatronics/robotics relevant:**
- Cochlear, ResMed, Boeing Australia, Thales Australia, BAE Systems Australia, Bosch Australia, ABB Australia, Siemens Australia

**Tier 2 — large consultancies (mostly penultimate-year, watch for 2028 timing):**
- Aurecon, Arup, WSP, Jacobs, GHD, SMEC, Downer

**Tier 3 — NSW public sector:**
- Transport for NSW, Sydney Water, Ausgrid, Sydney Trains

Implementation: store each careers URL plus a hash of the listings block. Flag when the hash changes. Don't parse each site properly — "something changed at Cochlear, go look" is enough and costs nothing to maintain.

**Note:** several defence-adjacent employers (BAE, Thales, Boeing, some TfNSW roles) require Australian citizenship or PR. Add a `citizenship_required` flag to the schema and confirm my own status in §12.

---

## 7. Schema

One row per unique opportunity. Google Sheet as the store, so I can update status from my phone.

| Column | Type | Notes |
|---|---|---|
| `id` | string | Hash of normalised company + normalised title + location |
| `title` | string | |
| `company` | string | |
| `location` | string | |
| `source` | string | Where it was first seen |
| `all_sources` | string | Comma-separated; shows cross-posting |
| `url` | string | Apply link, earliest seen |
| `eligibility` | enum | `eligible` / `unclear` / `penultimate_only` / `graduates_only` — see §8 |
| `eligibility_evidence` | string | The phrase that triggered the classification, so I can check it |
| `citizenship_required` | bool | |
| `salary_min` / `salary_max` | number | Nullable — most internships won't have this |
| `salary_is_estimated` | bool | From Adzuna |
| `posted_date` | date | |
| `closing_date` | date | Nullable but high value |
| `first_seen` | date | |
| `score` | number | §8 |
| `score_reason` | string | Short text so I can sanity-check the ranking |
| `status` | enum | `new` / `shortlisted` / `applied` / `interviewing` / `rejected` / `not_interested` |
| `applied_date` | date | I fill this in |
| `notes` | string | Mine |

**Critical rule:** the script writes every column *except* `status`, `applied_date`, and `notes`. Those are mine. A re-run must never clobber them. Match on `id`, update computed fields in place, append only genuinely new rows.

---

## 8. Eligibility classification + scoring

### 8.1 Eligibility (do this first, it gates everything)

Parse title and description for year-level signals:

**`penultimate_only`** — "penultimate year", "second-to-last year", "final year", "graduating in 2027", "graduating in 2028", "completed 96 credit points", "completed 144 credit points"

**`graduates_only`** — "recent graduate", "graduate program", "completed your degree", "PhD", "Master's required"

**`eligible`** — "all year levels", "students at any stage", "first or second year", "no prior experience", "currently enrolled", or *no year requirement mentioned at all* combined with a student-level title

**`unclear`** — the important middle case. Listings that say "penultimate year preferred/encouraged, but we welcome all students" go here, **not** in `penultimate_only`. Arup's wording is the canonical example. These are the highest-value listings in the whole system for me right now and must never be filtered out.

`penultimate_only` and `graduates_only` listings are **not deleted** — they get a low score and stay in the sheet. They're the reconnaissance data for 2028. Add a sheet filter view called "2028 watchlist."

### 8.2 Scoring

Weights live in `config.yaml`, not code.

- **Eligibility** — dominant weight. `eligible` > `unclear` > `penultimate_only` > `graduates_only`.
- **Closing urgency** — second heaviest. Under 7 days gets a large boost. A great role I missed the deadline on is worth zero.
- **Keyword fit** — see 8.3.
- **Location** — Sydney metro > NSW regional > interstate. Interstate is not zero (willing to relocate) but should sink.
- **Employer watchlist bonus** — flat boost for §6 companies.
- **Source bonus** — small boost for SEEK Grad / Prosple / Macquarie.
- **Salary** — only when `salary_is_estimated` is false. Otherwise contributes nothing. Unpaid roles are acceptable, so this is a tiebreaker, not a filter.

### 8.3 Keywords

**Discipline (positive):** mechatronics, mechanical, robotics, automation, control systems, embedded, PLC, CAD, SolidWorks, Fusion 360, Inventor, AutoCAD, MATLAB, Simulink, Python, Arduino, Raspberry Pi, prototyping, 3D printing, additive manufacturing, CNC, manufacturing, product design, R&D, test engineering, thermal, fluids, FEA, drafting

**Role type (positive — these matter more than discipline keywords for a first year):** intern, internship, vacation student, vacationer, work experience, undergraduate engineer, student engineer, engineering assistant, cadetship, cadet, trainee, junior, casual, part-time, workshop assistant, lab assistant, drafter

**Negative:** senior, lead, principal, 5+ years, 3+ years, experienced, PhD, postdoc, chartered

**Domain interest bonus (small):** automotive, motorsport, EV, aerospace, defence, medical devices, renewable energy

Tune these after two weeks of real data. Don't over-engineer them now.

### 8.4 Optional LLM pass

After rule-based scoring, send each *new* listing to Haiku 4.5 with `profile.md` and ask for a 0–10 fit score plus one sentence of reasoning, as JSON. At ~30 new listings per run this is a fraction of a cent. Blend with the rule score rather than replacing it — rules catch hard constraints, the LLM catches nuance and ambiguous eligibility wording.

**Build this last.** Run rules-only for two weeks first.

---

## 9. Digest email

**Weekly, Saturday 9:00 AM.** Plain HTML, no images, phone-readable.

1. **Closing within 7 days, not yet applied** — always top.
2. **New and eligible** — ranked, top 10. Company / title / location / eligibility / score reason / link.
3. **New but unclear eligibility** — separate section. Worth a manual read; this is where the Arup-type listings land.
4. **Shortlisted, still open, not yet applied** — the nag list.
5. **Stats** — X new, Y applied total, Z open.
6. **Link to the sheet.**

Everything classified `penultimate_only` / `graduates_only` is excluded from the digest entirely and lives only in the sheet.

**Urgent alert** (separate, fires from ingest): if a newly-found listing is `eligible` or `unclear` and closes within 5 days, send immediately. Subject line format: `[URGENT] {company} — closes {date}`. Keep it to three lines.

---

## 10. Repo layout

```
internship-bot/
├── .env                  # SECRETS — gitignored, never committed
├── .gitignore            # must include .env, *.json credentials, __pycache__
├── config.yaml           # keywords, weights, watchlist, schedule
├── profile.md            # my background, for the LLM scoring pass
├── src/
│   ├── ingest/
│   │   ├── gmail.py      # pull + parse alert emails by label
│   │   ├── adzuna.py     # API client
│   │   └── watchlist.py  # careers page change detection
│   ├── parsers/          # one module per source's email format
│   ├── eligibility.py    # year-level classifier
│   ├── dedupe.py
│   ├── score.py
│   ├── store.py          # Google Sheets read/write
│   └── digest.py
├── tests/
│   └── fixtures/         # saved real alert emails
├── run_ingest.py
├── run_digest.py
└── PLAN.md
```

**Save real alert emails as fixtures from day one.** When a parser breaks in four months, a fixture directory is the difference between a ten-minute fix and an afternoon re-deriving what the email used to look like.

### `.env` contents

```
ADZUNA_APP_ID=...
ADZUNA_APP_KEY=...
GMAIL_ADDRESS=bot-inbox@gmail.com
GMAIL_APP_PASSWORD=...        # generated app password, NOT the account password
GOOGLE_SHEETS_CREDENTIALS=./service-account.json
SHEET_ID=...
DIGEST_TO=...                 # my real email address
```

---

## 11. Build order

Each phase produces something that works before moving on.

1. **Adzuna only, print to console.** Proves the key, the schema, the scoring shape.
2. **Eligibility classifier + tests.** Write this early against hand-picked real listings — it's the highest-value component and easiest to test in isolation.
3. **Google Sheets write.** Get append/update-without-clobbering right. Test by manually setting a `status` and re-running.
4. **Gmail ingest, one source.** Start with SEEK Grad. Fixture everything.
5. **Remaining email parsers.** One at a time.
6. **Dedup.** Tune on real overlapping data now that multiple sources flow.
7. **Digest + urgent alert.**
8. **Scheduling.** systemd timers with `Persistent=true` so a missed run fires on next boot instead of being silently skipped.
9. **Watchlist checker.**
10. *(Optional)* LLM scoring pass.

---

## 12. Config — filled in

| Item | Value |
|---|---|
| Degree | Bachelor of Engineering (Honours), Mechatronics specialisation |
| Previous | First 6 months in Mechanical specialisation |
| University | Macquarie (transferring to UNSW or USyd — applying end of 2026, starting 2027) |
| Current stage | First year, semester 2 |
| Expected graduation | End of 2029 (penultimate year = 2028) |
| Target intake | Summer 2026/27, also open to 2027 opportunities |
| Interstate relocation | Yes |
| Unpaid internships | Acceptable |
| Citizenship | Australian citizen — no visa restrictions. Defence-adjacent employers (BAE, Thales, Boeing) are open. |
| Project location | `~/projects/internship-bot` on Linux Mint |
| Digest | Weekly, Saturday 9:00 AM |
| Ingest frequency | Every 2 days |
| Alert inbox | bot-inbox@gmail.com |
| Adzuna | Registered, Trial Access plan. Credentials in `.env`. |

### Done

- [x] Gmail 2FA enabled + app password generated
- [x] All job alerts configured
- [x] Gmail source filters + labels created
- [x] Adzuna account registered, credentials obtained
- [x] Google Sheets API enabled
- [x] Citizenship confirmed — Australian citizen, `citizenship_required` is not a blocking filter for me (keep the column for information, weight it at zero)

### Still outstanding

- [x] ~~Enable Google **Drive** API~~ — **not required.** `gspread.open_by_key()`
      with the `spreadsheets` scope talks only to the Sheets API. Drive is
      needed solely for opening a sheet *by name* or listing sheets, and
      `src/sheet.py` does neither.
- [x] Service account created + JSON key downloaded to `service-account.json`, `chmod 600`
- [x] Sheet created — still needs the service account email added as **Editor**
- [x] Alert emails arriving (confirmed 2026-08-12)
- [x] Sheet ID recorded in `.env`
- [x] `.env` populated — nothing that touches Adzuna, Gmail or the sheet can run without it
- [x] GradConnection fixtures captured (`tools/capture_mail.py`), parser written
- [x] `loginctl enable-linger` (2026-08-13) — the timers now run without a login session
- [ ] `profile.md` written — only needed for §8.4, the optional LLM pass

---

## 13. Open decisions

- **Hosting.** Laptop with systemd `Persistent=true` to start. If the Linux partition turns out to be rarely booted, move to Oracle free tier or a $5 VPS. Decide after a month of real use.
- **Watchlist depth.** Hash-based change detection vs parsing each careers page. Start with hashes; upgrade individual employers only if false positives get annoying.
- **LLM scoring.** Rules-only for two weeks first. Only add if ranking is wrong in ways rules can't fix.
- **Transfer timing.** If the UNSW/USyd transfer changes expected graduation year, the eligibility classifier's target dates need updating. Put the graduation year in `config.yaml`, not hardcoded.

---

## 14. Known limitations to accept up front

- **Most formal vacation programs won't be open to me until 2028.** The system's job right now is finding the exceptions and the informal market, and building the calendar for later. Volume of genuinely-eligible results will be low — that's the reality, not a bug in the code.
- Most internship listings don't state salary. Ranking by pay has sparse data; closing date and eligibility matter far more.
- I only see what my alerts surface. Alert configuration quality matters more than any code in this repo.
- Email parsers will break eventually. Budget one maintenance session every few months. That's the cost of not scraping, and it's a good trade.
- Some of the best roles never hit any aggregator — hence §6, and hence still checking the Macquarie portal manually.
