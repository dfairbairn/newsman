"""Cheap-model-first extraction: routing, review checks, escalation, resumable batches,
prompt caching. No network: the Anthropic client is faked."""
import json
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from storage.database import DatabaseManager
from summaries import extract
from summaries.db import SummaryDB
from summaries.models import Story
from summaries.review import review_email, rule_names

HAIKU, SONNET, COUNTER = 'claude-haiku-5-5', 'claude-sonnet-5-5', 'counter-model'

BODY = ("Ransomware gang LockBit hit the Port of Rotterdam logistics systems on Monday, "
        "halting container cranes for twelve hours <https://example.com/lockbit-port>\n\n"
        "Japan and the Philippines signed a reciprocal access agreement letting troops train "
        "on each other's soil, deepening defence ties amid tension with Beijing.\n\n"
        "Unsubscribe | Manage preferences")

GOOD = [
    dict(title="LockBit ransomware halts Port of Rotterdam cranes",
         summary="LockBit ransomware hit Port of Rotterdam logistics systems, halting container "
                 "cranes for twelve hours.",
         category="cyber-incident", keywords=["LockBit", "Port of Rotterdam"],
         urls=["https://example.com/lockbit-port"], regions=["europe"], topics=["security"],
         devices=["port logistics systems"], attack_methods=["ransomware"]),
    dict(title="Japan and Philippines sign reciprocal access agreement",
         summary="Japan and the Philippines signed a reciprocal access agreement so troops can "
                 "train on each other's soil, deepening defence ties.",
         category="geopolitics", keywords=["Japan", "Philippines"], urls=[],
         regions=["asia"], topics=["international"], devices=[], attack_methods=[]),
]


def stories(raw):
    return [Story.model_validate(d) for d in raw]


def bad_stories():
    """GOOD with the tags stripped from story 2 -> fails review (missing_tags)."""
    raw = json.loads(json.dumps(GOOD))
    raw[1]['topics'] = []
    return raw


def msg(raw_stories, stop='end_turn'):
    return NS(stop_reason=stop, usage=None,
              content=[NS(type='text', text=json.dumps({"stories": raw_stories}))])


def count_msg(n=2, is_list=True):
    return NS(stop_reason='end_turn', usage=None,
              content=[NS(type='text', text=json.dumps({"count": n, "is_list_of_items": is_list}))])


ROW = {'message_id': '<m1@x>', 'label': 'Risky-Biz', 'subject': 'Bulletin', 'sender': 's',
       'timestamp': 1, 'body': BODY, 'injection_flags': ''}


# --------------------------------------------------------------------------- #
class TestRouting(unittest.TestCase):
    def test_longest_prefix_route_wins(self):
        r = extract.Routing(HAIKU, {'Economist': SONNET, 'Economist/World in Brief': 'x'})
        self.assertEqual(r.model_for('Economist/World in Brief'), 'x')
        self.assertEqual(r.model_for('Economist/Drum Tower'), SONNET)
        self.assertEqual(r.model_for('Economist'), SONNET)
        self.assertEqual(r.model_for('EconomistX'), HAIKU)       # not a path prefix
        self.assertEqual(r.model_for('Risky-Biz'), HAIKU)

    def test_from_config(self):
        cfg = {'llm': {'extract_model': HAIKU, 'routes': {'Risky-Biz': SONNET}, 'review': True}}
        r = extract.routing_from_config(cfg)
        self.assertEqual((r.default, r.model_for('Risky-Biz'), r.escalate), (HAIKU, SONNET, SONNET))
        self.assertIsNone(extract.routing_from_config(cfg, review=False).escalate)
        forced = extract.routing_from_config(cfg, model='m')
        self.assertEqual((forced.default, forced.routes), ('m', {}))

    def test_review_off_by_default_and_never_escalates_to_itself(self):
        r = extract.routing_from_config({'llm': {}})
        self.assertIsNone(r.escalate)
        self.assertEqual(r.default, extract.DEFAULT_EXTRACT_MODEL)
        r = extract.Routing(SONNET, escalate=SONNET)
        self.assertFalse(r.should_escalate(SONNET))
        self.assertTrue(extract.Routing(HAIKU, escalate=SONNET).should_escalate(HAIKU))


