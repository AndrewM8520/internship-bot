"""Email parser registry.

One module per source. A source with no registered parser is never fetched --
src/ingest/gmail.py filters config's label list against `known_sources()` --
so adding a source is: write the module, add its name to `_MODULES`, add the
label to config.yaml.

The registry resolves modules lazily. Importing `src.parsers.links` must not
drag in every sender's parser; the link layer is the piece with the widest
reuse and it stays free of that coupling.
"""

from __future__ import annotations

import importlib
from datetime import date
from email.message import Message
from typing import Callable

from src.models import Job

#: source name -> module under src.parsers
_MODULES: dict[str, str] = {
    "gradconnection": "src.parsers.gradconnection",
    "seek": "src.parsers.seek",
    "linkedin": "src.parsers.linkedin",
    "prosple": "src.parsers.prosple",
    "indeed": "src.parsers.indeed",
    # Forwarded from his uni mailbox by an Outlook rule (2026-09-25).
    "macquarie": "src.parsers.macquarie",
    # glassdoor is deliberately absent: as at 2026-08-14 the label holds one
    # marketing email and no alert. Registering a source early fetches mail
    # nothing can read and fills the run report with phantom "0 listings" rows.
}


def get_parser(source: str) -> Callable[[Message, date], list[Job]] | None:
    module_name = _MODULES.get(source)
    if module_name is None:
        return None
    return importlib.import_module(module_name).parse


def parse_message(source: str, msg: Message, today: date) -> list[Job]:
    """Parse one message. Unknown source -> no listings, not an error."""
    parser = get_parser(source)
    return parser(msg, today) if parser else []


def known_sources() -> frozenset[str]:
    return frozenset(_MODULES)
