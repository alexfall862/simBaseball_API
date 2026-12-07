# services/clip_client.py
"""
Asking the clip service for an MP4 (viewer/service/server.ts).

Environment:

  CLIP_SERVICE_URL     the clip service's address, e.g. http://clips:4100
  CLIP_SERVICE_TOKEN   the secret both services share

The clip service fetches each matchup's view from this API and draws it with
the renderer the interface uses. This module only describes what to render.
"""

import logging
import os
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger("app")


class ClipError(RuntimeError):
    pass


def configured() -> bool:
    return bool((os.getenv("CLIP_SERVICE_URL") or "").strip()
                and (os.getenv("CLIP_SERVICE_TOKEN") or "").strip())


def clip_item(game_id: int, n: int, *, title: Optional[str] = None,
              subtitle: Optional[str] = None, last_beat_only: bool = True,
              field_tail_ms: Optional[int] = None, card_ms: int = 1300) -> Dict[str, Any]:
    """One matchup in a clip: the deciding pitch and play, behind a card."""
    item: Dict[str, Any] = {"game_id": int(game_id), "n": int(n),
                            "last_beat_only": bool(last_beat_only), "card_ms": int(card_ms)}
    if title:
        item["card"] = {"title": title, "subtitle": subtitle or ""}
    if field_tail_ms is not None:
        item["field_tail_ms"] = int(field_tail_ms)
    return item


def render_clip(items: List[Dict[str, Any]], *, final: Optional[Dict[str, str]] = None,
                max_seconds: Optional[int] = None, timeout: int = 600) -> Dict[str, Any]:
    """
    Render a clip. Returns ``{"mp4": bytes, "seconds": float, "items": int}``;
    ``items`` can be fewer than asked when ``max_seconds`` cut the tail.
    Raises ClipError when the service is not configured, unreachable or refuses.
    """
    url = (os.getenv("CLIP_SERVICE_URL") or "").strip().rstrip("/")
    token = (os.getenv("CLIP_SERVICE_TOKEN") or "").strip()
    if not url or not token:
        raise ClipError("CLIP_SERVICE_URL and CLIP_SERVICE_TOKEN must both be set")
    body: Dict[str, Any] = {"items": items}
    if final:
        body["final"] = final
    if max_seconds:
        body["max_seconds"] = int(max_seconds)
    try:
        res = requests.post(f"{url}/clips", json=body, timeout=timeout,
                            headers={"Authorization": f"Bearer {token}"})
    except requests.RequestException as e:
        raise ClipError(f"could not reach the clip service at {url}: {e.__class__.__name__}") from None
    if res.status_code != 200:
        try:
            detail = res.json().get("error", "")
        except ValueError:
            detail = res.text[:160]
        raise ClipError(f"the clip service answered {res.status_code}: {detail}")
    return {
        "mp4": res.content,
        "seconds": float(res.headers.get("x-clip-seconds") or 0),
        "items": int(res.headers.get("x-clip-items") or len(items)),
    }


def render_card(kind: str, data: Dict[str, Any], *, timeout: int = 60) -> bytes:
    """Draw a still card (viewer/service/cards.ts) and return the PNG. Raises ClipError."""
    url = (os.getenv("CLIP_SERVICE_URL") or "").strip().rstrip("/")
    token = (os.getenv("CLIP_SERVICE_TOKEN") or "").strip()
    if not url or not token:
        raise ClipError("CLIP_SERVICE_URL and CLIP_SERVICE_TOKEN must both be set")
    try:
        res = requests.post(f"{url}/cards", json={"kind": kind, "data": data}, timeout=timeout,
                            headers={"Authorization": f"Bearer {token}"})
    except requests.RequestException as e:
        raise ClipError(f"could not reach the clip service at {url}: {e.__class__.__name__}") from None
    if res.status_code != 200:
        try:
            detail = res.json().get("error", "")
        except ValueError:
            detail = res.text[:160]
        raise ClipError(f"the clip service answered {res.status_code} for a {kind} card: {detail}")
    return res.content


def health(timeout: int = 4) -> Dict[str, Any]:
    """The clip service's own report, or why it could not be reached. Never raises."""
    url = (os.getenv("CLIP_SERVICE_URL") or "").strip().rstrip("/")
    if not url:
        return {"ok": False, "error": "CLIP_SERVICE_URL is not set"}
    try:
        res = requests.get(f"{url}/health", timeout=timeout)
        return {"ok": res.status_code == 200, **(res.json() if res.status_code == 200 else {"error": f"answered {res.status_code}"})}
    except (requests.RequestException, ValueError) as e:
        return {"ok": False, "error": f"could not reach it: {e.__class__.__name__}"}
