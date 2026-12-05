"""
Facade for email account operations.
Supports multiple backends (currently: oauth, imap). Extend by adding a new
backend module under access/ and a matching branch in AccountQuery.__init__.
"""
import argparse
import datetime
import email as email_lib
import hashlib
import logging
import os
import pickle
import re
import time
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime

import toml

from access import oauth as access_oauth
from access import imap as access_imap
from storage.database import ensure_db
from storage.models import Email
from storage.sanitizer import PromptInjectionScanner, sanitize_to_text
from version import __version__

logger = logging.getLogger('newsletter')

STORAGE_PATH = 'output'
EML_ARCHIVE_PATH = os.path.join('storage', 'raw_eml')  # raw .eml archive for repeatable experiments
CONFIG_PATH = 'newsletter.toml'
BODY_PART_SEP = '\n\n\n\nXXXXX\n\n\n\n'


def setup_logging(config: dict):
    """Configure logging. Level from [logging].level (default info). By default also
    writes to a log file on disk ([logging].file, default logs/newsman.log); set
    [logging].file = "" to disable file logging. Noisy third-party loggers (httpx,
    anthropic) are pinned to WARNING so our own output — including flagged injection
    segments — stays readable even at debug level."""
    log_cfg = config.get('logging', {})
    level_name = str(log_cfg.get('level', 'info')).upper()
    level = getattr(logging, level_name, logging.INFO)
    handlers = [logging.StreamHandler()]
    logfile = log_cfg.get('file', 'logs/newsman.log')
    if logfile:
        os.makedirs(os.path.dirname(logfile) or '.', exist_ok=True)
        handlers.append(logging.FileHandler(logfile, encoding='utf-8'))
    logging.basicConfig(
        level=level,
        format='%(asctime)s %(levelname)-7s %(name)s: %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
        force=True,
        handlers=handlers,
    )
    for noisy in ('httpx', 'httpcore', 'httpx2', 'httpcore2', 'anthropic', 'urllib3'):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _pick_body(html_parts, text_parts) -> str:
    """Prefer HTML parts (richest for the sanitizer); fall back to plain text."""
    return BODY_PART_SEP.join(html_parts if html_parts else text_parts)


def _parse_duration(spec: str) -> datetime.datetime:
    """Parse a duration like '1w', '3d', '24h' into a past datetime (now - delta)."""
    m = re.fullmatch(r'(\d+)\s*([wdh])', spec.strip().lower())
    if not m:
        raise ValueError(f"Invalid duration '{spec}'; use e.g. 1w, 3d, 24h")
    n, unit = int(m.group(1)), m.group(2)
    delta = {'w': datetime.timedelta(weeks=n),
             'd': datetime.timedelta(days=n),
             'h': datetime.timedelta(hours=n)}[unit]
    return datetime.datetime.now() - delta


def load_config(path=CONFIG_PATH) -> dict:
    """Load newsletter.toml if present, else return an empty config."""
    if not os.path.exists(path):
        return {}
    return toml.load(path)


def _decode_mime_header(value: str) -> str:
    """Decode an RFC 2047 encoded header (e.g. '=?utf-8?q?...?=') to plain text."""
    if not value:
        return ''
    try:
        decoded = str(make_header(decode_header(value)))
    except Exception:
        decoded = value
    # collapse folded-header newlines / runs of whitespace into single spaces
    return re.sub(r'\s+', ' ', decoded).strip()


def _collect_gmail_parts(payload, html_parts, text_parts):
    """Recursively gather decoded text/html and text/plain bodies from a Gmail payload."""
    mime = payload.get('mimeType', '')
    data = payload.get('body', {}).get('data', '')
    if data and mime == 'text/html':
        html_parts.append(access_oauth.decode_b64url(data))
    elif data and mime == 'text/plain':
        text_parts.append(access_oauth.decode_b64url(data))
    for part in payload.get('parts', []):
        _collect_gmail_parts(part, html_parts, text_parts)


def _parse_email(raw_message, label) -> Email:
    """Parse a Gmail API message dict (oauth backend) into an Email."""
    headers = {h['name']: h['value'] for h in raw_message['payload'].get('headers', [])}
    html_parts, text_parts = [], []
    _collect_gmail_parts(raw_message['payload'], html_parts, text_parts)
    message_id = next((v for k, v in headers.items() if k.lower() == 'message-id'), '')
    return Email(
        subject=headers.get('Subject', ''),
        body=_pick_body(html_parts, text_parts),
        timestamp=int(raw_message.get('internalDate', 0)) // 1000,
        sender=headers.get('From', ''),
        label=label,
        message_id=message_id,
    )


