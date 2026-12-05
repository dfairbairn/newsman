"""Local web UI over the newsletter data.

Presents stories (summaries.db) and raw emails (emails.db), supports tag/keyword/
full-text/date filtering, and an optional LLM-assisted natural-language query.

Run:   python webserver.py          # http://127.0.0.1:5000  (--help for options;
       python webserver.py -a       #  -a/--all-interfaces binds 0.0.0.0)
Tests inject temp DB paths via create_app(...) and monkeypatch the NL query.
"""
import argparse
import datetime
import getpass
import hmac
import ipaddress
import logging
import os

from flask import Flask, Response, abort, jsonify, render_template, request
from werkzeug.security import check_password_hash, generate_password_hash

from storage.database import DatabaseManager, DB_PATH as EMAILS_DB_PATH
from summaries.db import SummaryDB, DB_PATH as SUMMARIES_DB_PATH, build_coverage, day_end, day_start
from summaries.models import Category
from summaries.extract import REGIONS, TOPICS
from summaries.query import gmail_account, gmail_link
from summaries.source import find_source
from typing import get_args

from query_account import load_config, setup_logging
from version import __version__

logger = logging.getLogger('newsletter.web')

CATEGORIES = list(get_args(Category))


def _run_nl_query(question: str, config, summaries_db=None, emails_db=None):
    """Thin wrapper around the LLM query so tests can monkeypatch it without the SDK."""
    from summaries.query import run_query
    return run_query(question, config=config, summaries_db=summaries_db, emails_db=emails_db)


def _clamp_limit(raw, default, maximum):
    """Parse a ?limit= value; garbage -> default, otherwise clamp to 1..maximum."""
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return default
    return max(1, min(n, maximum))


def _safe_urls(urls) -> list:
    """Keep only http(s) URLs -- LLM-extracted strings must never become javascript:/data: links."""
    out = []
    for u in urls or []:
        if isinstance(u, str) and u.strip().lower().startswith(('http://', 'https://')):
            out.append(u)
    return out


def _is_loopback(host: str) -> bool:
    """True only for hosts that bind to this machine alone (127.0.0.0/8, ::1, localhost)."""
    if (host or '').lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False        # wildcard shorthand ('0'), hostnames, etc.: assume reachable


def _ts_date(ts) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%d') if ts else ''


def _with_total(rows: list, total: int):
    """JSON list response plus X-Total-Count (all matches, ignoring the limit). The body
    stays a plain list so existing clients keep working."""
    resp = jsonify(rows)
    resp.headers['X-Total-Count'] = str(total)
    return resp


def _story_out(r: dict, account: str = '') -> dict:
    ts = r.get('published_ts') or 0
    mid = r.get('message_id', '') or ''
    link = gmail_link(mid, account)
    return {
        'id': r.get('id'),
        'title': r.get('title'),
        'summary': r.get('summary'),
        'category': r.get('category'),
        'newsletter': r.get('label'),
        'date': datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%d') if ts else '',
        'urls': _safe_urls(r.get('urls', [])),
        'keywords': r.get('keywords', []),
        'regions': r.get('regions', []),
        'topics': r.get('topics', []),
        'devices': r.get('devices', []),
        'attack_methods': r.get('attack_methods', []),
        'message_id': mid,
        'injection_flags': r.get('injection_flags', ''),
        'source_email_link': link,
    }


def auth_settings(cfg) -> tuple[str, str]:
    """(user, password_hash) for HTTP Basic auth, from $NEWSMAN_WEB_USER /
    $NEWSMAN_WEB_PASSWORD_HASH or [web].auth_user / auth_password_hash. ('', '') = no auth.
    Generate a hash with `python webserver.py --hash-password`."""
    web = (cfg or {}).get('web', {})
    user = os.environ.get('NEWSMAN_WEB_USER') or web.get('auth_user', '')
    pw_hash = os.environ.get('NEWSMAN_WEB_PASSWORD_HASH') or web.get('auth_password_hash', '')
    if bool(user) != bool(pw_hash):
        raise SystemExit("Web auth half-configured: set both auth_user and auth_password_hash.")
    return user, pw_hash


