from datetime import date

from src.dedupe import collapse_intra_run, is_same_job, jaccard, reconcile
from src.models import Job
from src.normalise import (
    normalise_company,
    normalise_location,
    normalise_title,
    title_tokens,
)

THRESHOLD = 0.85


def mk(title, company, location, source_id, *, first_seen=date(2026, 8, 1), url=""):
    city, state, bucket = normalise_location(location)
    source = source_id.split(":")[0]
    return Job(
        title=title,
        company=company,
        location=location,
        url=url or f"https://example.test/{source_id}",
        source=source,
        all_sources=source,
        source_ids=source_id,
        company_norm=normalise_company(company),
        title_norm=normalise_title(title),
        location_city=city,
        location_state=state,
        location_bucket=bucket,
        first_seen=first_seen,
        last_seen=first_seen,
    )


# --- similarity primitives -------------------------------------------------

def test_jaccard_edges():
    assert jaccard(frozenset(), frozenset({"a"})) == 0.0
    assert jaccard(frozenset({"a"}), frozenset({"a"})) == 1.0
    assert jaccard(frozenset({"a", "b"}), frozenset({"b", "c"})) == 1 / 3


def test_word_order_does_not_break_matching():
    a = mk("Vacation Student - Mechanical", "Arup", "Sydney", "adzuna:1")
    b = mk("Mechanical Vacation Student", "Arup Group", "Sydney NSW", "seek:2")
    assert is_same_job(a, b, THRESHOLD)


def test_internship_and_intern_are_the_same_token():
    assert title_tokens(normalise_title("Engineering Internship")) == title_tokens(
        normalise_title("Engineering Intern")
    )


def test_company_legal_suffixes_do_not_block_a_match():
    a = mk("Engineering Intern", "ARUP Australia Pty Ltd", "Sydney", "adzuna:1")
    b = mk("Engineering Intern", "Arup", "Sydney", "seek:2")
    assert is_same_job(a, b, THRESHOLD)


def test_different_companies_never_match():
    a = mk("Engineering Intern", "Arup", "Sydney", "adzuna:1")
    b = mk("Engineering Intern", "Aurecon", "Sydney", "seek:2")
    assert not is_same_job(a, b, THRESHOLD)


def test_different_roles_at_the_same_company_do_not_match():
    a = mk("Mechanical Engineering Intern", "Arup", "Sydney", "adzuna:1")
    b = mk("Software Developer", "Arup", "Sydney", "adzuna:2")
    assert not is_same_job(a, b, THRESHOLD)


def test_incompatible_locations_block_a_fuzzy_match():
    a = mk("Engineering Intern", "Arup", "Sydney", "adzuna:1")
    b = mk("Engineering Intern", "Arup", "Melbourne", "seek:2")
    assert not is_same_job(a, b, THRESHOLD)


def test_unknown_location_does_not_block_a_match():
    # The GradConnection case: often no location at all.
    a = mk("Engineering Intern", "Arup", "Sydney", "adzuna:1")
    b = mk("Engineering Intern", "Arup", "", "gradconnection:2")
    assert is_same_job(a, b, THRESHOLD)


def test_indeeds_two_templates_collapse_to_one_row():
    """Indeed's daily alert carries a real jk id; its alert-activation mail
    carries no usable link at all and falls back to a content hash. So the
    same job arrives under two different source_ids, stage 1 cannot match
    them, and stage 2 has to. Without this they are two rows for one job.
    """
    daily = mk("2026/27 Student Engineer - Transit", "Hatch", "Sydney NSW",
               "indeed:25b2bd2685963208",
               url="https://au.indeed.com/viewjob?jk=25b2bd2685963208")
    activation = mk("2026/27 Student Engineer - Transit", "Hatch", "Sydney NSW",
                    "indeed:h52ba4fd1721032ef")
    activation.url = ""          # the activation mail has no usable link

    survivors, _ = collapse_intra_run([activation, daily], THRESHOLD)
    assert len(survivors) == 1
    # dedupe fills an empty url from the row it merges in, so the surviving
    # row keeps the real link rather than the activation mail's blank.
    assert survivors[0].url == "https://au.indeed.com/viewjob?jk=25b2bd2685963208"


