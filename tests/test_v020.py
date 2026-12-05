"""v0.2.0: story facets (regions/topics/cyber), promo rules, source passages, new pages."""
import base64
import json
import os
import sqlite3
import tempfile
import unittest
from typing import get_args
from unittest import mock

import webserver
from storage.database import DatabaseManager
from summaries import extract
from summaries.db import SummaryDB
from summaries.models import NewsletterExtraction, Region, Story, Topic
from summaries.source import find_source, split_blocks


def _tmp():
    fd, p = tempfile.mkstemp(suffix='.db'); os.close(fd); os.remove(p)
    return p


CYBER = dict(title="Volt Typhoon hits routers", summary="Chinese hackers exploited SOHO routers.",
             category="cyber-incident", keywords=["Volt Typhoon", "routers"], urls=[],
             regions=["asia", "north-america"], topics=["security", "international"],
             devices=["edge routers", "Routers"], attack_methods=["zero-day exploitation"])


class TestStoryModel(unittest.TestCase):
    def test_new_fields_default_empty_for_old_payloads(self):
        st = Story(title="t", summary="s", category="other")
        self.assertEqual((st.regions, st.topics, st.devices, st.attack_methods), ([], [], [], []))

    def test_all_tags_merges_cyber_facets_and_dedups_casefold(self):
        st = Story(**{**CYBER, 'regions': ['global', 'asia']})
        self.assertEqual(st.all_tags(), ["Volt Typhoon", "routers", "edge routers",
                                         "zero-day exploitation"])

    def test_invalid_enum_rejected(self):
        with self.assertRaises(Exception):
            Story(title="t", summary="s", category="other", regions=["mars"])
        with self.assertRaises(Exception):
            Story(title="t", summary="s", category="other", topics=["gossip"])

    def test_user_requested_topics_and_regions_present(self):
        for t in ("politics", "economics", "arts", "culture", "business", "science", "international"):
            self.assertIn(t, get_args(Topic))
        self.assertIn("asia", get_args(Region))


class TestExtractionPrompt(unittest.TestCase):
    def test_schema_requires_facets_with_enums_matching_models(self):
        item = extract.RECORD_SCHEMA['properties']['stories']['items']
        for f in ("regions", "topics", "devices", "attack_methods"):
            self.assertIn(f, item['required'])
        self.assertEqual(item['properties']['regions']['items']['enum'], list(get_args(Region)))
        self.assertEqual(item['properties']['topics']['items']['enum'], list(get_args(Topic)))
        self.assertFalse(item['additionalProperties'])

    def test_promo_rule_in_counter_and_extractor(self):
        for sysprompt in (extract.EXTRACT_SYSTEM, extract.COUNT_SYSTEM):
            self.assertIn(extract.PROMO_RULE, sysprompt)
        for phrase in ("download our app", "personalised article-recommendation", "reading history"):
            self.assertIn(phrase, extract.PROMO_RULE)

    def test_cyber_tagging_instructions(self):
        p = extract.EXTRACT_SYSTEM
        for phrase in ("devices", "attack_methods", "CONOP", "must ALWAYS", "regions"):
            self.assertIn(phrase, p)

    def test_schema_output_validates_into_model(self):
        payload = {"stories": [CYBER]}
        self.assertEqual(NewsletterExtraction.model_validate(payload).stories[0].devices,
                         ["edge routers", "Routers"])

    def test_store_response_records_prompt_version(self):
        p = _tmp()
        db = SummaryDB(p); db.init_db()
        msg = mock.Mock(stop_reason='end_turn', content=[mock.Mock(type='text', text=json.dumps({"stories": [CYBER]}))])
        row = {'message_id': '<a@x>', 'label': 'Risky-Biz', 'sender': 's', 'subject': 'S',
               'timestamp': 1, 'injection_flags': ''}
        self.assertEqual(extract._store_response(db, row, msg, 'm'), 1)
        st = db.search_stories()[0]
        self.assertEqual(st['prompt_version'], extract.PROMPT_VERSION)
        self.assertEqual(st['regions'], ["asia", "north-america"])
        db.close(); os.remove(p)


