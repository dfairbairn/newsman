"""Tests for the IMAP backend (access/imap.py) and the ingest facade's failure handling.

A FakeIMAP stands in for imaplib.IMAP4_SSL: no network. Each test pins one robustness property
that was missing before 0.1.x (see CHANGELOG): UID-based batched fetches, tolerant parsing,
mark-read-after-store, reconnect-once, isolated per-message/per-label failures.
"""
import email
import imaplib
import os
import tempfile
import unittest
from unittest import mock

import query_account as qa
from access import imap as ai
from storage.database import ensure_db


def _raw(subject, mid, body='hello', charset='utf-8', date='Mon, 05 Oct 2026 10:00:00 +0000'):
    hdr = f"From: N <n@x.org>\r\nSubject: {subject}\r\nMessage-ID: <{mid}>\r\n"
    if date:
        hdr += f"Date: {date}\r\n"
    hdr += f"Content-Type: text/plain; charset={charset}\r\n\r\n"
    return hdr.encode() + body.encode('latin-1') + b"\r\n"


class FakeIMAP:
    """Minimal imaplib-compatible server: mailboxes = {name: {uid: raw_bytes}}."""

    def __init__(self, mailboxes, list_lines=None):
        self.mailboxes = mailboxes
        self.list_lines = list_lines
        self.selected = None
        self.readonly = None
        self.seen = set()          # (mailbox, uid)
        self.fetch_calls = []
        self.store_calls = []
        self.vanish = set()        # uids that disappear between SEARCH and FETCH
        self.unsolicited = False   # inject a FLAGS-only response into FETCH data

    def list(self):
        if self.list_lines is not None:
            return 'OK', self.list_lines
        return 'OK', [b'(\\HasNoChildren) "/" "%s"' % n.encode() for n in self.mailboxes]

    def select(self, quoted, readonly=False):
        name = quoted.strip('"')
        if name not in self.mailboxes:
            return 'NO', [b'[NONEXISTENT] Unknown Mailbox']
        self.selected, self.readonly = name, readonly
        return 'OK', [str(len(self.mailboxes[name])).encode()]

    def uid(self, cmd, *args):
        box = self.mailboxes[self.selected]
        if cmd == 'SEARCH':
            crit = args[1:]
            uids = sorted(box)
            if 'UNSEEN' in crit:
                uids = [u for u in uids if (self.selected, u) not in self.seen]
            return 'OK', [' '.join(map(str, uids)).encode()]
        if cmd == 'FETCH':
            uid_set, item = args
            assert 'PEEK' in item, "fetch must never set \\Seen implicitly"
            self.fetch_calls.append(uid_set)
            data = []
            for u in map(int, uid_set.split(',')):
                if u in self.vanish:
                    continue
                head = b'%d (UID %d INTERNALDATE "05-Oct-2026 10:00:00 +0000" BODY[] {%d}' % (
                    u, u, len(box[u]))
                data += [(head, box[u]), b')']
                if self.unsolicited:
                    data.append(b'99 (FLAGS (\\Seen))')
            return 'OK', data
        if cmd == 'STORE':
            assert self.readonly is False, "STORE needs a writable SELECT"
            uid_set, op, flags = args
            self.store_calls.append(uid_set)
            for u in map(int, uid_set.split(',')):
                self.seen.add((self.selected, u))
            return 'OK', [None]
        raise AssertionError(f"unexpected UID {cmd}")

    def login(self, *a):
        return 'OK', [b'ok']

    def logout(self):
        return 'BYE', [b'']

    def shutdown(self):
        pass


class TestListParsing(unittest.TestCase):
    def test_quoted_unquoted_escaped_and_utf7(self):
        lines = [b'(\\HasNoChildren) "/" "Economist/World in Brief"',
                 b'(\\HasNoChildren) "/" Plain',
                 b'(\\HasNoChildren) "/" "Has \\"q\\" x"',
                 b'(\\HasNoChildren) "/" "&AOk-t&AOk-"',
                 b'(\\HasChildren \\Noselect) "/" "[Gmail]"',
                 b'(\\HasNoChildren) NIL "Flat"']
        names = [l['name'] for l in ai.fetch_labels(FakeIMAP({}, list_lines=lines))]
        self.assertEqual(names, ['Economist/World in Brief', 'Plain', 'Has "q" x', 'été', 'Flat'])

    def test_literal_list_response(self):
        lines = [(b'(\\HasNoChildren) "/" {8}', b'Lit Name'), b')']
        self.assertEqual([l['name'] for l in ai.fetch_labels(FakeIMAP({}, list_lines=lines))],
                         ['Lit Name'])

    def test_garbage_line_is_skipped_not_fatal(self):
        lines = [b'garbage', b'(\\HasNoChildren) "/" "Ok"']
        with self.assertLogs('access.imap', 'WARNING'):
            names = [l['name'] for l in ai.fetch_labels(FakeIMAP({}, list_lines=lines))]
        self.assertEqual(names, ['Ok'])

    def test_mailbox_name_utf7_roundtrip(self):
        for name in ['été', 'A & B', 'Plain', '中文/新闻', 'Économie & Café']:
            self.assertEqual(ai.decode_mailbox_name(ai.encode_mailbox_name(name)), name)
        self.assertEqual(ai.encode_mailbox_name('A & B'), 'A &- B')

    def test_quote_mailbox_escapes(self):
        self.assertEqual(ai._quote_mailbox('a "b" \\c'), '"a \\"b\\" \\\\c"')


