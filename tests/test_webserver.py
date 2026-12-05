"""Tests for the local web UI (Flask test client; temp DBs; mocked LLM query)."""
import os
import tempfile
import unittest
from unittest import mock

import webserver
from storage.database import DatabaseManager
from summaries.db import SummaryDB
from summaries.models import Story


class WebBase(unittest.TestCase):
    def setUp(self):
        fd, self.spath = tempfile.mkstemp(suffix='.db'); os.close(fd); os.remove(self.spath)
        fd, self.epath = tempfile.mkstemp(suffix='.db'); os.close(fd); os.remove(self.epath)

        s = SummaryDB(self.spath); s.init_db()
        s.add_story(Story(title="KillSec dismantled",
                          summary="Europol arrested KillSec ransomware operators.",
                          category="cyber-incident", keywords=["KillSec", "Europol"], urls=["https://x/1"]),
                    message_id="<m1@x>", label="Risky-Biz", published_ts=1790000000)
        s.add_story(Story(title="Weibo gift drama", summary="A viral thread about gifts.",
                          category="trend", keywords=["Weibo"], urls=[]),
                    message_id="<m2@x>", label="China Watching/Chinese-Doom-Scroll",
                    published_ts=1789000000)
        s.quarantine_email("<evil@x>", "Suspicious", "bad", "a@b", 1, "instruction_override")
        s.close()

        e = DatabaseManager(self.epath); e.init_db()
        e.insert_email("Risky Bulletin", "full body one", 1790000000, "r@ghost.io",
                       "Risky-Biz", message_id="<m1@x>")
        e.insert_email("Weekly roundup", "flagged body", 1789000000, "a@evil.com",
                       "Suspicious", message_id="<evil@x>", injection_flags="instruction_override")
        e.close()

        self.app = webserver.create_app(summaries_db=self.spath, emails_db=self.epath,
                                        config={'llm': {'api_key': 'test'}})
        self.c = self.app.test_client()

    def tearDown(self):
        for p in (self.spath, self.epath):
            if os.path.exists(p):
                os.remove(p)


class TestPages(WebBase):
    def test_index_loads(self):
        r = self.c.get('/')
        self.assertEqual(r.status_code, 200)
        self.assertIn(b'Newsman', r.data)

    def test_stats(self):
        d = self.c.get('/api/stats').get_json()
        self.assertEqual(d['stories'], 2)
        self.assertEqual(d['emails'], 2)
        self.assertEqual(d['quarantined'], 1)

    def test_labels(self):
        labels = {l['label'] for l in self.c.get('/api/labels').get_json()}
        self.assertEqual(labels, {"Risky-Biz", "China Watching/Chinese-Doom-Scroll"})


class TestStoriesApi(WebBase):
    def test_all(self):
        self.assertEqual(len(self.c.get('/api/stories').get_json()), 2)

    def test_fulltext(self):
        rows = self.c.get('/api/stories?text=ransomware').get_json()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['title'], "KillSec dismantled")

    def test_keyword_tag(self):
        rows = self.c.get('/api/stories?keyword=Weibo').get_json()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['category'], "trend")

    def test_category_filter(self):
        rows = self.c.get('/api/stories?category=cyber-incident').get_json()
        self.assertEqual(len(rows), 1)

    def test_label_filter(self):
        rows = self.c.get('/api/stories?label=Doom-Scroll').get_json()
        self.assertEqual(len(rows), 1)

    def test_limit(self):
        self.assertEqual(len(self.c.get('/api/stories?limit=1').get_json()), 1)

    def test_story_shape_has_citation_link(self):
        r = self.c.get('/api/stories?text=ransomware').get_json()[0]
        self.assertIn('rfc822msgid', r['source_email_link'])
        self.assertEqual(r['urls'], ["https://x/1"])
        self.assertRegex(r['date'], r'\d{4}-\d{2}-\d{2}')


class TestEmailsApi(WebBase):
    def test_list(self):
        self.assertEqual(len(self.c.get('/api/emails').get_json()), 2)

    def test_flagged_only(self):
        rows = self.c.get('/api/emails?flagged=1').get_json()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['injection_flags'], "instruction_override")

    def test_list_excludes_body(self):
        self.assertNotIn('body', self.c.get('/api/emails').get_json()[0])

    def test_detail_has_body(self):
        eid = self.c.get('/api/emails').get_json()[0]['id']
        d = self.c.get(f'/api/emails/{eid}').get_json()
        self.assertIn('body', d)
        self.assertTrue(d['body'])

    def test_detail_404(self):
        self.assertEqual(self.c.get('/api/emails/99999').status_code, 404)

    def test_email_labels(self):
        labels = {l['label'] for l in self.c.get('/api/email_labels').get_json()}
        self.assertEqual(labels, {"Risky-Biz", "Suspicious"})


