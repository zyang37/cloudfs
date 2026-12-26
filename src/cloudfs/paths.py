"""Path handling: logical paths, lexical normalization, and segment escaping.

A *logical* path is the path the user took (it may pass through links); a
*canonical* path is where a node really lives. Both are absolute, use "/" as the
separator, and hold *escaped* segments, so any cloud name (an S3 key segment, an
alarm name with "/" in it, an empty segment) round-trips through a path.

Escaping rules for one segment:
- ""            -> "%"          (empty segment, e.g. the middle of S3 key "a//b")
- "%"           -> "%25"
- "/"           -> "%2F"
- control chars -> "%XX", one for each UTF-8 byte (see UNSAFE)
- "." / ".."    -> "%2E" / "%2E%2E"  (so they are never navigation)
Everything else is kept as is. `unescape` reverses this exactly.
"""

from __future__ import annotations

import re
from urllib.parse import unquote

# What a terminal acts on instead of showing: C0 and C1 control characters, the line
# and paragraph separators, and the marks that reorder the text around them.
UNSAFE = r"\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069"
_NEEDS_QUOTE = re.compile(f"[%/{UNSAFE}]")


def escape(name: str) -> str:
    if name == "":
        return "%"
    if name in (".", ".."):
        return "%2E" * len(name)
    return _NEEDS_QUOTE.sub(lambda m: "".join(f"%{b:02X}" for b in m.group().encode()), name)


def unescape(segment: str) -> str:
    if segment == "%":
        return ""
    if "%" not in segment:
        return segment
    return unquote(segment)


def split(path: str) -> list[str]:
    """Escaped segments of an absolute, normalized path ("/" -> [])."""
    return [s for s in path.split("/") if s]


def join(*segments: str) -> str:
    """Absolute path from already-escaped segments."""
    return "/" + "/".join(s for s in segments if s)


def child(path: str, escaped_name: str) -> str:
    return path.rstrip("/") + "/" + escaped_name if path != "/" else "/" + escaped_name


def parent(path: str) -> str:
    segs = split(path)
    return join(*segs[:-1])


def as_typed(typed: str | None, logical: str, path: str) -> str:
    """A path below `logical` printed the way its start was typed, as find
    and grep print them: "sqs/q/metadata.json" for `find sqs`, "./sqs/..."
    for `find .`, relative to the working directory without "./" when no
    PATH was given (grep -r), absolute for an absolute or ~ start."""
    if typed is not None and typed.startswith(("/", "~")):
        return path
    root = logical.rstrip("/")
    if path == logical:
        return typed if typed is not None else "."
    if not path.startswith(root + "/"):
        return path
    if typed is None:
        return path[len(root) + 1:]
    return (typed.rstrip("/") or typed) + path[len(root):]


def normalize(path: str, cwd: str = "/") -> str:
    """Resolve `path` against `cwd` lexically: "." is dropped, ".." pops one
    segment of the path taken (never below "/"), repeated and trailing "/" go."""
    if not path.startswith("/"):
        path = cwd.rstrip("/") + "/" + path
    out: list[str] = []
    for seg in path.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if out:
                out.pop()
            continue
        out.append(seg)
    return join(*out)
