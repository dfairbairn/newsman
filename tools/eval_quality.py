"""Quality evaluation harness — see docs/QUALITY_EVAL_PLAN.md.

    python tools/eval_quality.py metrics   [--out eval/DATE]          # deterministic A/B/C checks
    python tools/eval_quality.py sample    [--per-label 2 --max-emails 8 --seed 7]
    python tools/eval_quality.py aggregate [--out eval/DATE]          # merge judge JSONs + agreement
    python tools/eval_quality.py pair --a A.db --b B.db [-n 60]       # blind pairwise packets (two
    python tools/eval_quality.py pair-aggregate [--out eval/DATE]     #   extractions of the same emails)

Reads storage/emails.db, storage/summaries.db (or $NEWSMAN_*_DB) and raw .eml files under
storage/raw_eml. Read-only: never writes to the databases. No network / API calls.
"""
import argparse
import collections
import datetime
import email as email_lib
import email.parser
import glob
import json
import os
import random
import re
import sqlite3
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bs4 import BeautifulSoup  # noqa: E402

import query_account as qa  # noqa: E402
from storage.database import DB_PATH as EMAILS_DB  # noqa: E402
from summaries.db import DB_PATH as SUMMARIES_DB  # noqa: E402

WORD = re.compile(r"[A-Za-zÀ-ÿ]{4,}")
NUM = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?%?")
BOILER = re.compile(r"unsubscribe|view (?:this email )?in (?:your )?browser|manage (?:your )?"
                    r"(?:preferences|subscription)|you(?:'re| are) receiving this|forwarded this email",
                    re.I)
TRACKING = re.compile(r"[?&](?:utm_[a-z]+|mc_eid|mc_cid|_hsenc|_hsmi|ref_src)=", re.I)
MOJIBAKE = re.compile(r"�|Ã[\x80-\xbf©¨¢]|â€[™œ\x9d“”]")
SPONSOR = re.compile(r"\b(sponsor(?:ed)?|advert|partner content|promoted)\b", re.I)
PRONOUN_START = re.compile(r"^(?:It|They|He|She|This|These|The company|The firm|The group)\b")
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")


def ro(path):
    return sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True)


def _pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else None


def _summ(xs):
    return {"n": len(xs), "median": _pct(xs, .5), "p10": _pct(xs, .1),
            "mean": round(statistics.mean(xs), 3) if xs else None}


def reference_text(raw_html: str) -> str:
    """Independent rendering of the raw HTML: all visible text, scripts/styles dropped."""
    soup = BeautifulSoup(raw_html, "html.parser")
    for t in soup(["script", "style", "head", "title", "noscript"]):
        t.decompose()
    return soup.get_text(" ")


def eml_index(root="storage/raw_eml"):
    """message_id -> path for every archived .eml (first wins)."""
    idx = {}
    for p in glob.glob(os.path.join(root, "**", "*.eml"), recursive=True):
        with open(p, "rb") as f:
            hdr = email_lib.parser.BytesHeaderParser().parse(f)
        mid = (hdr.get("Message-ID") or "").strip()
        if mid:
            idx.setdefault(mid, p)
    return idx


def m_ingest(edb, idx):
    out = {"per_label": {}}
    rows = edb.execute("SELECT message_id, label, body, injection_flags FROM emails").fetchall()
    by_label = collections.defaultdict(list)
    for r in rows:
        by_label[r[1]].append(r)
    recall_all = []
    for label, rs in sorted(by_label.items()):
        bodies = [r[2] or "" for r in rs]
        lens = [len(b) for b in bodies]
        recalls = []
        for mid, _l, body, _f in rs:
            p = idx.get(mid)
            if not p:
                continue
            raw = qa._parse_any(qa.load_eml(p), label).body
            ref = {w.lower() for w in WORD.findall(reference_text(raw))}
            if len(ref) < 20:
                continue
            got = {w.lower() for w in WORD.findall(body or "")}
            recalls.append(round(len(ref & got) / len(ref), 3))
        recall_all += recalls
        out["per_label"][label] = {
            "emails": len(rs),
            "with_raw_eml": len(recalls),
            "word_recall": _summ(recalls),
            # Structure the story counter relies on: bodies with >= 1 blank-line paragraph break.
            # (Rows ingested before the structure-preserving sanitizer were flattened.)
            "has_paragraph_breaks": round(sum("\n\n" in b for b in bodies) / len(bodies), 3),
            "body_len": _summ(lens),
            "empty_or_tiny(<200)": sum(1 for x in lens if x < 200),
            "boilerplate_residue": round(sum(bool(BOILER.search(b)) for b in bodies) / len(bodies), 3),
            "tracking_params_left": sum(bool(TRACKING.search(b)) for b in bodies),
            "mojibake": sum(bool(MOJIBAKE.search(b)) for b in bodies),
            "injection_flag_rate": round(sum(bool(r[3]) for r in rs) / len(rs), 3),
        }
    out["word_recall_overall"] = _summ(recall_all)
    flags = collections.Counter()
    for r in rows:
        for f in filter(None, (r[3] or "").split(",")):
            flags[f] += 1
    out["injection_indicators"] = dict(flags.most_common())
    out["injection_flagged_total"] = sum(1 for r in rows if r[3])
    out["emails_total"] = len(rows)
    return out


