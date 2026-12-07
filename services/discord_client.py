# services/discord_client.py
"""
Talking to Discord as a bot, over Discord's REST API.

Environment (secrets and addresses only; everything else is set in the admin
panel and stored by services.discord_config):

  DISCORD_BOT_TOKEN  the bot's token. Read when a call is made, never logged.
  DISCORD_APP_ID     the application id, used only to build the invite link
  DISCORD_MODE       off (default) | dry_run | live. The starting mode; the
                     admin panel can override it.
  PUBLIC_SITE_URL    the interface's address, for links back to a game

The bot needs View Channel, Send Messages, Embed Links and Attach Files in
each channel (and Send Messages in Threads to post in one). It uses no
gateway connection, so it shows as offline.
"""

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger("app")

API = "https://discord.com/api/v10"
# View Channel + Send Messages + Embed Links + Attach Files + Send Messages in Threads
INVITE_PERMISSIONS = 1024 + 2048 + 16384 + 32768 + (1 << 38)
# A message's content limit.
MAX_CONTENT = 2000
# Attachments in one message.
MAX_FILES = 10
# Message flag: do not unfurl the links in the content.
SUPPRESS_EMBEDS = 1 << 2
MODES = ("off", "dry_run", "live")
# Channel types a bot can post in: text, announcement; threads of either.
_POSTABLE = {0: "text", 5: "announcement"}
_THREADS = {10, 11, 12}

File = Tuple[str, bytes, str]


class DiscordError(RuntimeError):
    pass


def env_mode() -> str:
    value = (os.getenv("DISCORD_MODE") or "off").strip().lower()
    return value if value in MODES else "off"


def token_set() -> bool:
    return bool((os.getenv("DISCORD_BOT_TOKEN") or "").strip())


def invite_url() -> Optional[str]:
    app_id = (os.getenv("DISCORD_APP_ID") or "").strip()
    if not app_id:
        return None
    return f"https://discord.com/oauth2/authorize?client_id={app_id}&scope=bot&permissions={INVITE_PERMISSIONS}"


def site_url(path: str) -> Optional[str]:
    """A link into the interface, or None when PUBLIC_SITE_URL is not set."""
    base = (os.getenv("PUBLIC_SITE_URL") or "").strip().rstrip("/")
    return f"{base}{path}" if base else None


def clip_content(text: str) -> str:
    """Trim a message to Discord's limit on a line boundary."""
    if len(text) <= MAX_CONTENT:
        return text
    kept: List[str] = []
    size = 0
    for line in text.split("\n"):
        if size + len(line) + 1 > MAX_CONTENT - 2:
            break
        kept.append(line)
        size += len(line) + 1
    return "\n".join(kept) + "\n…"


def describe(content: str, files: Optional[List[File]]) -> str:
    files = files or []
    return f"{len(content)} chars, {len(files)} file(s) " \
           f"({', '.join(f'{name} {len(data) // 1024} KB' for name, data, _ in files) or 'none'})"


_HINTS = {401: " (the bot token is wrong)", 403: " (the bot lacks permission there)",
          404: " (it does not exist, or the bot cannot see it)",
          413: " (the file is too large for this server)"}


def _request(method: str, path: str, **kwargs) -> Any:
    """One call to Discord, waiting out a rate limit twice. Raises DiscordError."""
    token = (os.getenv("DISCORD_BOT_TOKEN") or "").strip()
    if not token:
        raise DiscordError("DISCORD_BOT_TOKEN is not set")
    for attempt in range(3):
        try:
            res = requests.request(method, f"{API}{path}", headers={"Authorization": f"Bot {token}"},
                                   timeout=kwargs.pop("timeout", 30), **kwargs)
        except requests.RequestException as e:
            raise DiscordError(f"could not reach Discord: {e.__class__.__name__}") from None
        if res.status_code == 429 and attempt < 2:
            try:
                wait = float(res.json().get("retry_after", 1.0))
            except ValueError:
                wait = 1.0
            time.sleep(min(wait, 10.0) + 0.2)
            continue
        if res.status_code >= 300:
            try:
                detail = res.json().get("message", "")
            except ValueError:
                detail = res.text[:120]
            raise DiscordError(f"Discord answered {res.status_code}: {detail}{_HINTS.get(res.status_code, '')}")
        return res.json() if res.content else None
    raise DiscordError("Discord kept rate-limiting the request")


def send(channel_id: str, content: str, files: Optional[List[File]] = None) -> str:
    """
    Post a message to a channel or thread and return its id. ``files`` is a
    list of (file name, bytes, content type), at most ten. Pings no one.
    """
    files = list(files or [])[:MAX_FILES]
    payload = {
        "content": clip_content(content),
        "flags": SUPPRESS_EMBEDS,
        "allowed_mentions": {"parse": []},
        "attachments": [{"id": i, "filename": name} for i, (name, _, _) in enumerate(files)],
    }
    multipart = [("payload_json", (None, json.dumps(payload), "application/json"))]
    multipart += [(f"files[{i}]", (name, data, ctype)) for i, (name, data, ctype) in enumerate(files)]
    message = _request("POST", f"/channels/{channel_id}/messages", files=multipart, timeout=60)
    return str((message or {}).get("id"))


def me() -> Dict[str, str]:
    data = _request("GET", "/users/@me")
    return {"id": str(data.get("id")), "name": str(data.get("username") or "")}


def channel(channel_id: str) -> Dict[str, Any]:
    """A channel or thread the bot can see: id, name, kind, guild_id, parent_id."""
    data = _request("GET", f"/channels/{channel_id}")
    kind = _POSTABLE.get(data.get("type")) or ("thread" if data.get("type") in _THREADS else "other")
    return {"id": str(data.get("id")), "name": str(data.get("name") or ""), "kind": kind,
            "guild_id": str(data.get("guild_id") or "") or None,
            "parent_id": str(data.get("parent_id") or "") or None}


def servers() -> List[Dict[str, Any]]:
    """Every server the bot is in, with the channels and active threads it could post to."""
    out: List[Dict[str, Any]] = []
    for guild in _request("GET", "/users/@me/guilds") or []:
        gid = str(guild.get("id"))
        try:
            raw = _request("GET", f"/guilds/{gid}/channels") or []
        except DiscordError as e:
            out.append({"id": gid, "name": guild.get("name") or gid, "channels": [], "error": str(e)})
            continue
        groups = {str(c.get("id")): c.get("name") for c in raw if c.get("type") == 4}
        chans = [{"id": str(c.get("id")), "name": c.get("name") or "", "kind": _POSTABLE[c.get("type")],
                  "group": groups.get(str(c.get("parent_id"))), "position": c.get("position") or 0}
                 for c in raw if c.get("type") in _POSTABLE]
        chans.sort(key=lambda c: ((c["group"] or ""), c["position"]))
        names = {c["id"]: c["name"] for c in chans}
        try:
            threads = (_request("GET", f"/guilds/{gid}/threads/active") or {}).get("threads") or []
        except DiscordError:
            threads = []
        for t in threads:
            parent = str(t.get("parent_id"))
            if parent in names:
                chans.append({"id": str(t.get("id")), "name": f"{names[parent]} › {t.get('name') or ''}",
                              "kind": "thread", "group": None, "position": 0})
        out.append({"id": gid, "name": guild.get("name") or gid, "channels": chans})
    return out
