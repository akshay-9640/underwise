# Underwise: commercial auto

The commercial auto line of Underwise. It takes a broker submission package (one simulated email with a zip of workbooks, PDFs, scanned forms, MVRs, loss runs and IFTA filings), reads every file, pulls out the facts with their sources, finds what is missing or contradictory, runs a 16-rule underwriting guideline in plain code and shows it all in a signed-in review app.

It was built for a commercial auto case study with a mock guideline. The same idea as the property line applies: the model never decides a rule, picks between sources or invents a value. Outcomes are route, refer or decline recommendations for a human, never approval or pricing.

## How a package is processed

1. **Safe intake (code).** Archives are unpacked in memory with limits on path traversal, symlinks, decompression bombs and nesting depth. Every file is stored by SHA-256, so a duplicate copy of the same archive is ingested once.
2. **Read and classify (code).** Types come from content, not file names: a loss run named `DriverList.xlsx` is still a loss run. Image-only pages go through local OCR (macOS Vision) with row-strip re-reads for noisy tables, cached by file hash. Unreadable pages stay visible as exceptions.
3. **Extract (code).** Label-, header- and layout-driven parsers for the application workbook, vehicle and driver schedules, quote-form checkboxes, loss runs and claims, MVR bundles (current vs historical reports, photographed licences) and IFTA tables (positive-mile rows only). Every value carries its document, page or cell, excerpt, method and confidence.
4. **Reconcile (code).** Drivers are linked by licence and name (OCR-aware) and vehicles by VIN. When sources disagree, every value is kept with its source and the canonical value stays empty. No source is preferred.
5. **Rules (code).** 16 rules from [guideline.v2.json](knight_intake/guideline.v2.json): completeness, territory, prohibited exposures, driver age, CDL years, points, MVR and loss-run freshness, IFTA quarters, prior coverage, fleet-size routing and more. Missing facts refer, conflicts block the declines they affect, and OCR-only or model-only evidence cannot decline on its own.
6. **AI analysis (model).** The model gets an allowlisted, pseudonymized view: aliases instead of names, no DOBs, full licence numbers, FEINs, file names or source excerpts. It returns concerns, inconsistencies and next actions, each citing evidence IDs that code validates, plus a separately labelled industry-context section and a broker follow-up draft that is never sent. Results are cached by input, model and prompt version, with a per-run call budget.
7. **Review and correct.** A reviewer resolves a conflict (say, a driver's date of birth that differs between the schedule and the MVR) with a reason. The fact itself changes, the original observation stays, and the rules rerun as a new run with the old one kept. The full decision trace exports as JSON.

## Security (local prototype)

Sign-in with salted password hashes, three roles, a redacted default view with time-limited source access that requires a reason, Fernet encryption at rest for runs, caches and originals, an HMAC-linked audit log and retention controls. Details and limits in [docs/LOCAL_SECURITY.md](docs/LOCAL_SECURITY.md); production design in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). It is single-user and local: no SSO, KMS or multi-tenancy, and the audit log detects edits by others but is not tamper-proof against whoever holds the key.

## Run it

Python 3.11+. From this folder:

```sh
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e .
.venv/bin/python -m unittest discover -s tests     # offline, no API key
.venv/bin/streamlit run app.py --server.port 8879  # http://127.0.0.1:8879, sign-in required
```

The first start creates `.secrets/` with the encryption key, hashed accounts and a one-time `LOCAL_LOGIN.txt`. Change a password with `.venv/bin/python -m knight_intake.accounts set-password <user>`.

**AI provider.** Any OpenAI SDK host. The recorded demo used Fireworks (`AI_PROVIDER=fireworks`, `FIREWORKS_API_KEY`, `FIREWORKS_MODEL=accounts/fireworks/models/gpt-oss-120b`); OpenAI works with `AI_PROVIDER=openai`. Copy `.env.example` to `.env`. Without a key everything except the AI analysis still runs, and the app says AI is unavailable.

**Rules only**, on a facts JSON: `.venv/bin/python -m knight_intake facts.json --output decision.json`.

## Tests and the sample package

124 tests. The case-study sample package is not redistributed here. Without it, 97 tests run (rules, intake safety, reconciliation, AI adapter, privacy filter, encryption, sign-in, UI sessions) and the 27 that read the sample are skipped. To run them all and use **Load canonical sample package** in the app, place the package in `sample/` (git-ignored):

```
sample/Case Study - Commercial Auto.zip
sample/candidate_materials/Case Study - Commercial Auto (candidate pack)/
sample/reference_text/ocr_cache/
```

Or point `KNIGHT_SAMPLE_DIR` elsewhere. With the package, all 124 pass.

## Limitations

- No live mailbox or deployment; email intake is simulated.
- OCR is macOS-only, and a few rows on the noisiest IFTA scans stay unread (listed as exceptions). Handwriting is untested.
- Date anchors, some guideline wording (for example straight-truck vs box-truck) and reading "EXP. IN YRS" as CDL years are documented assumptions that need underwriter confirmation.