class TestPromptCaching(unittest.TestCase):
    def test_system_prompts_carry_cache_control(self):
        for p, text in ((extract._extract_params(HAIKU, ROW, 2, True), extract.EXTRACT_SYSTEM),
                        (extract._count_params(HAIKU, ROW), extract.COUNT_SYSTEM)):
            self.assertEqual(p['system'], [{"type": "text", "text": text,
                                            "cache_control": {"type": "ephemeral"}}])
            # the per-email content stays in the user turn, after the cached prefix
            self.assertIn(BODY, p['messages'][0]['content'])

    def test_cost_estimate_halves_for_batch(self):
        self.assertAlmostEqual(extract.estimate_cost(SONNET, 1_000_000, 100_000), 3.0)
        self.assertAlmostEqual(extract.estimate_cost(SONNET + ' (batch)', 1_000_000, 100_000), 1.5)
        self.assertIsNone(extract.estimate_cost('unknown-model', 1, 1))


# --------------------------------------------------------------------------- #
class TestReviewRules(unittest.TestCase):
    def test_good_extraction_passes(self):
        self.assertEqual(review_email(BODY, stories(GOOD), 2, True), [])

    def test_count_mismatch(self):
        self.assertIn('count_mismatch', rule_names(review_email(BODY, stories(GOOD), 10, True)))
        # small counts are noise: 2 vs 1 is fine
        self.assertNotIn('count_mismatch', rule_names(review_email(BODY, stories(GOOD), 1, False)))
        self.assertEqual(review_email(BODY, [], 5, True), ['no_stories:0/5'])
        self.assertEqual(review_email(BODY, [], 1, False), [])      # promo-only email

    def test_missing_tags_and_cyber_facets(self):
        raw = bad_stories()
        raw[0]['devices'] = []
        self.assertEqual(set(rule_names(review_email(BODY, stories(raw), 2, True))),
                         {'missing_tags', 'cyber_facets_missing'})

    def test_promo_like(self):
        raw = json.loads(json.dumps(GOOD))
        raw[1]['title'] = "Download our app for iOS and Android"
        self.assertIn('promo_like', rule_names(review_email(BODY, stories(raw), 2, True)))
        for title in ("The Economist quiz winners and answers", "LlamaParse agentic OCR promotion",
                      "Agents Can Now Sign Up For Your App (WorkOS, sponsored)"):
            raw[1]['title'] = title
            self.assertIn('promo_like', rule_names(review_email(BODY, stories(raw), 2, True)), title)
        for title in ("LinkedIn and the art of self-promotion", "Nike's sales slump despite viral World Cup advert"):
            raw[1]['title'] = title
            self.assertNotIn('promo_like', rule_names(review_email(BODY, stories(raw), 2, True)), title)
        raw[1]['title'] = "SongTrivia2 data leak"
        raw[1]['summary'] = "A popular music quiz app leaked 1m user records."   # news, not a promo
        self.assertNotIn('promo_like', rule_names(review_email(BODY, stories(raw), 2, True)))
        raw[1]['summary'] = GOOD[1]['summary']
        raw[1]['title'] = "Promoted by DigitalOcean: deploy GPU droplets"
        self.assertIn('promo_like', rule_names(review_email(BODY, stories(raw), 2, True)))

    def test_invented_url(self):
        raw = json.loads(json.dumps(GOOD))
        raw[1]['urls'] = ["https://example.com/not-in-email"]
        self.assertIn('url_not_in_body:1', review_email(BODY, stories(raw), 2, True))
        raw[1]['urls'] = ["NOT A URL"]
        self.assertIn('url_not_in_body:1', review_email(BODY, stories(raw), 2, True))
        raw[1]['urls'] = ["example.com/plain"]                      # scheme-less but quoted
        self.assertNotIn('url_not_in_body',
                         rule_names(review_email(BODY + "\n\nexample.com/plain", stories(raw), 2, True)))
        sub = BODY + "\n\nRead <https://x.substack.com/subscribe?next=https%3A%2F%2Fx.substack.com%2Fp%2Fstory>"
        raw[1]['urls'] = ["https://x.substack.com/p/story"]           # decoded Substack link is real
        self.assertNotIn('url_not_in_body', rule_names(review_email(sub, stories(raw), 2, True)))
        raw[1]['urls'] = ["https://example.com/lockbit-port/"]     # trailing slash tolerated
        self.assertNotIn('url_not_in_body', rule_names(review_email(BODY, stories(raw), 2, True)))

    def test_ungrounded_story(self):
        raw = json.loads(json.dumps(GOOD))
        raw.append(dict(GOOD[1], title="Martian volcano erupts spectacularly",
                        summary="Olympus Mons erupted, astronomers said.", keywords=["Mars"]))
        self.assertIn('ungrounded', rule_names(review_email(BODY, stories(raw), 3, True)))

    def test_duplicates(self):
        raw = [GOOD[0], GOOD[0]]
        self.assertIn('duplicate_titles', rule_names(review_email(BODY, stories(raw), 2, True)))


