"""Data models for the summarization engine.

`Story` / `NewsletterExtraction` are the *LLM output* shape (what Claude returns
when decomposing a newsletter). Provenance fields (message_id, label, dates, etc.)
are attached by the extractor at storage time, not produced by the model.
"""
from typing import Literal

from pydantic import BaseModel, Field

# Flexible-but-bounded classification. Keeps filtering consistent across very
# different newsletters; `keywords` carries the fine-grained detail.
Category = Literal[
    "cyber-incident",
    "geopolitics",
    "policy",
    "research",
    "product",
    "trend",
    "business",
    "other",
]

# Main world region(s) a story concerns (where it happens / who the main actors are).
Region = Literal[
    "global",
    "north-america",
    "latin-america",
    "europe",
    "middle-east",
    "africa",
    "asia",
    "oceania",
]

# Broad news-desk topics; a story usually has 1-2. Complements the finer `category`.
Topic = Literal[
    "politics",
    "economics",
    "business",
    "international",
    "science",
    "technology",
    "security",
    "arts",
    "culture",
]


class Story(BaseModel):
    """One atomic story/report extracted from a newsletter email."""
    title: str = Field(description="Short headline for this individual story.")
    summary: str = Field(
        description="A concise, self-contained summary of this story's key facts "
        "(2-5 sentences). Written so it is understandable without the original email."
    )
    category: Category = Field(
        description="Best-fit category for this story. Use 'other' if none fit."
    )
    keywords: list[str] = Field(
        default_factory=list,
        description="3-8 distinctive keywords/entities (people, orgs, tools, places, "
        "campaigns) that someone might search for to find this story.",
    )
    urls: list[str] = Field(
        default_factory=list,
        description="Any source/article URLs for this specific story, if present.",
    )
    regions: list[Region] = Field(
        default_factory=list,
        description="Main world region(s) the story concerns (usually 1, at most 3).",
    )
    topics: list[Topic] = Field(
        default_factory=list,
        description="Broad topic(s) (1-3).",
    )
    devices: list[str] = Field(
        default_factory=list,
        description="Cybersecurity stories only: device/platform types targeted or affected "
        "(e.g. 'edge routers', 'VPN appliances', 'Android phones'). Empty otherwise.",
    )
    attack_methods: list[str] = Field(
        default_factory=list,
        description="Cybersecurity stories only: the attack CONOP -- how the operation worked "
        "(e.g. 'spear-phishing', 'zero-day exploitation', 'ransomware', 'supply-chain "
        "compromise'). Empty otherwise.",
    )

    def all_tags(self) -> list[str]:
        """keywords + cyber facets (devices, attack methods), de-duplicated case-insensitively
        in order. This is what goes into story_keywords, so a tag search finds facets too.
        Regions/topics are structured fields with their own filters (and are added to the
        full-text index by SummaryDB.add_story), so they aren't repeated as tags."""
        out, seen = [], set()
        for t in [*self.keywords, *self.devices, *self.attack_methods]:
            t = (t or '').strip()
            if t and t.casefold() not in seen:
                seen.add(t.casefold())
                out.append(t)
        return out


class NewsletterExtraction(BaseModel):
    """The full set of stories decomposed from a single newsletter email."""
    stories: list[Story] = Field(
        description="Every distinct story, report, or item in the newsletter. "
        "A single-essay newsletter yields exactly one story; a bulletin-style "
        "newsletter yields one per item."
    )
