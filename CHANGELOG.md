# Changelog

All notable changes to newsman. Versions follow [Semantic Versioning](https://semver.org/);
the version lives in `version.py`.

## [Unreleased]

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