# --------------------------------------------------------------------------- #
class _DbCase(unittest.TestCase):
    def setUp(self):
        self.db = SummaryDB(':memory:'); self.db.init_db()

    def tearDown(self):
        self.db.close()

    def story_rows(self, mid='<m1@x>'):
        return [dict(r) for r in self.db.conn.execute(
            "SELECT title, model, review_status FROM stories WHERE message_id=? ORDER BY id", (mid,))]

    def ledger(self, mid='<m1@x>'):
        r = self.db.conn.execute("SELECT * FROM summarized_emails WHERE message_id=?", (mid,)).fetchone()
        return dict(r) if r else None


class TestIngestResponse(_DbCase):
    R = extract.Routing(HAIKU, escalate=SONNET)

    def test_flagged_is_stored_then_replaced_by_escalation(self):
        n, esc, reasons = extract._ingest_response(self.db, ROW, msg(bad_stories()), HAIKU, 2, True, self.R)
        self.assertEqual((n, esc, reasons), (2, True, ['missing_tags']))
        self.assertEqual({r['review_status'] for r in self.story_rows()}, {'flagged'})
        self.assertTrue(self.db.is_summarized('<m1@x>', 'Risky-Biz'))   # nothing lost meanwhile
        self.assertEqual(json.loads(self.ledger()['review']), ['missing_tags'])

        n, esc, _ = extract._ingest_response(self.db, ROW, msg(GOOD), SONNET, 2, True, self.R,
                                             escalated=True)
        self.assertEqual((n, esc), (2, False))
        rows = self.story_rows()
        self.assertEqual(len(rows), 2)                                  # replaced, not appended
        self.assertEqual({(r['model'], r['review_status']) for r in rows}, {(SONNET, 'escalated')})
        self.assertEqual(self.ledger()['model'], SONNET)
        fts = self.db.conn.execute("SELECT COUNT(*) FROM stories_fts").fetchone()[0]
        kws = self.db.conn.execute(
            "SELECT COUNT(*) FROM story_keywords WHERE story_id NOT IN (SELECT id FROM stories)").fetchone()[0]
        self.assertEqual((fts, kws), (2, 0))

    def test_passing_extraction_marked_ok(self):
        n, esc, reasons = extract._ingest_response(self.db, ROW, msg(GOOD), HAIKU, 2, True, self.R)
        self.assertEqual((n, esc, reasons), (2, False, []))
        self.assertEqual({r['review_status'] for r in self.story_rows()}, {'ok'})

    def test_truncated_escalates_when_reviewing(self):
        n, esc, reasons = extract._ingest_response(self.db, ROW, msg(GOOD, stop='max_tokens'),
                                                   HAIKU, 2, True, self.R)
        self.assertEqual((n, esc, reasons), (None, True, ['truncated']))
        self.assertFalse(self.db.is_summarized('<m1@x>', 'Risky-Biz'))  # retryable if escalation lost

    def test_promotions_dropped_at_store_time(self):
        raw = json.loads(json.dumps(GOOD)) + [dict(GOOD[1], title="Café Europa newsletter promotion",
                                                   summary="Sign up for our Europe newsletter.")]
        n, esc, reasons = extract._ingest_response(self.db, ROW, msg(raw), HAIKU, 2, True, self.R)
        self.assertEqual((n, esc, reasons), (2, False, []))
        self.assertNotIn("Café Europa newsletter promotion", [r['title'] for r in self.story_rows()])

    def test_no_review_no_status(self):
        self.assertEqual(extract._store_response(self.db, ROW, msg(bad_stories()), HAIKU), 2)
        self.assertEqual({r['review_status'] for r in self.story_rows()}, {''})

    def test_escalation_model_flagged_is_kept_without_loop(self):
        r = extract.Routing(SONNET, escalate=SONNET)
        n, esc, reasons = extract._ingest_response(self.db, ROW, msg(bad_stories()), SONNET, 2, True, r)
        self.assertEqual((n, esc), (2, False))
        self.assertEqual({x['review_status'] for x in self.story_rows()}, {'flagged'})