def m_tags(sdb, edb):
    kw = sdb.execute("SELECT s.label, k.keyword, s.id, s.message_id FROM story_keywords k "
                     "JOIN stories s ON s.id = k.story_id").fetchall()
    total_kw = len(kw)
    distinct = collections.Counter(k[1] for k in kw)
    lower_groups = collections.defaultdict(set)
    for k in distinct:
        lower_groups[k.lower()].add(k)
    case_dupes = {g: sorted(v) for g, v in lower_groups.items() if len(v) > 1}
    # B2 boilerplate: a keyword on >10% of a label's stories (labels with >= 30 stories)
    label_n = dict(sdb.execute("SELECT label, COUNT(*) FROM stories GROUP BY label").fetchall())
    per_label_kw = collections.Counter((k[0], k[1].lower()) for k in kw)
    boiler = sorted(((lbl, k, n, round(n / label_n[lbl], 3)) for (lbl, k), n in per_label_kw.items()
                     if label_n[lbl] >= 30 and n / label_n[lbl] > 0.10), key=lambda x: -x[3])
    # B3 grounding: keyword present in the source email body
    bodies = {}
    grounded = checked = 0
    ungrounded = collections.Counter()
    for lbl, k, _sid, mid in kw:
        key = (mid, lbl)
        if key not in bodies:
            r = edb.execute("SELECT body FROM emails WHERE message_id=? AND label=?", key).fetchone()
            bodies[key] = (r[0] or "").lower() if r else None
        b = bodies[key]
        if b is None:
            continue
        checked += 1
        if k.lower() in b:
            grounded += 1
        else:
            ungrounded[k] += 1
    per_story = [n for (n,) in sdb.execute(
        "SELECT COUNT(*) FROM story_keywords GROUP BY story_id").fetchall()]
    return {
        "keywords_total": total_kw,
        "keywords_distinct": len(distinct),
        "singleton_share": round(sum(1 for v in distinct.values() if v == 1) / max(1, len(distinct)), 3),
        "keywords_per_story": _summ(per_story),
        "case_duplicate_groups": len(case_dupes),
        "case_duplicate_examples": dict(list(case_dupes.items())[:15]),
        "boilerplate_keywords(>10% of label)": [
            {"label": b[0], "keyword": b[1], "stories": b[2], "share": b[3]} for b in boiler[:25]],
        "keyword_grounding": round(grounded / max(1, checked), 3),
        "keywords_checked": checked,
        "top_ungrounded": ungrounded.most_common(20),
        "category_by_label": {
            lbl: dict(sdb.execute("SELECT category, COUNT(*) FROM stories WHERE label=? "
                                  "GROUP BY category ORDER BY 2 DESC", (lbl,)).fetchall())
            for lbl in label_n},
    }