def test_two_requisitions_at_one_employer_stay_two_rows():
    """`is_same_job` treats a shared source id as sufficient but never as
    necessary, so two Workday reqs with the same title, company and location
    merged -- and one listing's url and identity vanished into the other's
    row. The ATS issued two ids: that is the employer saying these are two
    openings."""
    first = mk("Vacation Student - Civil", "Aurecon", "Sydney NSW",
               "watchlist:aurecon:REQ-1001",
               url="https://aurecon.wd3.myworkdayjobs.com/job/REQ-1001")
    second = mk("Vacation Student - Civil", "Aurecon", "Sydney NSW",
                "watchlist:aurecon:REQ-1002",
                url="https://aurecon.wd3.myworkdayjobs.com/job/REQ-1002")

    survivors, _ = collapse_intra_run([first, second], THRESHOLD)
    assert len(survivors) == 2
    assert {j.url for j in survivors} == {first.url, second.url}


def test_an_aggregators_differing_id_is_not_evidence_of_distinctness():
    """Only an ATS id counts. Adzuna lists one job twice under two ids and
    Indeed's activation mail falls back to a content hash, so for them a
    different id means nothing -- both merges above are deliberate."""
    a = mk("Engineering Intern", "Cochlear", "Sydney NSW", "adzuna:4900001")
    b = mk("Engineering Internship", "Cochlear", "Sydney NSW", "adzuna:4900010")
    assert is_same_job(a, b, THRESHOLD)


def test_a_watchlist_row_still_merges_with_the_same_job_from_an_aggregator():
    """The rule is about two ids from ONE ATS, not about the watchlist row
    refusing to join anything."""
    ats = mk("Vacation Student - Civil", "Aurecon", "Sydney NSW",
             "watchlist:aurecon:REQ-1001")
    email = mk("Vacation Student - Civil", "Aurecon", "Sydney NSW", "prosple:99")
    assert is_same_job(ats, email, THRESHOLD)


def test_location_formatting_differences_do_not_fork_the_row():
    """The exact failure a location-in-the-hash key would produce."""
    variants = [
        mk("Engineering Intern", "Arup", "Australia, New South Wales, Sydney", "adzuna:1"),
        mk("Engineering Intern", "Arup", "Sydney CBD, Inner West & Eastern Suburbs", "seek:2"),
        mk("Engineering Intern", "Arup", "Sydney NSW 2000", "indeed:3"),
    ]
    survivors, _ = collapse_intra_run(variants, THRESHOLD)
    assert len(survivors) == 1
    assert survivors[0].all_source_set == {"adzuna", "seek", "indeed"}


# --- stage 0: intra-run ----------------------------------------------------

def test_intra_run_collapse_by_native_id():
    """One run fires several queries; the same job returns on more than one."""
    jobs = [
        mk("Engineering Intern", "Arup", "Sydney", "adzuna:1"),
        mk("Engineering Intern", "Arup", "Sydney", "adzuna:1"),
        mk("Engineering Intern", "Arup", "Sydney", "adzuna:1"),
    ]
    survivors, stats = collapse_intra_run(jobs, THRESHOLD)
    assert len(survivors) == 1
    assert stats.intra_run_exact == 2
    assert stats.incoming == 3


def test_intra_run_keeps_genuinely_different_jobs():
    jobs = [
        mk("Engineering Intern", "Arup", "Sydney", "adzuna:1"),
        mk("Structural Drafter", "Aurecon", "Melbourne", "adzuna:2"),
        mk("Workshop Assistant", "Cochlear", "Macquarie Park", "adzuna:3"),
    ]
    survivors, stats = collapse_intra_run(jobs, THRESHOLD)
    assert len(survivors) == 3
    assert stats.intra_run_collapsed == 0


# --- stages 1-2: against the store ----------------------------------------

