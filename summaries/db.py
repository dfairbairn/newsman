"""Separate SQLite store for extracted newsletter stories (storage/summaries.db).

Kept deliberately apart from emails.db — this is the queryable knowledge base.
Stories are immutable once extracted, so the FTS5 index is populated inline at
insert (no triggers). Mirrors the patterns in storage/database.py.
"""
import datetime
import json
import os
import sqlite3
import time

from summaries.models import Story

# Ledger statuses that mean "finished" (record_email defaults to 'ok'; quarantine writes
# 'quarantined'). Anything else -- batch errored/expired/canceled -- is retried next run.
DONE_SQL = "COALESCE(status, 'ok') IN ('ok', 'quarantined')"

CREATE_STORIES = """
CREATE TABLE IF NOT EXISTS stories (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id      TEXT NOT NULL,
    label           TEXT NOT NULL,
    sender          TEXT,
    email_subject   TEXT,
    published_ts    INTEGER,
    title           TEXT,
    summary         TEXT,
    category        TEXT,
    urls            TEXT,            -- JSON array
    injection_flags TEXT DEFAULT '',
    model           TEXT,
    extracted_ts    INTEGER
);
"""

CREATE_KEYWORDS = """
CREATE TABLE IF NOT EXISTS story_keywords (
    story_id INTEGER NOT NULL,
    keyword  TEXT NOT NULL
);
"""

CREATE_LEDGER = """
CREATE TABLE IF NOT EXISTS summarized_emails (
    message_id   TEXT NOT NULL,
    label        TEXT NOT NULL,
    n_stories    INTEGER,
    status       TEXT,
    extracted_ts INTEGER,
    PRIMARY KEY (message_id, label)
);
"""

CREATE_QUARANTINE = """
CREATE TABLE IF NOT EXISTS quarantine (
    message_id      TEXT NOT NULL,
    label           TEXT NOT NULL,
    subject         TEXT,
    sender          TEXT,
    published_ts    INTEGER,
    injection_flags TEXT,
    quarantined_ts  INTEGER,
    PRIMARY KEY (message_id, label)
);
"""

# Message Batches submitted but not yet collected, so a run that dies after submitting can
# still collect (and pay for) its results later: `summarize.py collect`.
CREATE_BATCHES = """
CREATE TABLE IF NOT EXISTS batches (
    batch_id     TEXT PRIMARY KEY,
    stage        TEXT NOT NULL,      -- count | extract | escalate
    n_requests   INTEGER,
    created_ts   INTEGER,
    collected_ts INTEGER            -- NULL until its results are stored
);
"""

CREATE_BATCH_ITEMS = """
CREATE TABLE IF NOT EXISTS batch_items (
    batch_id   TEXT NOT NULL,
    custom_id  TEXT NOT NULL,
    message_id TEXT NOT NULL,
    label      TEXT NOT NULL,
    model      TEXT,
    count      INTEGER,
    is_list    INTEGER,
    PRIMARY KEY (batch_id, custom_id)
);
"""

CREATE_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS stories_fts
    USING fts5(title, summary, keywords, story_id UNINDEXED);