class TestQueryApi(WebBase):
    def test_query_mocked(self):
        orig = webserver._run_nl_query
        webserver._run_nl_query = lambda q, config, **kw: f"ANSWER to: {q}"
        try:
            d = self.c.post('/api/query', json={'question': 'how many?'}).get_json()
            self.assertEqual(d['answer'], "ANSWER to: how many?")
        finally:
            webserver._run_nl_query = orig

    def test_query_uses_app_db_paths(self):
        # Ask AI must search the same DBs the UI is browsing (--summaries-db/--emails-db).
        seen = {}
        orig = webserver._run_nl_query
        webserver._run_nl_query = lambda q, config, **kw: seen.update(kw) or "ok"
        try:
            self.c.post('/api/query', json={'question': 'x'})
            self.assertEqual(seen, {'summaries_db': self.spath, 'emails_db': self.epath})
        finally:
            webserver._run_nl_query = orig

    def test_query_empty_400(self):
        self.assertEqual(self.c.post('/api/query', json={'question': '  '}).status_code, 400)

    def test_query_error_500(self):
        orig = webserver._run_nl_query

        def boom(q, config, **kw):
            raise RuntimeError("nope")
        webserver._run_nl_query = boom
        try:
            r = self.c.post('/api/query', json={'question': 'x'})
            self.assertEqual(r.status_code, 500)
            self.assertIn('RuntimeError', r.get_json()['error'])
        finally:
            webserver._run_nl_query = orig

    def test_query_missing_key_400(self):
        orig = webserver._run_nl_query

        def needs_key(q, config, **kw):
            raise SystemExit("Set [llm].api_key in newsletter.toml to use the summarizer.")
        webserver._run_nl_query = needs_key
        try:
            r = self.c.post('/api/query', json={'question': 'x'})
            self.assertEqual(r.status_code, 400)
        finally:
            webserver._run_nl_query = orig


class TestHelpers(unittest.TestCase):
    def test_uses_shared_date_helpers(self):
        from summaries.db import day_end, day_start
        self.assertIs(webserver.day_start, day_start)
        self.assertIs(webserver.day_end, day_end)

    def test_story_out_no_message_id(self):
        out = webserver._story_out({"title": "t", "summary": "s", "label": "L",
                                    "category": "other", "published_ts": 0, "message_id": ""})
        self.assertEqual(out['source_email_link'], '')
        self.assertEqual(out['date'], '')


