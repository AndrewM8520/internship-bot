# Email fixtures

One directory per source. Two kinds of file, and the difference matters:

| Name | Origin | Trust |
|---|---|---|
| `00000123.eml` | Real mail, captured by `tools/capture_mail.py`. Named by IMAP UID. | Authoritative. |
| `synthetic-*.eml` | **Reconstructed by hand**, not real mail. | Provisional. |

A `not-alerts/` subdirectory holds mail that shares the label but must parse to
**zero** listings. Getting that split right is load-bearing for Prosple, where
the sender and subject say nothing about whether a message has jobs in it:
`marketing-dream-role.eml` sat under `not-alerts/` for two days while
containing ten. Check the body, not the envelope, before filing one.

A synthetic fixture proves the parser handles the template *shape* it was
written against. It cannot prove that shape matches what the sender actually
sends — only a real capture does that. So a parser validated solely against a
synthetic fixture is unverified, no matter how green the tests are.

Capture real ones as soon as credentials allow:

```bash
./venv/bin/python tools/capture_mail.py --list
./venv/bin/python tools/capture_mail.py --label src/gradconnection --limit 10
```

They drop straight in: `tests/test_parsers_gradconnection.py` globs the whole
directory and applies its invariant tests to every `.eml` it finds. Once real
fixtures are present and the invariants hold against them, delete the
synthetic file — it has served its purpose and keeping it around invites
tuning the parser to fit a fiction.

## Redaction

`capture_mail.py` redacts before writing and verifies its own output: the
inbox address, delivery headers and per-send tracking tokens all go. Click
wrapper *shape* is preserved so fixtures still exercise
`src/parsers/links.py`.

Before committing a new capture, eyeball it and run:

```bash
./venv/bin/python -m pytest tests/test_redact.py -q   # checks every fixture
```