"""

# Columns added after the first schema; init_db() ALTERs them in. JSON arrays (TEXT).
_ADDED_COLUMNS = {
    'regions': "TEXT DEFAULT '[]'",
    'topics': "TEXT DEFAULT '[]'",
    'devices': "TEXT DEFAULT '[]'",
    'attack_methods': "TEXT DEFAULT '[]'",
    'prompt_version': "TEXT DEFAULT ''",
    # Review loop: '' (no review), ok, flagged (failed checks, kept), escalated (re-extracted).
    'review_status': "TEXT DEFAULT ''",
}
# Columns added to the summarized_emails ledger: which model produced the stored stories and
# the review reasons (JSON list), so escalation rates can be reported per newsletter.
_ADDED_LEDGER_COLUMNS = {
    'model': "TEXT DEFAULT ''",
    'review': "TEXT DEFAULT ''",
}
_JSON_LIST_COLUMNS = ('urls', 'regions', 'topics', 'devices', 'attack_methods')

INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_story_keywords ON story_keywords(keyword)",
    "CREATE INDEX IF NOT EXISTS idx_stories_label ON stories(label)",
    "CREATE INDEX IF NOT EXISTS idx_stories_ts ON stories(published_ts)",
    "CREATE INDEX IF NOT EXISTS idx_stories_message_id ON stories(message_id)",
]


class SummaryDB:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row

    def init_db(self):
        self.conn.execute(CREATE_STORIES)
        self.conn.execute(CREATE_KEYWORDS)
        self.conn.execute(CREATE_LEDGER)
        self.conn.execute(CREATE_QUARANTINE)
        self.conn.execute(CREATE_FTS)
        self.conn.execute(CREATE_BATCHES)
        self.conn.execute(CREATE_BATCH_ITEMS)
        for table, added in (('stories', _ADDED_COLUMNS),
                             ('summarized_emails', _ADDED_LEDGER_COLUMNS)):
            cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for col, decl in added.items():
                if col not in cols:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        for stmt in INDEXES:
            self.conn.execute(stmt)
        self.conn.commit()

    # ---- writes -------------------------------------------------------------
    def add_story(self, story: Story, *, message_id: str, label: str, sender: str = '',
                  email_subject: str = '', published_ts: int = 0,
                  injection_flags: str = '', model: str = '', prompt_version: str = '',
                  review_status: str = '', commit: bool = True) -> int:
        """Insert one story plus its tags and FTS row. Returns the story id. Tags are the
        model's keywords plus the cyber facets (devices, attack methods), so a tag search
        finds e.g. 'VPN appliances'; region and topic words go into the full-text index, so a
        text search for 'asia' or 'economics' finds tagged stories too."""
        cur = self.conn.execute(
            "INSERT INTO stories (message_id, label, sender, email_subject, published_ts, "
            "title, summary, category, urls, injection_flags, model, extracted_ts, "
            "regions, topics, devices, attack_methods, prompt_version, review_status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (message_id, label, sender, email_subject, published_ts, story.title,
             story.summary, story.category, json.dumps(story.urls), injection_flags,
             model, int(time.time()), json.dumps(story.regions), json.dumps(story.topics),
             json.dumps(story.devices), json.dumps(story.attack_methods), prompt_version,
             review_status),
        )
        story_id = cur.lastrowid
        tags = story.all_tags()
        for kw in tags:
            self.conn.execute(
                "INSERT INTO story_keywords (story_id, keyword) VALUES (?, ?)",
                (story_id, kw),
            )
        self.conn.execute(
            "INSERT INTO stories_fts (title, summary, keywords, story_id) VALUES (?, ?, ?, ?)",
            (story.title, story.summary,
             ' '.join([*tags, *(r.replace('-', ' ') for r in story.regions if r != 'global'),
                       *story.topics]), story_id),
        )
        if commit:
            self.conn.commit()
        return story_id

    def delete_email_stories(self, message_id: str, label: str, commit: bool = True) -> int:
        """Remove an email's stories (with their tags and FTS rows), e.g. before storing
        the escalation model's re-extraction in their place. Returns how many were removed."""
        ids = [r[0] for r in self.conn.execute(
            "SELECT id FROM stories WHERE message_id = ? AND label = ?", (message_id, label))]
        for sid in ids:
            self.conn.execute("DELETE FROM story_keywords WHERE story_id = ?", (sid,))
            self.conn.execute("DELETE FROM stories_fts WHERE story_id = ?", (sid,))
            self.conn.execute("DELETE FROM stories WHERE id = ?", (sid,))
        if commit:
            self.conn.commit()
        return len(ids)

    def record_email(self, message_id: str, label: str, n_stories: int, status: str = 'ok',
                     model: str = '', review: str = ''):
        """Mark an (email, label) as processed in the idempotency ledger."""
        self.conn.execute(
            "INSERT OR REPLACE INTO summarized_emails "
            "(message_id, label, n_stories, status, extracted_ts, model, review) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (message_id, label, n_stories, status, int(time.time()), model, review),
        )
        self.conn.commit()

    # ---- Message Batches bookkeeping ----------------------------------------
    def record_batch(self, batch_id: str, stage: str, items: list[dict]):
        """Remember a submitted batch and what each custom_id stands for."""
        self.conn.execute(
            "INSERT OR REPLACE INTO batches (batch_id, stage, n_requests, created_ts) "
            "VALUES (?, ?, ?, ?)", (batch_id, stage, len(items), int(time.time())))
        self.conn.executemany(
            "INSERT OR REPLACE INTO batch_items "
            "(batch_id, custom_id, message_id, label, model, count, is_list) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(batch_id, it['custom_id'], it['message_id'], it['label'], it.get('model', ''),
              it.get('count'), int(bool(it.get('is_list')))) for it in items])
        self.conn.commit()

    def open_batches(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM batches WHERE collected_ts IS NULL ORDER BY created_ts, batch_id")]

    def batch_items(self, batch_id: str) -> dict:
        """{custom_id: item dict} for one batch."""
        return {r['custom_id']: dict(r) for r in self.conn.execute(
            "SELECT * FROM batch_items WHERE batch_id = ?", (batch_id,))}

    def mark_batch_collected(self, batch_id: str):
        self.conn.execute("UPDATE batches SET collected_ts = ? WHERE batch_id = ?",
                          (int(time.time()), batch_id))
        self.conn.commit()

    def pending_batch_keys(self) -> set:
        """(message_id, label) of emails inside batches not yet collected: a new run must not
        submit them again."""
        return {(r[0], r[1]) for r in self.conn.execute(
            "SELECT i.message_id, i.label FROM batch_items i JOIN batches b "
            "ON b.batch_id = i.batch_id WHERE b.collected_ts IS NULL")}

    def review_summary(self) -> dict:
        """{label: {model: emails}} plus per-label review outcome counts from the ledger."""
        out: dict = {}
        for label, model, review, n in self.conn.execute(
                "SELECT label, COALESCE(model, ''), COALESCE(review, ''), COUNT(*) "
                "FROM summarized_emails WHERE COALESCE(status, 'ok') = 'ok' "
                "GROUP BY 1, 2, 3"):
            d = out.setdefault(label, {'emails': 0, 'models': {}, 'flagged': 0})
            d['emails'] += n
            d['models'][model or '?'] = d['models'].get(model or '?', 0) + n
            if review and review != '[]':
                d['flagged'] += n
        return out

    def quarantine_email(self, message_id: str, label: str, subject: str = '', sender: str = '',
                         published_ts: int = 0, injection_flags: str = ''):
        """Divert a flagged email to the quarantine bin AND mark it processed in the
        ledger so future extraction runs skip it (it is never summarized)."""
        self.conn.execute(
            "INSERT OR REPLACE INTO quarantine "
            "(message_id, label, subject, sender, published_ts, injection_flags, quarantined_ts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (message_id, label, subject, sender, published_ts, injection_flags, int(time.time())),
        )
        self.record_email(message_id, label, 0, status='quarantined')

    def list_quarantine(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM quarantine ORDER BY quarantined_ts DESC")]

    def quarantine_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0]

    # ---- idempotency --------------------------------------------------------
    def is_summarized(self, message_id: str, label: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM summarized_emails WHERE message_id = ? AND label = ? AND " + DONE_SQL,
            (message_id, label),
        ).fetchone()
        return row is not None

    def summarized_keys(self) -> set:
        """Set of (message_id, label) pairs already processed. Batch failures
        (errored/expired/canceled) are recorded but NOT counted, so re-runs retry them."""
        return {(r[0], r[1]) for r in self.conn.execute(
            "SELECT message_id, label FROM summarized_emails WHERE " + DONE_SQL)}

    # ---- reads (used by the query tools) ------------------------------------
    def _where(self, text=None, label=None, category=None, keyword=None, since=None, until=None,
               label_exact=False, region=None, topic=None):
        clauses, params = [], []
        # regions/topics are JSON arrays of enum values: match the quoted value exactly.
        for col, val in (('regions', region), ('topics', topic)):
            if val:
                clauses.append(f"s.{col} LIKE ?")
                params.append('%' + json.dumps(str(val)) + '%')
        if text:
            # Quote each token so FTS5 treats operator-like characters as literals
            # (implicit AND between tokens); robust to arbitrary model/user input.
            # Trailing * makes tokens of >= 4 chars prefix queries ("ransom" matches
            # "ransomware"); shorter ones stay exact so "AI" doesn't match "aircraft".
            tokens = [t for t in text.replace('"', ' ').split() if t]
            fts = ' '.join(f'"{t}"*' if len(t) >= 4 else f'"{t}"' for t in tokens)
            if fts:
                clauses.append(
                    "s.id IN (SELECT story_id FROM stories_fts WHERE stories_fts MATCH ?)")
                params.append(fts)
        if label and label_exact:
            clauses.append("s.label = ?")
            params.append(label)
        elif label:
            clauses.append("s.label LIKE ?")
            params.append(f"%{label}%")
        if category:
            clauses.append("s.category = ?")
            params.append(category)
        if keyword:
            clauses.append("s.id IN (SELECT story_id FROM story_keywords WHERE keyword LIKE ?)")
            params.append(f"%{keyword}%")
        if since is not None:
            clauses.append("s.published_ts >= ?")
            params.append(int(since))
        if until is not None:
            clauses.append("s.published_ts <= ?")
            params.append(int(until))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def search_stories(self, text=None, label=None, category=None, keyword=None,
                       since=None, until=None, limit=50, label_exact=False,
                       region=None, topic=None) -> list[dict]:
        where, params = self._where(text, label, category, keyword, since, until, label_exact,
                                    region, topic)
        rows = self.conn.execute(
            f"SELECT s.* FROM stories s{where} ORDER BY s.published_ts DESC LIMIT ?",
            (*params, int(limit)),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def count_stories(self, text=None, label=None, category=None, keyword=None,
                      since=None, until=None, label_exact=False, region=None, topic=None) -> int:
        where, params = self._where(text, label, category, keyword, since, until, label_exact,
                                    region, topic)
        return self.conn.execute(
            f"SELECT COUNT(*) FROM stories s{where}", params
        ).fetchone()[0]

    def list_labels(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT label, COUNT(*) AS n FROM stories GROUP BY label ORDER BY n DESC"
        ).fetchall()
        return [{"label": r["label"], "stories": r["n"]} for r in rows]

    def ok_counts(self) -> dict:
        """{label: emails successfully summarized} -- ledger status 'ok' only.
        Quarantined emails are counted separately (quarantined_counts), never as summarized."""
        return {r[0]: r[1] for r in self.conn.execute(
            "SELECT label, COUNT(*) FROM summarized_emails "
            "WHERE COALESCE(status, 'ok') = 'ok' GROUP BY label")}

    def quarantined_counts(self) -> dict:
        """{label: emails diverted to quarantine} from the ledger."""
        return {r[0]: r[1] for r in self.conn.execute(
            "SELECT label, COUNT(*) FROM summarized_emails "
            "WHERE status = 'quarantined' GROUP BY label")}

    def keywords_for(self, story_ids) -> dict:
        """{story_id: [keyword, ...]} for the given ids (one query, for result lists)."""
        ids = [int(i) for i in story_ids]
        out = {i: [] for i in ids}
        for i in range(0, len(ids), 500):               # stay under SQLite's variable limit
            chunk = ids[i:i + 500]
            for sid, kw in self.conn.execute(
                    "SELECT story_id, keyword FROM story_keywords WHERE story_id IN (%s) "
                    "ORDER BY rowid" % ','.join('?' * len(chunk)), chunk):
                out[sid].append(kw)
        return out

    def ledger_status(self) -> dict:
        """{(message_id, label): (status, n_stories)} for every email the extractor has seen."""
        return {(r[0], r[1]): (r[2] or 'ok', r[3]) for r in self.conn.execute(
            "SELECT message_id, label, status, n_stories FROM summarized_emails")}

    def distinct_keywords(self) -> int:
        return self.conn.execute("SELECT COUNT(DISTINCT keyword) FROM story_keywords").fetchone()[0]

    def total_stories(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM stories").fetchone()[0]

    @staticmethod
    def _row_to_dict(r: sqlite3.Row) -> dict:
        d = dict(r)
        for col in _JSON_LIST_COLUMNS:
            try:
                v = json.loads(d.get(col) or "[]")
                d[col] = v if isinstance(v, list) else []
            except (TypeError, ValueError):
                d[col] = []
        return d

    def facet_counts(self, column: str) -> dict:
        """{value: stories} for a JSON-list column (regions/topics). Untagged stories
        (extracted before v0.2.0) are simply absent."""
        if column not in ('regions', 'topics'):
            raise ValueError(column)
        out: dict = {}
        for (raw,) in self.conn.execute(f"SELECT {column} FROM stories WHERE {column} NOT IN ('', '[]')"):
            try:
                for v in json.loads(raw):
                    out[v] = out.get(v, 0) + 1
            except (TypeError, ValueError):
                continue
        return dict(sorted(out.items(), key=lambda kv: -kv[1]))

    def get_story(self, story_id: int) -> dict | None:
        r = self.conn.execute("SELECT * FROM stories WHERE id = ?", (int(story_id),)).fetchone()
        return self._row_to_dict(r) if r else None

    def stories_for_email(self, message_id: str, label: str) -> list[dict]:
        return [self._row_to_dict(r) for r in self.conn.execute(
            "SELECT * FROM stories WHERE message_id = ? AND label = ? ORDER BY id",
            (message_id, label))]

    def close(self):
        self.conn.close()


def build_coverage(sdb: 'SummaryDB', email_labels: list) -> dict:
    """Per-label summarization coverage, shared by the Ask-AI tool and the web UI.
    `email_labels` is emails.db's email_labels() rows ({'label', 'n'}). Totals are summed
    over exactly those rows, so they always agree with the per-label breakdown."""
    done, quar = sdb.ok_counts(), sdb.quarantined_counts()
    stories = {r['label']: r['stories'] for r in sdb.list_labels()}
    labels = [{'label': r['label'], 'emails': r['n'], 'summarized': done.get(r['label'], 0),
               'quarantined': quar.get(r['label'], 0), 'stories': stories.get(r['label'], 0)}
              for r in email_labels]
    return {
        'labels': labels,
        'emails_total': sum(l['emails'] for l in labels),
        'emails_summarized': sum(l['summarized'] for l in labels),
        'quarantined': sum(l['quarantined'] for l in labels),
    }


# NEWSMAN_SUMMARIES_DB overrides the location (e.g. to run the pipeline against a temp copy).
DB_PATH = (os.environ.get('NEWSMAN_SUMMARIES_DB')
           or os.path.join(os.path.dirname(os.path.dirname(__file__)), 'storage', 'summaries.db'))


def day_start(s):
    """Epoch of local midnight starting YYYY-MM-DD, or None for empty/invalid input."""
    if not s:
        return None
    try:
        return int(datetime.datetime.strptime(s, '%Y-%m-%d').timestamp())
    except ValueError:
        return None


def day_end(s):
    """Epoch of the last second of YYYY-MM-DD (inclusive 'until'; DST-safe), or None."""
    if not s:
        return None
    try:
        d = datetime.datetime.strptime(s, '%Y-%m-%d')
    except ValueError:
        return None
    return int((d + datetime.timedelta(days=1)).timestamp()) - 1


def ensure_summary_db(db_path: str = DB_PATH) -> SummaryDB:
    """Open (or create) the summaries DB and ensure its schema exists."""
    db = SummaryDB(db_path)
    db.init_db()
    return db


if __name__ == "__main__":
    db = ensure_summary_db()
    print(f"summaries DB ready at {DB_PATH} ({db.total_stories()} stories)")
    db.close()