class TestApiHardening(WebBase):
    def test_story_urls_only_http(self):
        s = SummaryDB(self.spath); s.init_db()
        s.add_story(Story(title="Sneaky", summary="x", category="trend", keywords=["sneaky"],
                          urls=["javascript:alert(1)", "https://ok.example", " JavaScript:x",
                                "data:text/html,x", "http://also.ok", "//evil"]),
                    message_id="<m3@x>", label="Risky-Biz", published_ts=1790000100)
        s.close()
        d = self.c.get('/api/stories?keyword=sneaky').get_json()
        self.assertEqual(d[0]['urls'], ["https://ok.example", "http://also.ok"])

    def test_limit_garbage_and_clamped(self):
        for path in ('/api/stories', '/api/emails'):
            for lim in ('abc', '', '-1', '0', '999999999'):
                with self.subTest(path=path, limit=lim):
                    r = self.c.get(f'{path}?limit={lim}')
                    self.assertEqual(r.status_code, 200)
        self.assertEqual(webserver._clamp_limit('abc', 50, 500), 50)
        self.assertEqual(webserver._clamp_limit('-1', 50, 500), 1)
        self.assertEqual(webserver._clamp_limit('99999', 50, 500), 500)
        self.assertEqual(webserver._clamp_limit(None, 50, 500), 50)
        self.assertEqual(webserver._clamp_limit('7', 50, 500), 7)

    def test_negative_limit_not_unbounded(self):
        s = SummaryDB(self.spath); s.init_db()
        s.add_story(Story(title="Extra", summary="x", category="trend", keywords=[], urls=[]),
                    message_id="<m4@x>", label="Risky-Biz", published_ts=1790000200)
        s.close()
        self.assertEqual(len(self.c.get('/api/stories?limit=-1').get_json()), 1)
        self.assertEqual(len(self.c.get('/api/emails?limit=-1').get_json()), 1)

    def test_until_is_inclusive_of_end_day(self):
        import datetime
        noon = int(datetime.datetime(2026, 10, 12, 12, 0).timestamp())
        s = SummaryDB(self.spath); s.init_db()
        s.add_story(Story(title="Midday", summary="x", category="trend", keywords=["midday"], urls=[]),
                    message_id="<m5@x>", label="Risky-Biz", published_ts=noon)
        s.close()
        d = self.c.get('/api/stories?since=2026-10-12&until=2026-10-12').get_json()
        self.assertEqual([x['title'] for x in d], ["Midday"])
        d = self.c.get('/api/stories?until=2026-10-11&keyword=midday').get_json()
        self.assertEqual(d, [])

    def test_until_inclusive_on_dst_fall_back_day(self):
        import datetime, time
        old = os.environ.get('TZ')
        def restore():
            if old is None:
                os.environ.pop('TZ', None)
            else:
                os.environ['TZ'] = old
            time.tzset()
        self.addCleanup(restore)
        os.environ['TZ'] = 'America/New_York'; time.tzset()
        late = int(datetime.datetime(2026, 11, 1, 23, 30).timestamp())
        s = SummaryDB(self.spath); s.init_db()
        s.add_story(Story(title="LateDst", summary="x", category="trend", keywords=[], urls=[]),
                    message_id="<m6@x>", label="Risky-Biz", published_ts=late)
        s.close()
        d = self.c.get('/api/stories?since=2026-11-01&until=2026-11-01&text=LateDst').get_json()
        self.assertEqual([x['title'] for x in d], ["LateDst"])


class TestSearchAndCoverage(WebBase):
    def test_stories_prefix_search(self):
        d = self.c.get('/api/stories?text=ransom').get_json()
        self.assertEqual([r['title'] for r in d], ["KillSec dismantled"])

    def test_emails_text_search_with_snippet(self):
        d = self.c.get('/api/emails?text=BODY%20ONE').get_json()
        self.assertEqual([r['subject'] for r in d], ["Risky Bulletin"])
        self.assertIn('body one', d[0]['snippet'])
        self.assertNotIn('body', d[0])

    def test_emails_text_search_composes_with_filters(self):
        self.assertEqual(self.c.get('/api/emails?text=body&flagged=1').get_json()[0]['subject'],
                         "Weekly roundup")
        self.assertEqual(self.c.get('/api/emails?text=body&label=Risky').get_json()[0]['subject'],
                         "Risky Bulletin")
        self.assertEqual(self.c.get('/api/emails?text=%25').get_json(), [])   # literal '%'

    def test_blank_text_means_no_filter(self):
        self.assertEqual(len(self.c.get('/api/emails?text=%20%20').get_json()), 2)

    def test_stats_coverage(self):
        d = self.c.get('/api/stats').get_json()
        self.assertEqual(d['summarized_emails'], 0)            # quarantined != summarized
        self.assertEqual(d['quarantined'], 1)
        cov = {c['label']: (c['emails'], c['summarized']) for c in d['coverage']}
        self.assertEqual(cov, {'Risky-Biz': (1, 0), 'Suspicious': (1, 0)})


