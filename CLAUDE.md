# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

A **newsletter ingestion and summarization system**: it ingests newsletter emails, cleans them, stores them in SQLite (`emails.db`), decomposes each into individual **stories** via Claude into a **separate** store (`summaries.db`), and answers natural-language questions over those stories. The email **source is an implementation detail behind a pluggable backend** (`access/`) — Gmail is the current backend, not the point of the project. Treat any specific inbox (Gmail OAuth, IMAP, etc.) as swappable. Early-stage: no lint config or build step yet, but there is a stdlib `unittest` suite under `tests/`.

## Commands

```bash
pip install -r requirements.txt          # install deps (Python 3.10+; code uses list[...] generics)

python util_create_token.py              # one-time OAuth bootstrap -> writes token.json

# --backend (oauth|imap) required for account ops; NOT for file ingest (-f/-p)
python query_account.py --backend imap labels            # list non-default labels/folders
python query_account.py --backend imap list <label> -n 5 # print N recent emails under a label
python query_account.py --backend imap pickle <label>    # dump raw messages to output/*.pkl
# eml = archive RAW .eml to storage/raw_eml/<label>/ (non-destructive; for repeatable experiments)
python query_account.py --backend imap eml --since 90d   # all labels, last 90 days
python query_account.py --backend imap eml <label> -n 5 --out DIR  # one label, cap, custom dir

# ingest = fetch -> sanitize(to clean text) -> scan injection -> store (idempotent). No label = ALL user labels.
python query_account.py --backend imap ingest                    # timespan mode, default last 1 week
python query_account.py --backend imap ingest --since 3d         # last 3 days (units: w/d/h)
python query_account.py --backend imap ingest --unread           # ALL unread, every label, no time limit
python query_account.py --backend imap ingest --unread --keep-unread  # don't mark read (default marks read)
python query_account.py --backend imap ingest -n 5 --no-sanitize # cap per label; store raw
python query_account.py --backend imap ingest --since 800d --keep-unread --refresh  # re-sanitize stored bodies after a sanitizer change
python query_account.py ingest <label> -f file.eml               # ingest a local .eml (no backend)
python query_account.py ingest <label> -p file.pkl               # ingest a local pickle (no backend)

python -m storage.database               # create/migrate/validate storage/emails.db (run as module)
python -m storage.sanitizer              # sanitizer + injection-scanner self-test
python query_account.py sanitize -f file.eml       # sanitize a local .eml/.pkl and print result (no backend)
python query_account.py sanitize -p file.pkl --html  # ...as sanitized HTML instead of clean text
# scan = run injection detection over archived .eml/.pkl; logs flagged SEGMENTS to logs/newsman.log
python query_account.py scan                        # scan storage/raw_eml (default)
python query_account.py scan --dir tests/fixtures/injection   # scan the legit-but-unsafe test emails

# summarization engine (needs [llm].api_key in newsletter.toml). Two-pass: Haiku counts
# stories per email, Sonnet extracts them (so roundups aren't collapsed into one story).
python summarize.py extract              # decompose ALL un-summarized emails into stories (Batch API)
python summarize.py extract Risky-Biz --sync -n 2   # one label, synchronous, cap 2 (cheap smoke test)
python summarize.py extract --quarantine-sketchy    # divert injection-flagged emails to quarantine
python summarize.py query "how many ransomware incidents in the last year? list them"
python summarize.py stats                # story counts per newsletter (+ quarantine count)
python summarize.py quarantine           # list emails diverted to the quarantine bin
python -m summaries.db                   # create/validate storage/summaries.db

python webserver.py                      # local web UI at http://127.0.0.1:5000 (-p/PORT env to override)
python webserver.py -a                   # --all-interfaces (0.0.0.0); --host ADDR for one; --help for all
python webserver.py --hash-password      # hash for [web].auth_password_hash (HTTP Basic auth when auth_user is set)
# deployed copy: https://newsman.website (see deploy/README.md; Ask disabled there via [web].ask_enabled = false)

python tools/smoke_web.py                # differential smoke test: real server vs direct SQL, on temp DB copies
python tools/smoke_web.py --terms ransom mitm --ask "top 5 ransomware stories"   # + one live Ask AI call (paid)
NEWSMAN_EMAILS_DB=/tmp/e.db NEWSMAN_SUMMARIES_DB=/tmp/s.db python summarize.py stats   # any CLI against other DBs

python tools/eval_quality.py metrics      # deterministic quality metrics -> eval/<date>/metrics.json (no API)
python tools/eval_quality.py sample       # stratified judge packets; then judges write eval/<date>/judgements/*.json
python tools/eval_quality.py aggregate    # merge judgements + agreement stats (docs/QUALITY_EVAL_PLAN.md)

python query_account.py --version        # all three CLIs; version lives in version.py (see CHANGELOG.md)
python -m unittest discover -s tests          # run the full test suite (stdlib unittest)
python -m unittest tests.test_summaries -v    # just the summarization tests
```

