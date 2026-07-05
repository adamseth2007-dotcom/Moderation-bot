"""
Detection engine for the Reddit Mod Watch Bot.

Each detector is a small, self-contained function that inspects a normalized
`Item` and returns a list of human-readable reasons (empty = clean). Every
detector is independently toggled and tuned from config.yaml, so adding or
removing checks never touches the main loop.

The bot is READ-ONLY. Nothing here mutates Reddit state.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

# A generous URL matcher used for link-counting / domain checks.
_URL_RE = re.compile(r"https?://[^\s)>\]]+", re.IGNORECASE)


@dataclass
class Item:
    """A subreddit post or comment normalized into a single shape."""
    id: str
    kind: str                    # "post" or "comment"
    author: Optional[str]
    title: str                   # "" for comments
    body: str                    # selftext or comment body
    url: str                     # link to the item on reddit
    permalink: str
    over_18: bool = False
    is_crosspost: bool = False
    domain: Optional[str] = None            # link domain for link posts
    author_created_utc: Optional[float] = None
    author_comment_karma: Optional[int] = None
    author_link_karma: Optional[int] = None
    created_utc: Optional[float] = None

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.body}".strip()


@dataclass
class Flag:
    """Result of running all detectors against one item."""
    item: Item
    reasons: list[str] = field(default_factory=list)

    @property
    def flagged(self) -> bool:
        return bool(self.reasons)


# --------------------------------------------------------------------------
# Individual detectors
# --------------------------------------------------------------------------

def _check_nsfw(item: Item, cfg: dict) -> list[str]:
    if not cfg.get("enabled"):
        return []
    if item.over_18:
        return ["NSFW: item is marked over_18 / NSFW"]
    return []


def _check_keywords(item: Item, cfg: dict) -> list[str]:
    if not cfg.get("enabled"):
        return []
    reasons: list[str] = []
    flags = 0 if cfg.get("case_sensitive") else re.IGNORECASE
    text = item.text

    for word in cfg.get("words", []) or []:
        # Whole-word/phrase match, tolerant of surrounding punctuation.
        pattern = r"(?<!\w)" + re.escape(word) + r"(?!\w)"
        if re.search(pattern, text, flags):
            reasons.append(f'Keyword: matched "{word}"')

    for rx in cfg.get("regex", []) or []:
        try:
            if re.search(rx, text, flags):
                reasons.append(f"Regex: matched /{rx}/")
        except re.error as exc:
            reasons.append(f"Regex ERROR in config (/{rx}/): {exc}")

    return reasons


def _extract_domain(url: str) -> str:
    m = re.match(r"https?://([^/]+)/?", url, re.IGNORECASE)
    host = m.group(1).lower() if m else url.lower()
    return host[4:] if host.startswith("www.") else host


def _check_links(item: Item, cfg: dict) -> list[str]:
    if not cfg.get("enabled"):
        return []
    reasons: list[str] = []

    blacklist = {d.lower() for d in (cfg.get("blacklisted_domains") or [])}
    urls = _URL_RE.findall(item.text)

    # Include the domain of a link-type post itself.
    domains = {_extract_domain(u) for u in urls}
    if item.domain:
        domains.add(item.domain.lower())

    for dom in domains:
        for bad in blacklist:
            if dom == bad or dom.endswith("." + bad):
                reasons.append(f"Link: blacklisted domain {dom}")

    max_links = cfg.get("max_links")
    if isinstance(max_links, int) and len(urls) > max_links:
        reasons.append(f"Link: {len(urls)} links (limit {max_links})")

    if cfg.get("flag_crossposts") and item.is_crosspost:
        reasons.append("Link: item is a crosspost")

    return reasons


def _check_account(item: Item, cfg: dict) -> list[str]:
    if not cfg.get("enabled"):
        return []
    reasons: list[str] = []

    if item.author is None:
        # Deleted/suspended author — worth surfacing.
        return ["Account: author is deleted or unavailable"]

    min_age = cfg.get("min_account_age_days")
    if min_age is not None and item.author_created_utc is not None:
        age_days = (time.time() - item.author_created_utc) / 86400.0
        if age_days < min_age:
            reasons.append(
                f"Account: u/{item.author} is {age_days:.1f} days old "
                f"(min {min_age})"
            )

    min_karma = cfg.get("min_combined_karma")
    if min_karma is not None and (
        item.author_comment_karma is not None
        or item.author_link_karma is not None
    ):
        total = (item.author_comment_karma or 0) + (item.author_link_karma or 0)
        if total < min_karma:
            reasons.append(
                f"Account: u/{item.author} has {total} karma (min {min_karma})"
            )

    return reasons


# Registry: name -> (config_key, function)
_DETECTORS = [
    ("nsfw", _check_nsfw),
    ("keywords", _check_keywords),
    ("links", _check_links),
    ("account", _check_account),
]


def evaluate(item: Item, detectors_cfg: dict[str, Any]) -> Flag:
    """Run every enabled detector and collect all reasons."""
    flag = Flag(item=item)
    for key, fn in _DETECTORS:
        sub_cfg = detectors_cfg.get(key, {}) or {}
        flag.reasons.extend(fn(item, sub_cfg))
    return flag