def m_stories(sdb, edb, idx):
    rows = sdb.execute("SELECT id, message_id, label, title, summary, urls FROM stories").fetchall()
    bodies, raws = {}, {}
    n_num = n_num_bad = 0
    url_total = url_found = url_nonhttp = 0
    sponsor, pronoun = [], 0
    slen = []
    per_email = collections.Counter()
    for sid, mid, lbl, title, summary, urls in rows:
        per_email[(mid, lbl)] += 1
        slen.append(len(summary or ""))
        if SPONSOR.search(title or ""):
            sponsor.append(title)
        if PRONOUN_START.match(summary or ""):
            pronoun += 1
        key = (mid, lbl)
        if key not in bodies:
            r = edb.execute("SELECT body FROM emails WHERE message_id=? AND label=?", key).fetchone()
            bodies[key] = (r[0] or "") if r else None
        body = bodies[key]
        if body is not None:
            norm = body.replace(",", "")
            for n in NUM.findall(summary or ""):
                n_num += 1
                if n.replace(",", "").rstrip("%") not in norm:
                    n_num_bad += 1
        if mid not in raws:
            p = idx.get(mid)
            raws[mid] = qa._parse_any(qa.load_eml(p), lbl).body if p else None
        for u in json.loads(urls or "[]"):
            url_total += 1
            if not u.lower().startswith(("http://", "https://")):
                url_nonhttp += 1
            raw = raws[mid] if raws[mid] is not None else body
            if raw and u.split("?")[0].rstrip("/") in raw:
                url_found += 1
    ledger = sdb.execute("SELECT status, COUNT(*) FROM summarized_emails GROUP BY status").fetchall()
    return {
        "stories_total": len(rows),
        "stories_per_email": _summ(list(per_email.values())),
        "summary_len_chars": _summ(slen),
        "numbers_in_summaries": n_num,
        "numbers_not_in_source_share": round(n_num_bad / max(1, n_num), 3),
        "sponsor_like_titles": len(sponsor),
        "sponsor_examples": sponsor[:10],
        "unresolved_pronoun_openers": pronoun,
        "urls_total": url_total,
        "urls_found_in_raw_share": round(url_found / max(1, url_total), 3),
        "urls_non_http": url_nonhttp,
        "ledger_status": dict(ledger),
    }


def m_search(sdb, edb, terms):
    """B5: for each term, emails whose body mentions it (among summarized emails) vs emails
    reached by story full-text search. Recall < 1 = stories lost the mention."""
    done = {(m, l) for m, l in sdb.execute(
        "SELECT message_id, label FROM summarized_emails WHERE status='ok'")}
    res = {}
    for t in terms:
        gold = {(m, l) for m, l in edb.execute(
            "SELECT message_id, label FROM emails WHERE body LIKE ?", (f"%{t}%",)) if (m, l) in done}
        hit = {(m, l) for m, l in sdb.execute(
            "SELECT s.message_id, s.label FROM stories_fts f JOIN stories s ON s.id = f.story_id "
            "WHERE stories_fts MATCH ?", (f'"{t}"',))}
        res[t] = {"gold_emails": len(gold), "found": len(gold & hit),
                  "recall": round(len(gold & hit) / len(gold), 3) if gold else None}
    return res