class _FakeStream:
    def __init__(self, m): self.m = m
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def get_final_message(self): return self.m


class TestSyncReview(_DbCase):
    def test_haiku_flagged_then_sonnet_replaces(self):
        client = mock.Mock()
        client.messages.create.return_value = count_msg()
        client.messages.stream.side_effect = lambda **kw: _FakeStream(
            msg(bad_stories()) if kw['model'] == HAIKU else msg(GOOD))
        done, total = extract._extract_sync(client, extract.Routing(HAIKU, escalate=SONNET),
                                            COUNTER, self.db, [ROW])
        self.assertEqual((done, total), (1, 2))
        self.assertEqual([c.kwargs['model'] for c in client.messages.stream.call_args_list],
                         [HAIKU, SONNET])
        self.assertEqual({r['review_status'] for r in self.story_rows()}, {'escalated'})

    def test_plain_model_string_still_accepted(self):
        client = mock.Mock()
        client.messages.create.return_value = count_msg()
        client.messages.stream.side_effect = lambda **kw: _FakeStream(msg(bad_stories()))
        self.assertEqual(extract._extract_sync(client, HAIKU, COUNTER, self.db, [ROW]), (1, 2))
        self.assertEqual(client.messages.stream.call_count, 1)


# --------------------------------------------------------------------------- #
class FakeBatches:
    """messages.batches stand-in; responder(params) -> message."""
    def __init__(self, responder):
        self.responder, self.store, self.status, self.fail = responder, {}, 'ended', set()

    def create(self, requests):
        bid = f'msgbatch_{len(self.store) + 1}'
        self.store[bid] = [(r['custom_id'], dict(r['params'])) for r in requests]
        return NS(id=bid)

    def retrieve(self, bid):
        return NS(processing_status=self.status)

    def results(self, bid):
        for cid, params in self.store[bid]:
            if (bid, cid) in self.fail:
                yield NS(custom_id=cid, result=NS(type='errored'))
            else:
                yield NS(custom_id=cid, result=NS(type='succeeded', message=self.responder(params)))


def responder(params):
    if params['system'][0]['text'] == extract.COUNT_SYSTEM:
        return count_msg()
    return msg(bad_stories()) if params['model'] == HAIKU else msg(GOOD)