def test_exact_match_updates_rather_than_inserts():
    existing = [mk("Engineering Intern", "Arup", "Sydney", "adzuna:1")]
    incoming = [mk("Engineering Intern", "Arup", "Sydney", "adzuna:1")]
    result = reconcile(incoming, existing, threshold=THRESHOLD)
    assert result.to_insert == []
    assert len(result.to_update) == 1
    assert result.stats.exact_matches == 1
    assert result.stats.new == 0


def test_second_run_finds_nothing_new():
    """The core idempotency proof."""
    first = [
        mk("Engineering Intern", "Arup", "Sydney", "adzuna:1"),
        mk("Workshop Assistant", "Cochlear", "Macquarie Park", "adzuna:2"),
    ]
    run1 = reconcile(first, [], threshold=THRESHOLD)
    assert run1.stats.new == 2

    stored = run1.to_insert
    run2 = reconcile(
        [mk(j.title, j.company, j.location, list(j.source_id_set)[0]) for j in first],
        stored,
        threshold=THRESHOLD,
    )
    assert run2.stats.new == 0
    assert run2.to_insert == []
    assert len(run2.to_update) == 2


def test_cross_source_match_preserves_the_original_id_and_first_seen():
    existing = [mk("Engineering Intern", "Arup", "Sydney", "adzuna:1",
                   first_seen=date(2026, 7, 1))]
    original_id = existing[0].id
    incoming = [mk("Engineering Internship", "Arup Group", "Sydney NSW", "seek:77",
                   first_seen=date(2026, 8, 11))]

    result = reconcile(incoming, existing, threshold=THRESHOLD)
    assert result.to_insert == []
    assert result.stats.fuzzy_matches == 1

    merged = result.to_update[0]
    assert merged.id == original_id
    assert merged.first_seen == date(2026, 7, 1)
    assert merged.source == "adzuna"                      # first seen wins
    assert merged.source_id_set == {"adzuna:1", "seek:77"}
    assert merged.all_source_set == {"adzuna", "seek"}


def test_two_incoming_records_never_double_claim_one_stored_row():
    existing = [mk("Engineering Intern", "Arup", "Sydney", "adzuna:1")]
    incoming = [
        mk("Engineering Intern", "Arup", "Sydney", "seek:2"),
        mk("Engineering Internship", "Arup", "Sydney", "indeed:3"),
    ]
    result = reconcile(incoming, existing, threshold=THRESHOLD)
    assert result.to_insert == []
    assert len(result.to_update) == 1, "both should fold onto the same stored row"
    assert result.to_update[0].all_source_set == {"adzuna", "seek", "indeed"}


def test_new_job_is_inserted_with_its_own_id():
    existing = [mk("Engineering Intern", "Arup", "Sydney", "adzuna:1")]
    incoming = [mk("Robotics Intern", "Cochlear", "Macquarie Park", "adzuna:2")]
    result = reconcile(incoming, existing, threshold=THRESHOLD)
    assert len(result.to_insert) == 1
    assert result.to_insert[0].id != existing[0].id
    assert result.stats.new == 1


def test_missing_company_falls_back_to_exact_id_matching_only():
    existing = [mk("Engineering Intern", "", "Sydney", "adzuna:1")]
    incoming = [mk("Engineering Intern", "", "Sydney", "seek:2")]
    result = reconcile(incoming, existing, threshold=THRESHOLD)
    # No company to block on, so these stay separate rather than being
    # collapsed on title alone.
    assert len(result.to_insert) == 1


def test_merge_prefers_the_longer_description_and_any_closing_date():
    existing = [mk("Engineering Intern", "Arup", "Sydney", "adzuna:1")]
    existing[0].description = "short snippet…"
    existing[0].description_is_complete = False

    fresh = mk("Engineering Intern", "Arup", "Sydney", "gradconnection:9")
    fresh.description = "A much longer, complete description with eligibility details."
    fresh.description_is_complete = True
    fresh.closing_date = date(2026, 9, 1)

    result = reconcile([fresh], existing, threshold=THRESHOLD)
    merged = result.to_update[0]
    assert merged.description_is_complete is True
    assert merged.closing_date == date(2026, 9, 1)