def create_app(summaries_db=None, emails_db=None, config=None) -> Flask:
    app = Flask(__name__)
    cfg = config if config is not None else load_config()
    app.config['AUTH_USER'], app.config['AUTH_HASH'] = auth_settings(cfg)
    # [web].ask_enabled = false switches off the paid Ask (AI) endpoint (e.g. on a shared
    # deployment) without removing the API key; the UI shows the tab as disabled.
    app.config['ASK_ENABLED'] = bool((cfg or {}).get('web', {}).get('ask_enabled', True))

    @app.before_request
    def _require_auth():
        user = app.config['AUTH_USER']
        if not user:
            return None
        a = request.authorization
        if (a and a.type == 'basic' and a.username is not None and a.password is not None
                and hmac.compare_digest(a.username.encode(), user.encode())
                and check_password_hash(app.config['AUTH_HASH'], a.password)):
            return None
        return Response('Authentication required.\n', 401,
                        {'WWW-Authenticate': 'Basic realm="newsman", charset="UTF-8"'})

    app.config['SUMMARIES_DB'] = summaries_db or SUMMARIES_DB_PATH
    app.config['EMAILS_DB'] = emails_db or EMAILS_DB_PATH
    app.config['NL_CONFIG'] = config
    app.config['GMAIL_ACCOUNT'] = gmail_account(cfg)

    def sdb() -> SummaryDB:
        db = SummaryDB(app.config['SUMMARIES_DB'])
        db.init_db()
        return db

    def edb() -> DatabaseManager:
        db = DatabaseManager(app.config['EMAILS_DB'])
        db.init_db()
        return db

    def page(template, **kw):
        return render_template(template, version=__version__, categories=CATEGORIES,
                               regions=REGIONS, topics=TOPICS,
                               ask_enabled=app.config['ASK_ENABLED'], **kw)

    @app.route('/')
    def home():
        return page('home.html', active='home')

    @app.route('/browse')
    def browse():
        return page('browse.html', active='browse')

    @app.route('/ask')
    def ask_page():
        return page('ask.html', active='ask')

    @app.route('/api/overview')
    def overview():
        """Everything the UI needs to say what each search covers: per-label record counts
        (emails, flagged, summarized, quarantined, stories, date range) plus totals."""
        s, e = sdb(), edb()
        try:
            stats = e.label_stats()
            cov = {c['label']: c for c in build_coverage(s, [{'label': r['label'], 'n': r['n']}
                                                             for r in stats])['labels']}
            labels = []
            for r in stats:
                c = cov[r['label']]
                labels.append({
                    'label': r['label'], 'emails': r['n'], 'flagged': r['flagged'] or 0,
                    'summarized': c['summarized'], 'quarantined': c['quarantined'],
                    'not_summarized': r['n'] - c['summarized'] - c['quarantined'],
                    'stories': c['stories'],
                    'first': _ts_date(r['first_ts']), 'last': _ts_date(r['last_ts']),
                })
            # Stories whose label no longer exists in emails.db still count toward the total.
            cfg = app.config['NL_CONFIG'] or load_config()
            return jsonify({
                'version': __version__,
                'labels': labels,
                'totals': {
                    'emails': sum(l['emails'] for l in labels),
                    'flagged': sum(l['flagged'] for l in labels),
                    'summarized': sum(l['summarized'] for l in labels),
                    'quarantined': sum(l['quarantined'] for l in labels),
                    'not_summarized': sum(l['not_summarized'] for l in labels),
                    'stories': s.total_stories(),
                    'keywords': s.distinct_keywords(),
                    'labels': len(labels),
                    'last_email': max((l['last'] for l in labels), default=''),
                },
                'query_model': (cfg.get('llm', {}) or {}).get('query_model', ''),
                'ask_enabled': app.config['ASK_ENABLED'],
            })
        finally:
            s.close()
            e.close()

    @app.route('/api/stats')
    def stats():
        s, e = sdb(), edb()
        try:
            cov = build_coverage(s, e.email_labels())
            return jsonify({
                'version': __version__,
                'stories': s.total_stories(),
                'emails': cov['emails_total'],
                'summarized_emails': cov['emails_summarized'],
                'quarantined': cov['quarantined'],
                'story_labels': s.list_labels(),
                'coverage': cov['labels'],
            })
        finally:
            s.close()
            e.close()

    @app.route('/api/labels')
    def labels():
        s = sdb()
        try:
            return jsonify(s.list_labels())
        finally:
            s.close()

    @app.route('/api/stories')
    def stories():
        s = sdb()
        try:
            filters = dict(
                text=request.args.get('text') or None,
                label=request.args.get('label') or None,
                category=request.args.get('category') or None,
                keyword=request.args.get('keyword') or None,
                since=day_start(request.args.get('since')),
                until=day_end(request.args.get('until')),
                label_exact=request.args.get('label_exact') == '1',
                region=request.args.get('region') or None,
                topic=request.args.get('topic') or None,
            )
            rows = s.search_stories(**filters, limit=_clamp_limit(request.args.get('limit'), 50, 500))
            kws = s.keywords_for(r['id'] for r in rows)
            for r in rows:
                r['keywords'] = kws.get(r['id'], [])
            return _with_total([_story_out(r, app.config['GMAIL_ACCOUNT']) for r in rows],
                               s.count_stories(**filters))
        finally:
            s.close()

    @app.route('/api/stories/<int:story_id>/source')
    def story_source(story_id):
        """The passage(s) of the source email this story came from (see summaries/source.py)."""
        s, e = sdb(), edb()
        try:
            story = s.get_story(story_id)
            if not story:
                abort(404)
            sibs = s.stories_for_email(story['message_id'], story['label'])
            kws = s.keywords_for([x['id'] for x in sibs] or [story_id])
            for x in sibs:
                x['keywords'] = kws.get(x['id'], [])
            story['keywords'] = kws.get(story_id, [])
            em = e.get_email_by_message_id(story['message_id'], story['label'])
            if not em:
                return jsonify({'story_id': story_id, 'mode': 'missing', 'passages': [],
                                'email_id': None})
            found = find_source(story, sibs, em['body'] or '')
            return jsonify({'story_id': story_id, 'email_id': em['id'], 'subject': em['subject'],
                            'newsletter': em['label'], 'date': _ts_date(em['timestamp']),
                            'siblings': len(sibs), 'injection_flags': em['injection_flags'] or '',
                            **found})
        finally:
            s.close()
            e.close()

    @app.route('/api/facets')
    def facets():
        """Story counts per region / topic / category (for the home page and filters)."""
        s = sdb()
        try:
            cats = {r[0]: r[1] for r in s.conn.execute(
                "SELECT category, COUNT(*) FROM stories GROUP BY category ORDER BY 2 DESC")}
            tagged = s.conn.execute(
                "SELECT COUNT(*) FROM stories WHERE regions NOT IN ('', '[]')").fetchone()[0]
            return jsonify({'regions': s.facet_counts('regions'), 'topics': s.facet_counts('topics'),
                            'categories': cats, 'tagged_stories': tagged,
                            'stories': s.total_stories()})
        finally:
            s.close()

    @app.route('/api/query', methods=['POST'])
    def query():
        if not app.config['ASK_ENABLED']:
            return jsonify({'error': 'Ask (AI) is disabled on this server ([web].ask_enabled = false).'}), 403
        data = request.get_json(silent=True) or {}
        q = (data.get('question') or '').strip()
        if not q:
            return jsonify({'error': 'empty question'}), 400
        cfg = app.config['NL_CONFIG'] or load_config()
        try:
            answer = _run_nl_query(q, cfg, summaries_db=app.config['SUMMARIES_DB'],
                                   emails_db=app.config['EMAILS_DB'])
        except SystemExit as ex:                       # e.g. missing API key
            return jsonify({'error': str(ex)}), 400
        except Exception as ex:                         # noqa: BLE001 - surface to UI
            logger.exception('NL query failed')
            return jsonify({'error': f'{type(ex).__name__}: {ex}'}), 500
        return jsonify({'question': q, 'answer': answer})

    @app.route('/api/emails')
    def emails():
        e, s = edb(), sdb()
        try:
            filters = dict(
                label=request.args.get('label') or None,
                flagged_only=request.args.get('flagged') == '1',
                text=(request.args.get('text') or '').strip() or None,
                label_exact=request.args.get('label_exact') == '1',
            )
            rows = e.search_emails(**filters, limit=_clamp_limit(request.args.get('limit'), 100, 1000))
            # Whether each email is reachable by story search (Stories tab / Ask AI story tools).
            ledger = s.ledger_status()
            out = []
            for r in rows:
                d = dict(r)
                status, n = ledger.get((d['message_id'], d['label']), (None, 0))
                d['summary_status'] = ('summarized' if status == 'ok' else
                                       'quarantined' if status == 'quarantined' else
                                       'retry' if status else 'not summarized')
                d['n_stories'] = n or 0
                out.append(d)
            return _with_total(out, e.count_matching_emails(**filters))
        finally:
            e.close()
            s.close()

    @app.route('/api/emails/<int:email_id>')
    def email_detail(email_id):
        e = edb()
        try:
            row = e.get_email(email_id)
            if not row:
                abort(404)
            return jsonify(dict(row))
        finally:
            e.close()

    @app.route('/api/email_labels')
    def email_labels():
        e = edb()
        try:
            return jsonify([dict(r) for r in e.email_labels()])
        finally:
            e.close()

    return app


