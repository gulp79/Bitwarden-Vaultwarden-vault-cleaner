# AGENTS.md

Guidance for coding agents working on this repository.

## Project

Python tool that deduplicates Bitwarden/Vaultwarden JSON exports. A CLI and a PySide6 GUI share the same core engine. Core logic uses only the standard library; PySide6 is required only for the GUI.

## Repository map

| Path | Purpose |
|---|---|
| `vw_normalization.py` | Normalization levels, grouping keys, URI comparison helpers |
| `vw_cleaner_core.py` | Config, merge logic, stats, decision log, `clean_vault_advanced()` |
| `vw_cleaner_cli.py` | argparse CLI entry point |
| `vw_cleaner_gui_advanced.py` | PySide6 GUI entry point |
| `test_vw_cleaner.py` | pytest + hypothesis suite |
| `benchmark_vw_cleaner.py` | Performance benchmark |
| `requirements.txt` | Dependencies (core, GUI, test, dev) |
| `.github/workflows/` | PyInstaller/Nuitka builds and tag releases |

Run scripts from the repository root; there is no package or build config.

## Commands

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

python vw_cleaner_cli.py --help
python vw_cleaner_gui_advanced.py

pytest test_vw_cleaner.py -v
pytest test_vw_cleaner.py -k Property --hypothesis-show-statistics
pytest test_vw_cleaner.py --cov=vw_cleaner_core

python benchmark_vw_cleaner.py
black *.py
pylint vw_*.py
mypy vw_*.py
```

## Invariants (do not break)

- **Determinism**: master selection uses `stable_sort_key` ordered by `(revisionDate, creationDate, id)` descending (timezone-aware UTC). Same input must always produce the same output.
- **Idempotence**: running the cleaner on its own output must remove zero items (enforced via per-group fixed-point convergence).
- **Zero data loss**: merge is the union of URIs (preserving `match` modes), `fields`, `passwordHistory`, `collectionIds`, `login.fido2Credentials`, `attachments`, `reprompt` (max), `login.passwordRevisionDate` (newest), and unknown fields; notes are concatenated; TOTP is preserved when the master lacks it; items with conflicting `totp` or `organizationId` are never auto-merged; `favorite`/`folderId` are preserved only with `preserve_all_metadata`.
- **Conservative defaults**: `MergePolicy.LENIENT` and `NormalizationLevel.MIN` (passwords exact, URIs lowercase only scheme/host). Do not change defaults without an explicit request.
- **Untouched items**: non-login items (`type != 1`) and logins missing valid username or password are always kept.
- **Merge policies**: `strict` requires a shared URI and never merges empty-URI items; `lenient` merges when URIs overlap or either side has no URIs; `empty_only` merges only when at least one side has no URI (all respect `totp`/`organizationId` conflict guards).
- **Secrets**: never log or print usernames, passwords, TOTP seeds, or full vault contents.
- **File safety**: validate input (rejecting encrypted/malformed exports) and path collisions before writing; create a timestamped `.bak` before writing; write outputs atomically via temp file + `os.replace`, setting `0600` on POSIX. `--dry-run` writes no files on disk.

## Editing rules

- Keep the core dependency-free; import PySide6 only in the GUI module.
- Use type hints, dataclasses/enums, and docstrings consistent with the existing modules.
- Preserve CLI flag names and behavior; add new options as opt-in flags.
- Add or update tests for any behavior change. Use property-based tests for determinism, idempotence, and no-loss guarantees.
- Never commit real vault exports, `.bak` files, generated `bitwarden_*.json`, or merge logs.
- Write files as UTF-8.
- Update `README.md` and this file when commands, options, or architecture change.

## Definition of done

1. `pytest test_vw_cleaner.py -v` passes.
2. Idempotence still holds (second run removes zero items).
3. No secrets or generated vault data are added.
4. User-facing behavior and documentation are consistent.
