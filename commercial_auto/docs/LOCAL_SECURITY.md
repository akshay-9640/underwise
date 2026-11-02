# Local security: operation, controls and evidence

Verified November 1, 2026 on macOS (Apple silicon), Python 3.12, Streamlit 1.66.1, cryptography 50.0.2. This covers the **local single-user prototype** only. Production design is in [ARCHITECTURE.md](ARCHITECTURE.md).

## Run the secured app

From `commercial_auto/` (the Streamlit settings in `.streamlit/config.toml` apply only when launched from here):

```sh
.venv/bin/streamlit run app.py --server.port 8879
```

Open http://127.0.0.1:8879. The server binds to 127.0.0.1 only.

On first start the app creates `commercial_auto/.secrets/` (folder 0700, files 0600) containing:

- `data.key`: the encryption key. **Back it up separately from the data.** Without it the encrypted data cannot be read.
- `users.json`: three accounts with salted PBKDF2-SHA256 hashes (600,000 rounds): `akshay` (admin), `reviewer` and `viewer`.
- `LOCAL_LOGIN.txt`: the generated passwords, the only plaintext copy. Open it privately, keep it off camera, store the passwords in your password manager, then delete it:

```sh
.venv/bin/python -m knight_intake.accounts remove-bootstrap-copy
```

- `audit-<id>.anchor`: the latest audit sequence and HMAC, kept outside the data folder.

Encrypted run data goes to `commercial_auto/secure_runs/` (both folders are git-ignored). Set `KNIGHT_SECURE_DATA_DIR` for another data folder and `KNIGHT_PRIVATE_DIR` for another key/account folder. Disposable test and demo profiles use these, so they never touch your real accounts.

## Manage accounts

Passwords are typed without echo, must be at least 12 characters, and are stored only as salted hashes. Changes apply at the next sign-in.

```sh
.venv/bin/python -m knight_intake.accounts list
.venv/bin/python -m knight_intake.accounts set-password akshay
.venv/bin/python -m knight_intake.accounts add maria --role reviewer
.venv/bin/python -m knight_intake.accounts set-role maria viewer
.venv/bin/python -m knight_intake.accounts remove maria
```

At least one administrator must remain. Account changes are not yet written to the in-app audit chain (see Limits).

## Controls and how each was verified

| Control | Implementation | Verified by |
|---|---|---|
| Sign-in | PBKDF2-SHA256, 600,000 rounds, per-user salt, constant-time compare, dummy hash for unknown users | unit tests; browser check (wrong and right passwords) |
| Lockout | 5 failures lock an account for 5 minutes (in memory, per server process) | unit test; browser check (correct password refused while locked) |
| Session limits | 15 minutes idle or 1 hour total; checked at the next interaction/rerun, then back to sign-in, audited | headless AppTest with backdated sessions |
| Roles | viewer: redacted review. reviewer: + ingest, source grant, correct, AI refresh, redacted export. admin: + full-trace export, retention. Re-checked on the server for every action. | unit tests; browser checks for viewer, reviewer and admin |
| Redacted default | Aliases, ages, counts and rule results only. No names, identifiers, filenames, scans or OCR text in the page. | browser check of the page HTML before a grant, for viewer, and after a grant ends |
| Source grant | Reason of at least 8 characters; 5 minutes; expiry checked at the next interaction/rerun and audited | browser check (short reason refused); AppTest (expiry) |
| Inline delivery | Scans and exports are embedded data, not Streamlit media URLs | browser check |
| Correction identity | Reviewer name comes from the signed-in account (field disabled); a reason is required | browser check plus a decrypted store check |
| Encryption at rest | Fernet (AES-128-CBC + HMAC-SHA256), with each value bound to its context. Covers originals, sensitive SQLite columns (email metadata including received time, filenames, artifacts, corrections, stage details, audit bodies), OCR cache and AI cache. Plaintext legacy stores are refused. | unit tests, including a scan of every file in a full-sample secure store for names, VINs and the insured name |
| Tamper and key checks | Wrong keys, edited ciphertext and moves between encryption contexts fail closed. Context binding does not prevent all swaps within the same database column. Artifacts are hash-checked on load. | unit tests |
| Audit | Every security event is HMAC-linked to the previous one and encrypted. An anchor outside the data detects deleted entries. Verified on open and before each append. | unit tests; browser run decrypted the chain and found every exercised action |
| Temporary plaintext | Parser and OCR inputs use private temporary folders that are removed on success or error | unit tests (including the full sample) |
| Cache failures | An unreadable OCR cache is regenerated from the original. A mismatched one fails visibly. An unreadable AI cache is ignored. | unit tests |
| AI egress | `pseudonymized-v1` allowlist. Enforced: the client refuses any other profile, raw-document fallback and endpoints that are not HTTPS on the provider's official host. | unit tests on the full sample (the provider request contains none of 300+ sensitive strings); one live Fireworks call checked the same way |
| Citations | The E-id → evidence map is stored encrypted locally and shown only in authorized review. The provider sees aliases and metadata. | unit test; demo capture |
| Exports | Redacted export (reviewer and admin). Full trace only for an admin, with a reason. Both audited. | browser checks |
| Retention | Admin-only preview by age, legal holds, typed `DELETE EXPIRED` plus a reason, re-validated plan; shared caches cleared afterwards. No automatic deletion. | unit test; browser check with a disposable backdated upload |
| Hosting | 127.0.0.1 only, XSRF protection, 50 MB per file and 100 MB per submission, error details hidden | `lsof` showed 127.0.0.1:8880; upload without an XSRF token returned HTTP 403 |

## Limits

- Single user, one machine, one server process. Lockout state resets when the server restarts. There is no multi-tenancy.
- Whoever controls this OS account and `data.key` can read everything and could rewrite the audit chain and its anchor. The audit detects changes made by others, but it is not tamper-proof storage.
- No key rotation tool yet. Losing `data.key` makes the store unreadable.
- Plaintext exists in memory and briefly in private temporary files. Deleted files are unlinked, not forensically erased; SQLite `secure_delete` is on.
- HTTP on loopback, without TLS. Do not expose the port.
- Pseudonymization, not anonymity: dates, states, points, claim amounts and costs still reach the AI provider.
- Account-management commands are not recorded in the audit chain.
- Earlier plaintext work stores and videos (for example `demo/.work/appdata`, `brag-output/work/appdata` and the existing MP4s) are fictional historical artifacts outside this store. They were not retroactively encrypted.
- Nothing here constitutes compliance with any regulation. Obligations need confirming with Knight.

## Test evidence

```sh
cd commercial_auto
.venv/bin/python -m unittest discover -s tests -q
```