class TestBatchReview(_DbCase):
    def setUp(self):
        super().setUp()
        self.edb = DatabaseManager(':memory:'); self.edb.init_db()
        self.rows = []
        for i in range(3):
            mid = f'<m{i}@x>'
            self.edb.insert_email(f'S{i}', BODY, 1, 's', 'Risky-Biz', message_id=mid)
            self.rows.append(extract._email_row(self.edb, mid, 'Risky-Biz'))
        self.batches = FakeBatches(responder)
        self.client = NS(messages=NS(batches=self.batches, create=lambda **kw: count_msg()))
        self.R = extract.Routing(HAIKU, escalate=SONNET)

    def tearDown(self):
        self.edb.close(); super().tearDown()

    def test_extract_then_escalate_batches(self):
        with mock.patch.object(extract.time, 'sleep'):
            done, total = extract._extract_batch(self.client, self.R, COUNTER, self.db, self.rows,
                                                 edb=self.edb)
        self.assertEqual((done, total), (3, 6))      # 6 haiku stories, replaced by 6 sonnet ones
        stages = [r['stage'] for r in self.db.conn.execute("SELECT stage FROM batches ORDER BY batch_id")]
        self.assertEqual(stages, ['extract', 'escalate'])
        self.assertEqual(self.db.open_batches(), [])
        self.assertEqual(self.db.total_stories(), 6)
        self.assertEqual({r['review_status'] for r in self.story_rows('<m2@x>')}, {'escalated'})
        esc = self.batches.store['msgbatch_2']
        self.assertEqual({p['model'] for _, p in esc}, {SONNET})

    def test_no_wait_then_collect_and_pending_keys(self):
        extract._extract_batch(self.client, self.R, COUNTER, self.db, self.rows, edb=self.edb, wait=False)
        self.assertEqual(self.db.total_stories(), 0)
        self.assertEqual(len(self.db.pending_batch_keys()), 3)   # a new run won't resubmit them
        self.batches.status = 'in_progress'
        self.assertEqual(extract.collect_batches(self.client, self.db, self.edb, self.R, wait=False), (0, 0))
        self.assertEqual(len(self.db.open_batches()), 1)
        self.batches.status = 'ended'
        with mock.patch.object(extract.time, 'sleep'):
            emails, _ = extract.collect_batches(self.client, self.db, self.edb, self.R)
        self.assertEqual(emails, 3)
        self.assertEqual(self.db.pending_batch_keys(), set())
        self.assertEqual(len(self.db.summarized_keys()), 3)

    def test_recollect_does_not_duplicate(self):
        r = extract.Routing(HAIKU)                  # no review
        extract._extract_batch(self.client, r, COUNTER, self.db, self.rows, edb=self.edb, wait=False)
        extract.collect_batches(self.client, self.db, self.edb, r)
        self.db.conn.execute("UPDATE batches SET collected_ts = NULL")   # crash before marking
        extract.collect_batches(self.client, self.db, self.edb, r)
        self.assertEqual(self.db.total_stories(), 6)

    def test_batched_counter_stage(self):
        r = extract.Routing(HAIKU)
        with mock.patch.object(extract.time, 'sleep'):
            done, total = extract._extract_batch(self.client, r, COUNTER, self.db, self.rows,
                                                 edb=self.edb, batch_count=True)
        self.assertEqual((done, total), (3, 6))
        stages = [x['stage'] for x in self.db.conn.execute("SELECT stage FROM batches ORDER BY batch_id")]
        self.assertEqual(stages, ['count', 'extract'])
        hint = self.batches.store['msgbatch_2'][0][1]['messages'][0]['content']
        self.assertIn('about 2 distinct items', hint)            # the batched count reached the extractor

    def test_errored_result_is_retryable(self):
        self.batches.fail = {('msgbatch_1', 'e1')}
        r = extract.Routing(HAIKU)
        extract._extract_batch(self.client, r, COUNTER, self.db, self.rows, edb=self.edb)
        self.assertEqual(len(self.db.summarized_keys()), 2)
        self.assertEqual(self.db.conn.execute(
            "SELECT COUNT(*) FROM summarized_emails WHERE status='errored'").fetchone()[0], 1)

    def test_chunking(self):
        with mock.patch.object(extract, 'MAX_BATCH_REQUESTS', 2):
            extract._extract_batch(self.client, extract.Routing(HAIKU), COUNTER, self.db, self.rows,
                                   edb=self.edb, wait=False)
        self.assertEqual([b['n_requests'] for b in self.db.open_batches()], [2, 1])

    def test_routed_models_get_separate_batches(self):
        self.edb.insert_email('E', BODY, 1, 's', 'Economist/World in Brief', message_id='<e@x>')
        rows = self.rows + [extract._email_row(self.edb, '<e@x>', 'Economist/World in Brief')]
        r = extract.Routing(HAIKU, {'Economist': SONNET})
        extract._extract_batch(self.client, r, COUNTER, self.db, rows, edb=self.edb, wait=False)
        per_batch = {bid: {(it['label'], it['model']) for it in self.db.batch_items(bid).values()}
                     for bid in ('msgbatch_1', 'msgbatch_2')}
        self.assertEqual(per_batch, {'msgbatch_1': {('Risky-Biz', HAIKU)},          # one model per batch
                                     'msgbatch_2': {('Economist/World in Brief', SONNET)}})


