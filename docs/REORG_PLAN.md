# Project organization: review and plan (2026-11-30, newsman 0.1.0)

## Current state: what works

- Clear pipeline split: `access/` (backends) → `storage/` (emails.db) → `summaries/` (stories)
  → `webserver.py`. Two separate DBs keep raw data apart from derived data.
- The backend interface is small and genuinely pluggable.
- The test suite is good (stdlib only, no network, 290+ tests), and env-var DB overrides make
  temp-copy experiments easy.

## Problems, ranked

| # | Problem | Why it matters |
|---|---------|----------------|
| 1 | **Secrets next to test data, not ignored.** `misc/` holds `client3_secret.json`, `token.json` and `old.token.json`, and isn't in `.gitignore`. It also holds `misc/ground_truth/`, which `TestGroundTruth` needs. | One `git add .` publishes OAuth secrets. Tests depend on a directory that must never be committed. |
| 2 | **Untracked code.** `tools/` (smoke test, eval harness), `docs/` and this session's work aren't committed. CLAUDE.md documents `tools/smoke_web.py`, which a fresh clone doesn't have. | Lost work, docs that don't match the repo. |
| 3 | **`query_account.py` does six jobs** (~650 lines): config loading, logging setup, MIME parsing for both backends, the sanitize→scan→store step, the `AccountQuery` facade, and a 9-subcommand CLI. | Hard to navigate. Every import pulls in the Google API client (~1.6s of the 2.4s import time) even for IMAP-only or summarize-only use. |
| 4 | **Inverted dependency.** `summaries/extract.py`, `summaries/query.py`, `summarize.py` and `webserver.py` import `load_config`/`setup_logging` from `query_account` (the IMAP CLI). | The summarizer depends on the email-fetching CLI. You can't use one without the other. |
| 5 | **`storage/` mixes code and data**: Python modules next to `emails.db`, `summaries.db`, backups and 97 MB of `raw_eml/`. | Backups and archives grow inside a source package. Hard to point at another data directory as a whole. |
| 6 | **No package and no single entry point.** There are 3 top-level scripts, each with its own argparse. `tools/*.py` patch `sys.path`. Everything must run from the repo root. | Inconsistent CLI conventions (`-n` means count in one script and limit in another). Not installable. |
| 7 | **Loose artifacts**: `venv/` (WSL) and `venv-win/` both in the tree, `output/` (pickles/eml from `pickle`), `logs/newsletter.log` (old name), `__pycache__/` at the root, `.claude/20261012_history.log`. | Noise. Two venvs drift apart. |
| 8 | **Prompts buried in code.** Extraction and count prompts and JSON schemas sit inline in `summaries/extract.py`. | The quality loop (see `QUALITY_EVAL_RESULTS_*.md`) iterates on prompts. They should be versioned, diffable and recorded per story (`stories.model` exists, but there's no prompt version). |
| 9 | **One big test file.** `tests/test_newsletter.py` (758 lines) covers parsers, sanitizer, scanner, DB and CLI. | Hard to find things. Doesn't mirror the code. |
| 10 | **No lint, formatting or CI.** | Style drift; tests only run when someone remembers. |

## Target layout

```
newsman/                      # importable package
  __init__.py                 # __version__ (replaces top-level version.py)
  config.py                   # load_config, setup_logging, data paths, NEWSMAN_* env overrides
  ingest/
    backends/imap.py, oauth.py
    parse.py                  # MIME/Gmail-dict -> Email (from query_account)
    sanitize.py               # HTML -> structured text
    injection.py              # PromptInjectionScanner (split out of sanitizer)
    pipeline.py               # AccountQuery, ingest(), process_and_store, archive_eml
  store/
    models.py, emails.py      # DatabaseManager (storage/database.py)
  stories/
    models.py, db.py, extract.py, query.py
    prompts/extract_v1.md, count_v1.md   # + PROMPT_VERSION stored per story
  web/
    app.py, templates/index.html
  cli.py                      # single `newsman` entry point (subcommands below)
tools/                        # dev-only: smoke_web.py, eval_quality.py, eval_rubric.md
tests/                        # mirrors newsman/; fixtures/ground_truth/ moved from misc/
docs/
data/                         # runtime, gitignored: emails.db, summaries.db, raw_eml/,
                              #   backups/, logs/, exports/, eval/
```

One CLI: `newsman account labels|list|eml`, `newsman ingest`, `newsman extract`, `newsman query`,
`newsman stats`, `newsman web`, `newsman eval`. It's installed by `pip install -e .` through
`[project.scripts]` in `pyproject.toml`, which already exists for versioning.

## Migration plan (each phase ends with the full test suite green, and is committable on its own)

**Phase 0: hygiene (no code moves; do this first, about 30 min)**
1. `.gitignore`: add `misc/`, `venv*/`, `output/`, `__pycache__/`, `.claude/*.log`.
2. Move `misc/ground_truth/` → `tests/fixtures/ground_truth/` and update `TestGroundTruth`.
   Check the two `.eml` files are safe to commit first: they're real newsletters sent to the
   aggregator inbox, so the recipient address appears in the headers and footers. Redact it or
   keep the folder ignored.
3. Move the OAuth secrets to `secrets/` (ignored) or `~/.config/newsman/`, and fix
   `util_create_token.py`'s cwd assumption.
4. Commit `tools/` and `docs/`. Delete `logs/newsletter.log`, the stale pickles in `output/` and
   `venv-win/` (or document why both venvs exist).

**Phase 1: fix the dependency direction (small, high value)**
- Create `config.py` with `load_config`, `setup_logging`, `parse_duration` and the DB/data
  paths. `query_account`, `summaries/*`, `summarize.py` and `webserver.py` import from it.
  `query_account` re-exports the old names for one release.
- Import `access.oauth` lazily inside `AccountQuery.__init__`. IMAP, summarize and web then stop
  paying for the Google client imports (~1.6s).

**Phase 2: split `query_account.py`**
- Move parsers → `ingest/parse.py`, `process_and_store`/`AccountQuery` → `ingest/pipeline.py`,
  and leave argparse in the CLI.
- Split `PromptInjectionScanner` out of `sanitizer.py`.
- Split `tests/test_newsletter.py` the same way.

**Phase 3: package and single CLI**
- Move modules under `newsman/` with `git mv`, which keeps history.
- Keep `query_account.py`, `summarize.py` and `webserver.py` as 3-line shims that call
  `newsman.cli` for one minor release, so existing commands, cron jobs and CLAUDE.md keep working.
- Align flag names (`-n/--limit` everywhere, `--since` everywhere).

**Phase 4: data directory**
- Make `data/` the default via `config.py`, with a one-time move from `storage/*.db` and
  `storage/raw_eml`. Keep honoring `NEWSMAN_EMAILS_DB`/`NEWSMAN_SUMMARIES_DB`, and add
  `NEWSMAN_DATA_DIR`.
- Put backups in `data/backups/` and add a `newsman backup` command, replacing the manual
  `cp …bak-YYYYMMDD`.

**Phase 5: prompts and quality loop**
- Move the prompts to `stories/prompts/*.md` and store a `prompt_version` column with each story.
- `newsman eval` wraps `tools/eval_quality.py`, so prompt changes are compared against the fixed
  baseline sample in `eval/2026-11-30/`.

**Phase 6: tooling**
- `ruff` (lint and format) configured in `pyproject.toml`, with a pre-commit hook.
- A GitHub Action that runs `python -m unittest discover -s tests` on push.
- Bump the version per `CHANGELOG.md`: Phases 0–2 are 0.2.0, the package/CLI move in Phase 3 is
  0.3.0, and later phases are minor bumps.

## Not recommended (yet)

- **An ORM or migration framework.** Two small SQLite schemas with self-migrating `init_db()`
  are fine at this size.
- **Switching to pytest.** The stdlib suite works and has no dependencies. Revisit only if
  fixtures get painful.
- **Async IMAP.** Ingest time is Gmail latency (~1–1.5s per label), not CPU. A cheaper win is a
  single `[Gmail]/All Mail` search with `X-GM-LABELS`, instead of one SELECT per label.
