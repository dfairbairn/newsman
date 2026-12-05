"""Test servers for tools/browser_check.py: copies of the DBs in DIR, HTTP Basic auth
(guest/mellon), Ask stubbed so nothing is spent, plus an XSS probe story.
Run from the repo root: python tools/ui_stub_server.py DIR  (DIR holds emails.db + summaries.db COPIES)
"""
import os, sys, threading
sys.path.insert(0, os.getcwd())
from werkzeug.serving import make_server
from werkzeug.security import generate_password_hash
import webserver
from summaries.db import SummaryDB
from summaries.models import Story
D = sys.argv[1]
s = SummaryDB(f'{D}/summaries.db'); s.init_db()
s.add_story(Story(title='<img src=x onerror="window.__xss=1">XSS title', summary='<script>window.__xss=2</script> summary',
                  category='other', keywords=['"><script>window.__xss=3</script>', "o'neil"], urls=['javascript:window.__xss=4', 'https://example.com/ok'],
                  regions=['europe'], topics=['culture'], devices=['<b>dev</b>'], attack_methods=[]),
            message_id='<xss@x>', label='Zz-Test', published_ts=2000000000)
s.close()
ANSWER = ("## Ransomware this month\n\nThe **biggest** incidents were:\n\n- Kuwait hospitals [story](https://mail.google.com/mail/#search/x) \n"
          "- See https://example.com/report for more\n1. numbered item\n\n<script>window.__xss=5</script> and [bad](javascript:window.__xss=6)")
webserver._run_nl_query = lambda q, cfg, **kw: ANSWER + f"\n\nYou asked: {q}"
auth = {'auth_user': 'guest', 'auth_password_hash': generate_password_hash('mellon')}
apps = [(5091, {'llm': {'api_key': 'x'}, 'web': {**auth}}),
        (5092, {'web': {**auth, 'ask_enabled': False}})]
for port, cfg in apps:
    app = webserver.create_app(summaries_db=f'{D}/summaries.db', emails_db=f'{D}/emails.db', config=cfg)
    srv = make_server('127.0.0.1', port, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
print('ready', flush=True)
threading.Event().wait()
