"""Color and layout for a terminal: the interactive shell's prompt and its
`ls` columns, and the colors of --debug lines.

Color follows the terminal: NO_COLOR (any non-empty value) turns it off and
FORCE_COLOR forces it on. Nothing here decides whether the interactive shell
is running; callers pass what they found (Shell.color, Shell.columns).
"""

from __future__ import annotations

import json
import os
import re
from typing import TextIO

from .paths import UNSAFE

RESET = "\033[0m"
BOLD, DIM = "\033[1m", "\033[2m"
RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN = "\033[31m", "\033[32m", "\033[33m", "\033[34m", "\033[35m", "\033[36m"

# readline counts every character of a prompt as one column unless it sits
# between these two: without them line editing puts the cursor in the wrong place.
RL_START, RL_END = "\001", "\002"

GAP = 2  # spaces between two columns of names, as ls puts them

_ESCAPE = re.compile(r"\033\[[0-9;]*m|[\001\002]")
_OWN_CODE = r"\033\[(?:[012]|3[1-6])m"  # the color codes above
_UNSAFE = re.compile(f"[{UNSAFE}]")
# Text of several lines keeps its line ends and tabs; colored text, its colors too.
_UNSAFE_TEXT = re.compile(rf"(?P<keep>\r?\n|\t)|[{UNSAFE}]")
_UNSAFE_COLORED = re.compile(rf"(?P<keep>\r?\n|\t|{_OWN_CODE})|[{UNSAFE}]")


def want_color(stream: TextIO) -> bool:
    """Whether to color what is written to `stream`."""
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE"):
        return True
    return isatty(stream)


def isatty(stream: TextIO) -> bool:
    fn = getattr(stream, "isatty", None)
    return bool(fn and fn())


def paint(code: str, text: str, wrap: bool = False) -> str:
    """`text` in `code`'s style. `wrap`: for a readline prompt, each escape
    sequence between RL_START and RL_END."""
    if not text:
        return text
    if wrap:
        return f"{RL_START}{code}{RL_END}{text}{RL_START}{RESET}{RL_END}"
    return f"{code}{text}{RESET}"


def visible(text: str) -> str:
    """`text` without color codes or readline's markers: what a terminal shows."""
    return _ESCAPE.sub("", text)


def inline(text: str) -> str:
    """One value from the cloud (a Name tag, an S3 key) for a line of output:
    a character the terminal would act on is written as JSON writes it
    (`\\u001b`, `\\n`), so the value can neither control the terminal nor add a line."""
    return _UNSAFE.sub(lambda m: json.dumps(m.group())[1:-1], text)


def safe(text: str, color: bool = False) -> str:
    """Whole output as it may be printed: as `inline`, but line ends and tabs
    stay, and with `color` the color codes of this module."""
    pattern = _UNSAFE_COLORED if color else _UNSAFE_TEXT
    return pattern.sub(lambda m: m.group("keep") or inline(m.group()), text)


def prompt(cwd: str, writable: bool, color: bool = False, wrap: bool = False) -> str:
    """`cloudfs:/us-east-1$ `, or `cloudfs[write]:...` in write mode. With
    `color`: `cloudfs` dim, `[write]` bold yellow and the path bold blue;
    the text is the same. `wrap`: for readline (see paint)."""
    if not color:
        return f"cloudfs{'[write]' if writable else ''}:{cwd}$ "
    mode = paint(BOLD + YELLOW, "[write]", wrap) if writable else ""
    return f"{paint(DIM, 'cloudfs', wrap)}{mode}:{paint(BOLD + BLUE, cwd, wrap)}$ "


def columns(cells: list[str], width: int) -> list[str]:
    """`cells` (names, maybe colored) laid out in as few rows as fit in
    `width` columns, filled top to bottom and then left to right, as ls does
    on a terminal. Widths are measured on the visible text. A name wider
    than `width` leaves one name a line. The last column is not padded."""
    if not cells:
        return []
    widths = [len(visible(c)) for c in cells]
    n = len(cells)
    for rows in range(1, n + 1):
        cols = -(-n // rows)
        col_widths = [max(widths[c * rows:(c + 1) * rows]) for c in range(cols)]
        if sum(col_widths) + GAP * (cols - 1) <= width or rows == n:
            break
    lines = []
    for r in range(rows):
        line = ""
        for c in range(cols):
            i = c * rows + r
            if i >= n:
                break
            last = c == cols - 1 or (c + 1) * rows + r >= n
            pad = "" if last else " " * (col_widths[c] - widths[i] + GAP)
            line += cells[i] + pad
        lines.append(line)
    return lines


# A JSON document's parts, for json_colors, each in its color.
_STRING = r'"(?:\\.|[^"\\])*"'
_JSON_TOKEN = re.compile(rf'(?P<key>{_STRING})(?=\s*:)|(?P<string>{_STRING})|(?P<null>\bnull\b)'
                         r'|(?P<literal>\b(?:true|false)\b|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)')
_JSON_COLOR = {"key": BOLD + BLUE, "string": GREEN, "null": DIM, "literal": CYAN}


def json_colors(text: str) -> str:
    """A JSON document as jq colors it on a terminal: keys bold blue, strings
    green, numbers and true/false cyan, null dim. The text is otherwise the same."""
    return _JSON_TOKEN.sub(lambda m: paint(_JSON_COLOR[m.lastgroup], m.group(0)), text)
