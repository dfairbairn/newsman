# Quality evaluation plan: ingest, tagging, summarization

_Written 2026-11-30 against newsman 0.1.0. The harness is `tools/eval_quality.py`._

## Why we need this

There are 250+ unit tests, and they check *plumbing*: parsing headers, dedup, FTS syntax,
ledger states. Nothing checks the *output*. Do stored bodies keep the newsletter's content? Are
story boundaries right? Are summaries faithful? Are tags useful for search? This plan defines
measurable answers to those questions. The cheap answers run in seconds. The expensive ones go to
LLM judges, with several judges so we can see how much they agree.

## Principles

1. **Deterministic first.** Anything a script can check (word recall, URL grounding, tag
   hygiene) runs without an LLM, is reproducible and gives a hard number.
2. **Judges get one rubric and work blind.** For subjective checks (segmentation, faithfulness,
   category fit), ≥3 independent judges score the same sample with the same rubric and can't
   see each other's work. Disagreement is a result, not noise: where judges disagree, the
   rubric or the task is ambiguous.
3. **Stratified samples.** Risky-Biz is 98% of stories, so a uniform sample measures one
   newsletter. Sample per label, and report per label.
4. **Fixed seeds and versioned outputs.** Each run writes
   `eval/<date>/{metrics.json,sample/,judgements/}` so later prompt or model changes can be
   compared against a baseline.

## A. Ingest quality (emails.db), no LLM

| # | Question | Metric | How | Pass bar (initial) |
|---|----------|--------|-----|----|
| A1 | Did the sanitizer keep the content? | **word recall** = share of distinct content words (≥4 letters) from an independent rendering of the raw HTML (BeautifulSoup `get_text`, script/style dropped) that survive in the stored body | raw `.eml` from `storage/raw_eml`, matched on Message-ID | median ≥ 0.90 per label |
| A2 | Did it keep junk? | **boilerplate residue**: share of bodies still containing unsubscribe/footer/"view in browser" phrases; tracking-param URLs left | regex | report; trend down |
| A3 | Encoding damage? | **mojibake rate**: bodies with `�` or `Ã©`-style sequences | regex | < 1% |
| A4 | Structure kept for the counter? | **blocks per email** (blank-line paragraphs, `---` dividers) vs block elements in the raw HTML | count | ratio ≥ 0.5 for roundups |
| A5 | Anything empty or truncated? | empty / < 200-char bodies; per-label length distribution | SQL | 0 empty |
| A6 | Is the archive complete? | per-label **server count vs DB count**, in the window we ingest | IMAP STATUS/SEARCH vs SQL | gap explained |
| A7 | Is the injection flagger precise? | flag rate per label; **precision** from a labelled sample (true injection vs benign AI-topic text) | judges (C-style) on flagged context segments | precision reported; FP rate drives quarantine policy |

## B. Annotation and tagging quality (category + keywords in summaries.db)

| # | Question | Metric | How |
|---|----------|--------|-----|
| B1 | Are tags clean? | case-duplicate keyword groups; singleton share; keywords per story | SQL |
| B2 | Are tags about the story? | **boilerplate keywords**: tags on > 10% of one label's stories (hosts, segment names, the newsletter's own name) | SQL |
| B3 | Are tags grounded? | **keyword grounding**: share of keywords appearing (case-insensitive) in the source email body | join to emails.db |
| B4 | Are categories right? | judge-assigned category (blind to the stored one) vs stored: accuracy + Fleiss' κ across judges | judges |
| B5 | Does search work? | for a fixed query set (e.g. "ransomware", "Volt Typhoon", "DeepSeek"), story-search hits vs a gold set from substring search over email bodies: recall of emails covered | script (gold = substring over summarized emails) |

## C. Summarization quality (stories)

| # | Question | Metric | How |
|---|----------|--------|-----|
| C1 | Right number of stories? | judge's item count vs extracted count; **over-split / under-merge** rate; counter (Haiku) vs extractor agreement | judges + ledger |
| C2 | Is every item covered? | **coverage recall**: items in the email with no matching story | judges |
| C3 | Are summaries faithful? | share of stories with an **unsupported claim** (fact, number, entity not in source); automatic proxy: numbers in a summary that don't appear in the source | judges + regex |
| C4 | Self-contained and concise? | judge 1–5; length distribution; summaries opening with an unresolved pronoun | judges + regex |
| C5 | Ads leaking in? | share of stories that are sponsor/ad/house promos | regex on title + judges |
| C6 | Are URLs real? | share of story URLs found verbatim in the raw email; non-http URLs | script |
| C7 | Is extraction stable? | re-extract the same email twice: count delta, title overlap | paid; small N, only after prompt changes |

## Pairwise model comparison (cheaper extraction models)

Used to decide which newsletters a cheaper extractor (Haiku) can handle and which stay on
Sonnet (`[llm.routes]`).

1. Extract the same emails twice, into two temp copies of summaries.db
   (`NEWSMAN_SUMMARIES_DB=/tmp/a.db summarize.py extract --model claude-haiku-5-5 ...`, then
   the same with Sonnet into `/tmp/b.db`). Use the Batch API (the default) for half price.
2. `python tools/eval_quality.py pair --a /tmp/a.db --b /tmp/b.db -n 60` writes
   `eval/<date>/pair/P*.md`: the email's text, then the two extractions as VERSION X and
   VERSION Y in random order. The key is `eval/<date>/pair_key.json`; **judges must not read it**.