class TestPairEval(unittest.TestCase):
    """Blind pairwise packets: same email, two extractions, no model names, key kept apart."""
    def test_pair_packets_and_aggregate(self):
        import glob, importlib.util, os, tempfile
        REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location(
            'eval_quality', os.path.join(REPO_ROOT, 'tools', 'eval_quality.py'))
        ev = importlib.util.module_from_spec(spec); spec.loader.exec_module(ev)
        d = tempfile.mkdtemp()
        edb = DatabaseManager(os.path.join(d, 'e.db')); edb.init_db()
        edb.insert_email('Bulletin', BODY, 1, 's', 'Risky-Biz', message_id='<m1@x>')
        edb.close()
        for name, model, raw in (('a.db', HAIKU, bad_stories()), ('b.db', SONNET, GOOD)):
            db = SummaryDB(os.path.join(d, name)); db.init_db()
            extract._store(db, ROW, extract.NewsletterExtraction.model_validate({'stories': raw}), model)
            db.close()
        out = os.path.join(d, 'out')
        ev.main(['pair', '--a', os.path.join(d, 'a.db'), '--b', os.path.join(d, 'b.db'),
                 '--emails-db', os.path.join(d, 'e.db'), '--out', out])
        packets = glob.glob(os.path.join(out, 'pair', '*.md'))
        self.assertEqual(len(packets), 1)
        text = open(packets[0], encoding='utf-8').read()
        self.assertIn('VERSION X', text); self.assertIn('VERSION Y', text)
        self.assertNotRegex(text.lower(), r'haiku|sonnet|a\.db|b\.db')
        self.assertFalse(os.path.exists(os.path.join(out, 'pair', 'pair_key.json')))
        key = json.load(open(os.path.join(out, 'pair_key.json')))['packets'][0]
        # one judge prefers B (whichever letter it got)
        os.makedirs(os.path.join(out, 'pair_judgements'))
        b_letter = 'X' if key['X'] == 'B' else 'Y'
        a_letter = 'Y' if b_letter == 'X' else 'X'
        json.dump({'packets': [{'packet': 'P01', 'winner': b_letter,
                                'scores': {b_letter: {'tags': 5}, a_letter: {'tags': 2}}}]},
                  open(os.path.join(out, 'pair_judgements', 'j1.json'), 'w'))
        ev.main(['pair-aggregate', '--out', out])
        agg = json.load(open(os.path.join(out, 'pair_aggregate.json')))
        self.assertEqual(agg['majority_winner_total'], {'A': 0, 'B': 1, 'tie': 0})
        self.assertEqual(agg['mean_scores']['tags'], {'A': 2, 'B': 5})


class TestMigration(unittest.TestCase):
    def test_old_ledger_gains_columns(self):
        import os, sqlite3, tempfile
        p = os.path.join(tempfile.mkdtemp(), 's.db')
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE summarized_emails (message_id TEXT NOT NULL, label TEXT NOT NULL, "
                  "n_stories INTEGER, status TEXT, extracted_ts INTEGER, PRIMARY KEY (message_id, label))")
        c.execute("INSERT INTO summarized_emails VALUES ('<a@x>', 'L', 3, 'ok', 1)")
        c.commit(); c.close()
        db = SummaryDB(p); db.init_db()
        cols = {r[1] for r in db.conn.execute("PRAGMA table_info(summarized_emails)")}
        self.assertTrue({'model', 'review'} <= cols)
        self.assertIn(('<a@x>', 'L'), db.summarized_keys())
        self.assertIn('review_status', {r[1] for r in db.conn.execute("PRAGMA table_info(stories)")})
        self.assertEqual(db.review_summary()['L']['models'], {'?': 1})
        db.close()


if __name__ == '__main__':
    unittest.main()