def _decode_payload(payload: bytes, charset) -> str:
    """Decode a MIME part. Unknown/bogus charset labels (e.g. 'unknown-8bit', 'x-user-defined')
    raise LookupError even with errors='replace', so fall back to utf-8 then latin-1."""
    for cs in (charset or 'utf-8', 'utf-8'):
        try:
            return payload.decode(cs, errors='replace')
        except LookupError:
            continue
    return payload.decode('latin-1')


def _to_epoch(dt: datetime.datetime) -> int:
    """Epoch seconds; a tz-less datetime is taken as UTC (not the host's local zone)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return int(dt.timestamp())


def _imap_timestamp(msg) -> int:
    """Message time: the Date header (kept for consistency with existing rows and .eml files),
    falling back to the server INTERNALDATE the imap backend attaches, else 0."""
    date_hdr = msg.get('Date', '')
    if date_hdr:
        try:
            return _to_epoch(parsedate_to_datetime(date_hdr))
        except (TypeError, ValueError, IndexError, OverflowError):
            pass
    idate = getattr(msg, 'imap_internaldate', None)
    if idate:
        try:
            return _to_epoch(datetime.datetime.strptime(idate, '%d-%b-%Y %H:%M:%S %z'))
        except ValueError:
            pass
    return 0


def _parse_email_imap(msg, label) -> Email:
    """Parse an IMAP RFC822 email.message.Message (imap backend) into an Email."""
    html_parts, text_parts = [], []
    for part in msg.walk():  # walk() yields the message itself if non-multipart
        ctype = part.get_content_type()
        disposition = str(part.get('Content-Disposition', ''))
        if 'attachment' in disposition or ctype not in ('text/plain', 'text/html'):
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        decoded = _decode_payload(payload, part.get_content_charset())
        (html_parts if ctype == 'text/html' else text_parts).append(decoded)

    return Email(
        subject=_decode_mime_header(msg.get('Subject', '')),
        body=_pick_body(html_parts, text_parts),
        timestamp=_imap_timestamp(msg),
        sender=_decode_mime_header(msg.get('From', '')),
        label=label,
        message_id=(msg.get('Message-ID') or '').strip(),
    )


def _header(raw, name) -> str:
    """Best-effort raw header lookup on either backend shape (for log messages)."""
    try:
        if isinstance(raw, email_lib.message.Message):
            return raw.get(name, '') or ''
        hdrs = raw.get('payload', {}).get('headers', [])
        return next((h['value'] for h in hdrs if h['name'].lower() == name.lower()), '')
    except Exception:
        return ''


def _parse_any(raw, label) -> Email:
    """Parse a raw message of either backend shape into an Email.
    RFC822 email.message.Message (imap / .eml) vs. Gmail API dict (oauth / pickle)."""
    if isinstance(raw, email_lib.message.Message):
        return _parse_email_imap(raw, label)
    return _parse_email(raw, label)


def load_eml(path) -> email_lib.message.Message:
    """Load a local .eml file as an email.message.Message."""
    with open(path, 'rb') as f:
        return email_lib.message_from_binary_file(f)


def load_pickle(path):
    """Load a raw message previously written by the `pickle` command."""
    with open(path, 'rb') as f:
        return pickle.load(f)


def _slug(s: str) -> str:
    """Filesystem-safe slug for labels/subjects."""
    return re.sub(r'[^\w\-]', '_', s or '')


def _raw_to_eml_bytes(raw):
    """Serialize a raw message to RFC822 .eml bytes, or None if unsupported.
    imap backend gives email.message.Message (native .eml); Gmail API dicts are
    not serializable to .eml without a separate format='raw' fetch."""
    if isinstance(raw, email_lib.message.Message):
        return raw.as_bytes()
    return None


def process_and_store(email, db, sanitize=True, scanner=None) -> bool:
    """Sanitize (to clean text), scan for prompt injection, and store one Email.
    Returns True if a new row was inserted, False if it was a duplicate."""
    if sanitize:
        email.body = sanitize_to_text(email.body)
    if scanner is not None:
        flags = scanner.scan(email.body)
        if flags:
            email.injection_flags = ','.join(flags)
            logger.warning("prompt-injection indicators %s in [%s] %r",
                           flags, email.label, email.subject[:70])
    inserted = db.insert_email_obj(email) is not None
    logger.debug("%s [%s] %r (body=%d chars)",
                 'stored' if inserted else 'dup', email.label,
                 email.subject[:70], len(email.body or ''))
    return inserted


class AccountQuery:
    def __init__(self, backend, token_path='token.json', config=None):
        config = config if config is not None else load_config()
        if backend == 'oauth':
            service = access_oauth.connect(token_path)
            self._fetch_labels = lambda: access_oauth.fetch_labels(service)
            self._fetch_raw = lambda label, **kw: access_oauth.fetch_messages(service, label, **kw)
            self._parse = _parse_email
            self._mark_read = None      # oauth marks read inside fetch_messages(mark_read=True)
            self._close = lambda: None
        elif backend == 'imap':
            imap_cfg = config.get('imap', {})
            host = imap_cfg.get('host', 'imap.gmail.com')
            user = imap_cfg.get('sender')
            # Gmail IMAP accepts only an App Password, not the account password,
            # so prefer app_password when present.
            password = imap_cfg.get('app_password') or imap_cfg.get('password')
            if not user or not password:
                raise ValueError(
                    "imap backend requires 'sender' and 'app_password' (or 'password') "
                    f"under [imap] in {CONFIG_PATH}"
                )
            conn = access_imap.connect(host, user, password,
                                       timeout=imap_cfg.get('timeout', access_imap.DEFAULT_TIMEOUT))
            self._fetch_labels = lambda: access_imap.fetch_labels(conn)
            self._fetch_raw = lambda label, **kw: access_imap.fetch_messages(conn, label, **kw)
            self._parse = _parse_email_imap
            # Mark read only AFTER a message is safely stored (see ingest()).
            self._mark_read = lambda label, msgs: access_imap.mark_seen(
                conn, label, [getattr(m, 'imap_uid', None) for m in msgs])
            self._close = conn.close
        else:
            raise ValueError(f"Unknown backend: '{backend}'")
        self.failed_labels: list[str] = []      # filled by ingest()/archive_eml()
        self.failed_messages = 0

    def close(self):
        self._close()

    def list_labels(self):
        labels = self._fetch_labels()
        if not labels:
            print("No labels found.")
            return
        for l in labels:
            print(l['name'])

    def user_labels(self) -> list[str]:
        """Label names to ingest when none is specified: user labels only, excluding
        Gmail system containers ([Gmail]/*) and default labels (INBOX, SENT, ...)."""
        names = [l['name'] for l in self._fetch_labels()]
        return [n for n in names
                if not n.startswith('[Gmail]') and n not in access_oauth.DEFAULT_LABELS]

    def list_emails(self, label, n=1) -> list[Email]:
        """Return the N most recent emails under label as Email objects."""
        return [self._parse(m, label) for m in self._fetch_raw(label, max_results=n)]

    def ingest(self, db, label=None, unread=False, since=None, max_results=None,
               sanitize=True, mark_read=True, scanner=None, refresh=False) -> tuple[int, int]:
        """Fetch emails and store them via the DB. If label is None, ingest across all
        user labels. unread/since/max_results/mark_read are passed to the backend;
        bodies are sanitized to clean text unless sanitize=False, and scanned for
        prompt injection if a scanner is given. Returns (newly_inserted, total_fetched);
        duplicates are skipped by (message_id, label).

        Failures are isolated: a label that can't be fetched is recorded in
        self.failed_labels, and a message that can't be parsed/stored is counted in
        self.failed_messages (and, on imap, left unread so a later --unread run retries it)."""
        labels = [label] if label else self.user_labels()
        self.failed_labels, self.failed_messages = [], 0
        self.refreshed = 0      # refresh=True: already-stored rows whose body/flags were rewritten
        # Backends with a separate mark step (imap) fetch non-destructively and mark only
        # what was stored; others (oauth) mark inside the fetch.
        defer_mark = mark_read and self._mark_read is not None
        total_inserted = total_fetched = 0
        for lbl in labels:
            try:
                raw = self._fetch_raw(lbl, max_results=max_results, unseen_only=unread,
                                      since=since, mark_read=mark_read and not defer_mark)
            except Exception as e:
                logger.error("FAILED label '%s': %s: %s", lbl, type(e).__name__, e)
                self.failed_labels.append(lbl)
                continue
            inserted, done = 0, []
            for r in raw:
                try:
                    email = self._parse(r, lbl)
                    if process_and_store(email, db, sanitize=sanitize, scanner=scanner):
                        inserted += 1
                    elif refresh and db.update_email_obj(email):
                        self.refreshed += 1
                    done.append(r)           # stored or already present: safe to mark read
                except Exception as e:
                    self.failed_messages += 1
                    logger.exception("FAILED message in '%s' (subject=%r): %s", lbl,
                                     _decode_mime_header(_header(r, 'Subject'))[:70], e)
            if defer_mark and done:
                try:
                    self._mark_read(lbl, done)
                except Exception as e:
                    logger.warning("stored %d message(s) from '%s' but could not mark them read: %s",
                                   len(done), lbl, e)
            total_inserted += inserted
            total_fetched += len(raw)
            logger.info("  %s: +%d new / %d fetched", lbl, inserted, len(raw))
        return total_inserted, total_fetched

    def _save_each(self, label, n, suffix, dump):
        """Shared writer for pickle/eml exports. dump(raw) -> bytes|None."""
        os.makedirs(STORAGE_PATH, exist_ok=True)
        for raw in self._fetch_raw(label, max_results=n):
            email = self._parse(raw, label)
            data = dump(raw)
            if data is None:
                logger.warning("cannot export %r as .%s for this backend; skipping",
                               email.subject[:60], suffix)
                continue
            subject = re.sub(r'[^\w\-]', '_', email.subject or 'no_subject')[:30]
            label_slug = label.replace(' ', '_').replace('/', '.')
            fname = f"{label_slug}_{subject}_{email.timestamp}_{round(time.time())}.{suffix}"
            fpath = os.path.join(STORAGE_PATH, fname)
            with open(fpath, 'wb') as f:
                f.write(data)
            logger.info("Wrote %s", fpath)

    def fetch_and_pickle(self, label, n=1):
        """Retrieve N recent emails under label and write each to a pickle file."""
        self._save_each(label, n, 'pkl', lambda raw: pickle.dumps(raw))

    def archive_eml(self, label=None, since=None, max_results=None, out_dir=None) -> int:
        """Save raw .eml files (non-destructive, BODY.PEEK) into out_dir/<label>/ for
        repeatable offline experiments. No label = all user labels. Returns files written."""
        out_dir = out_dir or EML_ARCHIVE_PATH
        labels = [label] if label else self.user_labels()
        self.failed_labels = []
        total = 0
        for lbl in labels:
            try:
                raws = self._fetch_raw(lbl, max_results=max_results, since=since, mark_read=False)
            except Exception as e:
                logger.error("FAILED label '%s': %s: %s", lbl, type(e).__name__, e)
                self.failed_labels.append(lbl)
                continue
            lbl_dir = os.path.join(out_dir, _slug(lbl))
            os.makedirs(lbl_dir, exist_ok=True)
            saved = 0
            for raw in raws:
                data = _raw_to_eml_bytes(raw)
                if data is None:
                    logger.warning("cannot export .eml for this backend; skipping")
                    continue
                email = self._parse(raw, lbl)
                # Short Message-ID hash: two issues with the same second+subject no longer
                # overwrite each other, and re-archiving the same message is idempotent.
                mid = hashlib.sha1((email.message_id or repr(email.timestamp)).encode()).hexdigest()[:8]
                fname = f"{email.timestamp}_{_slug(email.subject or 'no_subject')[:40]}_{mid}.eml"
                with open(os.path.join(lbl_dir, fname), 'wb') as f:
                    f.write(data)
                saved += 1
            total += saved
            logger.info("  %s: saved %d .eml", lbl, saved)
        logger.info("Archived %d .eml file(s) to %s", total, out_dir)
        return total


def main():
    parser = argparse.ArgumentParser(description="Query an email account.")
    parser.add_argument('--version', action='version', version=f"newsman {__version__}")
    parser.add_argument('--backend', choices=['oauth', 'imap'], default=None,
                        help="Account access method; required for account operations "
                             "(not for `ingest -f/-p`)")
    sub = parser.add_subparsers(dest='command')

    sub.add_parser('labels', help="List all non-default labels")

    p_list = sub.add_parser('list', help="List recent emails under a label")
    p_list.add_argument('label')
    p_list.add_argument('-n', '--count', type=int, default=5)

    p_pickle = sub.add_parser('pickle', help="Fetch and write emails to pickle files")
    p_pickle.add_argument('label')
    p_pickle.add_argument('-n', '--count', type=int, default=1)

    p_eml = sub.add_parser(
        'eml', help="Archive raw .eml files to storage/raw_eml (non-destructive)")
    p_eml.add_argument('label', nargs='?', default=None,
                       help="Label to archive (default: all user labels)")
    p_eml.add_argument('--since', default=None, help="Only emails newer than e.g. 90d, 2w")
    p_eml.add_argument('-n', '--count', type=int, default=None, help="Cap messages per label")
    p_eml.add_argument('--out', default=None,
                       help=f"Destination directory (default: {EML_ARCHIVE_PATH})")

    p_ingest = sub.add_parser(
        'ingest', help="Fetch emails into the SQLite store (all user labels by default)")
    p_ingest.add_argument('label', nargs='?', default=None,
                          help="Label to ingest (default: all user labels)")
    p_ingest.add_argument('--unread', action='store_true',
                          help="Only unread messages")
    p_ingest.add_argument('--since', default=None,
                          help="Only messages newer than this, e.g. 1w, 3d, 24h "
                               "(default 1w; ignored if --unread with no --since)")
    p_ingest.add_argument('-n', '--count', type=int, default=None,
                          help="Cap messages per label (default: no cap)")
    p_ingest.add_argument('--keep-unread', action='store_true',
                          help="Do NOT mark fetched emails as read (default marks them read)")
    p_ingest.add_argument('--refresh', action='store_true',
                          help="Rewrite body + injection flags of already-stored emails "
                               "(re-sanitize after a sanitizer change); use with --keep-unread")
    p_ingest.add_argument('--no-sanitize', action='store_true',
                          help="Store raw bodies without running the sanitizer")
    p_ingest.add_argument('-f', '--eml-file', default=None,
                          help="Ingest a local .eml file instead of fetching (no backend needed)")
    p_ingest.add_argument('-p', '--pickle-file', default=None,
                          help="Ingest a local pickle file instead of fetching (no backend needed)")

    p_san = sub.add_parser(
        'sanitize', help="Sanitize a local .eml/.pkl and print the result (no backend)")
    p_san.add_argument('-f', '--eml-file', default=None, help="Path to a local .eml file")
    p_san.add_argument('-p', '--pickle-file', default=None, help="Path to a local pickle file")
    p_san.add_argument('--html', action='store_true',
                       help="Output sanitized HTML instead of clean text")

    p_scan = sub.add_parser(
        'scan', help="Run injection detection over archived .eml/.pkl files; log flagged segments")
    p_scan.add_argument('--dir', default=None,
                        help=f"Directory to scan recursively (default: {EML_ARCHIVE_PATH})")
    p_scan.add_argument('-f', '--eml-file', default=None, help="Scan a single .eml file")
    p_scan.add_argument('-p', '--pickle-file', default=None, help="Scan a single pickle file")

    args = parser.parse_args()

    config = load_config()
    setup_logging(config)

    if not args.command:
        parser.print_help()
        return

    # These commands operate on local files and need no account connection.
    if args.command == 'sanitize':
        _run_sanitize(args)
        return
    if args.command == 'scan':
        _run_scan(args)
        return
    if args.command == 'ingest' and (args.eml_file or args.pickle_file):
        _run_file_ingest(args)
        return

    if not args.backend:
        parser.error(f"--backend is required for '{args.command}' (choose oauth or imap)")
    q = AccountQuery(backend=args.backend, config=config)
    try:
        _run_account_command(q, args)
    finally:
        q.close()
    if q.failed_labels or q.failed_messages:
        logger.error("Completed with failures: %d label(s) %s, %d message(s) — see log",
                     len(q.failed_labels), q.failed_labels, q.failed_messages)
        raise SystemExit(1)


def _run_account_command(q, args):
    if args.command == 'labels':
        q.list_labels()

    elif args.command == 'list':
        emails = q.list_emails(args.label, args.count)
        if not emails:
            print("No emails found.")
        for e in emails:
            print(f"[{e.label}] {e.sender}  —  {e.subject}")

    elif args.command == 'pickle':
        q.fetch_and_pickle(args.label, args.count)

    elif args.command == 'eml':
        since = _parse_duration(args.since) if args.since else None  # datetime; backend does SINCE
        q.archive_eml(label=args.label, since=since, max_results=args.count, out_dir=args.out)

    elif args.command == 'ingest':
        # Timespan mode is the default; pure --unread (no --since) ingests all unread.
        if args.since:
            since = _parse_duration(args.since)
        elif not args.unread:
            since = _parse_duration('1w')
        else:
            since = None

        scope = args.label or 'ALL user labels'
        mode = []
        if args.unread:
            mode.append('unread')
        if since:
            mode.append(f"since {since:%Y-%m-%d}")
        mode.append('keep-unread' if args.keep_unread else 'mark-read')
        if args.no_sanitize:
            mode.append('raw')
        if args.refresh:
            mode.append('refresh')
        logger.info("Ingesting [%s] (%s) ...", scope, ', '.join(mode))

        db = ensure_db()
        scanner = PromptInjectionScanner()
        try:
            inserted, total = q.ingest(
                db, label=args.label, unread=args.unread, since=since,
                max_results=args.count, sanitize=not args.no_sanitize,
                mark_read=not args.keep_unread, scanner=scanner, refresh=args.refresh,
            )
            logger.info("Done: %d new / %d fetched (skipped %d duplicate(s)); %d total in DB",
                        inserted, total, total - inserted, db.count_emails())
            if args.refresh:
                logger.info("Refreshed %d already-stored email(s)", q.refreshed)
        finally:
            db.close()


def _run_file_ingest(args):
    """Ingest a single local .eml or pickle file into the DB (no backend)."""
    path = args.eml_file or args.pickle_file
    if not os.path.exists(path):
        raise SystemExit(f"File not found: {path}")
    raw = load_eml(path) if args.eml_file else load_pickle(path)
    label = args.label or 'imported'
    email = _parse_any(raw, label)
    db = ensure_db()
    scanner = PromptInjectionScanner()
    try:
        inserted = process_and_store(email, db, sanitize=not args.no_sanitize, scanner=scanner)
        logger.info("Ingested %s -> [%s] %r: %s; %d total in DB",
                    path, label, email.subject[:60],
                    'stored' if inserted else 'duplicate', db.count_emails())
    finally:
        db.close()


def _run_scan(args):
    """Run injection detection over local .eml/.pkl files and log flagged segments to the
    log file (logs/newsman.log by default) for review. No backend / no API calls."""
    from storage.sanitizer import sanitize_to_text, PromptInjectionScanner
    scanner = PromptInjectionScanner()

    if args.eml_file:
        files = [(args.eml_file, 'eml')]
    elif args.pickle_file:
        files = [(args.pickle_file, 'pkl')]
    else:
        root_dir = args.dir or EML_ARCHIVE_PATH
        files = []
        for root, _dirs, names in os.walk(root_dir):
            for n in names:
                if n.endswith('.eml'):
                    files.append((os.path.join(root, n), 'eml'))
                elif n.endswith('.pkl'):
                    files.append((os.path.join(root, n), 'pkl'))

    logger.info("injection scan: %d file(s)", len(files))
    flagged = 0
    for path, kind in files:
        try:
            raw = load_eml(path) if kind == 'eml' else load_pickle(path)
            email = _parse_any(raw, 'scan')
            hits = scanner.scan_detailed(sanitize_to_text(email.body))
        except Exception as e:
            logger.warning("scan error for %s: %s", path, e)
            continue
        if not hits:
            continue
        flagged += 1
        indicators = sorted({h['indicator'] for h in hits})
        logger.warning("FLAGGED %s | %s", os.path.basename(path), (email.subject or '')[:70])
        logger.warning("    indicators: %s", ', '.join(indicators))
        for h in hits:
            logger.warning("    [%s] %s", h['indicator'], h['context'])
    logger.info("injection scan complete: %d/%d file(s) flagged", flagged, len(files))
    print(f"Scanned {len(files)} file(s); {flagged} flagged. See the log for suspicious segments.")


def _run_sanitize(args):
    """Sanitize a single local .eml or pickle file and print the result (no backend)."""
    from storage.sanitizer import sanitize_email, sanitize_to_text, PromptInjectionScanner
    path = args.eml_file or args.pickle_file
    if not path:
        raise SystemExit("Provide -f <file.eml> or -p <file.pkl> to sanitize.")
    if not os.path.exists(path):
        raise SystemExit(f"File not found: {path}")
    raw = load_eml(path) if args.eml_file else load_pickle(path)
    email = _parse_any(raw, 'sanitize')
    text = sanitize_to_text(email.body)
    flags = PromptInjectionScanner().scan(text)
    logger.info("sanitized %s (subject=%r, %d chars, injection_flags=%s)",
                path, (email.subject or '')[:60], len(text), ','.join(flags) or 'none')
    print(sanitize_email(email.body) if args.html else text)


if __name__ == '__main__':
    main()