class TestSummaryDbFacets(unittest.TestCase):
    def setUp(self):
        self.p = _tmp()
        self.db = SummaryDB(self.p); self.db.init_db()
        self.cyber = self.db.add_story(Story(**CYBER), message_id="<1@x>", label="Risky-Biz", published_ts=10)
        self.econ = self.db.add_story(
            Story(title="ECB holds rates", summary="The ECB kept rates.", category="policy",
                  keywords=["ECB"], regions=["europe"], topics=["economics"]),
            message_id="<2@x>", label="Economist/World in Brief", published_ts=20)
        self.old = self.db.add_story(Story(title="Legacy", summary="old story", category="other"),
                                     message_id="<2@x>", label="Economist/World in Brief", published_ts=20)

    def tearDown(self):
        self.db.close(); os.remove(self.p)

    def test_region_and_topic_filters_are_exact(self):
        self.assertEqual(self.db.count_stories(region="asia"), 1)
        self.assertEqual(self.db.count_stories(region="europe"), 1)
        self.assertEqual(self.db.count_stories(region="as"), 0)          # no substring match
        self.assertEqual(self.db.count_stories(topic="economics"), 1)
        self.assertEqual(self.db.count_stories(topic="security", region="north-america"), 1)
        self.assertEqual(self.db.count_stories(topic="security", region="europe"), 0)

    def test_facets_are_searchable_as_tags_and_fulltext(self):
        self.assertEqual(self.db.count_stories(keyword="zero-day"), 1)
        self.assertEqual(self.db.count_stories(keyword="edge routers"), 1)
        self.assertEqual(self.db.count_stories(text="exploitation"), 1)
        self.assertEqual(self.db.count_stories(text="north america"), 1)   # region words in FTS
        self.assertEqual(self.db.count_stories(text="economics"), 1)       # topic words in FTS
        self.assertEqual(self.db.count_stories(keyword="asia"), 0)         # but not as tags
        kws = self.db.keywords_for([self.cyber])[self.cyber]
        self.assertEqual(len(kws), len({k.casefold() for k in kws}))    # Routers/routers deduped

    def test_facet_counts_and_row_decoding(self):
        self.assertEqual(self.db.facet_counts('regions'), {"asia": 1, "north-america": 1, "europe": 1})
        self.assertEqual(self.db.facet_counts('topics')["security"], 1)
        with self.assertRaises(ValueError):
            self.db.facet_counts('title; DROP TABLE stories')
        old = self.db.get_story(self.old)
        self.assertEqual((old['regions'], old['devices']), ([], []))
        self.assertIsNone(self.db.get_story(999))

    def test_stories_for_email(self):
        ids = [s['id'] for s in self.db.stories_for_email("<2@x>", "Economist/World in Brief")]
        self.assertEqual(ids, [self.econ, self.old])

    def test_migrates_pre_v020_schema(self):
        p = _tmp()
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE stories (id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT NOT NULL,"
                  " label TEXT NOT NULL, sender TEXT, email_subject TEXT, published_ts INTEGER, title TEXT,"
                  " summary TEXT, category TEXT, urls TEXT, injection_flags TEXT DEFAULT '', model TEXT,"
                  " extracted_ts INTEGER)")
        c.execute("INSERT INTO stories (message_id, label, title, summary, category, urls) "
                  "VALUES ('<o@x>', 'L', 'old', 's', 'other', '[]')")
        c.commit(); c.close()
        db = SummaryDB(p); db.init_db(); db.init_db()                  # idempotent
        st = db.search_stories()[0]
        self.assertEqual((st['title'], st['regions'], st['topics'], st['prompt_version']), ('old', [], [], ''))
        self.assertEqual(db.count_stories(region="asia"), 0)
        db.close(); os.remove(p)


ROUNDUP = """Today's top stories

▸ The ECB held interest rates at 2% on Thursday, citing sticky services inflation in the euro area.

▸ Japan's parliament elected a new prime minister after a coalition deal between two parties.

▸ Brazil's Supreme Court ordered the arrest of a former minister over a coup plot.

---

Download The Economist app for iOS and Android.

Read more <https://example.com/brazil-court>"""


