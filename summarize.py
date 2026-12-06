"""CLI for the newsletter summarization engine.

    python summarize.py extract [label] [--since 1w] [-n N] [--sync] [--model M] [--review]
    python summarize.py collect          # store results of batches submitted earlier
    python summarize.py query "how many ransomware incidents in the last year?"
    python summarize.py stats

Extraction decomposes ingested emails (emails.db) into individual stories stored
in the separate summaries.db; query answers natural-language questions over them.
"""
import argparse

from query_account import load_config, setup_logging, _parse_duration
from version import __version__


def _model_review_args(p):
    p.add_argument('--model', default=None,
                   help="Extract every newsletter with this model (overrides [llm].extract_model "
                        "and [llm.routes])")
    g = p.add_mutually_exclusive_group()
    g.add_argument('--review', dest='review', action='store_true', default=None,
                   help="Check each extraction and re-do failures with [llm].escalate_model")
    g.add_argument('--no-review', dest='review', action='store_false',
                   help="Don't review (overrides [llm].review)")


def main():
    parser = argparse.ArgumentParser(description="Newsletter summarization engine.")
    parser.add_argument('--version', action='version', version=f"newsman {__version__}")
    sub = parser.add_subparsers(dest='command')

    p_ex = sub.add_parser('extract', help="Decompose ingested emails into stories")
    p_ex.add_argument('label', nargs='?', default=None,
                      help="Only this newsletter label/substring (default: all)")
    p_ex.add_argument('--since', default=None, help="Only emails newer than e.g. 1w, 3d, 24h")
    p_ex.add_argument('-n', '--limit', type=int, default=None, help="Cap emails processed")
    p_ex.add_argument('--sync', action='store_true',
                      help="Synchronous extraction (default: Batch API, 50%% cheaper)")
    p_ex.add_argument('--quarantine-sketchy', action='store_true',
                      help="Divert injection-flagged emails to the quarantine bin instead of "
                           "summarizing them (they stay excluded from future runs)")
    _model_review_args(p_ex)
    p_ex.add_argument('--no-wait', action='store_true',
                      help="Batch mode: submit and exit; store results later with `collect`")
    p_ex.add_argument('--batch-count', action='store_true',
                      help="Batch mode: run the story counter as a batch too (cheaper, slower: "
                           "count batch, then extract batch)")

    p_co = sub.add_parser('collect', help="Store results of batches submitted earlier "
                                          "(after --no-wait or a crash)")
    p_co.add_argument('--no-wait', action='store_true',
                      help="Only collect batches that have already ended; don't poll")
    _model_review_args(p_co)

    p_q = sub.add_parser('query', help="Ask a natural-language question of the archive")
    p_q.add_argument('question')

    sub.add_parser('stats', help="Show story counts by newsletter")
    sub.add_parser('quarantine', help="List emails diverted to the quarantine bin")

    args = parser.parse_args()
    cfg = load_config()
    setup_logging(cfg)

    if not args.command:
        parser.print_help()
        return

    if args.command == 'extract':
        from summaries.extract import run_extract
        since_ts = None
        if args.since:
            since_ts = int(_parse_duration(args.since).timestamp())
        emails, stories, quarantined = run_extract(
            label=args.label, since=since_ts, limit=args.limit, sync=args.sync,
            quarantine_sketchy=args.quarantine_sketchy, config=cfg, model=args.model,
            review=args.review, wait=not args.no_wait, batch_count=args.batch_count)
        msg = f"Extracted {stories} story(ies) from {emails} email(s)."
        if quarantined:
            msg += f" Quarantined {quarantined} flagged email(s)."
        print(msg)

    elif args.command == 'collect':
        from summaries.extract import run_collect
        emails, stories = run_collect(config=cfg, wait=not args.no_wait, model=args.model,
                                      review=args.review)
        print(f"Collected {stories} story(ies) from {emails} email(s).")

    elif args.command == 'query':
        from summaries.query import run_query
        print(run_query(args.question, config=cfg))

    elif args.command == 'stats':
        from summaries.db import ensure_summary_db
        db = ensure_summary_db()
        try:
            print(f"Total stories: {db.total_stories()}")
            for row in db.list_labels():
                print(f"  {row['stories']:>4}  {row['label']}")
            review = db.review_summary()
            if any(set(d['models']) - {'?'} for d in review.values()):
                print("Models and review (emails):")
                for label, d in sorted(review.items()):
                    models = ', '.join(f"{m} {n}" for m, n in sorted(d['models'].items()))
                    print(f"  {label}: {models}"
                          + (f"; {d['flagged']} failed review" if d['flagged'] else ''))
            qn = db.quarantine_count()
            if qn:
                print(f"Quarantined emails: {qn}  (see `summarize.py quarantine`)")
        finally:
            db.close()

    elif args.command == 'quarantine':
        from summaries.db import ensure_summary_db
        import datetime
        db = ensure_summary_db()
        try:
            rows = db.list_quarantine()
            if not rows:
                print("Quarantine bin is empty.")
            for r in rows:
                when = datetime.datetime.fromtimestamp(r['quarantined_ts']).strftime('%Y-%m-%d')
                print(f"[{when}] {r['label']} | {r['subject']}")
                print(f"    flags: {r['injection_flags']}")
        finally:
            db.close()


if __name__ == '__main__':
    main()