class TestFetchMessages(unittest.TestCase):
    def setUp(self):
        self.box = {u: _raw(f's{u}', f'm{u}@x') for u in range(1, 8)}
        self.fake = FakeIMAP({'L': self.box})

    def test_batched_uid_fetch_readonly_and_attrs(self):
        with mock.patch.object(ai, 'FETCH_BATCH', 3):
            msgs = ai.fetch_messages(self.fake, 'L')
        self.assertEqual([m.imap_uid for m in msgs], list(range(1, 8)))
        self.assertEqual(self.fake.fetch_calls, ['1,2,3', '4,5,6', '7'])
        self.assertTrue(self.fake.readonly)
        self.assertEqual(self.fake.seen, set())
        self.assertEqual(msgs[0].imap_internaldate, '05-Oct-2026 10:00:00 +0000')

    def test_max_results_keeps_most_recent(self):
        self.assertEqual([m.imap_uid for m in ai.fetch_messages(self.fake, 'L', max_results=2)], [6, 7])
        self.assertEqual(ai.fetch_messages(self.fake, 'L', max_results=0), [])

    def test_vanished_and_unsolicited_responses_tolerated(self):
        self.fake.vanish = {3}
        self.fake.unsolicited = True
        with self.assertLogs('access.imap', 'WARNING'):
            msgs = ai.fetch_messages(self.fake, 'L')
        self.assertEqual([m.imap_uid for m in msgs], [1, 2, 4, 5, 6, 7])

    def test_unknown_mailbox_raises(self):
        with self.assertRaises(RuntimeError):
            ai.fetch_messages(self.fake, 'Nope')

    def test_mark_read_true_marks_after_fetch(self):
        ai.fetch_messages(self.fake, 'L', max_results=2, mark_read=True)
        self.assertEqual(self.fake.seen, {('L', 6), ('L', 7)})

    def test_unseen_filter(self):
        ai.mark_seen(self.fake, 'L', [1, 2])
        self.assertEqual([m.imap_uid for m in ai.fetch_messages(self.fake, 'L', unseen_only=True)],
                         [3, 4, 5, 6, 7])


class TestReconnect(unittest.TestCase):
    def test_reconnects_once_on_abort_then_succeeds(self):
        fakes = [FakeIMAP({'L': {1: _raw('a', 'a@x')}}), FakeIMAP({'L': {1: _raw('a', 'a@x')}})]

        def boom(*a, **k):
            raise imaplib.IMAP4.abort('socket error: EOF')
        fakes[0].select = boom
        with mock.patch.object(ai.imaplib, 'IMAP4_SSL', side_effect=fakes) as ctor:
            conn = ai.connect('h', 'u', 'p')
            with self.assertLogs('access.imap', 'WARNING'):
                msgs = ai.fetch_messages(conn, 'L')
        self.assertEqual(len(msgs), 1)
        self.assertEqual(ctor.call_count, 2)
        self.assertEqual(ctor.call_args.kwargs['timeout'], ai.DEFAULT_TIMEOUT)

    def test_second_failure_propagates(self):
        def boom(*a, **k):
            raise imaplib.IMAP4.abort('EOF')
        fakes = [FakeIMAP({}), FakeIMAP({})]
        for f in fakes:
            f.select = boom
        with mock.patch.object(ai.imaplib, 'IMAP4_SSL', side_effect=fakes):
            conn = ai.connect('h', 'u', 'p')
            with self.assertLogs('access.imap', 'WARNING'), self.assertRaises(imaplib.IMAP4.abort):
                ai.fetch_messages(conn, 'L')


def _query_over(fake):
    """An AccountQuery wired to a FakeIMAP exactly the way the imap branch wires a real one."""
    q = qa.AccountQuery.__new__(qa.AccountQuery)
    q._fetch_labels = lambda: ai.fetch_labels(fake)
    q._fetch_raw = lambda label, **kw: ai.fetch_messages(fake, label, **kw)
    q._parse = qa._parse_email_imap
    q._mark_read = lambda label, msgs: ai.mark_seen(fake, label, [m.imap_uid for m in msgs])
    q._close = lambda: None
    q.failed_labels, q.failed_messages = [], 0
    return q


