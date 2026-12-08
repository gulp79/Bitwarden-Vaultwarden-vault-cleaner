# Bitwarden/Vaultwarden Vault Cleaner

[![GitHub release](https://img.shields.io/github/v/release/gulp79/Bitwarden-Vaultwarden-vault-cleaner?include_prereleases)](https://github.com/gulp79/Bitwarden-Vaultwarden-vault-cleaner/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Safe, deterministic, and idempotent deduplication for Bitwarden/Vaultwarden JSON exports. Removes duplicate logins while preserving URIs, notes, and TOTP seeds.



☕ **Enjoying my work?** &nbsp; <a href="https://ko-fi.com/gulp79"><img src="https://ko-fi.com/img/githubbutton_sm.svg" alt="Support me on Ko-fi" height="32" style="vertical-align: middle;" /></a>



Remove duplicate entries from your password vault while preserving all critical information (URIs, notes, TOTP seeds) with guaranteed safety and explainability.

## 📸 Screenshots

### GUI Interface

<img width="713" height="522" alt="Screenshot 2026-01-30 083632" src="https://github.com/user-attachments/assets/29a4b32a-e6e1-4be1-b855-901ae5a6a17e" />

*Advanced GUI with tooltips, real-time progress, and extended metrics*
*Also in CLI version with real-time progress, and extended metrics*
---

## Features

- **Conservative**: merges only logins with identical credentials; optional strict URI matching.
- **Deterministic**: the same input always produces the same output.
- **Idempotent**: a second run removes zero items.
- **Zero data loss**: URIs are unioned, notes concatenated, TOTP preserved.
- **Safe by default**: timestamped backup, `0600` output permissions, dry-run mode.
- **Explainable**: optional JSON decision log for every merge.
- **CLI and GUI**: PySide6 desktop interface and scriptable command line.

## Requirements

- Python 3.10+ (CI builds with 3.12)
- Core: Python standard library only
- GUI: `PySide6`
- Tests/benchmark: `pytest`, `hypothesis`, `pytest-cov`, `matplotlib`

## Installation

```bash
git clone https://github.com/gulp79/Bitwarden-Vaultwarden-vault-cleaner.git
cd Bitwarden-Vaultwarden-vault-cleaner

python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate

pip install -r requirements.txt
```

## Quick start

**GUI**

```bash
python vw_cleaner_gui_advanced.py
```

**CLI** (interactive when no input file is given)

```bash
# Conservative defaults
python vw_cleaner_cli.py bitwarden_export.json

# Recommended: require a shared URI before merging
python vw_cleaner_cli.py bitwarden_export.json --merge-policy=strict

# Preview only, with detailed metrics
python vw_cleaner_cli.py bitwarden_export.json --dry-run --summary
```

## Options

| Flag                                         | Description                                              |
| -------------------------------------------- | -------------------------------------------------------- |
| `--merge-policy=lenient\|strict\|empty_only` | URI merge rule (default: `lenient`)                      |
| `--require-shared-uri`                       | Alias for `--merge-policy=strict`                        |
| `--normalize=none\|min\|std\|aggressive`     | Normalization level (default: `min`)                     |
| `--dry-run`                                  | Simulate without writing any file on disk                |
| `--explain`                                  | Write a JSON decision log                                |
| `--summary`                                  | Print extended metrics                                   |
| `--preserve-metadata`                        | Keep `favorite`/`folderId` from merged items             |
| `--compact`                                  | Write compact JSON without indentation (faster on large vaults) |
| `--notes-separator TEXT`                     | Separator used when concatenating notes                  |
| `-o, --output FILE`                          | Cleaned vault path                                       |
| `-d, --deleted FILE`                         | Removed-items path                                       |
| `-l, --log FILE`                             | Text log path                                            |
| `--decision-log FILE`                        | Decision log path (with `--explain`)                     |
| `--quiet`                                    | Only print errors                                        |

Default outputs: `bitwarden_cleaned_YYYYMMDD.json`, `bitwarden_deleted_YYYYMMDD.json`, `merge_log_YYYYMMDD.txt`, and `merge_decisions_YYYYMMDD.json` when `--explain` is used. `--dry-run` writes no files on disk (including no log file).

### Merge policies

| Policy                 | Behavior                                             |
| ---------------------- | ---------------------------------------------------- |
| `lenient` (default)    | Merge if URIs overlap **or** either side has no URIs |
| `strict` (recommended) | Merge only if at least one URI is shared             |
| `empty_only`           | Merge only if at least one side has no URIs          |

### Normalization levels

| Level           | Username           | Password | URI                                                          |
| --------------- | ------------------ | -------- | ------------------------------------------------------------ |
| `none`          | Exact              | Exact    | Exact                                                        |
| `min` (default) | Trim               | Exact    | Trim, lowercase scheme/host, trailing `/` removed            |
| `std`           | + case-insensitive | Exact    | + IDN Punycode, default ports, query sorting, fragment removal |
| `aggressive`    | + special chars    | Exact    | + eTLD+1 reduction (not recommended)                         |

## How it works

1. Reject encrypted or malformed JSON exports before creating any backup or output file.
2. Keep non-login items and logins missing a valid username or password unchanged.
3. Group remaining logins by normalized `(username, password)`.
4. Sort each group by `(revisionDate, creationDate, id)` descending (timezone-aware UTC) to choose a deterministic master.
5. Merge each candidate into the master according to the merge policy (with fixed-point convergence per group for idempotence), blocking auto-merge on conflicting `totp` or `organizationId`:
   - URIs: union, with normalized duplicate detection and `match` mode preservation.
   - Notes: concatenate using the configured separator.
   - TOTP: copy only if the master has none (conflicting TOTP seeds keep items separate).
   - Bitwarden schema fields: preserve `fields`, `passwordHistory`, `collectionIds`, `reprompt`, `login.fido2Credentials`, `login.passwordRevisionDate`, `attachments`, and unknown fields.
   - Metadata: copy `favorite`/`folderId` only with `--preserve-metadata`.
6. Write the cleaned vault, the removed items, and optional logs atomically (`temp` + `os.replace`).

## Safety

- Always work on a **copy** of your vault export.
- Run with `--dry-run` first and inspect the summary.
- Use `--merge-policy=strict` unless you deliberately want lenient behavior.
- Verify the deleted-items file before importing the cleaned vault.
- Delete the deleted-items file after verification: it contains credentials in plain text.
- Keep the automatic `.bak` backup until you have validated the result.

Passwords and usernames are never written to text logs. Output, deleted-items, backup, log, and decision files are created with owner-only permissions (`0600`) on POSIX; on Windows, place files in a private directory since `os.chmod(0600)` does not restrict NTFS ACLs.

## Testing and benchmark

```bash
pytest test_vw_cleaner.py -v
pytest test_vw_cleaner.py -k Property --hypothesis-show-statistics
pytest test_vw_cleaner.py --cov=vw_cleaner_core

python benchmark_vw_cleaner.py
```

## Project structure

| Path                         | Purpose                                     |
| ---------------------------- | ------------------------------------------- |
| `vw_normalization.py`        | Normalization and URI comparison            |
| `vw_cleaner_core.py`         | Core engine, config, stats, decision log    |
| `vw_cleaner_cli.py`          | CLI                                         |
| `vw_cleaner_gui_advanced.py` | PySide6 GUI                                 |
| `test_vw_cleaner.py`         | Unit, property-based, and integration tests |
| `benchmark_vw_cleaner.py`    | Performance benchmark                       |
| `AGENTS.md`                  | Instructions for coding agents              |

## License

MIT. See [LICENSE](LICENSE).

## Disclaimer

This tool modifies vault exports. You are responsible for your data and for verifying the result before importing it. No warranty is provided; use at your own risk.