def build_parser():
    p = argparse.ArgumentParser(
        description="Local web UI over the newsletter archive: browse/search stories "
                    "(summaries.db), browse raw emails (emails.db), and ask natural-language "
                    "questions (Ask tab; uses the Anthropic API).",
        epilog="examples:\n"
               "  python webserver.py                     # http://127.0.0.1:5000 (this machine only)\n"
               "  python webserver.py --port 8080\n"
               "  python webserver.py --all-interfaces    # listen on 0.0.0.0 (reachable from the LAN)\n"
               "  python webserver.py --host 192.168.1.20 # bind one specific interface\n\n"
               "Set [web].auth_user + auth_password_hash (see --hash-password) to require HTTP\n"
               "Basic auth; without it the UI is open and exposes email bodies plus a paid LLM\n"
               "query endpoint. Basic auth sends the password with every request, so expose it\n"
               "only behind HTTPS (e.g. an nginx reverse proxy).",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--version', action='version', version=f"newsman {__version__}")
    host = p.add_mutually_exclusive_group()
    host.add_argument('--host', default='127.0.0.1',
                      help="interface address to bind (default: 127.0.0.1, local only)")
    host.add_argument('-a', '--all-interfaces', action='store_const', dest='host', const='0.0.0.0',
                      help="bind every interface (same as --host 0.0.0.0)")
    p.add_argument('-p', '--port', type=int, default=None,
                   help="port to listen on (default: $PORT or 5000)")
    p.add_argument('--summaries-db', default=SUMMARIES_DB_PATH,
                   help=f"stories database (default: {os.path.relpath(SUMMARIES_DB_PATH)})")
    p.add_argument('--emails-db', default=EMAILS_DB_PATH,
                   help=f"emails database (default: {os.path.relpath(EMAILS_DB_PATH)})")
    p.add_argument('--hash-password', action='store_true',
                   help="prompt for a password, print its hash for [web].auth_password_hash, and exit")
    p.add_argument('--debug', action='store_true',
                   help="Flask debug mode (auto-reload + interactive debugger; never with --all-interfaces)")
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.hash_password:
        pw = getpass.getpass("Password: ")
        if not pw or pw != getpass.getpass("Repeat: "):
            raise SystemExit("Passwords empty or don't match.")
        print(generate_password_hash(pw))
        return
    if args.port is None:                      # resolve $PORT lazily so --help/--port never choke on it
        env = os.environ.get('PORT', '5000')
        try:
            args.port = int(env)
        except ValueError:
            parser.error(f"invalid $PORT value {env!r} (expected an integer; or pass --port)")
    exposed = not _is_loopback(args.host)
    if exposed and args.debug:
        raise SystemExit("Refusing --debug on a non-loopback host (the debugger allows code execution).")
    cfg = load_config()
    setup_logging(cfg)
    app = create_app(summaries_db=args.summaries_db, emails_db=args.emails_db, config=cfg)
    if app.config['AUTH_USER']:
        logger.info("HTTP Basic auth enabled for user %r", app.config['AUTH_USER'])
    if exposed and not app.config['AUTH_USER']:
        logger.warning("Listening beyond localhost (%s) -- no authentication; anyone who can reach "
                       "port %d can read emails and spend API credit via Ask.", args.host, args.port)
        logger.info("Newsman web UI → http://%s:%d", '127.0.0.1' if args.host in ('0.0.0.0', '::', '0', '::0') else args.host, args.port)
    else:
        logger.info("Newsman web UI → http://%s:%d", args.host, args.port)
    app.run(host=args.host, port=args.port, debug=args.debug)


if __name__ == '__main__':
    main()
