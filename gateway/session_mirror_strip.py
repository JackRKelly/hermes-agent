"""Strip retired routes from the ``sessions.json`` legacy mirror without re-serializing it.

The mirror is one JSON object of ~50k routes (tens of MB). ``json.load`` + ``json.dumps`` of the
whole object hold the GIL for a second or more each (C scanner / C encoder), so even run in a
worker thread they stall the gateway loop. This module walks the top-level members one at a time
(each ``raw_decode`` call is short, so the loop gets the GIL between members) and writes the kept
members back as their ORIGINAL text, so nothing is re-encoded and the result is the input minus the
stripped members.
"""
from __future__ import annotations

import json
import re
from typing import Callable, Iterator

_WS = re.compile(r"[ \t\n\r]*")
_decoder = json.JSONDecoder()
# Kept members are joined and written this many at a time (short C calls between GIL hand-offs).
_WRITE_CHUNK = 500


def _skip_ws(text: str, pos: int) -> int:
    m = _WS.match(text, pos)  # always matches (it may be empty)
    return m.end() if m else pos


def _members(text: str) -> Iterator[tuple[str, object, int, int]]:
    """Yield ``(key, value, start, end)`` for each member of the top-level object in *text*;
    ``text[start:end]`` is the member's own ``"key": value`` source. Raises ``ValueError`` for
    anything that is not exactly one JSON object, as ``json.load`` did."""
    pos = _skip_ws(text, 0)
    if text[pos:pos + 1] != "{":
        raise ValueError("not a JSON object")
    pos = _skip_ws(text, pos + 1)
    if text[pos:pos + 1] == "}":
        end = pos + 1
    else:
        while True:
            start = pos
            key, pos = _decoder.raw_decode(text, pos)
            if not isinstance(key, str):
                raise ValueError("object key is not a string")
            pos = _skip_ws(text, pos)
            if text[pos:pos + 1] != ":":
                raise ValueError("expected ':'")
            value, pos = _decoder.raw_decode(text, _skip_ws(text, pos + 1))
            yield key, value, start, pos
            pos = _skip_ws(text, pos)
            sep = text[pos:pos + 1]
            if sep == "}":
                end = pos + 1
                break
            if sep != ",":
                raise ValueError("expected ',' or '}'")
            pos = _skip_ws(text, pos + 1)
    if _skip_ws(text, end) != len(text):
        raise ValueError("data after the top-level object")


def stripped_chunks(text: str, doomed: Callable[[str, str], bool],
                    targets: set[str] | None) -> Iterator[str] | None:
    """The text chunks of *text* without the members *doomed* names, or ``None`` when none is stripped.

    A member is a candidate when its key does not start with ``_`` and its value is an object with a
    string ``session_id`` (in *targets*, when given); ``doomed(key, session_id)`` then decides.
    Duplicate keys collapse as ``json.load`` does (the last value wins, at the first position)."""
    members: dict[str, tuple[int, int] | None] = {}
    for key, value, start, end in _members(text):
        sid = value.get("session_id") if isinstance(value, dict) else None
        stripped = (isinstance(sid, str) and not key.startswith("_") and (targets is None or sid in targets)
                    and doomed(key, sid))
        members[key] = None if stripped else (start, end)
    kept = [span for span in members.values() if span is not None]
    if len(kept) == len(members):
        return None

    def chunks() -> Iterator[str]:
        if not kept:
            yield "{}"
            return
        yield "{\n"
        for i in range(0, len(kept), _WRITE_CHUNK):
            yield (",\n" if i else "") + ",\n".join("  " + text[s:e] for s, e in kept[i:i + _WRITE_CHUNK])
        yield "\n}"
    return chunks()
