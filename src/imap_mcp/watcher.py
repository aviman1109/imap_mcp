"""Background IMAP poller that fires webhooks on matching new messages.

Watch rules are loaded from WATCHES_JSON env var (or /data/watches.json if
present). Each rule polls its mailbox every POLL_INTERVAL_SECS, matches new
messages by IMAP search criteria, and POSTs a JSON body to webhook_url.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from imap_tools import AND

from imap_mcp.client import ImapClient, ImapConfig

log = logging.getLogger("imap_mcp.watcher")


@dataclass
class WatchRule:
    name: str
    mailbox: str
    criteria: str  # raw IMAP search string, e.g. 'FROM "noreply@garmin.com" SUBJECT "LiveTrack"'
    webhook_url: str
    mark_read: bool = True
    move_to: str | None = None  # optional: move message after firing
    seen_uids: set[str] = field(default_factory=set)


def load_rules(source: str | None) -> list[WatchRule]:
    if not source:
        return []
    src = source.strip()
    if not src:
        return []
    # source may be a JSON string or a path to a JSON file
    if src.startswith("["):
        raw = json.loads(src)
    else:
        p = Path(src)
        if not p.exists():
            log.warning("watches file not found: %s", src)
            return []
        raw = json.loads(p.read_text())
    return [
        WatchRule(
            name=r["name"],
            mailbox=r.get("mailbox", "INBOX"),
            criteria=r["criteria"],
            webhook_url=r["webhook_url"],
            mark_read=r.get("mark_read", True),
            move_to=r.get("move_to"),
        )
        for r in raw
    ]


class Watcher:
    def __init__(self, client: ImapClient, rules: list[WatchRule], poll_interval_secs: int):
        self.client = client
        self.rules = rules
        self.poll_interval = poll_interval_secs
        self._task: asyncio.Task | None = None
        self._http = httpx.AsyncClient(timeout=10)
        self.last_poll_at: str | None = None
        self.fired_count = 0

    def start(self) -> None:
        if not self.rules:
            log.info("No watch rules configured — watcher idle")
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())
            log.info("Watcher started with %d rules, interval=%ds", len(self.rules), self.poll_interval)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        await self._http.aclose()

    async def _loop(self) -> None:
        # First pass: mark existing messages as "seen by watcher" so we only fire
        # on mail that arrives AFTER startup.
        for rule in self.rules:
            try:
                existing = await self.client.list_messages(rule.mailbox, rule.criteria, limit=100)
                rule.seen_uids.update(m["uid"] for m in existing)
                log.info("Rule %s: primed %d existing UIDs", rule.name, len(rule.seen_uids))
            except Exception as exc:
                log.warning("Rule %s prime failed: %s", rule.name, exc)

        while True:
            try:
                await asyncio.sleep(self.poll_interval)
                from datetime import datetime, timezone
                self.last_poll_at = datetime.now(timezone.utc).isoformat()
                for rule in self.rules:
                    await self._check_rule(rule)
            except asyncio.CancelledError:
                log.info("Watcher cancelled")
                return
            except Exception as exc:
                log.exception("Watcher loop error: %s", exc)

    async def _check_rule(self, rule: WatchRule) -> None:
        try:
            matches = await self.client.list_messages(rule.mailbox, rule.criteria, limit=20, full=True)
        except Exception as exc:
            log.warning("Rule %s fetch failed: %s", rule.name, exc)
            return

        for msg in matches:
            if msg["uid"] in rule.seen_uids:
                continue
            log.info("Rule %s matched uid=%s subject=%s", rule.name, msg["uid"], msg["subject"])
            await self._fire(rule, msg)
            rule.seen_uids.add(msg["uid"])
            self.fired_count += 1

    async def _fire(self, rule: WatchRule, msg: dict) -> None:
        payload = {
            "rule": rule.name,
            "mailbox": rule.mailbox,
            "message": msg,
        }
        try:
            resp = await self._http.post(rule.webhook_url, json=payload)
            resp.raise_for_status()
            log.info("Rule %s webhook %s → %d", rule.name, rule.webhook_url, resp.status_code)
        except Exception as exc:
            log.error("Rule %s webhook failed: %s", rule.name, exc)
            return

        if rule.move_to:
            try:
                await self.client.move(rule.mailbox, rule.move_to, msg["uid"])
            except Exception as exc:
                log.warning("Rule %s move failed: %s", rule.name, exc)
        elif rule.mark_read:
            try:
                await self.client.mark_read(rule.mailbox, msg["uid"])
            except Exception as exc:
                log.warning("Rule %s mark_read failed: %s", rule.name, exc)

    def status(self) -> dict:
        return {
            "active": bool(self._task) and not self._task.done(),
            "rules": [
                {
                    "name": r.name,
                    "mailbox": r.mailbox,
                    "criteria": r.criteria,
                    "webhook_url": r.webhook_url,
                    "seen_count": len(r.seen_uids),
                }
                for r in self.rules
            ],
            "last_poll_at": self.last_poll_at,
            "fired_total": self.fired_count,
            "poll_interval_secs": self.poll_interval,
        }
