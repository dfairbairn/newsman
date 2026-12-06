"""Find the passages of a source email that a story was extracted from.

Stories don't record which part of the email they came from, so this recovers it at read
time, with no API call: the email body (structure-preserving text from ingest) is split
into paragraph blocks, and every story extracted from that email is scored against every
block (IDF-weighted overlap of title, summary, tags; a story URL found in a block is a
strong signal). Each block goes to the sibling story that scores it best. A story gets
its best-scoring block plus the nearby blocks it wins, so roundup items return their own
paragraph(s) and a single-story email returns the whole text.
"""
import math
import re

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9'\-]{2,}")
_BLOCK_SPLIT_RE = re.compile(r"\n\s*\n|\n-{3,}\n")
_STOP = frozenset("""
the and for that with this from have has had was were are been being not but they their them
you your our its his her she him who what when where which while will would could should can
into than then there these those about after before over under also more most such only other
some any all each just said says say new one two three four five out off very much many may
how why per via its it's let get got make made like news week year years day days today
""".split())

MAX_PASSAGE_CHARS = 6000      # cap on returned text, so a huge email can't flood the UI
NEIGHBOUR_REACH = 2           # blocks a story may grow away from what it already has
GROW_RATIO = 0.35             # a grown block must score >= this share of the story's best
MATCH_FLOOR = 0.08            # a story whose best block scores below this is 'unmatched'


def _tokens(text: str) -> list[str]:
    return [t for t in _TOKEN_RE.findall((text or '').lower()) if t not in _STOP]


def split_blocks(body: str) -> list[str]:
    return [b.strip() for b in _BLOCK_SPLIT_RE.split(body or '') if b.strip() and b.strip() != '---']


def _story_query(story: dict) -> dict:
    """Weighted bag of words for a story: title and tags count double."""
    q: dict = {}
    for text, w in ((story.get('title', ''), 2.0), (story.get('summary', ''), 1.0),
                    (' '.join(story.get('keywords') or []), 2.0)):
        for t in _tokens(text):
            q[t] = max(q.get(t, 0.0), w)
    return q


def _url_keys(story: dict) -> list[str]:
    """Distinctive pieces of a story's URLs to look for in block text."""
    keys = []
    for u in story.get('urls') or []:
        u = (u or '').strip().rstrip('/')
        if u.startswith(('http://', 'https://')) and len(u) > 15:
            keys.append(u.split('://', 1)[1].split('?')[0])
    return keys


def _score_matrix(stories: list[dict], blocks: list[str]) -> list[list[float]]:
    btoks = [set(_tokens(b)) for b in blocks]
    n = len(blocks)
    df: dict = {}
    for bt in btoks:
        for t in bt:
            df[t] = df.get(t, 0) + 1
    idf = {t: math.log((n + 1) / (c + 0.5)) for t, c in df.items()}
    out = []
    for st in stories:
        q, urls = _story_query(st), _url_keys(st)
        qmax = sum(w * idf.get(t, math.log(n + 2)) for t, w in q.items()) or 1.0
        row = []
        for b, bt in zip(blocks, btoks):
            s = sum(w * idf[t] for t, w in q.items() if t in bt) / qmax
            if urls and any(k in b for k in urls):
                s += 0.5
            row.append(s)
        out.append(row)
    return out


def find_source(story: dict, siblings: list[dict], body: str) -> dict:
    """Passages of `body` behind `story`. `siblings` are all stories from the same email
    (including `story`, matched by 'id'). Returns
    {mode: 'whole'|'excerpt'|'unmatched', passages: [str], blocks: [int], match: float}."""
    blocks = split_blocks(body)
    if not blocks:
        return {'mode': 'unmatched', 'passages': [], 'blocks': [], 'match': 0.0}
    sibs = siblings or [story]
    if len(sibs) <= 1:
        text = '\n\n'.join(blocks)
        return {'mode': 'whole', 'passages': [text[:MAX_PASSAGE_CHARS]],
                'blocks': list(range(len(blocks))), 'match': 1.0,
                'truncated': len(text) > MAX_PASSAGE_CHARS}
    me = next((i for i, s in enumerate(sibs) if s.get('id') == story.get('id')), None)
    if me is None:
        sibs, me = [story, *sibs], 0
    m = _score_matrix(sibs, blocks)
    mine = m[me]
    best_i = max(range(len(blocks)), key=lambda i: mine[i])
    best = mine[best_i]
    if best < MATCH_FLOOR:
        return {'mode': 'unmatched', 'passages': [], 'blocks': [], 'match': round(best, 3)}
    owner = [max(range(len(sibs)), key=lambda s: m[s][i]) for i in range(len(blocks))]
    chosen = {best_i}
    grew = True
    while grew:                                   # grow outward over blocks this story wins
        grew = False
        for i in range(len(blocks)):
            if i in chosen or owner[i] != me or mine[i] < GROW_RATIO * best:
                continue
            if any(abs(i - c) <= NEIGHBOUR_REACH for c in chosen):
                chosen.add(i)
                grew = True
    # a short heading right before the first chosen block gives the passage context
    first = min(chosen)
    if first > 0 and len(blocks[first - 1]) < 120 and (owner[first - 1] == me or mine[first - 1] > 0):
        chosen.add(first - 1)
    idx = sorted(chosen)
    passages, cur, total = [], [], 0
    for j, i in enumerate(idx):
        if cur and i != idx[j - 1] + 1:
            passages.append('\n\n'.join(cur))
            cur = []
        if total + len(blocks[i]) > MAX_PASSAGE_CHARS:
            break
        cur.append(blocks[i])
        total += len(blocks[i])
    if cur:
        passages.append('\n\n'.join(cur))
    return {'mode': 'excerpt', 'passages': passages, 'blocks': idx, 'match': round(min(best, 1.0), 3)}


def unmatched_stories(stories: list[dict], body: str) -> list[int]:
    """Indexes of stories with no block scoring at least MATCH_FLOOR, i.e. the ones
    find_source would call 'unmatched'. Scores the email once, for the review checks."""
    blocks = split_blocks(body)
    if not blocks:
        return list(range(len(stories)))
    return [i for i, row in enumerate(_score_matrix(stories, blocks)) if max(row) < MATCH_FLOOR]