class TestSourcePassages(unittest.TestCase):
    sibs = [
        {'id': 1, 'title': 'ECB holds interest rates', 'summary': 'The ECB kept rates at 2%, citing services inflation.',
         'keywords': ['ECB', 'interest rates', 'inflation'], 'urls': []},
        {'id': 2, 'title': 'Japan elects new prime minister', 'summary': 'Japan parliament picked a prime minister after a coalition deal.',
         'keywords': ['Japan', 'prime minister'], 'urls': []},
        {'id': 3, 'title': 'Brazil court orders arrest of ex-minister', 'summary': 'Arrest ordered over a coup plot.',
         'keywords': ['Brazil', 'Supreme Court', 'coup'], 'urls': ['https://example.com/brazil-court']},
    ]

    def test_split_blocks_drops_dividers_and_blanks(self):
        blocks = split_blocks(ROUNDUP)
        self.assertNotIn('---', blocks)
        self.assertEqual(blocks[0], "Today's top stories")

    def test_each_roundup_item_gets_its_own_paragraph(self):
        for st, needle in zip(self.sibs, ("ECB held", "Japan's parliament", "Brazil's Supreme Court")):
            r = find_source(st, self.sibs, ROUNDUP)
            self.assertEqual(r['mode'], 'excerpt')
            joined = '\n'.join(r['passages'])
            self.assertIn(needle, joined, st['title'])
            for other in ("ECB held", "Japan's parliament", "Brazil's Supreme Court"):
                if other != needle:
                    self.assertNotIn(other, joined, f"{st['title']} leaked {other}")
            self.assertNotIn("Download The Economist app", joined)

    def test_url_in_block_attracts_its_story(self):
        r = find_source(self.sibs[2], self.sibs, ROUNDUP)
        self.assertTrue(any('example.com/brazil-court' in p or "Brazil's" in p for p in r['passages']))

    def test_single_story_email_returns_whole_body(self):
        r = find_source(self.sibs[0], [self.sibs[0]], ROUNDUP)
        self.assertEqual(r['mode'], 'whole')
        self.assertIn("Japan's parliament", r['passages'][0])

    def test_unmatched_and_empty(self):
        st = {'id': 9, 'title': 'zzzz qqqq', 'summary': 'xxyyzz', 'keywords': []}
        self.assertEqual(find_source(st, self.sibs + [st], ROUNDUP)['mode'], 'unmatched')
        self.assertEqual(find_source(self.sibs[0], self.sibs, '')['mode'], 'unmatched')

    def test_story_missing_from_siblings_still_works(self):
        r = find_source(self.sibs[1], [self.sibs[0], self.sibs[2]], ROUNDUP)
        self.assertIn("Japan's parliament", '\n'.join(r['passages']))

    def test_output_capped(self):
        body = '\n\n'.join(f"ECB interest rates paragraph {i} " + 'word ' * 400 for i in range(40))
        r = find_source(self.sibs[0], [self.sibs[0]], body)
        self.assertLessEqual(sum(len(p) for p in r['passages']), 6000)
        self.assertTrue(r['truncated'])


class WebV020Base(unittest.TestCase):
    config = {'llm': {'api_key': 'test'}}

    def setUp(self):
        self.spath, self.epath = _tmp(), _tmp()
        s = SummaryDB(self.spath); s.init_db()
        self.cyber = s.add_story(Story(**CYBER), message_id="<r@x>", label="Risky-Biz", published_ts=1790000000)
        self.ecb = s.add_story(Story(title="ECB holds interest rates", summary="The ECB kept rates at 2%.",
                                     category="policy", keywords=["ECB"], regions=["europe"], topics=["economics"]),
                               message_id="<w@x>", label="Economist/World in Brief", published_ts=1790000000)
        self.japan = s.add_story(Story(title="Japan elects new prime minister", summary="Japan parliament picked a PM.",
                                       category="geopolitics", keywords=["Japan"], regions=["asia"], topics=["politics"]),
                                 message_id="<w@x>", label="Economist/World in Brief", published_ts=1790000000)
        self.orphan = s.add_story(Story(title="Gone", summary="email deleted", category="other"),
                                  message_id="<gone@x>", label="X", published_ts=1)
        s.close()
        e = DatabaseManager(self.epath); e.init_db()
        e.insert_email("World in Brief", ROUNDUP, 1790000000, "wib@economist.com",
                       "Economist/World in Brief", message_id="<w@x>")
        e.insert_email("Risky Bulletin", "Volt Typhoon exploited edge routers with a zero-day.", 1790000000,
                       "r@ghost.io", "Risky-Biz", message_id="<r@x>", injection_flags="exfiltration")
        e.close()
        self.app = webserver.create_app(summaries_db=self.spath, emails_db=self.epath, config=self.config)
        self.c = self.app.test_client()

    def tearDown(self):
        for p in (self.spath, self.epath):
            if os.path.exists(p):
                os.remove(p)


