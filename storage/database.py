import os
import pathlib
import sqlite3

from storage.models import Email

"""
Email data spec:
- message_id (RFC822 Message-ID header; stable dedup key, may be empty)
- Subject (parsed out ... somehow)
- Body (sanitized content of email parts stuck together)
- Timestamp
- Sender?
- Label
"""

CREATE_EMAILS_TABLE = """
CREATE TABLE IF NOT EXISTS emails (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id      TEXT,
    subject         TEXT,
    body            TEXT,
    timestamp       INTEGER,
    sender          TEXT,
    label           TEXT NOT NULL,
    injection_flags TEXT DEFAULT ''
);
"""

# Dedup on (message_id, label): the same message can legitimately appear under
# multiple labels (stored once per label). Restricted to non-empty message_id so
# that messages without a Message-ID header don't all collide onto one row.
CREATE_MESSAGE_ID_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_emails_message_id_label
    ON emails(message_id, label) WHERE message_id <> '';
"""


SNIPPET_CHARS = 240


class DatabaseManager:
    def __init__(self, db_path: str, read_only: bool = False):
        self.db_path = db_path
        if read_only:   # never creates the file; any write raises
            self.conn = sqlite3.connect(pathlib.Path(db_path).resolve().as_uri() + '?mode=ro',
                                        uri=True)
        else:
            self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row

    def init_db(self):
        self.conn.execute(CREATE_EMAILS_TABLE)
        self._migrate()
        # Drop the old single-column index (superseded by the (message_id, label) one).
        self.conn.execute("DROP INDEX IF EXISTS idx_emails_message_id")
        self.conn.execute(CREATE_MESSAGE_ID_INDEX)
        self.conn.commit()

    def _migrate(self):
        """Bring a pre-existing emails table up to the current schema."""
        cols = {row['name'] for row in self.conn.execute("PRAGMA table_info(emails)")}
        if 'message_id' not in cols:
            self.conn.execute("ALTER TABLE emails ADD COLUMN message_id TEXT DEFAULT ''")
        if 'injection_flags' not in cols:
            self.conn.execute("ALTER TABLE emails ADD COLUMN injection_flags TEXT DEFAULT ''")

    def insert_email(self, subject: str, body: str, timestamp: int, sender: str,
                     label: str, message_id: str = '', injection_flags: str = '') -> int | None:
        """Insert one email. Returns the new row id, or None if it was a duplicate
        (same non-empty (message_id, label) already stored)."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO emails "
            "(message_id, subject, body, timestamp, sender, label, injection_flags) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (message_id, subject, body, timestamp, sender, label, injection_flags),
        )
        self.conn.commit()
        return cur.lastrowid if cur.rowcount else None

    def insert_email_obj(self, email: Email) -> int | None:
        """Insert an Email dataclass. Returns new row id, or None if duplicate."""
        return self.insert_email(
            subject=email.subject,
            body=email.body,
            timestamp=email.timestamp,
            sender=email.sender,
            label=email.label,
            message_id=email.message_id,
            injection_flags=email.injection_flags,
        )

    def update_email_obj(self, email: Email) -> bool:
        """Overwrite body + injection_flags of an already-stored (message_id, label) row
        (ingest --refresh). Returns True if the row existed and changed."""
        if not email.message_id:
            return False
        cur = self.conn.execute(
            "UPDATE emails SET body = ?, injection_flags = ? "
            "WHERE message_id = ? AND label = ? AND (body <> ? OR injection_flags <> ?)",
            (email.body, email.injection_flags, email.message_id, email.label,
             email.body, email.injection_flags))
        self.conn.commit()
        return cur.rowcount > 0

    def get_emails_by_label(self, label: str) -> list[sqlite3.Row]:
        cur = self.conn.execute(
            "SELECT * FROM emails WHERE label = ? ORDER BY timestamp DESC", (label,)
        )
        return cur.fetchall()

    def search_emails(self, label: str = None, flagged_only: bool = False,
                      limit: int = 200, text: str = None, since: int = None,
                      until: int = None, exclude_flagged: bool = False,
                      label_exact: bool = False) -> list[sqlite3.Row]:
        """Metadata-oriented email listing for the web UI (body excluded for size).
        `text` is a case-insensitive substring match on subject/body; when given, each
        row also carries a short `snippet` of body text around the first match.
        `label` is a substring match unless label_exact (UI dropdowns pass exact labels, so
        'Economist' doesn't also pull in 'Economist/Drum Tower')."""
        where, params = self._email_where(label, flagged_only, text, since, until,
                                          exclude_flagged, label_exact)
        snippet = ""
        snippet_params = ()
        if text:
            # ~SNIPPET_CHARS of body centred on the first (case-insensitive) match;
            # empty when only the subject matched (the subject already shows it).
            snippet = (", CASE WHEN instr(lower(body), lower(?)) = 0 THEN '' ELSE "
                       "substr(body, max(1, instr(lower(body), lower(?)) - ?), ?) END AS snippet")
            snippet_params = (text, text, SNIPPET_CHARS // 2, SNIPPET_CHARS)
        rows = self.conn.execute(
            "SELECT id, message_id, subject, sender, timestamp, label, injection_flags, "
            "length(body) AS body_len" + snippet + " FROM emails" + where +
            " ORDER BY timestamp DESC LIMIT ?", (*snippet_params, *params, int(limit))
        ).fetchall()
        return rows

    def count_matching_emails(self, label: str = None, flagged_only: bool = False,
                              text: str = None, since: int = None, until: int = None,
                              exclude_flagged: bool = False, label_exact: bool = False) -> int:
        where, params = self._email_where(label, flagged_only, text, since, until,
                                          exclude_flagged, label_exact)
        return self.conn.execute("SELECT COUNT(*) FROM emails" + where, params).fetchone()[0]

    @staticmethod
    def _email_where(label=None, flagged_only=False, text=None, since=None, until=None,
                     exclude_flagged=False, label_exact=False):
        clauses, params = [], []
        if label and label_exact:
            clauses.append("label = ?")
            params.append(label)
        elif label:
            clauses.append("label LIKE ?")
            params.append(f"%{label}%")
        if flagged_only:
            clauses.append("injection_flags <> ''")
        if exclude_flagged:
            clauses.append("COALESCE(injection_flags, '') = ''")
        if text:
            # LIKE is case-insensitive for ASCII; escape so % and _ match literally.
            pat = '%' + text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
            clauses.append("(subject LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\')")
            params += [pat, pat]
        if since is not None:
            clauses.append("timestamp >= ?")
            params.append(int(since))
        if until is not None:
            clauses.append("timestamp <= ?")
            params.append(int(until))
        return ((" WHERE " + " AND ".join(clauses)) if clauses else ""), params

    def get_email(self, email_id: int) -> sqlite3.Row:
        return self.conn.execute(
            "SELECT * FROM emails WHERE id = ?", (int(email_id),)
        ).fetchone()

    def get_email_by_message_id(self, message_id: str, label: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM emails WHERE message_id = ? AND label = ? LIMIT 1", (message_id, label)
        ).fetchone()

    def email_labels(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT label, COUNT(*) AS n FROM emails GROUP BY label ORDER BY n DESC"
        ).fetchall()

    def label_stats(self) -> list[sqlite3.Row]:
        """Per-label overview: emails, injection-flagged emails, first/last timestamp."""
        return self.conn.execute(
            "SELECT label, COUNT(*) AS n, "
            "SUM(CASE WHEN COALESCE(injection_flags, '') <> '' THEN 1 ELSE 0 END) AS flagged, "
            "MIN(NULLIF(timestamp, 0)) AS first_ts, MAX(timestamp) AS last_ts "
            "FROM emails GROUP BY label ORDER BY n DESC"
        ).fetchall()

    def count_emails(self) -> int:
        return self.conn.execute("SELECT count(*) FROM emails").fetchone()[0]

    def close(self):
        self.conn.close()


# NEWSMAN_EMAILS_DB overrides the location (e.g. to run the pipeline against a temp copy).
DB_PATH = os.environ.get('NEWSMAN_EMAILS_DB') or os.path.join(os.path.dirname(__file__), 'emails.db')


def ensure_db(db_path: str = DB_PATH) -> DatabaseManager:
    """Open (or create) the DB and ensure the emails table/index exist."""
    db = DatabaseManager(db_path)
    db.init_db()
    return db


if __name__ == "__main__":
    db = ensure_db()
    print(f"DB ready at {DB_PATH} ({db.count_emails()} emails)")
    db.close()
