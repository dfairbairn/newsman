# Changelog

All notable changes to newsman. Versions follow [Semantic Versioning](https://semver.org/);
the version lives in `version.py`.

## [Unreleased]

### Added
- **Cheap-model-first extraction with a review loop.** `summaries/review.py` checks every
  extraction for free (story count vs. the counter's estimate, missing region/topic tags, cyber
  stories without device/attack facets, duplicate titles, promotional wording, URLs that aren't in
  the email, and stories that can't be matched to any paragraph of it). With review on
  (`[llm].review` or `--review`), emails that fail are re-extracted by `[llm].escalate_model`
  (default Sonnet 5.5) and its stories replace the first ones; `stories.review_status` records
  `ok` / `flagged` / `escalated` and the ledger records the model and the reasons.
- **Per-newsletter model routing:** `[llm.routes]` maps a label (and its sub-labels) to a model;
  `summarize.py extract --model M` overrides everything for one run.
- **Resumable Batch API runs.** Batches are recorded in summaries.db (`batches`, `batch_items`)
  before polling, so `summarize.py collect` stores the results after a crash or
  `extract --no-wait`; emails in an uncollected batch aren't resubmitted. Large runs are split
  into batches of at most 10,000 requests. `--batch-count` batches the story counter as well.
- Stories that plainly are promotions (sponsored messages, house newsletter/course plugs,
  quizzes, "(sponsored)" items) are dropped at store time.
- Prompt caching on the counter and extractor system prompts.
- The end-of-run usage log shows cache reads/writes and an estimated cost; `summarize.py stats`
  shows which model produced each newsletter's stories and how many failed review.
- `tools/eval_quality.py pair` / `pair-aggregate`: blind pairwise packets that compare two
  extractions of the same emails (e.g. Haiku vs Sonnet) and per-newsletter win/tie/loss.

## [0.2.0] - 2026-12-04

### Added
- **New web front end.** A plain-language home page (search box, browse by topic and region,
  latest stories, newsletter tiles), a Browse page (Stories / Emails / Newsletters tabs whose state
  lives in the URL, so filters, tags and the back button work and views can be bookmarked) and a
  standalone **Ask the AI** page (`/ask?q=…` URLs, example questions, clickable links in answers,
  recent questions kept in the browser so back/forward never re-spends credit). Shared
  `static/style.css` + `static/app.js`; light theme with automatic dark mode; works on phones.
- **Source text per story.** Each story card has an expandable "Show the source text from the
  email" panel (`/api/stories/<id>/source`). `summaries/source.py` finds the paragraph(s) the story
  came from with no API call, by scoring every story of that email against every paragraph; a
  single-story email shows its whole text. "Show the whole email" expands to the full body.
- **Story tagging (extraction prompt v2).** Every story gets `regions` (global, north-america,
  latin-america, europe, middle-east, africa, asia, oceania) and `topics` (politics, economics,
  business, international, science, technology, security, arts, culture). Cybersecurity stories
  always get `devices` (targeted device/platform types) and `attack_methods` (the attack CONOP);
  both are also stored as tags. `?region=` / `?topic=` filters, `/api/facets`, and
  `stories.prompt_version`. Old databases migrate in place.
- `[web].ask_enabled` is surfaced on the Ask page.

### Changed
- Extraction skips house promotions (app downloads, personalised-recommendation features,
  subscription and newsletter sign-ups, quizzes and crosswords, events, courses, sponsor ads) in
  both the counter and the extractor, while keeping headlines that point to specific articles
  ("Editor's picks"). On 16 World in Brief emails: promotional stories 11 -> 0.
- Extractor `max_tokens` 16k -> 64k (a 101-item Risky Bulletin truncated at 16k with the new
  fields); the `--sync` path streams.
- The `--sync` extractor retries a failed email once and then skips it without a ledger row, so one
  network error no longer ends the run.
- Story cards show the old category only when it adds something beyond the topics.

### Also in 0.2.0: deploy, auth, link-preserving re-ingest, IMAP and UI work (2026-11-30 to 12-02)

### Added (2026-12-02)
- Web UI: optional HTTP Basic auth (`[web].auth_user` + `auth_password_hash`, `--hash-password`),
  and `[web].ask_enabled` to switch off the paid Ask endpoint.
- `ingest --refresh` rewrites stored bodies and injection flags of already-ingested emails.
- Ingest keeps content links inline as `text <url>`, decoding Substack redirects. Boilerplate links,
  repeated links and opaque per-recipient trackers (Economist, beehiiv) are skipped.
- `deploy/`: systemd unit, nginx vhost and install scripts for newsman.website.

### Fixed (2026-12-02)
- Tracking-param stripping removed any query param starting with `m`/`ref` (e.g. `?month=`).
- The injection scanner ignores the inline link annotations, which otherwise false-flagged `exfiltration`.

### Fixed (IMAP robustness)
- One unparseable or unstorable message no longer aborts the whole multi-label ingest. Failures
  are isolated per message and per label, logged as `FAILED`, and the CLI exits 1.
- Unknown MIME charsets (e.g. `unknown-8bit`) no longer crash parsing.
- Messages expunged between SEARCH and FETCH, and unsolicited FETCH responses, are skipped.
- LIST parsing handles unquoted and escaped names, literals and modified-UTF-7 (non-ASCII)
  labels, and skips `\Noselect` containers.
- A tz-less `Date:` header is read as UTC (it was the host's local zone). If `Date` is missing or
  bad, the server INTERNALDATE is used.
- `eml` archive filenames include a Message-ID hash, so two issues with the same subject in the
  same second no longer overwrite each other.

### Changed
- The IMAP backend uses UIDs and batched `BODY.PEEK[]` fetches (archive about 2x faster), a socket
  timeout (`[imap].timeout`, default 60s) and one automatic reconnect.
- Ingest marks messages read **after** they are stored, never before, so a failed message stays
  unread for the next `--unread` run.
- Web UI: every tab says what it searches (story index vs raw email text vs agentic AI), with live
  record counts. Lists show "N of M matching". Story cards show clickable tags. The Emails tab
  shows each email's summarization status. New **Overview** tab with per-label stats (emails,
  summarized, not yet, quarantined, stories, flagged, date range). Label dropdowns now match
  exactly. New `/api/overview`, an `X-Total-Count` header, and `version` in `/api/stats`.

### Added
- `tests/test_imap.py` (fake IMAP server, 21 tests) and UI tests.
- `tools/eval_quality.py` + `tools/eval_rubric.md`: quality-evaluation harness
  (see `docs/QUALITY_EVAL_PLAN.md`, first results in `docs/QUALITY_EVAL_RESULTS_2026-11-30.md`).
- `docs/REORG_PLAN.md`.

## [0.1.0] - 2026-11-30

First versioned state of the project. Contents at this point:

- **Ingest:** pluggable account backends (`access/imap.py`, `access/oauth.py`); fetch →
  sanitize to structure-preserving text → prompt-injection scan → idempotent store in
  `storage/emails.db` (dedup on `(message_id, label)`). Raw `.eml` archiving, local-file
  ingest/sanitize/scan.
- **Summarization:** two-pass story extraction (Haiku counter + Sonnet extractor, Batch API
  by default) into `storage/summaries.db` with FTS5 search, keyword tags, categories, a
  per-email ledger and a quarantine bin for injection-flagged emails.
- **Querying:** `summarize.py query` (Tool Runner over read-only story/email tools) with
  Gmail deep-link citations.
- **Web UI:** `webserver.py` — Stories / Ask (AI) / Emails tabs, coverage stats.
- stdlib `unittest` suite (250 tests).