class TestPagesV020(WebV020Base):
    def test_three_pages_render_with_nav(self):
        for path, marker in (('/', b'Your newsletters, distilled'), ('/browse', b'id="panel-stories"'),
                             ('/ask', b'id="ask-form"')):
            r = self.c.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn(marker, r.data)
            for link in (b'href="/browse"', b'href="/ask"', b'href="/"'):
                self.assertIn(link, r.data, path)

    def test_ask_is_its_own_page_not_a_tab(self):
        self.assertNotIn(b'panel-ask', self.c.get('/browse').data)
        self.assertNotIn(b'Asking is switched off', self.c.get('/ask').data)

    def test_ask_page_disabled_state(self):
        app = webserver.create_app(summaries_db=self.spath, emails_db=self.epath,
                                   config={'web': {'ask_enabled': False}})
        d = app.test_client().get('/ask').data
        self.assertIn(b'Asking is switched off', d)
        self.assertIn(b'const ASK_ENABLED = false', d)

    def test_static_assets_served(self):
        for f in ('style.css', 'app.js'):
            r = self.c.get('/static/' + f)
            self.assertEqual(r.status_code, 200)
            r.close()

    def test_browse_dropdowns_list_every_region_and_topic(self):
        d = self.c.get('/browse').data
        for v in list(get_args(Region)) + list(get_args(Topic)):
            self.assertIn(f'value="{v}"'.encode(), d)


class TestApiV020(WebV020Base):
    def test_story_out_carries_facets(self):
        st = next(s for s in self.c.get('/api/stories').get_json() if s['id'] == self.cyber)
        self.assertEqual(st['devices'], ["edge routers", "Routers"])
        self.assertEqual(st['attack_methods'], ["zero-day exploitation"])
        self.assertEqual(st['regions'], ["asia", "north-america"])
        self.assertEqual(st['topics'], ["security", "international"])

    def test_region_topic_filters_and_total_header(self):
        r = self.c.get('/api/stories?region=asia')
        self.assertEqual({s['id'] for s in r.get_json()}, {self.cyber, self.japan})
        self.assertEqual(r.headers['X-Total-Count'], '2')
        self.assertEqual([s['id'] for s in self.c.get('/api/stories?region=asia&topic=politics').get_json()], [self.japan])
        self.assertEqual(self.c.get('/api/stories?region=nowhere').get_json(), [])

    def test_facets_endpoint(self):
        d = self.c.get('/api/facets').get_json()
        self.assertEqual(d['regions']['asia'], 2)
        self.assertEqual(d['topics']['economics'], 1)
        self.assertEqual((d['tagged_stories'], d['stories']), (3, 4))
        self.assertEqual(d['categories']['policy'], 1)

    def test_source_excerpt_for_roundup_story(self):
        d = self.c.get(f'/api/stories/{self.japan}/source').get_json()
        self.assertEqual(d['mode'], 'excerpt')
        self.assertEqual(d['siblings'], 2)
        joined = '\n'.join(d['passages'])
        self.assertIn("Japan's parliament", joined)
        self.assertNotIn("ECB held", joined)
        self.assertEqual(d['newsletter'], 'Economist/World in Brief')
        full = self.c.get(f"/api/emails/{d['email_id']}").get_json()
        self.assertIn("Japan's parliament", full['body'])

    def test_source_single_story_whole_and_flag_passthrough(self):
        d = self.c.get(f'/api/stories/{self.cyber}/source').get_json()
        self.assertEqual(d['mode'], 'whole')
        self.assertEqual(d['injection_flags'], 'exfiltration')

    def test_source_missing_email_and_unknown_story(self):
        self.assertEqual(self.c.get(f'/api/stories/{self.orphan}/source').get_json()['mode'], 'missing')
        self.assertEqual(self.c.get('/api/stories/99999/source').status_code, 404)


