# Quality evaluation: first run (2026-11-30, newsman 0.1.0)

Plan: `docs/QUALITY_EVAL_PLAN.md`. Raw artifacts (gitignored because they contain newsletter
text): `eval/2026-11-30/{metrics.json, aggregate.json, judgements/, sample/}`.

**Setup.**
- Deterministic metrics ran over all 3,834 emails and 17,368 stories. 827 emails were matched to
  raw `.eml` files.
- To cover more than Risky-Biz, 7 recent emails from other labels were extracted (`--sync`, about
  $0.20) into *temp copies* of the DBs. The real archive is unchanged.
- Three independent agents judged a stratified sample of 12 emails and 139 stories, one email per
  label. They used the same rubric, couldn't see the stored categories, and didn't see each
  other's work.

## Headline

Extraction quality is **good**. Summaries are faithful (≥98.6%), segmentation is close to what a
human would do, and categories are mostly sensible. The biggest problems aren't in the
summarizer. They're upstream and in coverage:

1. **Only 420 of 3,834 emails (11%) are summarized**, and 376 of those are Risky-Biz. For every
   other newsletter, story search sees almost nothing (404-Media: 1 of 308).
2. **Old stored bodies lost their structure.** 53% of the 3,531 rows ingested before
   2026-10-10 have no paragraph breaks (30% have no newlines at all), because the old sanitizer
   flattened them. All 303 rows ingested today are fine. The story counter relies on this
   structure.
3. **Link URLs are dropped at ingest.** `html_to_structured_text` keeps anchor text only. In one
   Risky Bulletin, 122 hrefs became 3 URLs. Only 6% of stories have any URL, and 15% of those
   aren't URLs at all ("The Record", or truncated display text).
4. **The injection flagger misfires on legitimate newsletters.** It flags 8% overall, 32% of
   404-Media and 37% of Unsupervised-Learning, mostly `exfiltration` and `jailbreak_terms` hits
   on articles *about* AI security. Flagged emails are hidden from Ask AI's email search, and
   `--quarantine-sketchy` would drop them entirely.
5. **Sponsors and house promos become stories.** 490 titles say "sponsor" outright. Judges found
   2–6% of sampled stories were ads or promos.

## Numbers

### A. Ingest (deterministic)
| metric | value | note |
|---|---|---|
| word recall vs independent HTML rendering | median 1.000, p10 0.997 (n=827) | content is kept, but the metric is lenient (recall only; both sides skip the same alt/link text) |
| empty / < 200-char bodies | 0 | |
| mojibake | 0 | |
| boilerplate residue (footer phrases kept) | ~100% of bodies | footers, postal addresses and the recipient's own address are stored |
| bodies without paragraph breaks | 53% of old rows, 0% of new rows | legacy flattening |
| injection-flag rate | 8.1% (309/3,834) | exfiltration 146, jailbreak_terms 131, role_reassignment 40 |

### B. Tags and categories
| metric | value |
|---|---|
| keywords per story | median 4 |
| distinct keywords / used once | 22,041 / 69% |
| case-duplicate groups (`8Base`/`8base`, `SonicWall`/`SONICWALL`) | 413 |
| keyword grounding (tag text appears in source) | 94%. Most "ungrounded" tags are fair abstractions ("data breach", "supply chain") |
| boilerplate tags | host or author names (`Tom Uren` ×524, `Daniel Miessler` on 11% of UL stories), segment names (`Between Two Nerds`) |
| category: judges vs each other (Fleiss κ) | **0.84** (79% unanimous): the categories are learnable |
| category: judge majority vs stored | **78%**. The stored category disagrees about 1 time in 5, mostly `research` vs `cyber-incident`/`product` for vendor threat reports. The extractor prompt gives no category definitions, and opinion pieces have no slot |
| FTS search recall vs substring (summarized emails) | 0.93–1.00 for most terms; **Taiwan 0.73** (passing mentions dropped from summaries) |

### C. Stories
| metric | judge A | judge B | judge C |
|---|---|---|---|
| true item count (sum over 12 emails; 139 extracted) | 139 | 145 | 149 |
| unfaithful stories | 1.4% | 1.4% | 0.7% |
| ad / boilerplate stories | 5.8% | 2.2% | 2.9% |
| self-contained (1–5) | 4.18 | 4.14 | 4.21 |
| missed items / merged stories | 3 / 1 | 3 / 1 | 9 / 1 |

- **Numbers in summaries that don't appear in the source:** 0.4% (n=11,646). This agrees with the
  judges' faithfulness scores.
- **Errors all three judges found:** E05 S140 calls an MP "Labour" when the source says "a British
  MP". E12 S101 merges 7 separately described videos into one story. E06 drops two "editor's
  pick" teasers, while E05 and E07 turn the same kind of teaser into thin stories.
- **Where judges disagreed:** E04 (22 vs 29 items) and E05 (8 vs 11). Both are back-catalogue
  teasers and promos, so the open question is whether a teaser counts as an item. The rubric,
  and the extractor prompt, need a rule for teasers.

## Interpretation

The independent readings converge. All three judges ranked the same issues at the top, in
nearly the same order: coverage, flag misfires, ads, teaser inconsistency, structure loss. That
agreement, plus κ = 0.84, makes the findings robust. They aren't one model's quirks.

## Recommended actions (by value per effort)

1. **Re-ingest with an update mode.** Re-fetch all messages from IMAP (they're still on the server)
   and *replace* stored bodies with (a) structure-preserving text and (b) link targets kept inline
   (e.g. `anchor text <https://…>`, with tracking parameters stripped). This fixes findings 2 and
   3 together. It needs a new `ingest --refresh` path, since today's `INSERT OR IGNORE` never
   updates. Trade-off: more input tokens per extraction, because URLs are long. Measure the cost
   on a sample first.
2. **Summarize the backlog.** About 3,400 emails at a measured ~4–6k input tokens each, on the
   Batch API. Do this *after* step 1 so the extractor sees structured text.
3. **Rework the injection policy.** Score flags instead of applying them as booleans. Drop or
   narrow `jailbreak_terms`/`exfiltration` for allow-listed senders. Store the matched segment so
   it can be reviewed in the UI. Don't hide flagged emails from Ask AI wholesale; send only their
   snippets through the existing untrusted-data framing.
4. **Prompt fixes (cheap; re-run this eval afterwards):**
   - Define each category in one line.
   - Add an `opinion/analysis` category, or route opinion pieces to `trend`.
   - Add an explicit rule for teasers and promos: skip house promos and sponsor content, and keep
     a teaser only if it carries a fact.
   - Tell the extractor not to tag the newsletter's own hosts or segment names.
5. **Normalize tags at write time:** casefold for matching while keeping a display form, and
   strip a per-label stop list of hosts and segment names. Backfill the existing rows with SQL.
6. **Improve the eval itself:**
   - Add a precision metric for B5.
   - Add a boilerplate-*ratio* metric (share of body after the footer marker) next to the
     present/absent check.
   - Replace `blocks_per_html_block` with the plain "has paragraph breaks" share used above.
   - Keep the 12-packet sample fixed as the regression baseline.
