#!/usr/bin/env python3
"""
Reddit Mod Watch Bot — a READ-ONLY subreddit watcher.

It scans new posts and/or comments in a subreddit, runs a set of tunable
detectors (NSFW flag, keyword/regex, spam/link filters, account quality),
and notifies moderators (Discord + email) about anything flagged.

It NEVER removes, reports, approves, or edits content on Reddit. The only
authenticated action it performs is reading. See README.md for setup.

Usage:
    python bot.py --once      # single scan pass, then exit (good for cron)
    python bot.py             # run continuously, polling on an interval
    python bot.py --dry-run   # scan + log flags but send no notifications
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

import praw
import yaml

from detectors import Item, evaluate
from notifiers import build_notifiers, dispatch

log = logging.getLogger("modwatch")


# --------------------------------------------------------------------------
# Config + seen-store
# --------------------------------------------------------------------------

def load_config(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        sys.exit(
            f"Config not found: {path}\n"
            "Copy config.example.yaml to config.yaml and fill it in."
        )
    with p.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


class SeenStore:
    """Remembers already-processed item ids so mods aren't notified twice."""

    def __init__(self, path: str):
        self.path = Path(path)
        self._ids: set[str] = set()
        if self.path.exists():
            try:
                self._ids = set(json.loads(self.path.read_text("utf-8")))
            except Exception:  # noqa: BLE001
                log.warning("Could not read seen store; starting fresh.")

    def __contains__(self, item_id: str) -> bool:
        return item_id in self._ids

    def add(self, item_id: str) -> None:
        self._ids.add(item_id)

    def save(self) -> None:
        try:
            self.path.write_text(json.dumps(sorted(self._ids)), "utf-8")
        except Exception as exc:  # noqa: BLE001
            log.error("Could not save seen store: %s", exc)


# --------------------------------------------------------------------------
# Reddit client + normalization
# --------------------------------------------------------------------------

def build_reddit(cfg: dict) -> praw.Reddit:
    r = cfg["reddit"]
    reddit = praw.Reddit(
        client_id=r["client_id"],
        client_secret=r["client_secret"],
        user_agent=r["user_agent"],
        # Read-only: no username/password, no write scopes requested.
    )
    reddit.read_only = True
    return reddit


def _author_fields(author) -> dict:
    """Fetch author metadata, tolerating deleted/suspended accounts."""
    if author is None:
        return {}
    try:
        return {
            "author_created_utc": getattr(author, "created_utc", None),
            "author_comment_karma": getattr(author, "comment_karma", None),
            "author_link_karma": getattr(author, "link_karma", None),
        }
    except Exception:  # noqa: BLE001  (suspended accounts raise on attr access)
        return {}


def post_to_item(submission) -> Item:
    return Item(
        id=f"t3_{submission.id}",
        kind="post",
        author=str(submission.author) if submission.author else None,
        title=submission.title or "",
        body=submission.selftext or "",
        url=f"https://reddit.com{submission.permalink}",
        permalink=submission.permalink,
        over_18=bool(submission.over_18),
        is_crosspost=bool(getattr(submission, "crosspost_parent", None)),
        domain=getattr(submission, "domain", None),
        created_utc=submission.created_utc,
        **_author_fields(submission.author),
    )


def comment_to_item(comment) -> Item:
    return Item(
        id=f"t1_{comment.id}",
        kind="comment",
        author=str(comment.author) if comment.author else None,
        title="",
        body=comment.body or "",
        url=f"https://reddit.com{comment.permalink}",
        permalink=comment.permalink,
        over_18=bool(getattr(comment, "over_18", False)),
        created_utc=comment.created_utc,
        **_author_fields(comment.author),
    )


# --------------------------------------------------------------------------
# Core scan
# --------------------------------------------------------------------------

def scan_once(cfg, reddit, seen: SeenStore, sinks, dry_run: bool) -> int:
    rc = cfg["reddit"]
    detectors_cfg = cfg.get("detectors", {})
    subreddit = reddit.subreddit(rc["subreddit"])
    backfill = int(rc.get("initial_backfill", 25))
    flagged_count = 0

    items = []
    if rc.get("scan_posts", True):
        for sub in subreddit.new(limit=backfill):
            items.append(post_to_item(sub))
    if rc.get("scan_comments", True):
        for com in subreddit.comments(limit=backfill):
            items.append(comment_to_item(com))

    for item in items:
        if item.id in seen:
            continue
        seen.add(item.id)

        flag = evaluate(item, detectors_cfg)
        if not flag.flagged:
            continue

        flagged_count += 1
        log.info("FLAGGED %s (%s): %s", item.id, item.kind, "; ".join(flag.reasons))
        if not dry_run:
            dispatch(sinks, flag)

    seen.save()
    return flagged_count


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only Reddit subreddit watcher.")
    parser.add_argument("--config", default="config.yaml", help="Path to config file.")
    parser.add_argument("--once", action="store_true", help="Run a single pass and exit.")
    parser.add_argument("--dry-run", action="store_true", help="Detect but don't notify.")
    args = parser.parse_args()

    cfg = load_config(args.config)
    runtime = cfg.get("runtime", {})

    logging.basicConfig(
        level=getattr(logging, str(runtime.get("log_level", "INFO")).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    reddit = build_reddit(cfg)
    seen = SeenStore(runtime.get("seen_db_path", "seen.json"))
    sinks = build_notifiers(cfg.get("notifications", {}))

    sub = cfg["reddit"]["subreddit"]
    log.info("Watching r/%s (read_only=%s, dry_run=%s)", sub, reddit.read_only, args.dry_run)

    if args.once:
        n = scan_once(cfg, reddit, seen, sinks, args.dry_run)
        log.info("Pass complete. %d new item(s) flagged.", n)
        return

    interval = int(runtime.get("poll_interval_seconds", 60))
    try:
        while True:
            try:
                n = scan_once(cfg, reddit, seen, sinks, args.dry_run)
                if n:
                    log.info("%d new item(s) flagged this cycle.", n)
            except Exception as exc:  # noqa: BLE001  (keep the watcher alive)
                log.exception("Scan cycle failed: %s", exc)
            time.sleep(interval)
    except KeyboardInterrupt:
        log.info("Shutting down (Ctrl-C).")
        seen.save()


if __name__ == "__main__":
    main()
