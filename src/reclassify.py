"""Re-run the classifiers over rows that are already stored.

The classifiers only ever ran on rows an ingest inserted or updated, so a rule
change reached the ~400 listings a run happens to touch and none of the other
2,600. `Store.backfill_*` does not cover it -- those key on EMPTY evidence,
which is "never classified", not "classified by older rules" -- and
`migrate_norms` covers normalisation only.

Whether to re-run is decided by a fingerprint of everything a verdict depends
on: a RULES_VERSION constant per classifier module (bumped when the code's
rules change meaning) AND the config subtrees the classifiers read. The config
half is not optional. Retuning is meant to need no code change, only an
edit to config.yaml, so a lexicon edit there has to trigger this too, and a
bare version constant would miss it.

The transition table this returns is the before/after measurement for any
rule change: run it against a COPY of the store (--db) and read every flip.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field

from src import eligibility, relevance, relocation, rolelevel

META_KEY = "classify_fingerprint"

#: Config subtrees read by any classifier. `watchlist` and `brokers` because
#: relevance answers by employer; `profile` because eligibility's year maths
#: reads the graduation year.
_CONFIG_SUBTREES = (
    "eligibility", "relevance", "role_level", "relocation", "watchlist",
    "brokers", "profile", "keywords.discipline", "keywords.domain_bonus",
)

#: The columns a reclassification may write. Nothing else -- not `last_seen`,
#: which aging is keyed on, and not the user's columns.
CLASSIFICATION_COLUMNS = (
    "eligibility_verdict", "eligibility_confidence", "eligibility_evidence",
    "role_level", "role_level_evidence",
    "relevance", "relevance_evidence",
    "relocation_support", "relocation_evidence",
)


def classify_fingerprint(config) -> str:
    payload = {
        "rules": {
            module.__name__: module.RULES_VERSION
            for module in (eligibility, rolelevel, relevance, relocation)
        },
        "config": {path: config.get(path, None) for path in _CONFIG_SUBTREES},
    }
    blob = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass
class Classifiers:
    """The four classifiers, built once and applied together.

    run_ingest's per-row loop and the store-wide pass both go through
    `apply`, so a fifth classifier cannot be added to one and not the other.
    """

    eligibility: eligibility.EligibilityClassifier
    role: rolelevel.RoleLevelClassifier
    relevance: relevance.RelevanceClassifier
    relocation: relocation.RelocationClassifier

    @classmethod
    def from_config(cls, config) -> "Classifiers":
        return cls(
            eligibility.EligibilityClassifier(config),
            rolelevel.RoleLevelClassifier(config),
            relevance.RelevanceClassifier(config),
            relocation.RelocationClassifier(config),
        )

    def apply(self, job) -> None:
        verdict = eligibility.classify_job(job, self.eligibility)
        job.eligibility_verdict = verdict.verdict
        job.eligibility_confidence = verdict.confidence
        job.eligibility_evidence = verdict.evidence
        # Separate question from the year level: is this a student role at
        # all? See src/rolelevel.py.
        role = rolelevel.classify_job(job, self.role)
        job.role_level = role.level
        job.role_level_evidence = role.evidence
        # Third gate: is it engineering? See src/relevance.py.
        rel = relevance.classify_job(job, self.relevance)
        job.relevance = rel.level
        job.relevance_evidence = rel.evidence
        # Not a gate: nothing is filtered on this. It only tells scoring
        # whether an out-of-Sydney role is affordable. See src/score.py.
        move = relocation.classify_job(job, self.relocation)
        job.relocation_support = move.level
        job.relocation_evidence = move.evidence


@dataclass
class ReclassifyResult:
    rows: int = 0
    changed: int = 0
    #: (column, old, new) -> count, for the three gates and relocation.
    transitions: Counter = field(default_factory=Counter)
    surfaced_before: int = 0
    surfaced_after: int = 0
    #: (title, company, "gained"|"lost") for every row whose surfaced state
    #: flipped -- the list a rule change has to be judged on.
    flips: list = field(default_factory=list)


_VERDICT_COLUMNS = ("eligibility_verdict", "role_level", "relevance",
                    "relocation_support")


def reclassify_store(store, classifiers: Classifiers) -> ReclassifyResult:
    from src.surfacing import is_surfaced

    result = ReclassifyResult()
    updates = []
    for job in store.all_jobs():
        result.rows += 1
        before = {c: getattr(job, c) for c in CLASSIFICATION_COLUMNS}
        was_surfaced = is_surfaced(job)
        classifiers.apply(job)
        now_surfaced = is_surfaced(job)
        result.surfaced_before += was_surfaced
        result.surfaced_after += now_surfaced
        after = {c: getattr(job, c) for c in CLASSIFICATION_COLUMNS}
        if after == before:
            continue
        result.changed += 1
        for column in _VERDICT_COLUMNS:
            if before[column] != after[column]:
                result.transitions[(column, before[column], after[column])] += 1
        if was_surfaced != now_surfaced:
            result.flips.append(
                (job.title, job.company, "gained" if now_surfaced else "lost")
            )
        updates.append((job.id, after))
    store.update_classification(updates)
    return result


def reclassify_if_stale(store, config, *, force: bool = False):
    """Run the store-wide pass when the rules or their config have changed.

    Returns the result, or None when the stored fingerprint already matches.
    """
    fingerprint = classify_fingerprint(config)
    if not force and store.get_meta(META_KEY) == fingerprint:
        return None
    result = reclassify_store(store, Classifiers.from_config(config))
    store.set_meta(META_KEY, fingerprint)
    return result
