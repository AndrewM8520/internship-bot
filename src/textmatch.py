"""One word-boundary matcher, shared by everything that reads a lexicon.

"Word boundaries in the keyword lexicons are load-bearing" is this project's
oldest recurring bug: "housing" matched inside "Automated Warehousing",
`\\bhr\\b` matched "8 hr shifts", and the hint "e." matched `au.prospl(e.)com`.
Each time, the cause was a module compiling a lexicon with its own copy of the
matching code.

The same split had opened between two readers of the SAME config terms:
src/score.py wrapped them in boundaries, src/relevance.py compiled them as bare
substrings -- so "cad" matched *Academic* and *Arcade*, "fea" matched
*Feasibility*, and off-discipline rows walked through the third gate. Sharing
the term list was never enough; the matcher has to be shared too.

`\\b` is deliberately not used. The terms are user-supplied and may begin or end
with a non-word character ("r&d", "3d printing"), where `\\b` asserts the
opposite of what is wanted. `(?<!\\w)` / `(?!\\w)` say "not glued to a word
character" whatever the term happens to start with.
"""

from __future__ import annotations

import re


def word_pattern(term: str) -> str:
    """Regex source matching `term` only as a whole word.

    Returned as a string rather than a compiled pattern because the callers
    compile whole lexicons in one pass, with their own flags.
    """
    return rf"(?<!\w){re.escape(term)}(?!\w)"


def word_present(term: str, text: str) -> bool:
    """Whether `term` appears in `text` as a whole word, case-insensitively."""
    return re.search(word_pattern(term), text or "", re.IGNORECASE) is not None


def first_match(patterns, text: str) -> str | None:
    """The text matched by the first of `patterns` to hit, or None.

    Order is the caller's: every classifier lists its patterns most-specific
    first, and the match itself is kept as the evidence shown beside the
    verdict.
    """
    for pattern in patterns:
        found = pattern.search(text or "")
        if found:
            return found.group(0)
    return None