class TestAuthCoversNewRoutes(WebV020Base):
    config = {'web': {'auth_user': 'guest'}}

    def setUp(self):
        from werkzeug.security import generate_password_hash
        self.config = {'web': {'auth_user': 'guest', 'auth_password_hash': generate_password_hash('mellon')}}
        super().setUp()

    def test_everything_requires_auth(self):
        for path in ('/', '/browse', '/ask', '/static/app.js', '/api/facets', f'/api/stories/{self.ecb}/source'):
            self.assertEqual(self.c.get(path).status_code, 401, path)
        ok = {'Authorization': 'Basic ' + base64.b64encode(b'guest:mellon').decode()}
        for path in ('/', '/browse', '/ask', '/api/facets'):
            self.assertEqual(self.c.get(path, headers=ok).status_code, 200, path)


if __name__ == '__main__':
    unittest.main()


class _FakeStream:
    def __init__(self, msg): self.msg = msg
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def get_final_message(self): return self.msg


class TestSyncExtractionRobustness(unittest.TestCase):
    """The sync path streams (64k max_tokens) and survives transient per-email failures."""
    def setUp(self):
        self.p = _tmp()
        self.db = SummaryDB(self.p); self.db.init_db()
        self.rows = [{'message_id': f'<{i}@x>', 'label': 'L', 'subject': f'S{i}', 'sender': 's',
                      'timestamp': 1, 'body': 'b', 'injection_flags': ''} for i in range(3)]
        ok = mock.Mock(stop_reason='end_turn', usage=None,
                       content=[mock.Mock(type='text', text=json.dumps({"stories": [CYBER]}))])
        self.ok = ok
        self.client = mock.Mock()
        self.client.messages.create.return_value = mock.Mock(
            usage=None, content=[mock.Mock(type='text', text='{"count": 1, "is_list_of_items": false}')])

    def tearDown(self):
        self.db.close(); os.remove(self.p)

    def test_streams_with_large_max_tokens_not_create(self):
        self.client.messages.stream.side_effect = lambda **kw: _FakeStream(self.ok)
        done, total = extract._extract_sync(self.client, 'm', 'c', self.db, self.rows)
        self.assertEqual((done, total), (3, 3))
        kw = self.client.messages.stream.call_args.kwargs
        self.assertEqual(kw['max_tokens'], extract.EXTRACT_MAX_TOKENS)
        self.assertGreater(extract.EXTRACT_MAX_TOKENS, 16000)

    def test_transient_error_retried_then_skipped_without_ledger_row(self):
        calls = {'n': 0}
        def stream(**kw):
            calls['n'] += 1
            subject = kw['messages'][0]['content']
            if 'S1' in subject:                      # email 1 fails twice -> skipped
                raise ConnectionResetError('reset')
            if 'S2' in subject and calls['n'] == 4:  # email 2 fails once -> retried, succeeds
                raise ConnectionResetError('reset')
            return _FakeStream(self.ok)
        self.client.messages.stream.side_effect = stream
        done, _ = extract._extract_sync(self.client, 'm', 'c', self.db, self.rows)
        self.assertEqual(done, 2)
        self.assertEqual(self.db.summarized_keys(), {('<0@x>', 'L'), ('<2@x>', 'L')})

    def test_auth_error_aborts_run(self):
        import anthropic
        err = anthropic.AuthenticationError('bad key', response=mock.Mock(status_code=401), body=None)
        self.client.messages.stream.side_effect = err
        with self.assertRaises(anthropic.AuthenticationError):
            extract._extract_sync(self.client, 'm', 'c', self.db, self.rows)
