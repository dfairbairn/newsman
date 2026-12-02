"""IMAP account backend.

Interface shared with access/oauth.py: connect(...), fetch_labels(x), fetch_messages(x, label, ...).
IMAP extras: mark_seen(x, label, uids) and close(x).

Robustness design:
- **UIDs, not sequence numbers.** Sequence numbers shift when anything else expunges the mailbox
  mid-run; UIDs are stable within a UIDVALIDITY epoch.
- **Batched, non-destructive fetches.** Messages are fetched FETCH_BATCH at a time with
  BODY.PEEK[] (never sets \\Seen), so a crash mid-label marks nothing read.
- **Mark-read is a separate step.** Callers mark_seen() only the UIDs they actually stored, so a
  parse/store failure can't silently "consume" an unread message.
- **Reconnect once.** A dropped connection (Gmail closes idle/long sessions) triggers one
  reconnect + retry of the whole (idempotent) label operation instead of failing every
  remaining label.
- **Tolerant response parsing.** Expunged-between-SEARCH-and-FETCH messages and unsolicited
  FETCH responses are skipped, not crashes.
"""
import base64
import email as email_lib
import imaplib
import logging
import re
import socket

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 60      # seconds per socket operation; None would hang forever on a dead link
FETCH_BATCH = 50          # UIDs per FETCH round trip (≈20x fewer round trips than one-by-one)
_RECOVERABLE = (imaplib.IMAP4.abort, OSError, socket.timeout)

_LIST_RE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$')
_UID_RE = re.compile(rb'UID (\d+)')
_INTERNALDATE_RE = re.compile(rb'INTERNALDATE "([^"]+)"')


class ImapConnection:
    """An IMAP4_SSL session that knows how to re-establish itself."""

    def __init__(self, host, user, password, timeout=DEFAULT_TIMEOUT):
        self.host, self.user, self._password, self.timeout = host, user, password, timeout
        self.conn = None
        self.reconnect()

    def reconnect(self):
        if self.conn is not None:
            try:
                self.conn.shutdown()
            except Exception:
                pass
        self.conn = imaplib.IMAP4_SSL(self.host, timeout=self.timeout)
        self.conn.login(self.user, self._password)

    def run(self, op):
        """Run op(imaplib_conn); on a dropped connection reconnect once and retry."""
        try:
            return op(self.conn)
        except _RECOVERABLE as e:
            logger.warning("IMAP connection lost (%s: %s); reconnecting once", type(e).__name__, e)
            self.reconnect()
            return op(self.conn)

    def close(self):
        if self.conn is None:
            return
        try:
            self.conn.logout()
        except Exception:
            pass
        self.conn = None


def connect(host, user, password, timeout=DEFAULT_TIMEOUT):
    return ImapConnection(host, user, password, timeout=timeout)


def close(x):
    x.close()


def _conn(x):
    """Accept an ImapConnection (normal use) or a bare imaplib-like object (tests/legacy)."""
    return x.run if isinstance(x, ImapConnection) else (lambda op: op(x))


def _check(status, data, what):
    if status != 'OK':
        detail = data[0].decode(errors='replace') if data and isinstance(data[0], bytes) else data
        raise RuntimeError(f"IMAP {what} failed: {status} {detail}")


def decode_mailbox_name(name: str) -> str:
    """Decode RFC 3501 modified UTF-7 ('&AOk-t&AOk-' -> 'été'). '&-' is a literal '&'."""
    def _dec(m):
        chunk = m.group(1)
        if chunk == '':
            return '&'
        b64 = chunk.replace(',', '/')
        b64 += '=' * (-len(b64) % 4)
        return base64.b64decode(b64).decode('utf-16-be')
    return re.sub(r'&([A-Za-z0-9+,]*)-', _dec, name)


def encode_mailbox_name(name: str) -> str:
    """Inverse of decode_mailbox_name, for SELECT/STATUS on non-ASCII label names."""
    out, buf = [], []

    def flush():
        if buf:
            b64 = base64.b64encode(''.join(buf).encode('utf-16-be')).decode().rstrip('=')
            out.append('&' + b64.replace('/', ',') + '-')
            buf.clear()
    for ch in name:
        if 0x20 <= ord(ch) <= 0x7e:
            flush()
            out.append('&-' if ch == '&' else ch)
        else:
            buf.append(ch)
    flush()
    return ''.join(out)


def _unquote(raw: bytes) -> str:
    s = raw.decode('utf-8', errors='replace').strip()
    if len(s) >= 2 and s[0] == s[-1] == '"':
        s = re.sub(r'\\(.)', r'\1', s[1:-1])
    return s


def parse_list_line(line):
    """Parse one LIST response line into {'name', 'flags', 'delimiter'}, or None if unparseable.
    Handles quoted names (with escaped quotes), unquoted atoms and literal ({n}) tuples."""
    if isinstance(line, tuple):  # literal: (b'(\\Flags) "/" {12}', b'Name w/ "q"')
        head, literal = line[0], line[1]
        m = _LIST_RE.match(head.rstrip() + b' X')
        if not m:
            return None
        name = literal.decode('utf-8', errors='replace')
    else:
        m = _LIST_RE.match(line.strip())
        if not m:
            return None
        name = _unquote(m.group('name'))
    flags = m.group('flags').decode(errors='replace').split()
    delim = m.group('delim')
    return {
        'name': decode_mailbox_name(name),
        'flags': flags,
        'delimiter': None if delim == b'NIL' else _unquote(delim),
    }


