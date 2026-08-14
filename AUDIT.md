# Audit — 2026-08-14

**Summary.** The architecture holds up well under inspection: SQL is fully
parameterised, the user-column allowlist is genuinely structural, pull-then-push
is implemented as documented, tests really are network-blocked, and redaction is
unusually thorough. The genuine bugs cluster exactly where the project's own
history said to look: lexicon matching. Two high-severity findings are live in
the current store — the relocation classifier marks three rows `provided` whose
text says the opposite ("Visa sponsorship is **not** available", "This is
**not** a FIFO role"), which is the precise error the module documents itself
as existing to prevent; and the relevance gate compiles its config keywords
without word boundaries, so "cad" matches *Academic* and *Arcade*, "fea" matches
*Feasibility*, and "instrument" matches *instrumental* — off-discipline rows are
passing the third gate today. Below those: a watchlist substring match that
diverges from score.py's boundary-safe version, a dedupe merge that can destroy
the rare `description_is_complete` flag, watchlist state-recording that never
runs for `api`-mode employers (leaving the rot detector inert for 7 of 10 wired
employers), a Gmail watermark that can advance past mail that was never stored,
a salary parser that multiplies by 1000 on any text containing the letter "k",
and Adzuna credentials that can reach journald via exception text. Verified
counts: **746 tests pass** (CLAUDE.md's 630 is stale); store total 876 matches
the README handoff; the digest "closing within 7 days = 28" reproduces exactly;
the gate pass-through and location numbers in README are older snapshots that
no longer match the live store (detailed under *Doc/reality drift*). No finding
here contests anything on the "Decisions already made" or "Invariants" lists,
and I have no disagreement with any documented decision.

Severity order: HIGH → MEDIUM → LOW → doc drift → verified-OK.

---

## HIGH

### H1. Relocation classifier returns `provided` for explicit refusals its negators don't cover

- **File:** `src/relocation.py:45-67` (signals `visa sponsorship`, `\bfifo\b`), `src/relocation.py:71-82` (negators)
- **What happens:** Negators are checked first, but the negator list misses the
  most common Australian refusal phrasings. Anything the negators miss falls
  through to the signal list, where the bare `visa sponsorship` and `\bfifo\b`
  tokens match and return `provided` (+4 bonus) instead of `refused` (−15) or
  at worst `unclear` (−9) — a swing of up to 19–24 points in the wrong
  direction, on the factor whose docstring says "a false `provided` is worse
  than a miss: it promotes a role he cannot actually afford to take, which is
  the exact error this module exists to prevent."
- **What should happen:** These texts should classify `refused` (or at minimum
  `unclear`).
- **Live impact (confirmed in data/jobs.db):** three rows today —
  - UNSW "Technical Assistant" and "Research Assistant": *"Visa sponsorship
    **is not available** for this role"* → `provided`, evidence `"Visa sponsorship"`.
  - DSP Mechanical "Trade Assistant" (Kalgoorlie): *"This is **not a** FIFO
    role"* → `provided`, evidence `"FIFO"`.
- **Reproduce:**
  ```python
  RelocationClassifier(cfg).classify("x", "This position does not offer visa sponsorship.")
  # -> provided, evidence "visa sponsorship"   (also: "Visa sponsorship is not available",
  #    "we do not provide visa sponsorship", "This is not a FIFO role")
  ```
- **Severity:** high — false `provided` on live rows; the failure direction the
  module was built to prevent.
- **Suggested fix:** extend `_DEFAULT_NEGATORS` with the missed shapes:
  `r"(?:do(?:es)?|will|can)\s*not\s+(?:offer|provide|include)[^.;!?]{0,30}(?:visa|sponsorship|relocation|accommodation)"`,
  `r"(?:visa\s+)?sponsorship\s+(?:is|are)?\s*not\s+(?:available|offered|provided)"`,
  `r"not\s+an?\s+fifo\b"`. Alternatively (more robust): require positive
  context on the two bare-noun signals — `visa sponsorship
  (?:is )?(?:available|offered|provided|on offer)` — the way the accommodation
  and flights signals already do. Note this is **not** the documented
  penalise-silence decision; silence handling is untouched.

### H2. Relevance gate compiles config keywords with no word boundaries — off-topic rows pass the gate today

- **File:** `src/relevance.py:92-94` (`include_terms.append(re.escape(str(term)))`), fed by `config.yaml keywords.discipline/domain_bonus`
- **What happens:** `keywords.discipline` terms like `cad`, `fea`, `inventor`,
  `plc` are compiled as bare substrings. `_EXTRA_INCLUDE` and
  `_DEFAULT_EXCLUDE` are hand-anchored, and `score.py:_word_present` wraps the
  *same config terms* in `(?<!\w)…(?!\w)` — relevance.py is the one consumer
  that doesn't. So "cad" matches **Academic/Arcade/decade**, "fea" matches
  **Feasibility**, "inventor" matches **Inventory**, and the `_EXTRA_INCLUDE`
  pattern `instrument` matches **instrumental** (ubiquitous corporate
  boilerplate). Because a title include-hit beats the exclude scan, and a
  description include-hit fires when the title carries no exclude word, this
  marks off-discipline listings RELEVANT — a gate pass, so they reach the
  digest and the `top` tab if the other gates pass.
- **What should happen:** matches only on whole words, as everywhere else in
  the project ("Word boundaries in the keyword lexicons are load-bearing").
- **Live impact (confirmed):** `relevance='relevant'` today via these matches:
  "Payroll Lead" (`description: "cad"`), "Senior Contracts Administrator" ×2,
  "Compounds Australia Operations Manager", "Environmental Student @ Hydro
  Tasmania" (student-level, so fully surfaced), "Field Service Representative"
  (`description: "fea"`), "Commissioning Lead (SCADA & Control)"
  (`title: "CAD"` inside SCADA).
- **Reproduce:**
  ```python
  RelevanceClassifier(cfg).classify("Academic Support Officer")   # -> relevant, title: "cad"
  RelevanceClassifier(cfg).classify("Feasibility Analyst")        # -> relevant, title: "Fea"
  RelevanceClassifier(cfg).classify("Customer Success Intern",
      "You will be instrumental in shaping our team.")            # -> relevant, description: "instrument"
  ```
- **Severity:** high — breaks the gate this classifier exists to be, and is the
  exact documented bug class ("housing" in "Warehousing").
- **Suggested fix:** wrap config-derived terms the way score.py does:
  `rf"(?<!\w){re.escape(term)}(?!\w)"` (share one helper between the two
  modules). Separately tighten `_EXTRA_INCLUDE`'s `instrument` →
  `instrument(?:ation|s\b|\b)` so *instrumental* stops matching. Expect some
  rows to change relevance on the next run (the accidental matches inside
  "Cadet"/"SCADA" titles were mostly saved by other terms anyway).

---

## MEDIUM

### M1. Watchlist matching in relevance.py is plain substring; score.py uses word boundaries — the two "cannot drift apart" readers disagree

- **File:** `src/relevance.py:121` (`w in company_norm`) vs `src/score.py:239-245` (`is_watchlisted`, boundary-safe)
- **What happens:** `src/watchlist.py` exists so score and relevance "cannot
  drift" — but they share only the *list*, not the *matcher*. Relevance uses
  raw substring containment, so with `abb` on the watchlist, `company_norm`
  "abbott", "abbott laboratories", even "cabbage patch kids" classify
  WATCHLIST — relevant by definition, gate bypassed. score.py's boundary-safe
  version correctly rejects the same inputs, so a false-watchlist row would be
  "relevant by definition" yet score no watchlist bonus — silently
  inconsistent.
- **Live impact:** none today (checked every distinct `company_norm` with
  `relevance='watchlist'` — all are genuine word-boundary matches). Latent,
  and realistic: Abbott is a major AU med-device employer, exactly this
  pipeline's catchment.
- **Reproduce:** `RelevanceClassifier(cfg).classify("Office Junior", company_norm="abbott")` → `watchlist`.
- **Severity:** medium (latent, gate-bypassing, plausible trigger).
- **Suggested fix:** move the matching into `src/watchlist.py` (e.g. a
  `matches(company_norm)` helper using score.py's `(?<!\w)…(?!\w)` logic) and
  have both consumers call it — completing the anti-drift design the module
  documents.

### M2. Dedupe merge can replace a complete description with a longer incomplete one, downgrading `description_is_complete`

- **File:** `src/dedupe.py:83-85` (`_absorb`: `if len(other.description) > len(target.description)`)
- **What happens:** the "prefer whichever record actually carries a
  description" rule compares only length and copies the winner's
  `description_is_complete` flag. A watchlist row holding a short-but-complete
  ad merged with an email row carrying a longer teaser loses both the full
  text and the flag. That flag is "the only thing between the eligibility
  classifier and inferring `open` from silence" — the store has only 28
  complete descriptions and 3 `open` verdicts, so each loss is expensive: on
  the next reclassification the row's `open` can silently revert to `unknown`.
- **What should happen:** a complete description should never be displaced by
  an incomplete one, whatever the lengths.
- **Reproduce:**
  ```python
  t = Job(description="Full ad. "*20, description_is_complete=True)
  o = Job(description="Teaser! "*60, description_is_complete=False)
  _absorb(t, o)   # t.description_is_complete is now False
  ```
- **Severity:** medium — silent, hits the project's scarcest asset, but needs a
  cross-source merge where the teaser outlengths the full ad (WSP is a live
  candidate: watchlist-listed *and* Prosple-delivered).
- **Suggested fix:** order by `(description_is_complete, len(description))` —
  take `other`'s description only if it is more complete, or equally complete
  and longer.

### M3. `api`-mode watchlist employers never record success state — the rot detector is inert for 7 of 10 wired employers

- **File:** `src/ingest/watchlist.py:405-410` (page fetched only when `mode != "api" or not jobs`), `:455-459` (`_record` returns when `html is None`)
- **What happens:** for the seven employers configured `mode: api` (Cochlear,
  ResMed, Thales, Boeing, ABB, Aurecon, SMEC), a successful check fetches no
  page → `html is None` → `_record()` returns without calling
  `set_watchlist_state`. Only the *error* path (in `fetch()`) ever writes their
  state. Consequences: `consecutive_errors` increments on failures but is
  never reset by a success, `last_checked` stays stale, and the schema's
  stated "rot detector" cannot work for exactly the employers that produce the
  listings. The comment above line 405 ("the page itself is still fetched even
  when the API worked") describes what the code does for `auto` mode but
  contradicts it for `api` mode. Compounding it: nothing anywhere *reads*
  `consecutive_errors` (grep: written in store.py, never consumed by report.py
  or digest.py), so even where it counts correctly it never surfaces.
- **What should happen:** a successful api check should record
  `last_checked`, reset `consecutive_errors`, and store `listing_count`; and a
  climbing error count should appear in the run report or digest.
- **Reproduce:** `run_ingest.py --replay-watchlist` against a store where a
  prior live run errored on Cochlear; `store.get_watchlist_state('cochlear')`
  keeps the stale error row after the successful pass.
- **Severity:** medium — no data corrupted, but the designed early-warning for
  "an employer silently dropped out" doesn't function where it matters most.
- **Suggested fix:** in `check()`, call a state write on the api-success path
  too (hash of the listing payload, or keep the old hash and update
  checked/errors/listing_count only); add a `consecutive_errors >= N` warning
  line to `print_watchlist_summary`.

### M4. Gmail UID watermark advances before parsed mail is persisted — a crash later in the run permanently skips messages

- **File:** `src/ingest/gmail.py:307-308` (`set_mail_state` at end of `_fetch_folder`), `src/ingest/gmail.py:253` (per-folder catch is `(imaplib.IMAP4.error, OSError)` only)
- **What happens:** each folder's watermark is committed the moment that
  folder is fetched, but jobs reach SQLite only at `run_ingest.py:288`
  (`upsert_many`). Any uncaught exception in between loses the fetched
  listings while the watermark says they were handled. The realistic trigger
  is inside the same function: `_parse_raw` guards only
  `email.message_from_bytes`; an exception raised by a *parser* (`parse_message`
  on a malformed template) propagates, and the per-folder handler catches only
  IMAP/OS errors — so folder B's parser bug kills the whole run *after* folder
  A's watermark advanced, and folder A's listings are never stored and never
  refetched. Recovery exists (`--replay-mail` from the disk cache) but is
  manual and requires noticing.
- **What should happen:** either watermarks advance only after the store
  commit, or no plausible exception can escape between fetch and persist.
- **Severity:** medium — silent listing loss on a code path (template change →
  parser crash) the README calls "guaranteed to break eventually".
- **Suggested fix:** cheapest: wrap `parse_message` in `_parse_raw`'s
  try/except (count it as an `error` + `empty`); belt-and-braces: pass the
  watermark values back to the caller and write them after `upsert_many`.

### M5. `parse_salary` multiplies by 1000 if the letter "k" appears anywhere in the text

- **File:** `src/parsers/base.py:127` (`value * 1000 if value < 1000 and "k" in text.lower()`)
- **What happens:** the `k` check scans the whole string, not the matched
  amount. `"$700 per week"` → `(700000.0, None)` (and `salary_period` is `""`,
  so score.py ranks it as a $700k annual salary — full +2 salary bonus);
  `"Casual work, $38/hr"` → `38000.0` (period `hour` keeps it unscored, but the
  wrong figure reaches the sheet). "work", "week", "weekend" make this easy to
  hit.
- **Live impact:** none yet (all stored sub-1000 salaries are unmultiplied),
  purely because current Prosple salary lines happen not to contain a "k".
- **Reproduce:** `parse_salary("$700 per week")` → `(700000.0, None)`.
- **Severity:** medium — latent, produces confidently wrong stored data and a
  small wrong score contribution.
- **Suggested fix:** capture the suffix in `_SALARY` (make `(?:k\b)?` a group
  per amount) and scale only when that number's own `k` matched.

### M6. Adzuna credentials can reach the console and journald via requests exception text

- **File:** `src/ingest/adzuna.py:239-242` (`stats.errors.append(f"{name} p{page}: {exc}")`), surfaced by `src/report.py:115-116` and `emit_json`
- **What happens:** `app_id`/`app_key` travel as query params. A
  `requests.RequestException` (connect timeout, retries exceeded) stringifies
  with the full URL *including the query string*, e.g.
  `Max retries exceeded with url: /v1/api/jobs/au/search/1?app_id=…&app_key=…`.
  That string lands in `stats.errors`, is printed in the run summary, and —
  under the systemd units — is persisted to the journal. The HTTP-error branch
  (`resp.text`) is safe; only the exception branch leaks.
- **What should happen:** secrets never appear in logs (the same standard the
  URL-cleaning code applies to the Adzuna `utm_source=<app id>` leak).
- **Reproduce:** point `BASE_URL` at an unroutable host (or drop network) and
  run a live fetch; inspect the printed error.
- **Severity:** medium — local single-user machine, but journald persists and
  the project already treats this exact credential's leakage into stored URLs
  as a bug worth structural fixes.
- **Suggested fix:** log `f"{name} p{page}: {type(exc).__name__}"` plus
  host-only detail, or scrub `app_id`/`app_key` values from the message before
  appending.

---

## LOW

### L1. "graduating from 2027 onwards" → `graduates_only` at high confidence

`src/eligibility.py:52` — `_OPEN_ENDED_LATER` requires the word "or"
(`\bor\s+(?:later|beyond|after|onwards?)`), so "from 2027 onwards" / "2027
onwards" / "in or after 2027" (the last matches, the first two don't) get no
open-ended expansion: accepted={2027}, and a 2029 graduate is filed as
`graduates_only` — an eligible listing hidden from the digest, with `high`
confidence. Reproduced: `"Open to students graduating from 2027 onwards."` →
`graduates_only/high`. Fix: also accept `(?:from\s+)?20\d\d\s+(?:and\s+)?onwards?`
and `in\s+or\s+after` as open-ended-later markers.

### L2. Role-level description fallback promotes on incidental prose

`src/rolelevel.py:127-130` — the description rescue trusts the full
student/entry lexicons, so "**Casual** dress code" → `entry`, "we offer
**scholarship** opportunities to staff" → `student`, "flexible **part-time**
options" → `entry`: each one a role-gate pass for a possibly professional role.
The rescue itself is documented design; the breadth of the description-trusted
lexicon is the problem. Fix: use a narrower description lexicon (intern,
cadet, vacation program, work experience, apprentice) than the title one.
Related, title-side and accepted-order trade-off (documented, so not a bug):
"Internship Program Manager" → `student`.

### L3. Two distinct requisitions with identical titles merge into one row

`src/dedupe.py:60-68` — `is_same_job` treats source-id overlap as sufficient
but never as *necessary*: two different Workday req ids, same company + same
title tokens + compatible location, merge (reproduced). One listing's URL and
identity vanish into the other's row. Rare (needs same employer, same title,
same bucket) and partially deliberate (cross-source matching must ignore ids),
but for two rows from the *same source* with *different native ids*, the ids
are affirmative evidence of distinctness. Fix: in `is_same_job`, treat
"same source prefix, disjoint native ids" as a non-match.

### L4. Indeed's subject fallback `\bat\b` accepts almost any subject

`src/parsers/indeed.py:50` — `_ALERT_SUBJECT` includes `\bat\b`, so if the
sender gate ever misses (address change), virtually every Indeed mail passes
the alert gate and parses to zero listings — polluting the `empty` column,
which is the parser-rot signal the project relies on. Fix: anchor the title
shape (`.+\bat\b.+`) is still weak; better to drop `\bat\b` and rely on
`job alert|new job|jobs? for you`.

### L5. `sheet.open_named` catches bare `Exception` and creates a worksheet

`src/sheet.py:166-171` — any transient API/auth error on `worksheet()` is
treated as "tab doesn't exist" and answered with `add_worksheet`, which can
duplicate-or-fail confusingly instead of surfacing the real error. Fix: catch
`gspread.exceptions.WorksheetNotFound` only.

### L6. Digest watermark advances even when nothing was sent

`run_digest.py:76-77` — an empty digest (not sent, by config) still calls
`set_last_digest(today)`, so a listing that becomes surfaced later (backfill,
lexicon change) with an older `first_seen` is never "new" to any future
digest. Fix: record the watermark only when a digest was actually sent, or
key `is_new` on something later than `first_seen`.

### L7. A failed ingest is visible only in journalctl; the digest masks it

`deploy/*.service` — no `OnFailure=`, no failure mail. If ingest fails for
three weeks (expired app password, Adzuna quota), Saturday's digest still
sends happily from the stale store — "0 new" is the only tell. The units do
log to journal and `Restart=no` is correct; what's missing is a push signal.
Fix: an `OnFailure=` unit that sends a one-line failure mail via the existing
`Mailer`, or a "data last ingested N days ago" warning line in the digest when
staleness exceeds the ingest cadence. Related minor: after a long-off boot,
both `Persistent` timers fire near-simultaneously, so the digest can build
from pre-catch-up data and the two processes can contend on SQLite
(default 5s busy timeout, no WAL) — worst case the digest errors and sends
next week.

### L8. Miscellaneous

- `watchlist_check.min_description_chars` is read (`src/ingest/watchlist.py:199`)
  and never used anywhere — dead knob; the real threshold is the hardcoded
  `>= 400` in `src/parsers/jobposting.py:622`.
- `src/ingest/gmail.py:298-305` — a transient FETCH failure (`raw is None`)
  skips that UID while later successes advance the watermark past it; the
  message is never fetched again.
- `src/score.py:316-321` — `score_reason` names all penalties (the documented
  invariant holds) but only the top **3** positive contributors; with up to 7
  positive factors the named lines need not sum to the shown score. Also, the
  0/100 clamp is not reflected in the reason. Cosmetic.
- `src/eligibility.py:102-106` — `_containing_sentence` returns `(0, 0)` for a
  position not inside any span (match starting on a sentence-break char),
  making the negator window degenerate. Unreachable with current signal
  patterns; worth a `return 0, len(text)` fallback.
- `.gitignore` covers `.env`, `service-account.json`, `data/` (verified with
  `git check-ignore`; both secret files are mode 600; nothing sensitive is
  tracked). Nit: a scratch copy of `jobs.db` made outside `data/` (the README
  recommends copying it) would be committable — consider adding `*.db`.

---

## Doc/reality drift

- **Test count:** live run: **746 passed**. README says 746 ✓; **CLAUDE.md
  says 630** — stale, update it.
- **Sheet width:** the `jobs` tab is **31 columns** (`len(sheet.COLUMNS)`);
  README says 29, and the comment at `src/sheet.py:84` says 27 — two
  generations stale. `top` = 10 ✓.
- **Gate pass-through:** README "704 stored → 656 → 309 → 235" and "389 passed
  eligibility alone, 152 passed both" are snapshots of the 704-row store. Live
  (876 rows): **876 → 813 → 394 → 304**. Not a code bug, but the README
  presents them as "measured on the live store" — worth dating them or
  refreshing.
- **Location split:** "557 of 746 rows are outside commuting range" → live is
  **659 of 876**. Three different snapshots of this number coexist
  (`relocation.py` docstring: 551/731; `score.py` docstring: 557/746;
  README: 557/746).
- **Closing dates:** README "54 rows" → live **55** (one arrived since; fine).
  Digest "closing within 7 days = 28" **reproduces exactly** against the live
  store. `open` verdicts: README table says 2 (Phase 9); live is **3**
  (Prosple-era addition). Complete descriptions: live 28 vs "27 of 27
  watchlist rows" — consistent with one addition.
- **Stale reference:** `src/config.py:20` comment says `ENV_KEYS` is "written
  verbatim by tools/init_env.py" — no such file exists.

## Checked and found sound

- **SQL construction** (`src/store.py`): every identifier comes from Python
  constants (dataclass fields / fixed dicts); every value is parameterised. No
  injection path found, including `set_user_columns` and `merge`.
- **USER_COLUMNS protection:** `COMPUTED_COLUMNS` provably excludes
  status/applied_date/notes; `set_user_columns` is the only writer and
  `sheet.pull()` + `tools/mark.py` its only callers. `dedupe._merge_onto_existing`
  never touches them; `store.merge` rescues them keep-wins.
- **Pull-then-push:** implemented as documented (`sync()` pulls, invalidates
  the cached grid, re-reads, pushes); `_user_cell` correctly makes the sheet
  authoritative except blank/`new`. Header realignment reads through the old
  index and writes through the new one. (Unavoidable residual: an edit landing
  in the seconds between push's read and its `batch_update` is overwritten.)
- **Migration idempotency:** `migrate_norms` (guarded against destroying
  buckets, exactly as documented), `reclean_urls`, and the three backfills
  (keyed on empty evidence, which no classifier result produces) are all
  idempotent; `_add_missing_columns` fails loudly on an unmapped column.
- **Score division-by-zero:** all four CORE factors are constructed
  `applicable=True` unconditionally, and the renormalisation still guards
  `core_weight == 0` — unreachable and safe.
- **Test isolation:** `tests/conftest.py` both strips credentials (and neuters
  `load_dotenv`) and blocks `requests.adapters.HTTPAdapter.send`; imaplib and
  smtplib paths are gated on the stripped credentials.
- **Redaction:** header drop-list, decoded-body-first URL pass (header-only
  second pass, per the documented invariant), base64 leak detection including
  JSON wrapper payloads, and `find_leaks` as a post-condition all check out.
- **Alerts:** `alerts_sent` recording covers every job in a group, dry-run
  never records, cap counts emails — all as documented.

---

## Resolution — 2026-08-14

Every finding above is fixed on `master`. Full suite: **868 passed** (746 at
audit time; the 122 new tests are the fixes' own coverage). The live store was
reclassified twice, once per batch, each time through `store.update_computed`
(COMPUTED_COLUMNS only, so `status` / `applied_date` / `notes` could not be
touched — verified 0 user-column changes both times) with a timestamped backup
beside `data/jobs.db`.

### Which commit fixed which finding

| Finding | Commit | |
|---|---|---|
| H1 relocation false `provided` | `e5ca8e1` | negators for the AU refusal shapes; `visa sponsorship` needs the positive word |
| H2 relevance without word boundaries | `e5ca8e1` | one matcher, `src/textmatch.py`, shared with score.py |
| M1 two watchlist matchers | `e5ca8e1` | `src/watchlist.py:matches()`, called by both readers |
| M2 dedupe loses a complete description | `8f67ccf` | ordered by `(is_complete, length)` |
| M5 `parse_salary` "k" anywhere | `af9b558` | the suffix is captured per amount |
| M6 Adzuna credentials in journald | `0e5568f` | `_safe_error` scrubs by param name |
| M3 `api` employers record no success | `7468d04` | listing hash when the page is never fetched; error streak printed |
| M4 mail watermark ahead of the store | `e5f1349` | `commit_state` after `upsert_many`; parser crashes caught |
| L1 "from 2027 onwards" | `3ed1417` | open-ended marker no longer requires "or" |
| L2 role level from incidental prose | `3ed1417` | description rescue has its own narrow lexicon |
| L3 two requisitions merged | `5ce7aa8` | ATS ids only — see the note below |
| L4 Indeed `\bat\b` | `f109908` | dropped; alert-shaped phrasings only |
| L5 `open_named` catches everything | `34a8c5c` | `WorksheetNotFound` only |
| L6 digest watermark on an unsent digest | `8f28ed0` | recorded only when something was sent |
| L7 a failed run is invisible | `2f3474a` | `OnFailure=` mail **and** a staleness line in the digest |
| L8 misc (4 items) | `af313a6` | plus the transient-FETCH item in `e5f1349` |
| Doc/reality drift | `119b5dc` | every figure re-measured, not adjusted |

### Two findings were not implemented as written

**L3.** "Same source prefix, disjoint native ids → non-match" would have broken
two merges that are the intended behaviour: Adzuna lists one Cochlear
internship twice under two ids, and Indeed's activation mail has no usable link
so its row falls back to a content hash and joins the daily alert's real `jk`
later (README "Prosple and Indeed"). For an aggregator a differing id is not
evidence of anything. The rule therefore applies to `watchlist` ids only, where
the id is the employer's own requisition number.

**L8's `min_description_chars`.** Wiring the dead knob up would have made the
`description_is_complete` threshold settable from `config.yaml`, where a low
value would quietly let a teaser claim to be a full ad. It is now a named
constant (`jobposting.COMPLETE_DESCRIPTION_CHARS`) and `config.yaml` carries a
comment saying why it is deliberately not tunable.

### The L1/L2 reclassification, on the live store

Backup: `data/jobs-backup-20260814T120350Z.db`. 876 rows, 483 rewritten (most
of those only for `score_reason`, whose format changed under L8).

| | before | after |
|---|---|---|
| surfaced (all three gates) | 301 | **288** |
| `role_level` = student | 309 | **295** |
| `role_level` = entry | 101 | **86** |
| eligibility verdicts changed | — | **0** |
| scores changed | — | **0** |

**L1 changed nothing in the store**, as expected: no stored listing phrases its
year requirement as "from 2027 onwards". It is a latent fix, and the corpus
case is the guard.

**L2 moved 29 rows** out of `student`/`entry` and into `unclear`, 13 of which
were surfaced. Eleven are unambiguous corrections — professional roles promoted
by prose that says nothing about the role:

```
Radiographer - Cath Lab            was: description: "casual"
Clinical Nurse - Cardiac Cath Lab  was: description: "part-time"
Lecturer, Movement Ecology         was: description: "undergraduate"
Teacher of Automotive Light Vehicle was: description: "students"
Mechanical Engineer RPEQ           was: description: "part-time"
Medical Laboratory Scientist       was: description: "Part Time"
```

**Two were arguable** — `Workshop trade assistants (Canning Vale)` and `Trade
Assistants`, exactly the informal-market work PLAN.md §2.2 targets, reaching
the digest only through the description rescue. Their titles do say
"assistants"; the title lexicon's `\bassistant\b` did not match the plural.
That gap predated L2 — narrowing the rescue is simply what exposed it.

**Decided and fixed** (`1b3e270`): the entry lexicon now reads
`\bassistants?\b`. Seven stored rows moved `unclear` → `entry` and six
rejoined the digest, every one a trade-assistant opening advertised in the
plural because the employer is filling several of them:

```
Workshop trade assistants (Canning Vale Workshop)   Workshop General Hands and Trade Assistants (x2)
Trade Assistants                                    Trade Assistants - Immediate Start
Electrical Fitters And Trade Assistants (Switchboards)
```

Backup: `data/jobs-backup-20260814T120941Z.db`. Nothing but `role_level` and
its evidence was written — role level feeds no scoring factor, so no score
moved. **Surfaced: 288 → 294.** Net effect of L2 plus this widening: 301 → 294,
i.e. 13 professional roles filed and 6 genuine informal-market ones recovered.
