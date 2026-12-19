"""Config loading: config.yaml for tunables, .env for secrets."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"
DATA_DIR = PROJECT_ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
MAIL_DIR = DATA_DIR / "mail"
WATCHLIST_DIR = DATA_DIR / "watchlist"
#: Full listing pages (src/ingest/details.py), one file per listing.
DETAILS_DIR = DATA_DIR / "details"
#: His own mark emails, cached before parsing like every other fetch.
MARKS_DIR = DATA_DIR / "marks"
DB_PATH = DATA_DIR / "jobs.db"

#: Echoed in MissingSecret and in .env.example. (An earlier comment here
#: credited a tools/init_env.py that does not exist and never did.)
ENV_KEYS = (
    ("ADZUNA_APP_ID", "Adzuna application id"),
    ("ADZUNA_APP_KEY", "Adzuna application key"),
    ("GMAIL_ADDRESS", "the Gmail address of the bot's own alert inbox"),
    ("GMAIL_APP_PASSWORD", "16-char app password, NOT the account password"),
    ("SHEET_ID", "Google Sheet id from its URL (Phase 3)"),
    ("GOOGLE_SHEETS_CREDENTIALS", "./service-account.json (Phase 3)"),
)


class MissingSecret(RuntimeError):
    """A required credential is absent from the environment."""


class Config:
    """Dotted-path read access over config.yaml, plus env-backed secrets."""

    def __init__(self, data: dict[str, Any]):
        self._data = data

    def get(self, path: str, default: Any = None) -> Any:
        node: Any = self._data
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def require(self, path: str) -> Any:
        sentinel = object()
        value = self.get(path, sentinel)
        if value is sentinel:
            raise KeyError(f"config.yaml is missing required key: {path}")
        return value

    @property
    def raw(self) -> dict[str, Any]:
        return self._data

    @staticmethod
    def secret(name: str, *, required: bool = True) -> str | None:
        value = os.environ.get(name)
        if required and not value:
            listing = "\n".join(
                f"  {key + '=...':<34}# {why}" for key, why in ENV_KEYS
            )
            raise MissingSecret(
                f"{name} is not set. Create a .env file in {PROJECT_ROOT} "
                f"containing:\n{listing}\n\n"
                "  cp .env.example .env   then fill it in. Never commit it."
            )
        return value


def load_config(path: Path | None = None) -> Config:
    load_dotenv(PROJECT_ROOT / ".env")
    config_path = path or DEFAULT_CONFIG_PATH
    with open(config_path, "r", encoding="utf-8") as fh:
        return Config(yaml.safe_load(fh))


def ensure_data_dirs() -> None:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    MARKS_DIR.mkdir(parents=True, exist_ok=True)
