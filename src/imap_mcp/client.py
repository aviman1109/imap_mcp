"""Thin async wrapper over imap_tools — connect-per-op for reliability.

IMAP connections are cheap on a LAN Dovecot, and short-lived connections
avoid the long-living-idle reconnect complexity. The watcher opens its own
long-lived session for polling.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from imap_tools import AND, MailBox, MailBoxUnencrypted

log = logging.getLogger("imap_mcp.client")


@dataclass(frozen=True)
class ImapConfig:
    host: str
    port: int
    username: str
    password: str
    use_ssl: bool
    default_mailbox: str = "INBOX"


def _connect(cfg: ImapConfig, mailbox: str) -> MailBox:
    cls = MailBox if cfg.use_ssl else MailBoxUnencrypted
    box = cls(cfg.host, port=cfg.port)
    box.login(cfg.username, cfg.password, initial_folder=mailbox)
    return box


def _to_summary(msg) -> dict[str, Any]:
    return {
        "uid": msg.uid,
        "from": msg.from_,
        "to": list(msg.to),
        "subject": msg.subject,
        "date": msg.date.isoformat() if msg.date else None,
        "flags": list(msg.flags),
        "size": len(msg.obj.as_bytes()) if hasattr(msg, "obj") else None,
        "snippet": (msg.text or msg.html or "")[:200],
    }


def _to_full(msg) -> dict[str, Any]:
    return {
        "uid": msg.uid,
        "from": msg.from_,
        "to": list(msg.to),
        "cc": list(msg.cc),
        "subject": msg.subject,
        "date": msg.date.isoformat() if msg.date else None,
        "flags": list(msg.flags),
        "headers": {k: v[0] if v else "" for k, v in msg.headers.items()},
        "text": msg.text or "",
        "html": msg.html or "",
    }


class ImapClient:
    def __init__(self, cfg: ImapConfig):
        self.cfg = cfg

    async def _run(self, fn):
        return await asyncio.get_running_loop().run_in_executor(None, fn)

    def _list_sync(self, mailbox: str, criteria, limit: int, full: bool) -> list[dict]:
        with _connect(self.cfg, mailbox) as box:
            msgs = list(box.fetch(criteria, limit=limit, reverse=True, mark_seen=False))
            return [(_to_full if full else _to_summary)(m) for m in msgs]

    async def list_messages(
        self,
        mailbox: str,
        criteria: Any = "ALL",
        limit: int = 20,
        full: bool = False,
    ) -> list[dict]:
        return await self._run(lambda: self._list_sync(mailbox, criteria, limit, full))

    def _fetch_sync(self, mailbox: str, uid: str) -> dict | None:
        with _connect(self.cfg, mailbox) as box:
            msgs = list(box.fetch(AND(uid=uid), limit=1, mark_seen=False))
            return _to_full(msgs[0]) if msgs else None

    async def fetch(self, mailbox: str, uid: str) -> dict | None:
        return await self._run(lambda: self._fetch_sync(mailbox, uid))

    def _mark_read_sync(self, mailbox: str, uid: str) -> bool:
        with _connect(self.cfg, mailbox) as box:
            box.flag([uid], "\\Seen", True)
            return True

    async def mark_read(self, mailbox: str, uid: str) -> bool:
        return await self._run(lambda: self._mark_read_sync(mailbox, uid))

    def _move_sync(self, source: str, dest: str, uid: str) -> bool:
        with _connect(self.cfg, source) as box:
            if not box.folder.exists(dest):
                box.folder.create(dest)
            box.move([uid], dest)
            return True

    async def move(self, source: str, dest: str, uid: str) -> bool:
        return await self._run(lambda: self._move_sync(source, dest, uid))

    def _folders_sync(self) -> list[str]:
        with _connect(self.cfg, self.cfg.default_mailbox) as box:
            return [f.name for f in box.folder.list()]

    async def list_folders(self) -> list[str]:
        return await self._run(self._folders_sync)

    def _ping_sync(self) -> dict:
        with _connect(self.cfg, self.cfg.default_mailbox) as box:
            return {
                "ok": True,
                "mailbox": self.cfg.default_mailbox,
                "exists": box.folder.status(self.cfg.default_mailbox).get("MESSAGES", 0),
            }

    async def ping(self) -> dict:
        try:
            return await self._run(self._ping_sync)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