def test_a_longer_teaser_never_displaces_a_complete_description():
    """Completeness outranks length. A watchlist row carries the full ad; an
    alert email carries a teaser that can easily be longer, and merging on
    length alone threw away the full text AND cleared
    `description_is_complete` with it. That flag is the only thing between the
    eligibility classifier and inferring `open` from silence -- the store
    holds 28 of them -- so a lost one silently reverts the row to `unknown`
    at the next reclassification."""
    existing = [mk("Graduate Engineer", "WSP", "Sydney", "watchlist:1")]
    existing[0].description = "Full ad. Open to all year levels. "
    existing[0].description_is_complete = True

    fresh = mk("Graduate Engineer", "WSP", "Sydney", "prosple:9")
    fresh.description = "Teaser! " * 60          # far longer, still a teaser
    fresh.description_is_complete = False

    merged = reconcile([fresh], existing, threshold=THRESHOLD).to_update[0]
    assert merged.description_is_complete is True
    assert merged.description.startswith("Full ad.")


def test_a_complete_description_still_replaces_an_incomplete_one():
    """The rule is completeness first, THEN length -- not "never replace"."""
    existing = [mk("Graduate Engineer", "WSP", "Sydney", "prosple:9")]
    existing[0].description = "Teaser! " * 60
    existing[0].description_is_complete = False

    fresh = mk("Graduate Engineer", "WSP", "Sydney", "watchlist:1")
    fresh.description = "Short but complete."
    fresh.description_is_complete = True

    merged = reconcile([fresh], existing, threshold=THRESHOLD).to_update[0]
    assert merged.description == "Short but complete."
    assert merged.description_is_complete is True


# --- post-migration duplicate detection ------------------------------------

def test_find_duplicate_pairs_keeps_the_older_row():
    from src.dedupe import find_duplicate_pairs

    older = mk("Engineering Intern", "Arup", "Sydney", "adzuna:1",
               first_seen=date(2026, 7, 1))
    newer = mk("Engineering Internship", "Arup Group", "Sydney", "seek:2",
               first_seen=date(2026, 8, 1))
    pairs = find_duplicate_pairs([newer, older], THRESHOLD)
    assert len(pairs) == 1
    keep, drop = pairs[0]
    assert keep.id == older.id
    assert drop.id == newer.id


def test_find_duplicate_pairs_returns_nothing_for_distinct_rows():
    from src.dedupe import find_duplicate_pairs

    rows = [
        mk("Engineering Intern", "Arup", "Sydney", "adzuna:1"),
        mk("Workshop Assistant", "Cochlear", "Macquarie Park", "adzuna:2"),
        mk("Structural Drafter", "Aurecon", "Melbourne", "adzuna:3"),
    ]
    assert find_duplicate_pairs(rows, THRESHOLD) == []


