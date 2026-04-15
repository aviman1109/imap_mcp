"""IMAP MCP server — read mail + fire webhooks on matching new messages."""
from __future__ import annotations

import asyncio
import logging
import os
import sys

import uvicorn
from mcp.server.fastmcp import FastMCP

from imap_mcp.otel import setup_otel
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from imap_mcp.client import ImapClient, ImapConfig
from imap_mcp.watcher import Watcher, load_rules

_LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, _LOG_LEVEL, logging.INFO),
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("imap_mcp.server")


def _load_client() -> ImapClient:
    host = os.environ["IMAP_HOST"]
    port = int(os.environ.get("IMAP_PORT", "993"))
    username = os.environ["IMAP_USERNAME"]
    password = os.environ["IMAP_PASSWORD"]
    use_ssl = os.environ.get("IMAP_SSL", "true").lower() == "true"
    default_mailbox = os.environ.get("IMAP_DEFAULT_MAILBOX", "INBOX")
    return ImapClient(ImapConfig(
        host=host, port=port,
        username=username, password=password,
        use_ssl=use_ssl, default_mailbox=default_mailbox,
    ))


PORT = int(os.environ.get("PORT", "38105"))
HOST = os.environ.get("HOST", "0.0.0.0")
MCP_PATH = os.environ.get("MCP_PATH", "/mcp")
POLL_INTERVAL_SECS = int(os.environ.get("POLL_INTERVAL_SECS", "30"))
WATCHES_SRC = os.environ.get("WATCHES_JSON") or os.environ.get("WATCHES_FILE", "/data/watches.json")
_ALLOWED_HOSTS = os.environ.get("MCP_ALLOWED_HOSTS", "127.0.0.1:*,localhost:*")
_ALLOWED_ORIGINS = os.environ.get("MCP_ALLOWED_ORIGINS", "http://127.0.0.1:*,http://localhost:*")


_client = _load_client()
_watcher: Watcher | None = None


def _get_watcher() -> Watcher:
    global _watcher
    if _watcher is None:
        rules = load_rules(WATCHES_SRC)
        _watcher = Watcher(_client, rules, POLL_INTERVAL_SECS)
    return _watcher


SERVER_INSTRUCTIONS = """
IMAP client MCP. Read mail from a Dovecot/Synology MailPlus mailbox, and
optionally fire webhooks when new messages match a watch rule (replaces
fragile Gmail OAuth for automation triggers).

## Tools

- list_unread(mailbox="INBOX", limit=20) — unread message summaries
- search(criteria, mailbox="INBOX", limit=20) — IMAP search (raw criteria string)
- fetch(uid, mailbox="INBOX") — full message including headers + text + html
- mark_read(uid, mailbox="INBOX")
- move(uid, source, dest) — move to another folder (creates folder if missing)
- list_folders() — all mailboxes / folders visible to the account
- get_status() — connection ping + watcher rule state

## Watches

Rules are loaded from WATCHES_JSON env var (inline JSON) or WATCHES_FILE
(path, default /data/watches.json). Each rule polls every POLL_INTERVAL_SECS
and POSTs to webhook_url on matching new mail.

Rule shape:
```json
{
  "name": "garmin-livetrack",
  "mailbox": "INBOX",
  "criteria": "FROM \\"noreply@garmin.com\\" SUBJECT \\"LiveTrack\\" UNSEEN",
  "webhook_url": "http://host.docker.internal:5678/webhook/livetrack-mail",
  "mark_read": true,
  "move_to": null
}
```

## Search criteria

Accepts raw IMAP SEARCH strings. Common forms:
- `UNSEEN`
- `FROM "user@example.com"`
- `SUBJECT "keyword"`
- `FROM "x" SUBJECT "y" UNSEEN`
- `SINCE 15-Apr-2026`
""".strip()


mcp = FastMCP(name="IMAP MCP", instructions=SERVER_INSTRUCTIONS)
mcp.settings.transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=[h.strip() for h in _ALLOWED_HOSTS.split(",")],
    allowed_origins=[o.strip() for o in _ALLOWED_ORIGINS.split(",")],
)
mcp.settings.stateless_http = True
mcp.settings.json_response = True
mcp.settings.streamable_http_path = MCP_PATH


@mcp.tool(annotations={"readOnlyHint": True, "idempotentHint": True})
async def list_unread(mailbox: str = "INBOX", limit: int = 20) -> list[dict]:
    """List unread messages (UNSEEN) in mailbox, newest first, up to limit."""
    return await _client.list_messages(mailbox, "UNSEEN", limit=limit)


@mcp.tool(annotations={"readOnlyHint": True, "idempotentHint": True})
async def search(criteria: str, mailbox: str = "INBOX", limit: int = 20) -> list[dict]:
    """Search mailbox with raw IMAP SEARCH criteria. Returns message summaries."""
    return await _client.list_messages(mailbox, criteria, limit=limit)


@mcp.tool(annotations={"readOnlyHint": True, "idempotentHint": True})
async def fetch(uid: str, mailbox: str = "INBOX") -> dict | None:
    """Fetch full message by UID — includes headers, text body, html body."""
    return await _client.fetch(mailbox, uid)


@mcp.tool()
async def mark_read(uid: str, mailbox: str = "INBOX") -> bool:
    """Mark message as seen (\\Seen flag)."""
    return await _client.mark_read(mailbox, uid)


@mcp.tool()
async def move(uid: str, source: str, dest: str) -> bool:
    """Move message from source folder to dest folder (dest created if missing)."""
    return await _client.move(source, dest, uid)


@mcp.tool(annotations={"readOnlyHint": True, "idempotentHint": True})
async def list_folders() -> list[str]:
    """List all mailboxes / folders."""
    return await _client.list_folders()


@mcp.tool(annotations={"readOnlyHint": True, "idempotentHint": True})
async def get_status() -> dict:
    """IMAP ping + watcher rule state."""
    ping = await _client.ping()
    return {"imap": ping, "watcher": _get_watcher().status()}


@mcp.custom_route("/health", methods=["GET"])
async def health(_req: Request) -> JSONResponse:
    ping = await _client.ping()
    return JSONResponse({"status": "ok" if ping.get("ok") else "degraded", "imap": ping})


def main() -> None:
    setup_otel()
    log.info("IMAP MCP starting on %s:%d (mcp=%s)", HOST, PORT, MCP_PATH)

    async def run() -> None:
        _get_watcher().start()
        starlette_app = mcp.streamable_http_app()
        config = uvicorn.Config(
            starlette_app, host=HOST, port=PORT, log_level=_LOG_LEVEL.lower()
        )
        await uvicorn.Server(config).serve()

    asyncio.run(run())


if __name__ == "__main__":
    main()
