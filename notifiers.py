"""
Notification sinks for the Reddit Mod Watch Bot.

Two sinks are supported and independently toggled in config.yaml:
  - Discord webhook (rich embed per flagged item)
  - Email via SMTP (one message per flagged item)

Each notifier fails soft: a delivery error is logged but never crashes the
bot, so one broken channel can't take the watcher offline.
"""

from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage
from typing import Protocol

import requests

log = logging.getLogger("modwatch.notifiers")


class Notifier(Protocol):
    def send(self, flag) -> None: ...  # flag: detectors.Flag


class DiscordNotifier:
    def __init__(self, webhook_url: str):
        self.webhook_url = webhook_url

    def send(self, flag) -> None:
        item = flag.item
        who = f"u/{item.author}" if item.author else "[deleted]"
        reasons = "\n".join(f"- {r}" for r in flag.reasons)
        snippet = (item.text[:500] + "…") if len(item.text) > 500 else item.text

        embed = {
            "title": (item.title or f"{item.kind} by {who}")[:256],
            "url": item.url,
            "description": snippet or "(no text)",
            "color": 0xE74C3C,
            "fields": [
                {"name": "Type", "value": item.kind, "inline": True},
                {"name": "Author", "value": who, "inline": True},
                {"name": "Reasons", "value": reasons[:1024] or "-", "inline": False},
                {"name": "Link", "value": item.url, "inline": False},
            ],
        }
        payload = {
            "username": "Mod Watch Bot",
            "content": ":rotating_light: Flagged in a watched subreddit",
            "embeds": [embed],
        }
        try:
            resp = requests.post(self.webhook_url, json=payload, timeout=15)
            resp.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            log.error("Discord notify failed for %s: %s", item.id, exc)


class EmailNotifier:
    def __init__(self, cfg: dict):
        self.host = cfg["smtp_host"]
        self.port = int(cfg["smtp_port"])
        self.use_tls = bool(cfg.get("use_tls", True))
        self.username = cfg.get("username")
        self.password = cfg.get("password")
        self.from_addr = cfg["from_addr"]
        self.to_addrs = cfg["to_addrs"]

    def send(self, flag) -> None:
        item = flag.item
        who = f"u/{item.author}" if item.author else "[deleted]"
        reasons = "\n".join(f"  - {r}" for r in flag.reasons)

        body = (
            f"A watched subreddit item was flagged.\n\n"
            f"Type:    {item.kind}\n"
            f"Author:  {who}\n"
            f"Title:   {item.title or '(none)'}\n"
            f"Link:    {item.url}\n\n"
            f"Reasons:\n{reasons}\n\n"
            f"---- content ----\n{item.text[:2000]}\n"
        )

        msg = EmailMessage()
        subj_title = (item.title or item.body or item.id)[:60]
        msg["Subject"] = f"[ModWatch] {item.kind} flagged: {subj_title}"
        msg["From"] = self.from_addr
        msg["To"] = ", ".join(self.to_addrs)
        msg.set_content(body)

        try:
            with smtplib.SMTP(self.host, self.port, timeout=20) as server:
                if self.use_tls:
                    server.starttls()
                if self.username and self.password:
                    server.login(self.username, self.password)
                server.send_message(msg)
        except Exception as exc:  # noqa: BLE001
            log.error("Email notify failed for %s: %s", item.id, exc)


def build_notifiers(notif_cfg: dict) -> list[Notifier]:
    """Instantiate every enabled notifier from config."""
    sinks: list[Notifier] = []

    dcfg = notif_cfg.get("discord", {}) or {}
    if dcfg.get("enabled"):
        url = dcfg.get("webhook_url", "")
        if url and "XXX" not in url:
            sinks.append(DiscordNotifier(url))
        else:
            log.warning("Discord enabled but webhook_url not configured; skipping.")

    ecfg = notif_cfg.get("email", {}) or {}
    if ecfg.get("enabled"):
        try:
            sinks.append(EmailNotifier(ecfg))
        except KeyError as exc:
            log.warning("Email enabled but missing config key %s; skipping.", exc)

    if not sinks:
        log.warning("No notifiers configured — flags will only be logged.")
    return sinks


def dispatch(sinks: list[Notifier], flag) -> None:
    for sink in sinks:
        sink.send(flag)
