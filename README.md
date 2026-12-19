# internship-bot

Collects engineering internship listings from the Adzuna API, job-alert emails
and employer careers pages, filters out the ones a first-year student cannot
apply for, and emails me what is left.

<!-- TODO: full README (phase 5 of the cleanup) -->

## Getting started

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements-dev.txt   # runtime + pytest and ruff
cp .env.example .env        # then fill it in
./venv/bin/python -m pytest -q
```

The design, every source and every decision, with the measurements behind
them, are in [docs/design-notes.md](docs/design-notes.md). The original plan
is [docs/plan.md](docs/plan.md).
