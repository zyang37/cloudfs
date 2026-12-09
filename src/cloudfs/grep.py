"""grep: the lines of files that match a pattern.

A file's text is what `cat` prints (a resource's configuration, an object's
metadata, a metric), so `grep PATTERN FILE` prints the lines of `cat FILE`
that match. Options and patterns are GNU grep's: a basic regular expression by
default (`\\|`, `\\(`, `\\+` are operators; `|`, `(`, `+` are literal), extended
with -E, fixed strings with -F.

This module parses the command line, compiles the pattern and formats each
file's matches; the shell finds and reads the files (shell.cmd_grep).
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from typing import Any

from .model import UsageError

USAGE = "usage: grep [OPTION]... PATTERN FILE...   (grep -r PATTERN [DIR] searches a directory)"

HELP = """\
grep [OPTION]... PATTERN [FILE]...: print the lines of files that match PATTERN.
A file's text is what cat prints (configuration or metadata, never object bodies).

  -r            search directories (.versions/, .uploads/ and metrics/ are entered
                only when you start inside them; links are not followed)
  -R            the same, and follow links (each thing they point to searched once)
  -i            ignore case             -v   select lines that do not match
  -w            match whole words       -x   match whole lines
  -E            extended regex (a|b)    -F   fixed strings      -e PATTERN  (repeatable)
  -n            line numbers            -o   only the matching part
  -l / -L       names of files with / without a match
  -c            count matching lines    -m N stop a file after N matching lines
  -A N, -B N, -C N   lines of context after / before / around a match
  -H / -h       print / hide file names -q   quiet: say only whether something matched
  -s            no messages about unreadable files
  --include GLOB / --exclude GLOB   search only / skip files whose name matches
PATHs may be globs: grep -r PATTERN '/*/cloudwatch/alarms' searches the alarms of every region.
Bounded like find: it stops early, and says so, when its request budget runs out.
Exit status: 0 a line was selected, 1 none was, 2 an error or an early stop."""

# Single-letter flags without a value: letter -> (attribute, value).
FLAGS: dict[str, tuple[str, Any]] = {
    "i": ("ignore_case", True), "y": ("ignore_case", True), "v": ("invert", True), "n": ("number", True),
    "l": ("files_with", True), "L": ("files_without", True), "c": ("count", True), "w": ("word", True),
    "x": ("line", True), "F": ("mode", "fixed"), "E": ("mode", "extended"), "G": ("mode", "basic"),
    "r": ("recursive", True), "R": ("follow", True), "o": ("only", True), "q": ("quiet", True),
    "s": ("no_messages", True), "H": ("with_name", True), "h": ("with_name", False),
    "I": (None, None), "a": (None, None), "U": (None, None),  # binary handling: every file is text here
}
LONG_FLAGS: dict[str, tuple[str | None, Any]] = {
    "--ignore-case": ("ignore_case", True), "--invert-match": ("invert", True), "--line-number": ("number", True),
    "--files-with-matches": ("files_with", True), "--files-without-match": ("files_without", True),
    "--count": ("count", True), "--word-regexp": ("word", True), "--line-regexp": ("line", True),
    "--fixed-strings": ("mode", "fixed"), "--extended-regexp": ("mode", "extended"),
    "--basic-regexp": ("mode", "basic"), "--recursive": ("recursive", True),
    "--dereference-recursive": ("follow", True), "--only-matching": ("only", True),
    "--quiet": ("quiet", True), "--silent": ("quiet", True), "--no-messages": ("no_messages", True),
    "--with-filename": ("with_name", True), "--no-filename": ("with_name", False), "--json": ("json", True),
    "--help": ("help", True), "--text": (None, None), "--color": (None, None), "--colour": (None, None),
}
# Options that take a value, short and long.
VALUES = {"e": "regexp", "A": "after", "B": "before", "C": "context", "m": "max_count"}
LONG_VALUES = {"--regexp": "regexp", "--after-context": "after", "--before-context": "before",
               "--context": "context", "--max-count": "max_count", "--include": "include",
               "--exclude": "exclude", "--color": None, "--colour": None}


@dataclass
class Options:
    patterns: list[str] = field(default_factory=list)
    operands: list[str] = field(default_factory=list)
    mode: str = "basic"              # basic | extended | fixed
    ignore_case: bool = False
    invert: bool = False
    word: bool = False
    line: bool = False
    number: bool = False
    only: bool = False
    files_with: bool = False
    files_without: bool = False
    count: bool = False
    quiet: bool = False
    no_messages: bool = False
    recursive: bool = False
    follow: bool = False             # -R: links found below a directory are searched too
    with_name: bool | None = None    # -H / -h; None: grep's default
    before: int = 0
    after: int = 0
    max_count: int | None = None
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    json: bool = False
    help: bool = False

    def wants(self, name: str) -> bool:
        """--include / --exclude, on a file's (unescaped) name."""
        if self.include and not any(fnmatch.fnmatchcase(name, g) for g in self.include):
            return False
        return not any(fnmatch.fnmatchcase(name, g) for g in self.exclude)