class TestSalaryProvenance:
    """docs/plan.md s5/s8.2: never rank a predicted figure as if the employer had
    published it. Adzuna predicts; an alert email quotes. Merge order must not
    decide which number survives -- and Adzuna is always fetched first.
    """

    def _pair(self):
        estimated = Job(
            company_norm="aecom", title_norm="summer intern acoustics",
            source_ids="adzuna:1", all_sources="adzuna", source="adzuna",
            location_bucket="sydney_metro",
            salary_min=58000, salary_max=72000, salary_is_estimated=True,
        )
        stated = Job(
            company_norm="aecom", title_norm="summer intern acoustics",
            source_ids="gradconnection:h1", all_sources="gradconnection",
            source="gradconnection", location_bucket="sydney_metro",
            salary_min=60000, salary_max=70000, salary_is_estimated=False,
        )
        return estimated, stated

    def test_stated_replaces_estimated(self):
        estimated, stated = self._pair()
        merged, _ = collapse_intra_run([estimated, stated], 0.85)
        assert len(merged) == 1
        assert merged[0].salary_is_estimated is False
        assert (merged[0].salary_min, merged[0].salary_max) == (60000, 70000)

    def test_estimated_never_replaces_stated(self):
        estimated, stated = self._pair()
        merged, _ = collapse_intra_run([stated, estimated], 0.85)
        assert len(merged) == 1
        assert merged[0].salary_is_estimated is False
        assert (merged[0].salary_min, merged[0].salary_max) == (60000, 70000)

    def test_a_stored_stated_salary_survives_an_adzuna_refetch(self):
        estimated, stated = self._pair()
        result = reconcile([estimated], [stated], threshold=0.85)
        assert len(result.to_update) == 1
        assert result.to_update[0].salary_is_estimated is False
        assert result.to_update[0].salary_min == 60000

    def test_a_like_for_like_refresh_still_updates(self):
        old = Job(company_norm="aecom", title_norm="intern", source_ids="adzuna:1",
                  all_sources="adzuna", location_bucket="sydney_metro",
                  salary_min=50000, salary_is_estimated=True)
        fresh = Job(company_norm="aecom", title_norm="intern", source_ids="adzuna:1",
                    all_sources="adzuna", location_bucket="sydney_metro",
                    salary_min=55000, salary_is_estimated=True)
        result = reconcile([fresh], [old], threshold=0.85)
        assert result.to_update[0].salary_min == 55000

    def test_a_source_with_no_salary_does_not_erase_one(self):
        estimated, stated = self._pair()
        stated.salary_min = stated.salary_max = None
        merged, _ = collapse_intra_run([estimated, stated], 0.85)
        assert merged[0].salary_min == 58000


def test_ids_that_point_at_two_stored_rows_land_on_the_older_one():
    """A listing that has merged across sources carries several ids, and
    they can match DIFFERENT stored rows. Which one won used to depend on the
    order a set yielded its ids in -- that is, on Python's per-process hash
    seed -- so two runs over the same data stored different rows."""
    for attempt in range(20):
        older = mk("Engineering Intern", "Arup", "Sydney", "adzuna:1",
                   first_seen=date(2026, 7, 1))
        newer = mk("Engineering Intern (Sydney)", "Arup Group", "Sydney", "seek:2",
                   first_seen=date(2026, 8, 1))
        # Enough ids on the newer row that set order would favour each side
        # some of the time.
        newer.source_ids = ",".join(["seek:2"] + [f"linkedin:{attempt}{n}" for n in range(6)])
        fresh = mk("Engineering Intern", "Arup", "Sydney", "adzuna:1",
                   first_seen=date(2026, 9, 1))
        fresh.source_ids = f"adzuna:1,{newer.source_ids}"

        result = reconcile([fresh], [newer, older], threshold=THRESHOLD)

        assert [j.id for j in result.to_update] == [older.id]
        assert result.to_insert == []


def test_one_program_under_two_company_names_and_its_acronym_is_one_row():
    # Issue #5, the digest of 12 December: the same AGL internship three times.
    rows = [
        mk("IWE - Engineering Intern", "AGL", "Sydney NSW", "linkedin:1"),
        mk("IWE - Engineering Intern", "AGL Energy", "Sydney", "seek:2"),
        mk("Industrial Work Experience - Engineering Internship",
           "AGL Energy Limited", "Sydney NSW", "prosple:3"),
    ]
    kept, _stats = collapse_intra_run(rows, THRESHOLD)
    assert len(kept) == 1
    assert kept[0].source_id_set == {"linkedin:1", "seek:2", "prosple:3"}


def test_one_airbus_internship_from_two_sources_is_one_row():
    # Issue #5, the new-listings email of 18 December. Adzuna's area array
    # files Richmond under Hawkesbury, which is Sydney; LinkedIn says
    # "Richmond, NSW", which used to fall through to regional NSW.
    adzuna = mk("Engineering Intern", "Airbus Group Australia Pacific",
                "Sydney, Hawkesbury, Richmond", "adzuna:6005680119")
    linkedin = mk("Engineering Intern", "Airbus", "Richmond, NSW", "linkedin:4502790117")
    assert adzuna.location_bucket == linkedin.location_bucket == "sydney_metro"
    assert is_same_job(adzuna, linkedin, THRESHOLD)
