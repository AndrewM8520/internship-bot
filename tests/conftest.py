"""Session-wide guarantee: the test suite never touches the network.

Without this, the suite's behaviour depends on whether `.env` happens to be
populated. `run_ingest.main()` is exercised end-to-end by test_pipeline, and
with real credentials present that call would open an IMAP connection to the
live mailbox and -- worse -- open and WRITE to the real Google Sheet, from a
test whose whole point is to run offline.

Clearing os.environ is not enough on its own, because load_config() calls
load_dotenv(), which would read .env straight back in. So the loader is
neutered for the duration of the session as well.
"""

import os

import pytest

import src.config

#: Every secret that gates an outbound connection.
_NETWORK_SECRETS = (
    "ADZUNA_APP_ID", "ADZUNA_APP_KEY",
    "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD",
    "SHEET_ID", "GOOGLE_SHEETS_CREDENTIALS",
    "DIGEST_TO",
)


@pytest.fixture(autouse=True, scope="session")
def _no_live_credentials():
    saved = {key: os.environ.pop(key, None) for key in _NETWORK_SECRETS}
    original_loader = src.config.load_dotenv
    src.config.load_dotenv = lambda *args, **kwargs: False
    try:
        yield
    finally:
        src.config.load_dotenv = original_loader
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value


@pytest.fixture(autouse=True, scope="session")
def _no_outbound_http():
    """Make the no-network guarantee actually enforced, not merely intended.

    Clearing credentials is enough for Adzuna, Gmail and the sheet, because
    none of them can connect without one. Phase 9's watchlist checker needs no
    credential at all -- it fetches public careers pages -- so the moment it
    was wired into run_ingest.main(), test_pipeline's `--replay` runs started
    making real requests to Boeing and ABB and the suite hung.

    Blocking at the transport adapter catches any future source with the same
    shape, whoever writes it. Tests that need HTTP inject a fake session, so
    nothing legitimate goes through here.
    """
    import requests.adapters

    original = requests.adapters.HTTPAdapter.send

    def blocked(self, request, *args, **kwargs):
        raise RuntimeError(
            f"the test suite tried to reach {request.url!r}. Tests never touch "
            f"the network -- inject a fake session, or pass the flag that "
            f"disables this source."
        )

    requests.adapters.HTTPAdapter.send = blocked
    try:
        yield
    finally:
        requests.adapters.HTTPAdapter.send = original