## Architecture

The pipeline is **fetch → parse → sanitize → store (emails.db) → extract stories → store (summaries.db) → query**. The first half (through emails.db) is driven by `AccountQuery.ingest()` in `query_account.py`; `process_and_store()` is the shared per-email sanitize→scan→store step (also used by file ingest). The second half (stories + querying) lives in the `summaries/` package behind the `summarize.py` CLI.

- **`access/` — pluggable account backends.** Each module (`oauth.py`, `imap.py`) exposes `connect(...)`, `fetch_labels(x)`, `fetch_messages(x, label, max_results=None, unseen_only=False, since=None, mark_read=False)`. Both honor the same filters (imap via `UNSEEN`/`SINCE` search; oauth via `is:unread`/`after:`). Return shapes differ (oauth → Gmail API dicts; imap → `email.message.Message`), so each has its own parser. **imap internals:** `connect()` returns an `ImapConnection` (socket timeout `[imap].timeout`, default 60s; `run(op)` reconnects **once** on abort/OSError and retries the idempotent label op). Fetching is **UID-based and batched** (`UID SEARCH` + `UID FETCH` of `FETCH_BATCH`=50, always `BODY.PEEK[]` on a readonly SELECT, so fetching never sets `\Seen`); each Message gets `imap_uid` + `imap_internaldate` attributes. Vanished/unsolicited FETCH items are skipped. `fetch_labels` parses LIST robustly (quoted/unquoted/literal, modified-UTF-7 decoded, `\Noselect` skipped). **Mark-read:** `ingest()` fetches non-destructively and calls `mark_seen(conn, label, uids)` only for messages that were stored or already present, so a failed message stays unread; `fetch_messages(mark_read=True)` still exists (marks after fetch). oauth marks inside fetch (and note: oauth requests the `gmail.readonly` scope, so its mark-read `modify` call will 403, and it doesn't paginate past ~100 results; both unfixed). IMAP `SINCE` is day-granular (`--since 24h` rounds to the day) and compares INTERNALDATE.
- **`query_account.py` — facade + CLI.** `AccountQuery.__init__` picks a backend, binds its fetch via `self._fetch_raw(label, **kw)`, selects the parser (`self._parse`); add a backend by writing `access/<name>.py` + a branch. `--backend` is optional at the argparse level but enforced in `main()` for account ops; **file ingest (`-f`/`-p`) needs no backend**. Config from `newsletter.toml` via `load_config()`. Parsers emit `storage.models.Email` (`message_id` from RFC822 header; body = HTML part if present else plain, via `_pick_body`); `_parse_any` dispatches by type so pickle/eml of either shape parse correctly. `ingest(db, label=None, unread, since, max_results, sanitize, mark_read=True, scanner)` loops over `user_labels()` (excludes `[Gmail]/*` and `DEFAULT_LABELS`) when no label given. **Failures are isolated**: a label that can't be fetched goes into `q.failed_labels`, and a message that can't be parsed or stored increments `q.failed_messages` (logged with traceback). `main()` exits 1 if either is non-zero. Parsing tolerates bogus charsets (`_decode_payload`) and reads a tz-less `Date` as UTC, falling back to INTERNALDATE (`_imap_timestamp`). **CLI defaults: timespan 1 week, and marks emails read** (`--keep-unread` to preserve, `--since`/`--unread` to change scope). `eml` **archives raw `.eml`** (non-destructive, BODY.PEEK) to `storage/raw_eml/<label>/` for repeatable offline experiments (`--since`, all-labels by default). Two local-file subcommands need no backend: `sanitize -f/-p [--html]` (print cleaned output) and `scan [--dir|-f|-p]` (run injection detection over archived .eml/.pkl and **log the flagged segments with context**). `setup_logging()` reads `[logging].level` and **also writes to `[logging].file`** (default `logs/newsman.log`; `""` to disable); it pins httpx/anthropic loggers to WARNING so our output — including flagged segments — stays readable at debug level.
- **`storage/` — persistence + sanitization.** `models.py`: `Email` dataclass (+ `injection_flags`). `database.py`: `DatabaseManager` + `ensure_db()` over one `emails` table. **Idempotent**: `INSERT OR IGNORE` against a *partial* unique index on `(message_id, label)` (`WHERE message_id <> ''`) — one row per message per label; empty-message_id rows never collide. `init_db()` self-migrates (adds `message_id`/`injection_flags`, drops the old single-column index). Run as `python -m storage.database`.
- **`storage/sanitizer.py` — cleaning + anti-injection** (BeautifulSoup + bleach; needs `beautifulsoup4`, `bleach`, `html5lib`). `sanitize_to_text(raw)` is the ingest entry point: sanitizes HTML (removes `script`/`style`/`head`/dangerous tags *with contents*, strips `on*`/`style`/unsafe `src`/`href`, drops tracking params, removes images, re-linkifies) **then reduces to structure-preserving clean text** via `html_to_structured_text` — it keeps paragraph breaks and turns `<hr>` into a `---` divider (`hr` is in `ALLOWED_TAGS` so it survives bleach). That coarse structure is what the story **counter** relies on to see item boundaries in roundups; `html_to_text` (flat, single-line) is retained for other callers. `PromptInjectionScanner` applies static regex heuristics (instruction-override, role-reassignment, reveal/suppress, exfiltration, chat delimiters, unicode-tag chars, long base64) returning indicator names; ingest records them in `emails.injection_flags` and logs a warning. It flags only — never mutates content.
- **`summaries/` — summarization engine** (needs `anthropic`, `pydantic`). `models.py`: Pydantic `Story` (title, summary, `category` enum, keywords, urls) + `NewsletterExtraction`. `db.py`: `SummaryDB`/`ensure_summary_db()` over the **separate** `storage/summaries.db` — `stories` + `story_keywords` + an **FTS5** index + a `summarized_emails` ledger keyed by `(message_id, label)` + a **`quarantine`** table; read-only `search_stories`/`count_stories`/`list_labels` back the query tools (FTS text sanitized into quoted tokens, ANDed; tokens of **≥4 chars are prefix queries** — `"ransom"*` matches "ransomware" — while shorter ones like `AI`/`US` stay exact so they don't match "aircraft"/"use"). Ledger rows count as done only when `status` is `ok`/`quarantined` (`DONE_SQL`) — batch `errored`/`expired` rows are retried next run. Coverage reporting goes through `build_coverage(sdb, email_labels)` (shared by the `coverage` tool and `/api/stats`): "summarized" = ledger `ok` only (`ok_counts()`), quarantine counted separately (`quarantined_counts()`), totals summed over emails.db labels only. `day_start`/`day_end` are the shared YYYY-MM-DD → epoch helpers (inclusive, DST-safe `until`). **`extract.py` — two-pass, idempotent:** a cheap **counter** pass (`count_model`, default `claude-haiku-5-5`) estimates how many stories an email holds (+ whether it's a list), then an **extractor** pass (`extract_model`, default `claude-sonnet-5-5`) splits/summarizes guided by that count — so link-roundups aren't collapsed and long essays stay one story. Both use **structured outputs** (`output_config.format` + a hand-built strict schema), *not* forced `tool_choice` (the 5.5 models reject forced tool use) and omit `thinking` (its "off" value differs per model). Default path is the **Batch API** (extractor) with the counter run synchronously; `--sync` does both inline. **`--quarantine-sketchy`** diverts emails whose `injection_flags` are set to the quarantine bin and records them in the ledger so future runs skip them. `extract.py` logs token **usage** per model at the end of each run (for cost extrapolation). `query.py`: `run_query(question, config, summaries_db=, emails_db=)` (serialized by `_RUN_LOCK`, since the tools read module globals and the web server is threaded) uses the SDK **Tool Runner** with `@beta_tool` read-only tools — story tools plus **`coverage`** (summarized vs total emails per label) and **`search_emails`** (substring search over raw emails.db, opened `mode=ro`; returns ~240-char snippets, never bodies; excludes injection-flagged emails and reports how many) so it can answer from not-yet-summarized emails; cites with a Gmail `rfc822msgid` deep link. Models + `[llm].api_key` (or `anthropic_api_key`) come from `newsletter.toml`.
- **`summarize.py` — CLI** (replaces the former `llm_summarize.py`): `extract` (`--sync`, `--quarantine-sketchy`), `query`, `stats`, `quarantine`.
- **`webserver.py` + `templates/index.html` — local Flask web UI** (needs `flask`). `create_app(summaries_db=, emails_db=, config=)` is an app factory (tests inject temp DB paths). JSON endpoints: `/api/overview` (per-label emails/flagged/summarized/not_summarized/quarantined/stories/first/last + totals + query_model; drives the scope banners and Overview tab), `/api/stats` (+`version`), `/api/labels`, `/api/stories` (tag/keyword/FTS/category/date filters over summaries.db), `/api/emails` (`?text=` substring search over subject/body with a `snippet`; LIKE-escaped) + `/api/emails/<id>` + `/api/email_labels` (browse emails.db; list excludes body); `/api/stats` includes `summarized_emails` + per-label `coverage`, and `POST /api/query` (LLM NL query via `_run_nl_query`, a module-level wrapper tests monkeypatch; it passes the app's DB paths so Ask AI searches the same DBs the UI shows; errors surface as 400/500 JSON). `/api/stories` and `/api/emails` return plain lists plus an **`X-Total-Count`** header (all matches, ignoring limit); stories carry `keywords`, emails carry `summary_status` (summarized/not summarized/quarantined/retry) + `n_stories`; `?label_exact=1` switches the label filter from substring to exact (the UI dropdowns send it; LLM tools keep substring). The single-page UI has four tabs (Stories, Emails, Ask (AI), Overview), and each has a **scope banner** explaining what it searches: Stories = the story index built at *summarize* time (only summarized emails); Emails = substring over all stored text; Ask = agentic tool use, paid, with flagged emails excluded from its email search. The header shows version and coverage. Opens a fresh DB connection per request (sqlite). CLI via `build_parser()`/`main(argv)`: `--host` (default 127.0.0.1) | `-a/--all-interfaces`, `-p/--port` (default `$PORT` or 5000), `--summaries-db`, `--emails-db`, `--debug` (refused on 0.0.0.0); binding all interfaces logs a no-auth warning.
- **`tests/` — stdlib `unittest` suite** (`test_newsletter.py` + `test_summaries.py` + `test_webserver.py`, builders in `helpers.py`; legit-but-unsafe `.eml` fixtures in `tests/fixtures/injection/`; no pytest/deps). The webserver tests use the Flask test client with temp DBs and a monkeypatched NL query — no network. Covers parsers, sanitizer, injection scanner, DB dedup/migration, logging, file loaders, and the summaries layer (FTS, keyword/label/date filters, composite-key ledger, extraction plumbing, query helpers) — all **without network/API calls**. `TestGroundTruth` validates parsing against two real `.eml` newsletters in `misc/ground_truth/` (exact headers, no body truncation, ≥90% plain-text word coverage). Run from the repo root so imports resolve.

## Secrets & environment

- `NEWSMAN_EMAILS_DB` / `NEWSMAN_SUMMARIES_DB` override the default DB locations for every CLI (read at import) — use them to run the pipeline against temp copies. Backups of the real DBs live alongside them as `storage/*.db.bak-YYYYMMDD` (gitignored).

- `.gitignore` covers `newsletter.toml`, `token.json`, `storage/*.db`, `eval/` (judge packets contain newsletter text) and `misc/` (holds `client3_secret.json` + tokens; `misc/ground_truth/` is still used by `TestGroundTruth`, so see `docs/REORG_PLAN.md` Phase 0).
- `newsletter.toml` is loaded by `load_config()`. For Gmail IMAP, `[imap].app_password` must be a 16-char App Password (2-Step Verification required); the real account password is rejected by Gmail's IMAP. `[llm].api_key` holds the Anthropic key for `summarize.py` (one `[llm]` table only — TOML rejects duplicates).
- `util_create_token.py` (oauth bootstrap) reads `client3_secret.json` from the **current directory**, but the file lives in `misc/` — copy it to the repo root (or fix the path) before running.
- **Dev environment note:** the in-repo `venv/` was created under WSL (its interpreter symlinks resolve to `/usr/bin/python3.14`), so it does **not** run from Windows PowerShell or Git Bash. Invoke it through WSL, e.g. `wsl.exe bash -c "cd /mnt/c/.../newsletter-aggregator && venv/bin/python ..."`.