def fetch_labels(x):
    """Return selectable mailboxes as label-like dicts matching the oauth interface:
    [{'name': ..., 'flags': [...], 'delimiter': '/'}]. \\Noselect containers are omitted."""
    def op(c):
        status, data = c.list()
        _check(status, data, 'LIST')
        return data
    labels = []
    for line in _conn(x)(op) or []:
        if line is None or line == b')':
            continue
        parsed = parse_list_line(line)
        if parsed is None:
            logger.warning("unparseable LIST line: %r", line)
            continue
        if any(f.lower() == '\\noselect' for f in parsed['flags']):
            continue
        labels.append(parsed)
    return labels


def _quote_mailbox(label):
    """Quote a mailbox name for SELECT/STATUS (spaces, quotes, backslashes, non-ASCII)."""
    enc = encode_mailbox_name(label)
    return '"%s"' % enc.replace('\\', '\\\\').replace('"', '\\"')


def _search_criteria(unseen_only, since):
    criteria = []
    if unseen_only:
        criteria.append('UNSEEN')
    if since is not None:
        # IMAP SINCE is day-granular and compares the server's INTERNALDATE (not the Date header).
        criteria += ['SINCE', since.strftime('%d-%b-%Y')]
    return criteria or ['ALL']


def _parse_fetch_response(data):
    """imaplib FETCH data -> [(uid:int, raw_bytes, internaldate:str|None)].
    Skips separators (b')'), unsolicited FLAGS-only responses and None entries."""
    out = []
    for item in data or []:
        if not isinstance(item, tuple) or len(item) < 2 or item[1] is None:
            continue
        m = _UID_RE.search(item[0])
        if not m:
            continue
        idate = _INTERNALDATE_RE.search(item[0])
        out.append((int(m.group(1)), item[1], idate.group(1).decode() if idate else None))
    return out


def fetch_messages(x, label, max_results=None, unseen_only=False, since=None, mark_read=False):
    """Return messages from label as email.message.Message objects, oldest first.

    Each message carries two extra attributes: `imap_uid` (int) and `imap_internaldate`
    (server receipt time string, or None) — pass the UIDs to mark_seen() once stored.

    - unseen_only=True restricts to unread messages (IMAP UNSEEN).
    - since: a datetime/date; restricts to messages on/after that day (IMAP SINCE).
    - max_results: cap on the number of (most recent) messages; None = no cap.
    - mark_read: if True, marks every returned message \\Seen after fetching. Prefer
      leaving this False and calling mark_seen() for the UIDs you actually stored.
    Fetching always uses BODY.PEEK[] in a read-only SELECT, so it never changes flags itself.
    """
    criteria = _search_criteria(unseen_only, since)

    def op(c):
        status, data = c.select(_quote_mailbox(label), readonly=True)
        if status != 'OK':
            raise RuntimeError(f"Could not select mailbox '{label}': {data}")
        status, data = c.uid('SEARCH', None, *criteria)
        _check(status, data, f"SEARCH {' '.join(criteria)} in '{label}'")
        uids = data[0].split() if data and data[0] else []
        if max_results is not None:  # UIDs ascend with arrival: keep the N most recent
            uids = uids[-max_results:] if max_results > 0 else []
        logger.debug("fetch %d msg(s) from '%s' (criteria=%s)", len(uids), label, criteria)

        messages = []
        for i in range(0, len(uids), FETCH_BATCH):
            batch = b','.join(uids[i:i + FETCH_BATCH]).decode()
            status, data = c.uid('FETCH', batch, '(UID INTERNALDATE BODY.PEEK[])')
            _check(status, data, f"FETCH in '{label}'")
            got = _parse_fetch_response(data)
            if len(got) < len(uids[i:i + FETCH_BATCH]):
                logger.warning("'%s': %d of %d message(s) vanished between SEARCH and FETCH",
                               label, len(uids[i:i + FETCH_BATCH]) - len(got), len(uids[i:i + FETCH_BATCH]))
            for uid, raw, idate in got:
                msg = email_lib.message_from_bytes(raw)
                msg.imap_uid = uid
                msg.imap_internaldate = idate
                messages.append(msg)
        messages.sort(key=lambda m: m.imap_uid)
        return messages

    messages = _conn(x)(op)
    if mark_read and messages:
        mark_seen(x, label, [m.imap_uid for m in messages])
    return messages


def mark_seen(x, label, uids):
    """Set \\Seen on the given UIDs in label (opens the mailbox writable). Returns count."""
    uids = [str(u) for u in uids if u is not None]
    if not uids:
        return 0

    def op(c):
        status, data = c.select(_quote_mailbox(label), readonly=False)
        if status != 'OK':
            raise RuntimeError(f"Could not select mailbox '{label}' for writing: {data}")
        for i in range(0, len(uids), FETCH_BATCH * 4):
            status, data = c.uid('STORE', ','.join(uids[i:i + FETCH_BATCH * 4]), '+FLAGS.SILENT', '(\\Seen)')
            _check(status, data, f"STORE \\Seen in '{label}'")
        return len(uids)
    n = _conn(x)(op)
    logger.debug("marked %d message(s) seen in '%s'", n, label)
    return n
