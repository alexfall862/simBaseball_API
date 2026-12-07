# services/pbp_codec.py
"""
Storage codec for play-by-play (docs/game_replay_plan.md section 5).

Play-by-play is stored compressed in ``game_results.play_by_play_z``
(MEDIUMBLOB). Rows written before the change keep their JSON text in
``game_results.play_by_play_json``; ``load_pbp`` reads whichever is populated,
so no backfill is required for old rows to keep working.

Blob layout: magic ``PBZ1`` (4 bytes) followed by zlib(JSON utf-8).

Two read views:

- ``load_pbp(row)`` — what every existing consumer gets. Replay-only keys
  (``REPLAY_ONLY_KEYS``) are removed, so the raw export looks exactly as it
  did before those keys were kept at ingestion.
- ``load_pbp(row, internal=True)`` — everything stored, for the replay view
  builder only. This includes effective ratings (``Viz``), which must never be
  returned to a client.
"""

import json
import zlib
from typing import Any, List, Mapping, Optional

MAGIC = b"PBZ1"
_ZLIB_LEVEL = 6

# Both columns, for SELECT lists and presence filters. ``{a}`` is the
# game_results alias including the dot, e.g. "gr." or "".
_SELECT = "{a}play_by_play_json, {a}play_by_play_z"
_PRESENT = "({a}play_by_play_json IS NOT NULL OR {a}play_by_play_z IS NOT NULL)"

# Keys kept at ingestion for internal use only (the replay view builder and
# tuning analysis). Stripped from the public view: they are engine internals,
# and Interaction_Data / At_Bat_Modifiers / Viz hold ratings.
REPLAY_ONLY_KEYS = frozenset({
    "At_Bat_Modifiers",
    "Interaction_Data",
    "Viz",
    "Play_Events",
    "Runner_Moves",
    "Play_Timing",
    "Timing_Diagnostics",
    "Catch Probability",
    "Pre_R1",
    "Pre_R2",
    "Pre_R3",
})


class PbpCodecError(ValueError):
    pass


def select_cols(alias: str = "gr") -> str:
    """SQL fragment selecting both play-by-play columns."""
    return _SELECT.format(a=f"{alias}." if alias else "")


def present_sql(alias: str = "gr") -> str:
    """SQL predicate: this row has play-by-play in either column."""
    return _PRESENT.format(a=f"{alias}." if alias else "")


def encode_pbp(actions: Any) -> Optional[bytes]:
    """Compress a play-by-play list for ``play_by_play_z``. None for empty."""
    if not actions:
        return None
    raw = json.dumps(actions, separators=(",", ":")).encode("utf-8")
    return MAGIC + zlib.compress(raw, _ZLIB_LEVEL)


def decode_blob(blob: Any) -> Any:
    """Decode a ``play_by_play_z`` value."""
    data = bytes(blob)
    if data[:4] != MAGIC:
        raise PbpCodecError("not a play-by-play blob")
    try:
        return json.loads(zlib.decompress(data[4:]).decode("utf-8"))
    except (zlib.error, ValueError) as e:
        raise PbpCodecError(f"corrupt play-by-play blob: {e}") from e


def strip_replay_only(actions: Any) -> Any:
    if not isinstance(actions, list):
        return actions
    return [
        {k: v for k, v in a.items() if k not in REPLAY_ONLY_KEYS}
        if isinstance(a, dict) else a
        for a in actions
    ]


def decode_pbp(text_value: Any, blob_value: Any, *, internal: bool = False) -> Optional[List[Any]]:
    """
    Decode play-by-play from the two column values. The blob wins when both
    are set. Returns None when neither is populated. Raises PbpCodecError (a
    ValueError) on corrupt data.
    """
    if blob_value:
        actions = decode_blob(blob_value)
    elif text_value:
        if isinstance(text_value, (bytes, bytearray)):
            text_value = bytes(text_value).decode("utf-8")
        actions = json.loads(text_value) if isinstance(text_value, str) else text_value
    else:
        return None
    return actions if internal else strip_replay_only(actions)


def load_pbp(row: Mapping[str, Any], *, internal: bool = False) -> Optional[List[Any]]:
    """Decode play-by-play from a row mapping that selected both columns."""
    blob = row["play_by_play_z"] if "play_by_play_z" in row else None
    text = row["play_by_play_json"] if "play_by_play_json" in row else None
    return decode_pbp(text, blob, internal=internal)


def split_boxscore(boxscore: Any):
    """
    Separate the engine's embedded play-by-play from a boxscore.

    The engine's boxscore carries a verbatim copy of the game's action list at
    ``stats.playbyplay`` (about 800 KB a game). Returns ``(slim, actions)``:
    the boxscore without that key, and the list that was there (None when the
    boxscore has no such copy). The input is not modified.
    """
    if not isinstance(boxscore, dict):
        return boxscore, None
    stats = boxscore.get("stats")
    if not isinstance(stats, dict) or "playbyplay" not in stats:
        return boxscore, None
    slim = {**boxscore, "stats": {k: v for k, v in stats.items() if k != "playbyplay"}}
    actions = stats.get("playbyplay")
    return slim, actions if isinstance(actions, list) and actions else None