class TestCli(unittest.TestCase):
    def parse(self, *argv):
        return webserver.build_parser().parse_args(list(argv))

    def test_defaults_localhost_only(self):
        a = self.parse()
        self.assertEqual(a.host, '127.0.0.1')
        self.assertFalse(a.debug)

    def test_all_interfaces(self):
        self.assertEqual(self.parse('--all-interfaces').host, '0.0.0.0')
        self.assertEqual(self.parse('-a').host, '0.0.0.0')

    def test_explicit_host_and_port(self):
        a = self.parse('--host', '192.168.1.20', '-p', '8080')
        self.assertEqual((a.host, a.port), ('192.168.1.20', 8080))

    def test_host_and_all_interfaces_conflict(self):
        with self.assertRaises(SystemExit):
            self.parse('--host', '10.0.0.1', '-a')

    def test_debug_refused_on_all_interfaces(self):
        orig_run = webserver.Flask.run
        webserver.Flask.run = lambda *a, **k: self.fail("server should not start")
        try:
            with self.assertRaises(SystemExit):
                webserver.main(['-a', '--debug'])
        finally:
            webserver.Flask.run = orig_run

    def _main_no_side_effects(self, argv):
        """Run main() with config/logging/server patched to fail if reached."""
        with mock.patch.object(webserver, 'load_config',
                               side_effect=AssertionError("load_config reached")), \
             mock.patch.object(webserver, 'setup_logging',
                               side_effect=AssertionError("setup_logging reached")), \
             mock.patch.object(webserver.Flask, 'run',
                               side_effect=AssertionError("server should not start")):
            webserver.main(argv)

    def test_debug_refused_on_non_loopback_hosts(self):
        for host in ('192.168.1.20', '0', '::0', '0.0.0.0', '::', 'example.com'):
            with self.subTest(host=host):
                with self.assertRaises(SystemExit) as cm:
                    self._main_no_side_effects(['--host', host, '--debug'])
                self.assertIn('Refusing', str(cm.exception))

    def test_is_loopback(self):
        for h in ('127.0.0.1', '127.1.2.3', '::1', 'localhost', 'LOCALHOST'):
            self.assertTrue(webserver._is_loopback(h), h)
        for h in ('192.168.1.20', '0', '::0', '0.0.0.0', '::', '10.0.0.1', 'example.com'):
            self.assertFalse(webserver._is_loopback(h), h)

    def test_warns_on_specific_non_loopback_host(self):
        with mock.patch.object(webserver, 'load_config', return_value={}), \
             mock.patch.object(webserver, 'setup_logging'), \
             mock.patch.object(webserver.Flask, 'run'), \
             self.assertLogs('newsletter.web', level='WARNING') as cm:
            webserver.main(['--host', '192.168.1.20', '--summaries-db', ':memory:',
                            '--emails-db', ':memory:'])
        self.assertIn('no authentication', '\n'.join(cm.output))

    def test_bad_port_env_does_not_break_parser_or_help(self):
        for bad in ('', 'http'):
            with self.subTest(PORT=bad), mock.patch.dict(os.environ, {'PORT': bad}):
                a = self.parse('--port', '8080')
                self.assertEqual(a.port, 8080)
                with self.assertRaises(SystemExit) as cm:
                    webserver.build_parser().parse_args(['--help'])
                self.assertEqual(cm.exception.code, 0)

    def test_bad_port_env_clean_error_when_used(self):
        with mock.patch.dict(os.environ, {'PORT': 'http'}):
            with self.assertRaises(SystemExit) as cm:
                self._main_no_side_effects([])
            self.assertEqual(cm.exception.code, 2)

    def test_port_env_used_when_valid_and_no_flag(self):
        with mock.patch.dict(os.environ, {'PORT': '6000'}), \
             mock.patch.object(webserver, 'load_config', return_value={}), \
             mock.patch.object(webserver, 'setup_logging'), \
             mock.patch.object(webserver.Flask, 'run') as run:
            webserver.main(['--summaries-db', ':memory:', '--emails-db', ':memory:'])
        self.assertEqual(run.call_args.kwargs['port'], 6000)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestScopeAndCounts(WebBase):
    """0.1.x UI clarity features: totals, per-email story status, overview, exact labels."""

    def setUp(self):
        super().setUp()
        s = SummaryDB(self.spath); s.init_db()
        s.record_email("<m1@x>", "Risky-Biz", 1)
        s.close()
        e = DatabaseManager(self.epath); e.init_db()
        e.insert_email("Unsummarized", "body three", 1791000000, "r@ghost.io",
                       "Risky-Biz", message_id="<m3@x>")
        e.insert_email("Sub-label issue", "body four", 1791000001, "n@x", "Risky-Biz/Extra",
                       message_id="<m4@x>")
        e.close()

    def test_version_exposed(self):
        from version import __version__
        self.assertEqual(self.c.get('/api/stats').get_json()['version'], __version__)
        self.assertIn(__version__.encode(), self.c.get('/').data)

    def test_total_count_header_ignores_limit(self):
        r = self.c.get('/api/emails?limit=1')
        self.assertEqual(len(r.get_json()), 1)
        self.assertEqual(r.headers['X-Total-Count'], '4')
        r = self.c.get('/api/stories?limit=1')
        self.assertEqual((len(r.get_json()), r.headers['X-Total-Count']), (1, '2'))

    def test_story_keywords_included(self):
        r = self.c.get('/api/stories?text=KillSec').get_json()[0]
        self.assertEqual(r['keywords'], ['KillSec', 'Europol'])

    def test_email_summary_status(self):
        rows = {r['subject']: r for r in self.c.get('/api/emails').get_json()}
        self.assertEqual((rows['Risky Bulletin']['summary_status'], rows['Risky Bulletin']['n_stories']),
                         ('summarized', 1))
        self.assertEqual(rows['Unsummarized']['summary_status'], 'not summarized')
        self.assertEqual(rows['Weekly roundup']['summary_status'], 'quarantined')

    def test_label_exact_vs_substring(self):
        self.assertEqual(self.c.get('/api/emails?label=Risky-Biz').headers['X-Total-Count'], '3')
        self.assertEqual(
            self.c.get('/api/emails?label=Risky-Biz&label_exact=1').headers['X-Total-Count'], '2')
        self.assertEqual(
            self.c.get('/api/stories?label=Risky&label_exact=1').headers['X-Total-Count'], '0')

    def test_overview_per_label_and_totals(self):
        ov = self.c.get('/api/overview').get_json()
        by = {l['label']: l for l in ov['labels']}
        rb = by['Risky-Biz']
        self.assertEqual((rb['emails'], rb['summarized'], rb['not_summarized'], rb['stories']),
                         (2, 1, 1, 1))
        self.assertEqual((rb['first'] != '', rb['last'] != ''), (True, True))
        sus = by['Suspicious']
        self.assertEqual((sus['flagged'], sus['quarantined'], sus['not_summarized']), (1, 1, 0))
        T = ov['totals']
        self.assertEqual((T['emails'], T['summarized'], T['quarantined'], T['flagged'], T['labels']),
                         (4, 1, 1, 1, 3))
        self.assertEqual(T['emails'], T['summarized'] + T['quarantined'] + T['not_summarized'])
        self.assertEqual(T['stories'], 2)
        self.assertEqual(T['keywords'], 3)


