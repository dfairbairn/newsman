# Progress: fixing "open original email" Gmail links

_Last updated: 2026-11-09. Recovered from Claude Code session `0f936f2f` (2026-10-27 → 2026-10-28)._

## Status

**Code is done and the tests pass (250 at the time), but it isn't committed and hasn't been tested in a browser.**
The changes are staged in the working tree on `master`.

## Problem

Links to original emails in the web UI (Stories tab and Ask AI citations) were broken, even when
signed into the right Google account (`daves.newsletter.aggregator@gmail.com`). Example of a broken link:

```
https://mail.google.com/mail/#search/rfc822msgid:%3C20260401055321.8df011ff19574ff8%40m.ghost.io%3E
```

It only showed an empty Gmail search page.

## Root causes

1. **No account in the link.** `mail.google.com/mail/#…` always opens the browser's *default*
   (first signed-in) Google account, which isn't the newsletter inbox.
2. **Angle brackets.** The Message-ID was wrapped in `<…>`, and Gmail's `rfc822msgid:` search
   expects it without them.
3. (First attempt) **`/mail/u/<address>/` with `@` encoded as `%40`** didn't work in Brave. `/u/1/`
   works but depends on sign-in order, so it isn't a durable fix.

## Fix (current state)

- **`summaries/query.py` → `gmail_link(mid, account='')`**: strips `<>` and picks the account by
  address with Google's `authuser` query parameter (`@` left unencoded):
  ```
  https://mail.google.com/mail/?authuser=daves.newsletter.aggregator@gmail.com#search/rfc822msgid:20260401055321.8df011ff19574ff8%40m.ghost.io
  ```
  If `account` is all digits (e.g. `"1"`), it builds `/mail/u/1/#search/...` instead.
- **`summaries/query.py` → `gmail_account(cfg)`**: resolves the account from `[web].gmail_account`,
  falling back to `[imap].sender`, then `[oauth].sender`.
- **`webserver.py`**: Stories-tab links use the helper, and the account is stored in `app.config['GMAIL_ACCOUNT']`.
- **Ask AI citations** (`run_query` in `summaries/query.py`) use the same helper.
- **`newsletter.toml.example`**: documents the optional `[web].gmail_account` setting
  (address, or a number like `"1"` as an order-dependent fallback).
- **`tests/test_summaries.py`**: new tests for both link forms. The old test that expected the brackets was updated.

## Next steps

1. **Test in Brave:** restart `python webserver.py`, click an original-email link, and confirm it
   opens the newsletter account's search with the one email in it.
   - If `authuser` still opens the wrong account, set `[web] gmail_account = "1"` in `newsletter.toml` as a stopgap.
2. **Commit** the link changes (see the note below about the other staged changes).
3. **Optional improvement:** links currently open a one-result *search page*, not the email itself.
   Gmail has no URL that opens a message by RFC822 Message-ID. To link straight to the email, store
   Gmail's own thread ID at ingest (IMAP `X-GM-THRID` via Gmail's IMAP extensions; the OAuth API
   returns `threadId`) in a new `emails` column, then link to `#all/<thread-id-hex>`.

## Note: other staged changes not related to links

These changes are staged too and look like they come from separate work. Review them before committing:

- `summaries/extract.py`: `_store_response()`. Truncated (`max_tokens`) or unparseable extractor
  responses get a non-done ledger status (`truncated` / `unparsed`) so the next run retries them,
  instead of being recorded as `ok` with 0 stories.
- `query_account.py`: also sets the `httpx2` / `httpcore2` loggers to WARNING.

Untracked: `tools/` (incl. `tools/smoke_web.py`), `output/`, `misc/` (**contains secrets, don't `git add`**),
`.claude/20261012_history.log`.