def _number(opt: str, value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        n = -1
    if n < 0:
        raise UsageError(f"{opt}: invalid number: {value!r}")
    return n


def parse(tokens: list[str]) -> Options:
    """GNU grep's command line: options anywhere (before `--`), bundled short
    flags (-rin), values attached or not (-A3, -A 3, --context=3), -NUM for
    -C NUM. The first operand is the pattern unless -e gave one."""
    o = Options()
    patterns: list[str] = []
    rest: list[str] = []
    it = iter(tokens)

    def value(opt: str, attached: str | None) -> str:
        if attached is not None:
            return attached
        try:
            return next(it)
        except StopIteration:
            raise UsageError(f"option {opt} needs a value") from None

    def set_value(key: str | None, opt: str, v: str) -> None:
        if key is None:
            return  # --color=never and the like: accepted, nothing to do
        if key == "regexp":
            patterns.append(v)
        elif key == "context":
            o.before = o.after = _number(opt, v)
        elif key in ("after", "before"):
            setattr(o, key, _number(opt, v))
        elif key == "max_count":
            o.max_count = _number(opt, v)
        else:
            getattr(o, key).append(v)

    for t in it:
        if t == "--":
            rest.extend(it)
            break
        if t.startswith("--"):
            name, eq, attached = t.partition("=")
            if name in LONG_VALUES and (eq or name not in LONG_FLAGS):
                set_value(LONG_VALUES[name], name, value(name, attached if eq else None))
            elif name in LONG_FLAGS and not eq:
                attr, v = LONG_FLAGS[name]
                if attr:
                    setattr(o, attr, v)
            else:
                raise UsageError(f"unknown option {t}")
        elif t.startswith("-") and len(t) > 1:
            if t[1:].isdigit():
                o.before = o.after = int(t[1:])
                continue
            for k, ch in enumerate(t[1:], start=1):
                if ch in VALUES:
                    set_value(VALUES[ch], f"-{ch}", value(f"-{ch}", t[k + 1:] or None))
                    break
                if ch not in FLAGS:
                    raise UsageError(f"invalid option -- '{ch}'")
                attr, v = FLAGS[ch]
                if attr:
                    setattr(o, attr, v)
        else:
            rest.append(t)
    o.recursive = o.recursive or o.follow
    if o.help:
        return o
    if not patterns:
        if not rest:
            raise UsageError(USAGE)
        patterns.append(rest.pop(0))
    o.patterns = patterns
    o.operands = rest
    return o


# --------------------------------------------------------------------------
# Patterns: POSIX regular expressions as Python ones
# --------------------------------------------------------------------------
CLASSES = {
    "alpha": "a-zA-Z", "digit": "0-9", "alnum": "a-zA-Z0-9", "upper": "A-Z", "lower": "a-z",
    "space": r" \t\n\r\f\v", "blank": r" \t", "xdigit": "0-9A-Fa-f", "cntrl": r"\x00-\x1f\x7f",
    "print": r"\x20-\x7e", "graph": r"\x21-\x7e", "punct": re.escape("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"),
}
OPERATORS = "+?|(){}"  # operators in an extended expression; in a basic one only when escaped


def _bracket(p: str, i: int) -> tuple[int, str]:
    """The bracket expression starting at p[i] ("["): (the index after it,
    a Python character class). Inside one, a backslash is an ordinary
    character, and "]" first is literal."""
    out = ["["]
    j = i + 1
    if j < len(p) and p[j] == "^":
        out.append("^")
        j += 1
    first = True
    while j < len(p):
        c = p[j]
        if c == "]" and not first:
            out.append("]")
            return j + 1, "".join(out)
        first = False
        if c == "[" and j + 1 < len(p) and p[j + 1] in ":.=":
            end = p.find(p[j + 1] + "]", j + 2)
            if end < 0:
                break
            name = p[j + 2:end]
            if p[j + 1] == ":":
                if name not in CLASSES:
                    raise UsageError(f"invalid character class [:{name}:]")
                out.append(CLASSES[name])
            else:  # [.c.] and [=c=]: the character itself
                out.append(re.escape(name))
            j = end + 2
            continue
        out.append("\\" + c if c in "\\[]^" else c)
        j += 1
    raise UsageError("unmatched [ in the pattern")


def translate(pattern: str, extended: bool) -> str:
    """A POSIX basic (or, with `extended`, extended) regular expression as a
    Python one, with GNU's extensions (\\| \\+ \\? in basic ones, \\< \\> \\w \\s \\b)."""
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "\\" and i + 1 < n:
            d = pattern[i + 1]
            i += 2
            if d in OPERATORS:
                out.append("\\" + d if extended else d)
            elif d == "<":
                out.append(r"\b(?=\w)")
            elif d == ">":
                out.append(r"\b(?<=\w)")
            else:
                out.append("\\" + d)
            continue
        if c == "[":
            i, cls = _bracket(pattern, i)
            out.append(cls)
            continue
        if c == "*" and (not out or out[-1] in ("^", "(", "|")):
            out.append(r"\*")  # nothing to repeat: a literal star, as in grep
        elif c in OPERATORS:
            out.append(c if extended else "\\" + c)
        else:
            out.append(c)
        i += 1
    return "".join(out)


def compile_pattern(o: Options) -> re.Pattern:
    """Every -e pattern, and every line of one, is an alternative."""
    alts = [p for pat in o.patterns for p in pat.split("\n")]
    if o.mode == "fixed":
        parts = [re.escape(p) for p in alts]
    else:
        parts = [translate(p, o.mode == "extended") for p in alts]
    body = "|".join(f"(?:{p})" for p in parts)
    if o.line:
        body = f"^(?:{body})$"
    elif o.word:
        body = rf"(?<!\w)(?:{body})(?!\w)"
    try:
        return re.compile(body, re.IGNORECASE if o.ignore_case else 0)
    except re.error as exc:
        raise UsageError(f"invalid pattern: {exc}") from None


# --------------------------------------------------------------------------
# Matching one file and formatting what grep prints
# --------------------------------------------------------------------------
class Search:
    """Feed it files in order; it keeps what grep prints and the matches."""

    def __init__(self, o: Options):
        self.o = o
        self.rx = compile_pattern(o)
        self.lines: list[str] = []          # what grep prints
        self.matches: list[dict[str, Any]] = []
        self.files: list[str] = []          # files with a selected line
        self.counts: list[dict[str, Any]] = []
        self.searched = 0
        self.selected = False               # any line selected (grep's exit status 0)
        self._grouped = False               # a context group was printed (for "--")

    @property
    def done(self) -> bool:
        """-q: the answer is known at the first selected line."""
        return self.o.quiet and self.selected

    def feed(self, shown: str, named: bool, text: str) -> None:
        o = self.o
        self.searched += 1
        lines = text.splitlines()
        sel: list[int] = []
        for i, ln in enumerate(lines):
            if bool(self.rx.search(ln)) != o.invert:
                sel.append(i)
                if o.max_count is not None and len(sel) >= o.max_count:
                    break
        if o.max_count == 0:
            sel = []
        self.matches += [{"path": shown, "line": i + 1, "text": lines[i]} for i in sel]
        if sel:
            self.files.append(shown)
            self.selected = True
        if o.count:
            self.counts.append({"path": shown, "count": len(sel)})
        if o.quiet:
            return
        if o.files_with or o.files_without:
            if bool(sel) == o.files_with:
                self.lines.append(shown)
            return
        if o.count:
            self.lines.append(f"{shown}:{len(sel)}" if named else str(len(sel)))
            return

        def fmt(i: int, sep: str, s: str) -> str:
            return (f"{shown}{sep}" if named else "") + (f"{i + 1}{sep}" if o.number else "") + s

        if o.only:
            if not o.invert:
                for i in sel:
                    self.lines += [fmt(i, ":", m.group(0)) for m in self.rx.finditer(lines[i]) if m.group(0)]
            return
        if not (o.before or o.after):
            self.lines += [fmt(i, ":", lines[i]) for i in sel]
            return
        shown_at: dict[int, str] = {}
        for i in sel:
            for j in range(max(0, i - o.before), min(len(lines), i + o.after + 1)):
                shown_at.setdefault(j, "-")
            shown_at[i] = ":"
        prev = None
        for j in sorted(shown_at):
            if (prev is None and self._grouped) or (prev is not None and j != prev + 1):
                self.lines.append("--")
            self.lines.append(fmt(j, shown_at[j], lines[j]))
            prev = j
        if shown_at:
            self._grouped = True

    def output(self, complete: bool, stopped: str | None) -> dict[str, Any]:
        out: dict[str, Any] = {"matches": self.matches, "files": self.files, "searched": self.searched,
                               "complete": complete, "stopped": stopped}
        if self.o.count:
            out["counts"] = self.counts
        return out