class TestAuth(WebBase):
    def setUp(self):
        super().setUp()
        import base64
        from werkzeug.security import generate_password_hash
        self.app = webserver.create_app(
            summaries_db=self.spath, emails_db=self.epath,
            config={'web': {'auth_user': 'guest',
                            'auth_password_hash': generate_password_hash('mellon')}})
        self.client = self.app.test_client()
        self.hdr = lambda u, p: {'Authorization': 'Basic ' + base64.b64encode(f'{u}:{p}'.encode()).decode()}

    def test_no_credentials_is_401_with_challenge(self):
        for path in ('/', '/api/stats', '/api/emails'):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 401, path)
            self.assertIn('Basic', r.headers['WWW-Authenticate'])
        self.assertEqual(self.client.post('/api/query', json={'question': 'x'}).status_code, 401)

    def test_wrong_credentials_rejected(self):
        self.assertEqual(self.client.get('/', headers=self.hdr('guest', 'nope')).status_code, 401)
        self.assertEqual(self.client.get('/', headers=self.hdr('root', 'mellon')).status_code, 401)

    def test_right_credentials_pass(self):
        self.assertEqual(self.client.get('/', headers=self.hdr('guest', 'mellon')).status_code, 200)
        self.assertEqual(self.client.get('/api/stats', headers=self.hdr('guest', 'mellon')).status_code, 200)

    def test_half_configured_refuses_to_start(self):
        with self.assertRaises(SystemExit):
            webserver.create_app(summaries_db=self.spath, emails_db=self.epath,
                                 config={'web': {'auth_user': 'guest'}})


class TestAskToggle(WebBase):
    def test_ask_disabled_returns_403_and_overview_says_so(self):
        app = webserver.create_app(summaries_db=self.spath, emails_db=self.epath,
                                   config={'llm': {'api_key': 'test'}, 'web': {'ask_enabled': False}})
        c = app.test_client()
        with mock.patch.object(webserver, '_run_nl_query') as run:
            r = c.post('/api/query', json={'question': 'x'})
        self.assertEqual(r.status_code, 403)
        run.assert_not_called()
        self.assertIs(c.get('/api/overview').get_json()['ask_enabled'], False)
        self.assertIs(self.c.get('/api/overview').get_json()['ask_enabled'], True)