def cmd_metrics(args):
    edb, sdb = ro(args.emails_db), ro(args.summaries_db)
    idx = eml_index(args.eml_root)
    out = {
        "generated": datetime.datetime.now().isoformat(timespec="seconds"),
        "emails_db": args.emails_db, "summaries_db": args.summaries_db,
        "raw_eml_indexed": len(idx),
        "A_ingest": m_ingest(edb, idx),
        "B_tags": m_tags(sdb, edb),
        "C_stories": m_stories(sdb, edb, idx),
        "B5_search_recall": m_search(sdb, edb, args.terms),
    }
    os.makedirs(args.out, exist_ok=True)
    path = os.path.join(args.out, "metrics.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
    print(f"wrote {path}")


def cmd_sample(args):
    edb, sdb = ro(args.emails_db), ro(args.summaries_db)
    rng = random.Random(args.seed)
    keys = sdb.execute("SELECT message_id, label, n_stories FROM summarized_emails "
                       "WHERE status='ok' AND n_stories > 0").fetchall()
    by_label = collections.defaultdict(list)
    for k in keys:
        by_label[k[1]].append(k)
    picked = []
    for lbl in sorted(by_label):
        rng.shuffle(by_label[lbl])
        picked += by_label[lbl][:args.per_label]
    rng.shuffle(picked)
    picked = picked[:args.max_emails]
    d = os.path.join(args.out, "sample")
    os.makedirs(d, exist_ok=True)
    manifest = []
    for i, (mid, lbl, n) in enumerate(sorted(picked, key=lambda k: k[1]), 1):
        e = edb.execute("SELECT subject, sender, timestamp, body FROM emails "
                        "WHERE message_id=? AND label=?", (mid, lbl)).fetchone()
        cols = ("id", "title", "summary", "category", "urls", "regions", "topics", "devices",
                "attack_methods")
        stories = [dict(zip(cols, r))
                   for r in sdb.execute(f"SELECT {', '.join(cols)} FROM stories "
                                        "WHERE message_id=? AND label=? ORDER BY id", (mid, lbl))]
        for s in stories:
            for k in ("urls", "regions", "topics", "devices", "attack_methods"):
                s[k] = json.loads(s[k] or "[]")
            s["keywords"] = [k for (k,) in sdb.execute(
                "SELECT keyword FROM story_keywords WHERE story_id=?", (s["id"],))]
        pid = f"E{i:02d}"
        with open(os.path.join(d, f"{pid}.md"), "w", encoding="utf-8") as f:
            f.write(f"# Packet {pid}\n\n- label: {lbl}\n- subject: {e[0]}\n- sender: {e[1]}\n"
                    f"- extracted stories: {len(stories)}\n\n## SOURCE (stored clean text)\n\n"
                    f"<source>\n{e[3]}\n</source>\n\n## EXTRACTED STORIES\n\n")
            for s in stories:
                f.write(f"### S{s['id']}: {s['title']}\n- category: {s['category']}\n")
                if s["regions"] or s["topics"]:
                    f.write(f"- regions: {', '.join(s['regions'])} | topics: {', '.join(s['topics'])}\n")
                if s["devices"] or s["attack_methods"]:
                    f.write(f"- devices: {', '.join(s['devices'])} | attack methods: "
                            f"{', '.join(s['attack_methods'])}\n")
                f.write(f"- keywords: {', '.join(s['keywords'])}\n- urls: {', '.join(s['urls'])}\n\n"
                        f"{s['summary']}\n\n")
        manifest.append({"packet": pid, "message_id": mid, "label": lbl,
                         "story_ids": [s["id"] for s in stories]})
    with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    print(f"wrote {len(manifest)} packet(s) to {d}")


def _fleiss_kappa(table):
    """table: list of rows, each a Counter of category -> raters choosing it (same n per row)."""
    rows = [r for r in table if sum(r.values()) > 1]
    if not rows:
        return None
    n = sum(rows[0].values())
    cats = set().union(*rows)
    N = len(rows)
    p_j = {c: sum(r.get(c, 0) for r in rows) / (N * n) for c in cats}
    P_i = [(sum(v * v for v in r.values()) - n) / (n * (n - 1)) for r in rows]
    P_bar, P_e = sum(P_i) / N, sum(p * p for p in p_j.values())
    return round((P_bar - P_e) / (1 - P_e), 3) if P_e < 1 else 1.0


def cmd_aggregate(args):
    jdir = os.path.join(args.out, "judgements")
    judges = {}
    for p in sorted(glob.glob(os.path.join(jdir, "*.json"))):
        with open(p, encoding="utf-8") as f:
            judges[os.path.splitext(os.path.basename(p))[0]] = json.load(f)
    if not judges:
        raise SystemExit(f"no judgements in {jdir}")
    sdb = ro(args.summaries_db)
    stored_cat = dict(sdb.execute("SELECT id, category FROM stories"))
    per_judge, cat_votes, count_votes = {}, collections.defaultdict(collections.Counter), \
        collections.defaultdict(dict)
    for name, j in judges.items():
        pk = j.get("packets", [])
        stories = [s for p in pk for s in p.get("stories", [])]
        acc = [s["category"] == stored_cat.get(s["id"]) for s in stories if s.get("category")]
        for s in stories:
            if s.get("category"):
                cat_votes[s["id"]][s["category"]] += 1
        for p in pk:
            count_votes[p["packet"]][name] = p.get("true_item_count")
        per_judge[name] = {
            "packets": len(pk),
            "stories_judged": len(stories),
            "category_agrees_with_stored": round(sum(acc) / len(acc), 3) if acc else None,
            "unfaithful_share": round(sum(1 for s in stories if s.get("faithful") is False)
                                      / max(1, len(stories)), 3),
            "ad_or_boilerplate_share": round(sum(1 for s in stories if s.get("is_ad_or_boilerplate"))
                                             / max(1, len(stories)), 3),
            "self_contained_mean": round(statistics.mean(
                [s["self_contained"] for s in stories if isinstance(s.get("self_contained"), (int, float))]
                or [0]), 2),
            "missed_items_total": sum(len(p.get("missed_items", [])) for p in pk),
            "merged_items_total": sum(len(p.get("merged_stories", [])) for p in pk),
            "count_ratio_extracted_over_true": [
                round(p["extracted_count"] / p["true_item_count"], 2)
                for p in pk if p.get("true_item_count")],
        }
    n_judges = len(judges)
    full = [c for c in cat_votes.values() if sum(c.values()) == n_judges]
    unanimous = sum(1 for c in full if len(c) == 1)
    out = {
        "judges": list(judges),
        "per_judge": per_judge,
        "category_fleiss_kappa": _fleiss_kappa(full),
        "category_unanimous_share": round(unanimous / max(1, len(full)), 3),
        "item_count_by_packet": count_votes,
        "majority_category_vs_stored": round(sum(
            1 for sid, c in cat_votes.items() if c.most_common(1)[0][0] == stored_cat.get(sid))
            / max(1, len(cat_votes)), 3),
    }
    path = os.path.join(args.out, "aggregate.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    print(json.dumps(out, indent=2))


# ---- blind pairwise comparison (e.g. Haiku vs Sonnet extraction) --------------------------
PAIR_SCORES = ("coverage", "faithfulness", "tags", "promo_exclusion", "splitting")


def _pair_stories(db, mid, lbl):
    out = []
    for r in db.execute("SELECT title, summary, category, urls, regions, topics, devices, "
                        "attack_methods, id FROM stories WHERE message_id=? AND label=? ORDER BY id",
                        (mid, lbl)):
        d = dict(zip(("title", "summary", "category", "urls", "regions", "topics", "devices",
                      "attack_methods"), r[:8]))
        for k in ("urls", "regions", "topics", "devices", "attack_methods"):
            d[k] = json.loads(d[k] or "[]")
        d["keywords"] = [k for (k,) in db.execute(
            "SELECT keyword FROM story_keywords WHERE story_id=?", (r[8],))]
        out.append(d)
    return out


def _write_side(f, name, stories):
    f.write(f"## VERSION {name} ({len(stories)} stories)\n\n")
    for i, s in enumerate(stories, 1):
        f.write(f"### {name}{i}: {s['title']}\n- category: {s['category']}\n"
                f"- regions: {', '.join(s['regions'])} | topics: {', '.join(s['topics'])}\n")
        if s["devices"] or s["attack_methods"]:
            f.write(f"- devices: {', '.join(s['devices'])} | attack methods: "
                    f"{', '.join(s['attack_methods'])}\n")
        f.write(f"- keywords: {', '.join(s['keywords'])}\n- urls: {', '.join(s['urls'])}\n\n"
                f"{s['summary']}\n\n")


def cmd_pair(args):
    """Packets showing the same email extracted twice (DB A and DB B) as VERSION X / Y in a
    random order per packet. The X/Y -> A/B key goes to pair_key.json OUTSIDE the packet
    folder; judges must not read it."""
    if not (args.a and args.b):
        raise SystemExit("pair needs --a and --b (two summaries DBs)")
    edb, a, b = ro(args.emails_db), ro(args.a), ro(args.b)
    rng = random.Random(args.seed)
    ok = "SELECT message_id, label FROM summarized_emails WHERE COALESCE(status,'ok')='ok'"
    both = sorted(set(a.execute(ok).fetchall()) & set(b.execute(ok).fetchall()))
    by_label = collections.defaultdict(list)
    for k in both:
        by_label[k[1]].append(k)
    picked = []
    for lbl in sorted(by_label):
        rng.shuffle(by_label[lbl])
        picked += by_label[lbl][:args.per_label]
    rng.shuffle(picked)
    picked = sorted(picked[:args.n], key=lambda k: k[1])
    d = os.path.join(args.out, "pair")
    os.makedirs(d, exist_ok=True)
    key = []
    for i, (mid, lbl) in enumerate(picked, 1):
        e = edb.execute("SELECT subject, body FROM emails WHERE message_id=? AND label=?",
                        (mid, lbl)).fetchone()
        if e is None:
            continue
        sides = {"A": _pair_stories(a, mid, lbl), "B": _pair_stories(b, mid, lbl)}
        x_is = rng.choice("AB")
        y_is = "B" if x_is == "A" else "A"
        pid = f"P{i:02d}"
        with open(os.path.join(d, f"{pid}.md"), "w", encoding="utf-8") as f:
            f.write(f"# Packet {pid}\n\n- label: {lbl}\n- subject: {e[0]}\n\n"
                    f"## SOURCE (stored clean text)\n\n<source>\n{e[1]}\n</source>\n\n")
            _write_side(f, "X", sides[x_is])
            _write_side(f, "Y", sides[y_is])
        key.append({"packet": pid, "message_id": mid, "label": lbl, "X": x_is, "Y": y_is,
                    "n_A": len(sides["A"]), "n_B": len(sides["B"])})
    with open(os.path.join(args.out, "pair_key.json"), "w", encoding="utf-8") as f:
        json.dump({"A": os.path.basename(args.a), "B": os.path.basename(args.b), "packets": key},
                  f, indent=2)
    print(f"wrote {len(key)} pair packet(s) to {d} (key: {args.out}/pair_key.json)")


def cmd_pair_aggregate(args):
    """Judgements: <out>/pair_judgements/<judge>.json =
    {"packets": [{"packet": "P01", "winner": "X"|"Y"|"tie",
                  "scores": {"X": {score: 1-5}, "Y": {...}}, "notes": "..."}]}"""
    with open(os.path.join(args.out, "pair_key.json"), encoding="utf-8") as f:
        key = json.load(f)
    kp = {p["packet"]: p for p in key["packets"]}
    jdir = os.path.join(args.out, "pair_judgements")
    judges = {}
    for p in sorted(glob.glob(os.path.join(jdir, "*.json"))):
        with open(p, encoding="utf-8") as f:
            judges[os.path.splitext(os.path.basename(p))[0]] = json.load(f)
    if not judges:
        raise SystemExit(f"no judgements in {jdir}")
    votes = collections.defaultdict(list)                     # packet -> ['A'|'B'|'tie']
    scores = {s: {"A": [], "B": []} for s in PAIR_SCORES}
    label_scores = collections.defaultdict(lambda: {s: {"A": [], "B": []} for s in PAIR_SCORES})
    for j in judges.values():
        for p in j.get("packets", []):
            k = kp.get(p.get("packet"))
            if not k:
                continue
            w = p.get("winner")
            votes[k["packet"]].append(k[w] if w in ("X", "Y") else "tie")
            for side in ("X", "Y"):
                for s, v in (p.get("scores", {}).get(side) or {}).items():
                    if s in scores and isinstance(v, (int, float)):
                        scores[s][k[side]].append(v)
                        label_scores[k["label"]][s][k[side]].append(v)
    per_label = collections.defaultdict(lambda: {"A": 0, "B": 0, "tie": 0})
    split = 0
    for pid, vs in votes.items():
        c = collections.Counter(vs)
        top, n = c.most_common(1)[0]
        if n * 2 <= len(vs):
            top = "tie"
        if len(c) > 1:
            split += 1
        per_label[kp[pid]["label"]][top] += 1
    mean = lambda xs: round(statistics.mean(xs), 2) if xs else None  # noqa: E731
    out = {
        "A": key["A"], "B": key["B"], "judges": list(judges), "packets": len(votes),
        "packets_with_split_votes": split,
        "majority_winner_by_label": dict(per_label),
        "majority_winner_total": {w: sum(d[w] for d in per_label.values()) for w in ("A", "B", "tie")},
        "mean_scores": {s: {side: mean(v[side]) for side in "AB"} for s, v in scores.items()},
        "mean_scores_by_label": {lbl: {s: {side: mean(v[side]) for side in "AB"}
                                       for s, v in d.items()} for lbl, d in label_scores.items()},
        "story_counts": {p["packet"]: {"A": p["n_A"], "B": p["n_B"]} for p in key["packets"]},
    }
    path = os.path.join(args.out, "pair_aggregate.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    print(json.dumps({k: out[k] for k in ("A", "B", "packets", "majority_winner_total",
                                         "mean_scores")}, indent=2))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["metrics", "sample", "aggregate", "pair", "pair-aggregate"])
    p.add_argument("--a", help="pair: first summaries DB (e.g. the Haiku run)")
    p.add_argument("--b", help="pair: second summaries DB (e.g. the Sonnet run)")
    p.add_argument("-n", type=int, default=60, help="pair: max packets")
    p.add_argument("--out", default=os.path.join("eval", datetime.date.today().isoformat()))
    p.add_argument("--emails-db", default=EMAILS_DB)
    p.add_argument("--summaries-db", default=SUMMARIES_DB)
    p.add_argument("--eml-root", default=os.path.join("storage", "raw_eml"))
    p.add_argument("--per-label", type=int, default=2)
    p.add_argument("--max-emails", type=int, default=8)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--terms", nargs="*", default=[
        "ransomware", "Volt Typhoon", "DeepSeek", "CISA", "Salt Typhoon", "Taiwan", "npm", "zero-day"])
    args = p.parse_args(argv)
    {"metrics": cmd_metrics, "sample": cmd_sample, "aggregate": cmd_aggregate,
     "pair": cmd_pair, "pair-aggregate": cmd_pair_aggregate}[args.command](args)


if __name__ == "__main__":
    main()
