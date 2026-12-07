# admin/routes_discord.py — Discord bot settings and routing (registered on admin_bp).
"""
GET  /admin/discord                      status, settings, and every message with its route and last post
GET  /admin/discord/servers              the bot's servers, channels and active threads
PUT  /admin/discord/settings             {mode?, signing_min_value?, commit_min_stars?, home_run_limit?, ...}
PUT  /admin/discord/routes/<key>         {enabled, channel_id, channel_name?}
POST /admin/discord/routes/<key>/test    send a test message to that route's channel
GET  /admin/discord/posts                ?limit=&kind=&status=   the post log

Posting itself runs as the ``discord_post`` job (POST /admin/jobs/run).
"""

import logging
from datetime import datetime, timezone

from flask import jsonify, request

from admin import admin_bp, _require_admin

log = logging.getLogger(__name__)


def _engine():
    from db import get_engine
    return get_engine()


def _body():
    return request.get_json(force=True, silent=True) or {}


def _overview(conn):
    from services import clip_client, discord_client, discord_config
    discord_config.ensure_tables(conn)
    settings = discord_config.settings(conn)
    routes = discord_config.routes(conn)
    last = discord_config.last_posts(conn)
    messages = [{**m, **routes[m["key"]], "last_post": last.get(m["key"])} for m in discord_config.catalogue()]
    clips = clip_client.health() if clip_client.configured() else {
        "ok": False, "error": "CLIP_SERVICE_URL and CLIP_SERVICE_TOKEN are not both set"}
    return {
        "mode": {"effective": discord_config.mode(conn), "environment": discord_client.env_mode(),
                 "admin": settings.get("mode")},
        "token_set": discord_client.token_set(),
        "invite_url": discord_client.invite_url(),
        "site_url_set": bool(discord_client.site_url("")),
        "clip_service": {"ok": bool(clips.get("ok")), "error": clips.get("error"),
                         "render_version": clips.get("render_version")},
        "settings": settings,
        "defaults": discord_config.SETTING_DEFAULTS,
        "messages": messages,
    }


@admin_bp.get("/discord")
def discord_overview():
    guard = _require_admin()
    if guard:
        return guard
    with _engine().connect() as conn:
        return jsonify(ok=True, **_overview(conn))


@admin_bp.get("/discord/servers")
def discord_servers():
    guard = _require_admin()
    if guard:
        return guard
    from services import discord_client
    try:
        return jsonify(ok=True, bot=discord_client.me(), servers=discord_client.servers())
    except discord_client.DiscordError as e:
        return jsonify(ok=False, error="discord", message=str(e)), 502


@admin_bp.put("/discord/settings")
def discord_settings_save():
    guard = _require_admin()
    if guard:
        return guard
    from services import discord_config
    with _engine().connect() as conn:
        discord_config.ensure_tables(conn)
        try:
            discord_config.save_settings(conn, _body())
        except ValueError as e:
            return jsonify(ok=False, error="validation", message=str(e)), 400
        return jsonify(ok=True, **_overview(conn))


@admin_bp.put("/discord/routes/<key>")
def discord_route_save(key):
    guard = _require_admin()
    if guard:
        return guard
    from services import discord_client, discord_config
    if key not in discord_config.MESSAGE_KEYS:
        return jsonify(ok=False, error="not_found", message=f"unknown message '{key}'"), 404
    b = _body()
    channel_id = (str(b.get("channel_id") or "").strip()) or None
    name, guild_id, warning = b.get("channel_name"), b.get("guild_id"), None
    if channel_id and discord_client.token_set():
        # Check the channel with Discord now, so a typo shows here and not as failed posts later.
        try:
            info = discord_client.channel(channel_id)
        except discord_client.DiscordError as e:
            return jsonify(ok=False, error="validation", message=f"The bot cannot use channel {channel_id}. {e}"), 400
        if info["kind"] == "other":
            return jsonify(ok=False, error="validation",
                           message="Pick a text channel, an announcement channel or a thread."), 400
        guild_id = info["guild_id"] or guild_id
        name = name or info["name"]
    elif channel_id:
        warning = "Saved without checking: DISCORD_BOT_TOKEN is not set."
    with _engine().connect() as conn:
        discord_config.ensure_tables(conn)
        try:
            saved = discord_config.save_route(conn, key, enabled=bool(b.get("enabled", True)), channel_id=channel_id,
                                              channel_name=name, guild_id=guild_id)
        except ValueError as e:
            return jsonify(ok=False, error="validation", message=str(e)), 400
    return jsonify(ok=True, route=saved, warning=warning)


@admin_bp.post("/discord/routes/<key>/test")
def discord_route_test(key):
    """A test message, sent now whatever the mode: pressing the button is the instruction."""
    guard = _require_admin()
    if guard:
        return guard
    from services import discord_client, discord_config
    entry = next((m for m in discord_config.catalogue() if m["key"] == key), None)
    if not entry:
        return jsonify(ok=False, error="not_found", message=f"unknown message '{key}'"), 404
    with _engine().connect() as conn:
        discord_config.ensure_tables(conn)
        route = discord_config.route(conn, key)
    if not route["channel_id"]:
        return jsonify(ok=False, error="validation", message="Choose and save a channel first."), 400
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    text = f"**Test: {entry['league']} · {entry['label']}**\n{entry['description']}\n" \
           f"{entry['when']}. Sent from the admin panel at {stamp}."
    try:
        message_id = discord_client.send(route["channel_id"], text)
    except discord_client.DiscordError as e:
        return jsonify(ok=False, error="discord", message=str(e)), 502
    return jsonify(ok=True, message_id=message_id)


@admin_bp.get("/discord/posts")
def discord_posts_list():
    guard = _require_admin()
    if guard:
        return guard
    from services import discord_config
    with _engine().connect() as conn:
        discord_config.ensure_tables(conn)
        posts = discord_config.recent_posts(conn, int(request.args.get("limit") or 50),
                                            request.args.get("kind") or None, request.args.get("status") or None)
    return jsonify(ok=True, posts=posts)