class TestIngestRobustness(unittest.TestCase):
    def setUp(self):
        self.db = ensure_db(':memory:')

    def tearDown(self):
        self.db.close()

    def test_bad_message_is_isolated_and_left_unread(self):
        fake = FakeIMAP({'A': {1: _raw('good', 'g@x'), 2: _raw('bad', 'b@x'), 3: _raw('ok', 'o@x')},
                         'B': {1: _raw('fine', 'f@x')}})
        q = _query_over(fake)
        real = qa.process_and_store

        def flaky(email, db, **kw):
            if email.subject == 'bad':
                raise ValueError('boom')
            return real(email, db, **kw)
        with mock.patch.object(qa, 'process_and_store', side_effect=flaky), \
                self.assertLogs('newsletter', 'ERROR'):
            inserted, fetched = q.ingest(self.db, mark_read=True)
        self.assertEqual((inserted, fetched), (3, 4))
        self.assertEqual(q.failed_messages, 1)
        self.assertEqual(fake.seen, {('A', 1), ('A', 3), ('B', 1)})   # bad one stays unread

    def test_duplicates_are_marked_read_too(self):
        fake = FakeIMAP({'A': {1: _raw('x', 'x@x')}})
        q = _query_over(fake)
        q.ingest(self.db, mark_read=False)
        self.assertEqual(fake.seen, set())
        self.assertEqual(q.ingest(self.db, mark_read=True), (0, 1))
        self.assertEqual(fake.seen, {('A', 1)})

    def test_failed_label_recorded_and_others_continue(self):
        fake = FakeIMAP({'A': {1: _raw('x', 'x@x')}, 'B': {1: _raw('y', 'y@x')}})
        q = _query_over(fake)
        real_select = fake.select
        fake.select = lambda quoted, readonly=False: (
            ('NO', [b'gone']) if quoted == '"A"' else real_select(quoted, readonly))
        with self.assertLogs('newsletter', 'ERROR'):
            self.assertEqual(q.ingest(self.db), (1, 1))
        self.assertEqual(q.failed_labels, ['A'])

    def test_unknown_charset_is_ingested(self):
        fake = FakeIMAP({'A': {1: _raw('cs', 'cs@x', body='caf\xe9', charset='unknown-8bit')}})
        q = _query_over(fake)
        self.assertEqual(q.ingest(self.db, sanitize=False), (1, 1))
        self.assertEqual(q.failed_messages, 0)


class TestParseRobustness(unittest.TestCase):
    def test_naive_date_is_utc(self):
        msg = email.message_from_bytes(_raw('d', 'd@x', date='Mon, 05 Oct 2026 10:00:00'))
        self.assertEqual(qa._parse_email_imap(msg, 'L').timestamp, 1791194400)

    def test_internaldate_fallback_when_date_missing_or_bad(self):
        for date in (None, 'not a date'):
            msg = email.message_from_bytes(_raw('d', 'd@x', date=date))
            msg.imap_internaldate = '05-Oct-2026 12:00:00 +0200'
            self.assertEqual(qa._parse_email_imap(msg, 'L').timestamp, 1791194400)

    def test_bogus_charset_decodes(self):
        self.assertEqual(qa._decode_payload(b'caf\xc3\xa9', 'x-made-up'), 'café')
        self.assertEqual(qa._decode_payload(b'abc', None), 'abc')


class TestArchiveNames(unittest.TestCase):
    def test_same_second_same_subject_do_not_collide(self):
        same = 'Mon, 05 Oct 2026 10:00:00 +0000'
        fake = FakeIMAP({'A': {1: _raw('Daily', 'one@x', date=same), 2: _raw('Daily', 'two@x', date=same)}})
        q = _query_over(fake)
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(q.archive_eml(out_dir=d), 2)
            self.assertEqual(len(os.listdir(os.path.join(d, 'A'))), 2)
            q.archive_eml(out_dir=d)                      # re-archive: idempotent, no growth
            self.assertEqual(len(os.listdir(os.path.join(d, 'A'))), 2)


if __name__ == '__main__':
    unittest.main()


class TestRefresh(unittest.TestCase):
    def test_update_email_obj_rewrites_existing_row_only(self):
        import tempfile, os
        from storage.database import DatabaseManager
        from storage.models import Email
        d = tempfile.mkdtemp()
        db = DatabaseManager(os.path.join(d, 'e.db')); db.init_db()
        e = Email(subject='s', body='old', timestamp=1, sender='a', label='L', message_id='<1@x>')
        db.insert_email_obj(e)
        e.body = 'new'
        self.assertTrue(db.update_email_obj(e))
        self.assertFalse(db.update_email_obj(e))            # unchanged -> no-op
        self.assertEqual(db.get_emails_by_label('L')[0]['body'], 'new')
        other = Email(subject='s', body='x', timestamp=1, sender='a', label='L', message_id='<2@x>')
        self.assertFalse(db.update_email_obj(other))        # not stored -> no insert
        db.close()
