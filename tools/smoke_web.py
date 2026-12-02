"""Differential smoke test for the web UI's JSON API (stdlib only).

Starts `webserver.py` as a real subprocess on a free port against a pair of DBs
(default: temp COPIES of storage/emails.db + storage/summaries.db, so the real
ones are never touched), then checks every answer against an independent oracle
computed straight from SQLite / Python on the same files. curl would get the JSON;
this also says whether the JSON is *right*.

    python tools/smoke_web.py                          # copies of the real DBs
    python tools/smoke_web.py --terms ransom mitm lockbit
    python tools/smoke_web.py --emails-db E --summaries-db S   # use these files as-is
    python tools/smoke_web.py --ask "top 5 ransomware stories"  # + one live Ask AI call (paid)

Exit code 0 = all checks passed, 1 = a mismatch, 2 = the server didn't come up.
"""
import argparse
import json
import os
import pathlib
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_EMAILS = os.path.join(REPO, 'storage', 'emails.db')
REAL_SUMMARIES = os.path.join(REPO, 'storage', 'summaries.db')
DEFAULT_TERMS = ['ransom', 'ransomware', 'mitm', 'China']
STORY_MAX, EMAIL_MAX = 500, 1000          # the API's clamp limits (webserver._clamp_limit)


class Smoke:
    def __init__(self, base, emails_db, summaries_db):
        self.base = base
        # as_uri() percent-encodes '?', '#', '%' etc. so odd paths still open
        self.e = sqlite3.connect(pathlib.Path(emails_db).resolve().as_uri() + '?mode=ro', uri=True)
        self.s = sqlite3.connect(pathlib.Path(summaries_db).resolve().as_uri() + '?mode=ro', uri=True)
        self.results = []

    def get(self, path, **params):
        url = self.base + path + ('?' + urllib.parse.urlencode(params) if params else '')
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as ex:
            return ex.code, None

    def check(self, name, expected, got):
        self.results.append((name, expected == got, expected, got))

    def one(self, db, sql, *args):
        return db.execute(sql, args).fetchone()[0]

    # ---- checks ---------------------------------------------------------------
    def stats(self):
        _, st = self.get('/api/stats')
        self.check('stats.stories', self.one(self.s, 'SELECT COUNT(*) FROM stories'), st['stories'])
        self.check('stats.emails', self.one(self.e, 'SELECT COUNT(*) FROM emails'), st['emails'])
        done = self.one(self.s, "SELECT COUNT(*) FROM summarized_emails "
                                "WHERE COALESCE(status,'ok') = 'ok'")
        self.check('stats.summarized_emails', done, st['summarized_emails'])
        self.check('stats.coverage sums to emails', st['emails'],
                   sum(c['emails'] for c in st['coverage']))
        return st

    def stories(self, term):
        n = self.one(self.s, "SELECT COUNT(*) FROM stories_fts WHERE stories_fts MATCH ?",
                     f'"{term}"*' if len(term) >= 4 else f'"{term}"')   # mirrors SummaryDB._where
        _, rows = self.get('/api/stories', text=term, limit=STORY_MAX)
        self.check(f'stories?text={term} count', min(n, STORY_MAX), len(rows))
        return n

    def emails(self, term):
        # Oracle is Python substring search, independent of the API's SQL LIKE.
        t = term.lower()
        n = sum(1 for subj, body in self.e.execute('SELECT subject, body FROM emails')
                if t in (subj or '').lower() or t in (body or '').lower())
        _, rows = self.get('/api/emails', text=term, limit=EMAIL_MAX)
        self.check(f'emails?text={term} count', min(n, EMAIL_MAX), len(rows))
        bad = [r['id'] for r in rows
               if t not in (r['subject'] or '').lower() and t not in (r.get('snippet') or '').lower()]
        self.check(f'emails?text={term} snippet/subject shows match', [], bad)
        self.check(f'emails?text={term} omits body', False, any('body' in r for r in rows))
        return n

    def email_detail(self):
        _, rows = self.get('/api/emails', limit=1)
        if not rows:
            return
        eid = rows[0]['id']
        _, d = self.get(f'/api/emails/{eid}')
        self.check('emails/<id> body round-trips',
                   self.one(self.e, 'SELECT body FROM emails WHERE id = ?', eid), d['body'])
        missing = self.one(self.e, 'SELECT COALESCE(MAX(id), 0) + 1 FROM emails')
        self.check('emails/<missing> is 404', 404, self.get(f'/api/emails/{missing}')[0])

    def limits(self):
        total = self.one(self.e, 'SELECT COUNT(*) FROM emails')
        self.check('emails?limit=-1 clamps to 1', min(1, total), len(self.get('/api/emails', limit=-1)[1]))
        self.check('emails?limit=abc uses default', min(100, total),
                   len(self.get('/api/emails', limit='abc')[1]))

    def urls(self):
        _, rows = self.get('/api/stories', limit=STORY_MAX)
        bad = [u for r in rows for u in r['urls']
               if not u.strip().lower().startswith(('http://', 'https://'))]
        self.check('stories urls are http(s) only', [], bad)

    def report(self):
        w = max(len(r[0]) for r in self.results)
        for name, ok, exp, got in self.results:
            line = f"{'PASS' if ok else 'FAIL'}  {name:<{w}}"
            if not ok:
                line += f"  expected={exp!r} got={got!r}"
            print(line)
        failed = sum(not r[1] for r in self.results)
        print(f"\n{len(self.results) - failed}/{len(self.results)} checks passed")
        return failed == 0


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--emails-db', help="use this emails DB as-is (default: temp copy of the real one)")
    ap.add_argument('--summaries-db', help="use this summaries DB as-is (default: temp copy)")
    ap.add_argument('--terms', nargs='+', default=DEFAULT_TERMS, help="search terms to cross-check")
    ap.add_argument('--ask', help="also POST one live Ask AI question (paid API call) and print it")
    args = ap.parse_args()

    tmp = None
    edb, sdb = args.emails_db, args.summaries_db
    if not (edb and sdb):
        tmp = tempfile.mkdtemp(prefix='newsman-smoke-')
        if not edb:
            edb = shutil.copy2(REAL_EMAILS, os.path.join(tmp, 'emails.db'))
        if not sdb:
            sdb = shutil.copy2(REAL_SUMMARIES, os.path.join(tmp, 'summaries.db'))

    port = free_port()
    base = f'http://127.0.0.1:{port}'
    log = open(os.path.join(tmp or tempfile.gettempdir(), 'smoke_server.log'), 'w')
    proc = subprocess.Popen([sys.executable, os.path.join(REPO, 'webserver.py'), '-p', str(port),
                             '--emails-db', edb, '--summaries-db', sdb],
                            cwd=REPO, stdout=log, stderr=subprocess.STDOUT)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + '/api/stats', timeout=2)
                break
            except OSError:
                if proc.poll() is not None:
                    break
                time.sleep(0.2)
        else:
            proc.poll()
        if proc.returncode is not None:
            print(f"server exited early (code {proc.returncode}); see {log.name}")
            return 2

        sm = Smoke(base, edb, sdb)
        print(f"server {base}  emails={edb}  summaries={sdb}\n")
        st = sm.stats()
        print(f"{st['stories']} stories, {st['summarized_emails']}/{st['emails']} emails summarized\n")
        print(f"{'term':<14}{'stories':>8}{'emails':>8}")
        for t in args.terms:
            ns, ne = sm.stories(t), sm.emails(t)
            print(f"{t:<14}{ns:>8}{ne:>8}")
        print()
        sm.email_detail()
        sm.limits()
        sm.urls()
        ok = sm.report()

        if args.ask:
            req = urllib.request.Request(base + '/api/query', method='POST',
                                         data=json.dumps({'question': args.ask}).encode(),
                                         headers={'Content-Type': 'application/json'})
            try:
                with urllib.request.urlopen(req, timeout=600) as r:
                    print(f"\n--- Ask AI: {args.ask}\n{json.loads(r.read())['answer']}")
            except urllib.error.HTTPError as ex:
                print(f"\n--- Ask AI failed: HTTP {ex.code} {ex.read().decode()[:500]}")
        return 0 if ok else 1
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        log.close()
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
