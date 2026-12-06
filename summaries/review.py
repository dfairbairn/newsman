"""Free, deterministic checks on one email's extracted stories (no API calls).

Used by extraction with review on: a cheap model (Haiku) extracts first, and an email that
fails any check here is re-extracted by the escalation model (Sonnet). Each failed check
adds a reason string 'rule' or 'rule:detail'; an empty list means the email passed.
The thresholds are module constants so the pilot can tune them.
"""
import re
from urllib.parse import unquote

from summaries.source import unmatched_stories

# Story count vs. the counter's estimate.
COUNT_MIN_FOR_RATIO = 3      # below this, small differences are noise
COUNT_LOW_RATIO = 0.6        # fewer than 60% of the estimate -> probably merged/skipped items
COUNT_HIGH_RATIO = 1.6       # more than 160% (+1) -> probably split or promotions kept
LIST_LOW_RATIO = 0.5         # a list email with under half its items extracted
# Stories whose source paragraph can't be found (a hallucination signal).
UNGROUNDED_SMALL_EMAIL = 10  # up to this many stories, a single unmatched story fails
UNGROUNDED_RATIO = 0.1       # above it, more than 10% unmatched fails

# Promotional wording, not topics: "Google Play bans 80,000 accounts" is news, so store
# names alone don't count (calibrated against the stored Sonnet stories).
PROMO_RE = re.compile(
    r"\b(?:download|get) our (?:\w+ )?app\b|"
    r"(?:available|download\w*) (?:on|from) (?:the )?app store and google play|"
    r"\bsubscribe (?:now|today)\b|(?:gift|digital|print) subscription|subscription offer|"
    r"\bsign up (?:for|to) our\b|"
    r"(?:stories|articles) (?:recommended|picked|chosen) for you|based on your reading history|"
    r"your favou?rite topics|\bpromo code\b|\bsponsored (?:message|content|segment|post)\b|"
    r"\b(?:join|register for) (?:our|the|this) (?:free )?webinar\b|"
    # newsletter phrasing only: "Kenya's ministry sponsored by ..." in a summary is news
    r"\b(?:this|the) (?:piece|item|post|article|story|issue) is (?:sponsored|promoted|presented) by\b|"
    r"(?:^|[.!]\s+)(?:sponsored|promoted|presented) by [\w .&'-]{1,40}[.!]?\s*$",
    re.I)


_URLISH = re.compile(r"^(?:https?://)?[\w.-]+\.[a-z]{2,}(?:[/?#]\S*)?$", re.I)

# Checked against titles only: "quiz" in a summary can be news (a trivia app's data leak),
# but a story titled as a quiz or tagged "(sponsored)" is the newsletter's own furniture.
PROMO_TITLE_RE = re.compile(r"\bquiz\b|\bcrossword\b|^(?:sponsor|sponsored|promoted):|^(?:sponsored|promoted|presented) by\b|\b(?:newsletter|course|podcast|app|product|subscription|offer|event|webinar|ocr|use cases) promotion$|\(\s*(?:\w+,\s*)?(?:sponsored|promoted|ad)\s*\)", re.I)


def is_promo(story) -> bool:
    return bool(PROMO_RE.search(f"{story.title} {story.summary}") or PROMO_TITLE_RE.search(story.title))


def _url_base(u: str) -> str:
    return u.split('#')[0].rstrip('/')


def review_email(body: str, stories: list, count: int = 0, is_list: bool = False) -> list[str]:
    """Reasons this extraction looks wrong; [] if it passes. `stories` are summaries.models.Story."""
    body = body or ''
    n = len(stories)
    reasons: list[str] = []

    if n == 0:
        if count >= 2:
            reasons.append(f'no_stories:0/{count}')
        return reasons
    if count >= COUNT_MIN_FOR_RATIO and (n < COUNT_LOW_RATIO * count
                                         or n > COUNT_HIGH_RATIO * count + 1):
        reasons.append(f'count_mismatch:{n}/{count}')
    elif is_list and count >= 2 and n < LIST_LOW_RATIO * count:
        reasons.append(f'count_mismatch:{n}/{count}')

    if any(not s.topics or not s.regions for s in stories):
        reasons.append('missing_tags')
    if any(s.category == 'cyber-incident' and (not s.devices or not s.attack_methods)
           for s in stories):
        reasons.append('cyber_facets_missing')

    titles = [s.title.strip().casefold() for s in stories]
    if len(set(titles)) < len(titles):
        reasons.append('duplicate_titles')
    if any(not s.summary.strip() or not s.title.strip() for s in stories):
        reasons.append('empty_text')

    promo = sum(1 for s in stories if is_promo(s))
    if promo:
        reasons.append(f'promo_like:{promo}')

    # Substack wraps article links as /subscribe?next=<percent-encoded article URL>, so a model
    # that decodes them is quoting the email: compare against the decoded body too. A URL that
    # isn't in the email (e.g. a bare domain made up from a name in the text, or a long token
    # copied with a typo) or doesn't look like a URL at all counts as invented.
    decoded = unquote(body)
    invented = sum(1 for s in stories for u in s.urls
                   if u and (not _URLISH.match(u)
                             or (_url_base(u) not in body and _url_base(u) not in decoded)))
    if invented:
        reasons.append(f'url_not_in_body:{invented}')

    if n >= 2:
        sibs = [{'title': s.title, 'summary': s.summary, 'keywords': s.all_tags(),
                 'urls': s.urls} for s in stories]
        unmatched = len(unmatched_stories(sibs, body))
        if unmatched and (n <= UNGROUNDED_SMALL_EMAIL or unmatched / n > UNGROUNDED_RATIO):
            reasons.append(f'ungrounded:{unmatched}/{n}')
    return reasons


def rule_names(reasons: list[str]) -> list[str]:
    return [r.split(':', 1)[0] for r in reasons]