3. Three independent judge agents read every packet and write
   `eval/<date>/pair_judgements/<judge>.json`:
   ```json
   {"packets": [{"packet": "P01", "winner": "X" | "Y" | "tie",
                 "scores": {"X": {"coverage": 4, "faithfulness": 5, "tags": 3,
                                  "promo_exclusion": 5, "splitting": 4},
                            "Y": {...}},
                 "notes": "one or two sentences on the deciding differences"}]}
   ```
   Scores are 1–5: **coverage** (every real news item in the email has a story),
   **faithfulness** (no claim, number or name that isn't in the source), **tags** (regions and
   topics right; cyber stories have sensible devices and attack methods), **promo_exclusion**
   (no house promotions, sponsor segments or boilerplate as stories) and **splitting** (one story
   per item: no merged items, no single item split in two). Pick `tie` when neither is clearly
   better.
4. `python tools/eval_quality.py pair-aggregate` → `pair_aggregate.json` with majority winners
   per newsletter and mean scores per model.
5. Gate: the cheap model is used for a newsletter only if it is not worse on faithfulness and
   promo_exclusion and within about 10% on coverage; otherwise route that newsletter to Sonnet.

### Pilot result, 2026-12-05 (Haiku 5.5 vs Sonnet 5.5, prompt v2)

102 emails (80 not yet summarized, about 5 per newsletter, plus the 22 that already had v2 Sonnet
stories), Batch API. 34 of them were judged blind by 3 judge agents each.

- **Cost:** Haiku about $0.11 to extract 102 emails, plus about $0.07 for counting; Sonnet
  $1.45 to extract 80. Sonnet writes about 2,300 output tokens per email. Scaled to the
  3,636-email backlog, Sonnet costs about $66 in batch and Haiku about $4, plus about $2 for
  counting.
- **Verdict:** 18 ties, 10 Sonnet wins, 6 Haiku wins. Mean scores (1–5), Haiku vs Sonnet:
  coverage 4.78 / 4.95, faithfulness 4.49 / 4.63, tags 4.58 / 4.62, promo_exclusion
  4.63 / 4.66, splitting 4.68 / 4.74.
- **Where Haiku lost:** house podcast plugs and sponsor or "Promoted" items kept as stories
  (Risky-Biz, TheCode, Pointer); padded stories built from teaser lines; made-up URLs and an
  author's name in Unsupervised-Learning; merged link lists. **Where Sonnet lost:** report-download
  and promoted items kept as stories; merged separate items; a story with its direction reversed.
- **Review checks:** they fail Haiku on 9% of emails and Sonnet on 4%. They catch mechanical
  defects (made-up URLs, missing facets, promotional wording) but only 1 of Haiku's 10 judged
  losses, so the checks don't replace the judges.
- **Decision:** Haiku with review for the bulk of the archive. Newsletters where Haiku lost
  repeatedly, or where errors matter most, go to Sonnet: China Watching/The China Week,
  Technology Misc./Unsupervised-Learning and Risky-Biz.

### Backlog run, 2026-12-05 (with the decision above)

All 3,636 emails, batched end to end: count, then extract, then escalate. It took 53 minutes and
cost about $13.30 (upper bound). Haiku extracted 3,446 emails and Sonnet the 190 in the routed
newsletters; 170 of Haiku's emails (4.9%) failed review and were re-done by Sonnet. 56 obvious
promotions (quizzes, sponsored messages, house newsletter and course plugs) were then removed; the
pipeline now drops these at store time (`review.is_promo`).

Audit by 3 judge agents of 30 emails (317 stories, 2 per newsletter, one judge per email):
- 5.0% of stories had a faithfulness slip: misreadings, reversed figures, outside knowledge.
- 1.6% were promotions; most were Pointer "Promoted by" articles, which look like normal articles.
- 8.8% had a tag problem, mostly made-up generic cyber facets ("enterprise IT systems") on
  headline-only items.
- 317 stories for 334 real items: 13 short podcast or column pointers were missed and 5 stories
  wrongly merged.

## D. Agentic query (Ask AI), later

A gold set of ~20 questions with known answers (counts, lists, "when did X happen"), scored for
correct answer, citation validity (does the cited Message-ID exist and support the claim) and
tool calls used. It needs C to be healthy first, so it isn't in the first run.

## Procedure (first run)

1. `python tools/eval_quality.py metrics` → A1–A6, B1–B3, B5, C3-proxy, C5-proxy, C6 into `eval/<date>/metrics.json`.
2. `python tools/eval_quality.py sample --per-label 2 --max-emails 8` → one judge packet
   per email (source text + extracted stories + ledger count), stratified by label.
3. To get label diversity beyond Risky-Biz, first extract a small, **paid**, `--sync` sample
   of recently ingested emails from other labels into *temp copies* of the DBs
   (`NEWSMAN_*_DB`), so the real archive is untouched.
4. Three independent judge agents score every packet with the rubric in
   `tools/eval_rubric.md` and write `judgements/<judge>.json`.
5. `python tools/eval_quality.py aggregate` → per-metric means, per-label breakdown and
   agreement statistics.
6. Read the disagreements by hand. That's where the real findings are.

## What changes would be judged by this

Before changing any prompt, model, chunking or sanitizer, run 1–5 on the same sample and
compare. Treat a drop in A1, C2 or C3 as a regression even if other numbers improve.
