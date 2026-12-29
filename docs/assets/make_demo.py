"""Draw the home page demos, each a GIF and a still of its last frame, in the
site's light and dark colors: demo-browse (listing an account) and demo-bucket
(a bucket that only looks empty). The home page plays demo-browse as an MP4; the
README needs the GIF, because GitHub does not play a video from the repository.

    uv run --with pillow --with imageio-ffmpeg python docs/assets/make_demo.py

The CloudFS panes run the real shell on fake AWS answers (tests/fakes.py and
tests/regression/account.py). The AWS CLI panes are what aws-cli 2.25.5 printed
for the same resources, served by a local stand-in for AWS. The fonts are San
Francisco and SF Mono, so run this on macOS.
"""

from __future__ import annotations

import datetime as dt
import functools
import re
import subprocess
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import imageio_ffmpeg
from PIL import Image, ImageColor, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1] / "tests"), str(HERE.parents[1] / "tests" / "regression")]

import account  # noqa: E402 - needs the path above
from fakes import FakeFactory, make_shell  # noqa: E402

# --- what the AWS CLI printed -----------------------------------------------------
AWS_LISTS = (
    ('aws ec2 describe-instances --query "Reservations[].Instances[].InstanceId" --output text', "i-0a1b2c3d"),
    ('aws sqs list-queues --query "QueueUrls[]" --output text',
     "https://sqs.us-east-1.amazonaws.com/123456789012/orders\t"
     "https://sqs.us-east-1.amazonaws.com/123456789012/orders-dlq"),
    ("aws s3 ls", "2026-01-15 09:30:00 example-documents"),
    ('aws lambda list-functions --query "Functions[].FunctionName" --output text', "process-orders"),
)
AWS_VERSIONS = r'''{
    "Versions": [
        {
            "ETag": "\"9b2cf535f27731c974343645a3985328\"",
            "Size": 48318382080,
            "StorageClass": "STANDARD",
            "Key": "ledger.csv",
            "VersionId": "3HL4kqtJlcpXroDT",
            "IsLatest": false,
            "LastModified": "2026-02-03T09:30:00+00:00",
            "Owner": {
                "ID": "75aa57f09aa0c8ca"
            }
        }
    ],
    "DeleteMarkers": [
        {
            "Owner": {
                "ID": "75aa57f09aa0c8ca"
            },
            "Key": "ledger.csv",
            "VersionId": "Qw8vZr1nUe5yTg7k",
            "IsLatest": true,
            "LastModified": "2026-06-01T14:02:00+00:00"
        }
    ],
    "RequestCharged": null,
    "Prefix": ""
}'''
AWS_UPLOADS = '''{
    "Uploads": [
        {
            "UploadId": "VXBsb2FkIElE",
            "Key": "export.bin",
            "Initiated": "2026-03-14T11:20:00+00:00",
            "StorageClass": "STANDARD",
            "Owner": {
                "ID": "75aa57f09aa0c8ca"
            }
        }
    ],
    "RequestCharged": null,
    "Prefix": null
}'''


# --- what CloudFS prints ----------------------------------------------------------
BUCKET = "pilot-data"
VERSION = {"Key": "ledger.csv", "VersionId": "3HL4kqtJlcpXroDT", "IsLatest": False, "Size": 48318382080,
           "StorageClass": "STANDARD", "LastModified": dt.datetime(2026, 2, 3, 9, 30, tzinfo=dt.UTC)}
MARKER = {"Key": "ledger.csv", "VersionId": "Qw8vZr1nUe5yTg7k", "IsLatest": True,
          "LastModified": dt.datetime(2026, 6, 1, 14, 2, tzinfo=dt.UTC)}
UPLOAD = {"Key": "export.bin", "UploadId": "VXBsb2FkIElE", "StorageClass": "STANDARD",
          "Initiated": dt.datetime(2026, 3, 14, 11, 20, tzinfo=dt.UTC)}



def pilot_data(f: FakeFactory) -> None:
    """An account holding one bucket: no objects, an old version and an unfinished upload."""
    for service, operation, answer in (
            ("s3", "ListBuckets", {"Buckets": [{"Name": BUCKET, "BucketRegion": "us-east-1",
                                                "CreationDate": VERSION["LastModified"]}]}),
            ("s3", "ListDirectoryBuckets", {"Buckets": []}),
            ("s3tables", "ListTableBuckets", {"tableBuckets": []}),
            ("s3", "HeadBucket", {"BucketRegion": "us-east-1"}),
            ("s3", "ListObjectsV2", {"IsTruncated": False}),
            ("s3", "GetBucketVersioning", {"Status": "Enabled"}),
            ("s3", "ListObjectVersions", {"IsTruncated": False, "Versions": [VERSION], "DeleteMarkers": [MARKER]}),
            ("s3", "ListMultipartUploads", {"IsTruncated": False, "Uploads": [UPLOAD]})):
        f.on(service, operation, lambda region, params, answer=answer: answer)


def cloudfs(setup: Callable[[FakeFactory], None], *commands: str, **options) -> list[tuple[str, str, str]]:
    """Run `commands` in one real session: (prompt, command, output) of each."""
    shell, _, _ = make_shell(setup, start="/us-east-1", **options)
    shell.startup()
    ran = []
    for command in commands:
        prompt = f"cloudfs:{shell.cwd}$ "
        result = shell.run(command)
        assert result.ok, result.error
        ran.append((prompt, command, result.text or ""))
    return ran


# --- drawing ----------------------------------------------------------------------
SCALE = 2  # pixels to a point, which every size below is in; use_scale changes it
VIDEO_SCALE = 3  # H.264 keeps color at half the resolution, which at 2 muddies the colored text
W, PAD, ROW, ROWS = 824, 24, 20, 14
NARROW = 640  # the width without a task
TITLED, PLAIN = 74, 52  # the header's height, with a task and note above the terminal or only the tabs
THEMES = {
    # The window is a small step from the page behind it (--cfs-hero in extra.css), in both themes.
    "light": {"window": "#f7f9fc", "panel": "#e8ecf3", "pill": "#ffffff", "line": "#d8dee8", "faint": "#b3bbc8",
              "text": "#3f4856", "muted": "#5f6878", "bright": "#0d1017", "orange": "#c8430f", "blue": "#1f5fd0",
              "green": "#16744a", "gold": "#8a5b00", "teal": "#0b7570"},
    "dark": {"window": "#141922", "panel": "#1e2530", "pill": "#333d4d", "line": "#28303d", "faint": "#4a5568",
             "text": "#bcc5d1", "muted": "#8793a5", "bright": "#f5f7fa", "orange": "#ff7a45", "blue": "#82b4ff",
             "green": "#86d3a5", "gold": "#f5c451", "teal": "#5cc8c2"},
}
color = dict(THEMES["light"])  # the theme being drawn
TABS = (("AWS CLI", "bright"), ("CloudFS", "orange"))
FOUND = {"ledger.csv": ("48.3 GB old version", "gold"), "export.bin": ("unfinished upload", "teal")}

# What gets a color, as (pattern, color, bold). The first match at a position wins.
OUTPUT = [(f'"?{re.escape(name)}["/]?', accent, True) for name, (_, accent) in FOUND.items()] + [
    (r'"[^"]*"(?=:)', "blue", False),  # a JSON key
    (r'"(?:\\.|[^"\\])*"', "green", False),  # a JSON string
    (r"[\w.-]+/(?=\s|$)", "blue", False),  # a directory
    (r"[\w.-]+(?= -> /)", "teal", True),  # a link
]
COMMAND = [(r"^\S+( (ec2|sqs|s3|s3api|lambda) [a-z-]+(?= |$))?", "bright", True),
           (r'"[^"]*"?', "green", False), (r"(?<= )--?[a-z-]+", "muted", False)]


def font(file: str, size: float, weight: str) -> ImageFont.FreeTypeFont:
    face = ImageFont.truetype(f"/System/Library/Fonts/{file}.ttf", round(size * SCALE))
    face.set_variation_by_name(weight)
    return face


def use_scale(scale: int) -> None:
    """Draw from now on with `scale` pixels to a point."""
    global SCALE, MONO, MONO_BOLD, CHIP, TITLE, NOTE, TAB, SMALL, CELL
    SCALE = scale
    MONO, MONO_BOLD = font("SFNSMono", 12.5, "Regular"), font("SFNSMono", 12.5, "Semibold")
    CHIP = font("SFNSMono", 11.5, "Semibold")
    TITLE, NOTE, TAB, SMALL = (font("SFNS", 16, "Semibold"), font("SFNS", 13, "Regular"),
                               font("SFNS", 12.5, "Medium"), font("SFNS", 11, "Regular"))
    CELL = MONO.getlength("M") / SCALE  # the width of one character
    for shape in (rounded, bucket_shape, rim):
        shape.cache_clear()


@dataclass
class Pane:
    name: str
    cols: int  # where its text wraps
    note: str = ""  # what to notice, under the task
    bucket: bool = False  # draw the bucket beside the text
    typing: bool = True  # show the cursor
    lines: list[tuple[str, int]] = field(default_factory=list)  # (text, length of its prompt)
    caption: str = ""
    chips: dict[str, float] = field(default_factory=dict)  # name -> how far above its place it still is


def xy(*points: float) -> list[int]:
    return [round(p * SCALE) for p in points]


SMOOTH = 4  # Pillow draws shapes with hard edges, so draw them larger and shrink them


@functools.cache
def rounded(w: float, h: float, radius: float) -> Image.Image:
    big = Image.new("L", xy(w * SMOOTH, h * SMOOTH))
    ImageDraw.Draw(big).rounded_rectangle((0, 0, big.width - 1, big.height - 1), radius * SCALE * SMOOTH, 255)
    return big.resize(xy(w, h), Image.Resampling.LANCZOS)


def box(img: Image.Image, x: float, y: float, w: float, h: float, radius: float, fill: str, edge: str = "") -> None:
    if edge:
        box(img, x, y, w, h, radius, edge)
        x, y, w, h, radius = x + 1, y + 1, w - 2, h - 2, radius - 1
    img.paste(color[fill], tuple(xy(x, y)), rounded(w, h, radius))


def spans(text: str, rules: list[tuple[str, str, bool]], tone: str) -> list[tuple[int, str, str, bool]]:
    """Split `text` into (column, part, color, bold) by the first rule matching at each position."""
    found, at = [], 0
    while at < len(text):
        hits = [(m.start(), n, m) for n, (pattern, _, _) in enumerate(rules)
                if (m := re.compile(pattern).search(text, at)) and m.group()]
        if not hits:
            break
        start, n, match = min(hits, key=lambda hit: hit[:2])
        found += [(at, text[at:start], tone, False), (start, match.group(), *rules[n][1:])]
        at = match.end()
    return [*found, (at, text[at:], tone, False)]


def wrap_command(line: tuple[str, int], cols: int) -> list[tuple[str, int, int, int]]:
    """The rows a line takes, as (text, prompt, first column, end column), broken between words."""
    text, prompt = line
    rows, at = [], 0
    while prompt and len(text) - at > cols and (cut := text.rfind(" ", at + prompt, at + cols + 1) + 1):
        rows.append((text, prompt, at, cut))
        at = cut
    return [*rows, (text, prompt, at, len(text))]


def draw_line(d: ImageDraw.ImageDraw, x: float, y: float, text: str, prompt: int, first: int, end: int) -> None:
    """One row of the terminal, `y` being its middle: `text` from column `first` to `end`."""
    if prompt:
        path = re.match(r"(cloudfs:)(.*)(\$ )$", text[:prompt])
        parts = [(0, path[1], "muted", False), (len(path[1]), path[2], "orange", False),
                 (prompt - 2, "$", "muted", False)] if path else [(0, "$", "muted", False)]
        parts += [(prompt + column, *rest) for column, *rest in spans(text[prompt:], COMMAND, "text")]
    else:
        branches = len(text) - len(text.lstrip("│├└─ \xa0"))
        for column, char in enumerate(text[:branches]):  # joined up, which the font's own are not at this spacing
            left, middle = x + column * CELL, x + (column + 0.5) * CELL
            if char in "│├└":
                d.line(xy(middle, y - ROW / 2, middle, y if char == "└" else y + ROW / 2), color["faint"], SCALE)
            if char in "├└─":
                d.line(xy(left if char == "─" else middle, y, left + CELL, y), color["faint"], SCALE)
        parts = [(branches + column, *rest) for column, *rest in spans(text[branches:], OUTPUT, "text")]
    for column, part, tone, bold in parts:
        part = part[max(first - column, 0):max(end - column, 0)]
        column = max(column, first) - first
        d.text(xy(x + column * CELL, y), part, color[tone], MONO_BOLD if bold else MONO, anchor="lm")


@functools.cache
def bucket_shape(wide: float, narrow: float, deep: float, lip: float, inset: float) -> Image.Image:
    """A bucket seen from the side, filled, `inset` smaller all round."""
    size, bend = SCALE * SMOOTH, 16 - inset
    big = Image.new("L", (round(2 * wide * size), round((deep + 2 * lip) * size)))
    d = ImageDraw.Draw(big)
    brim, foot, floor = wide - inset, narrow - inset, lip + deep - inset
    lean = (brim - foot) / (floor - lip)  # how far a side moves in for each point down
    start, corner, end = (foot + lean * bend, floor - bend), (foot, floor), (foot - bend, floor)
    curve = [tuple((1 - t) ** 2 * p + 2 * t * (1 - t) * q + t * t * r for p, q, r in zip(start, corner, end, strict=True))
             for t in (step / 24 for step in range(25))]
    right = [(brim, lip), *curve]
    d.polygon([((wide + x) * size, y * size) for x, y in right + [(-x, y) for x, y in reversed(right)]], 255)
    d.ellipse([v * size for v in (inset, inset, 2 * wide - inset, 2 * lip - inset)], 255)
    return big.resize((big.width // SMOOTH, big.height // SMOOTH), Image.Resampling.LANCZOS)


def draw_bucket(img: Image.Image, cx: float, top: float, pane: Pane) -> None:
    wide, narrow, deep, lip = 94, 80, 168, 9
    corner = tuple(xy(cx - wide, top))
    img.paste(color["faint"], corner, bucket_shape(wide, narrow, deep, lip, 0))
    img.paste(color["panel"], corner, bucket_shape(wide, narrow, deep, lip, 1.5))
    for inset, tone in ((0, "faint"), (1.5, "window")):  # the opening
        img.paste(color[tone], tuple(xy(cx - wide + inset, top + inset)),
                  rim(2 * (wide - inset), 2 * (lip - inset)))
    d = ImageDraw.Draw(img)
    for slot, (name, lift) in enumerate(pane.chips.items()):
        note, accent = FOUND[name]
        y = top + lip + deep - 60 - slot * 54 - lift
        box(img, cx - 69, y, 138, 47, 8, "window", "line")
        box(img, cx - 58, y + 13, 7, 7, 3.5, accent)
        d.text(xy(cx - 44, y + 16.5), name, color[accent], CHIP, anchor="lm")
        d.text(xy(cx - 44, y + 32.5), note, color["muted"], SMALL, anchor="lm")
    d.text(xy(cx, top + deep + 2 * lip + 14), pane.caption, color["text"], TAB, anchor="mm")


@functools.cache
def rim(w: float, h: float) -> Image.Image:
    big = Image.new("L", xy(w * SMOOTH, h * SMOOTH))
    ImageDraw.Draw(big).ellipse((0, 0, big.width - 1, big.height - 1), 255)
    return big.resize(xy(w, h), Image.Resampling.LANCZOS)


def to_palette(frames: list[Image.Image]) -> list[Image.Image]:
    """`frames` in the theme's colors and the steps between each and its background that smooth the text."""
    inks = [ImageColor.getrgb(value) for value in color.values()]
    steps = [tuple(round(b + (f - b) * step / 8) for b, f in zip(ImageColor.getrgb(ground), ink, strict=True))
             for ground in (color["window"], color["panel"]) for ink in inks for step in range(1, 8)]
    # Pillow rounds a color down to a multiple of 4 before looking for the nearest. Round the palette
    # down too, and put the real colors back after, or white comes out gray.
    real: dict[tuple[int, ...], tuple[int, ...]] = {}
    for rgb in inks + steps:
        real.setdefault(tuple(v & ~3 for v in rgb), rgb)
    palette = Image.new("P", (1, 1))
    palette.putpalette([v for rgb in real for v in rgb])
    drawn = [frame.quantize(palette=palette, dither=Image.Dither.NONE) for frame in frames]
    for frame in drawn:
        frame.putpalette([v for rgb in real.values() for v in rgb])
    return drawn


def draw(task: str, pane: Pane, slide: float = 0) -> Image.Image:
    """The task and a note on top, beside the two interfaces as tabs, and the terminal under them.
    Without a task, the window is narrower and the header is only the tabs. `slide` is how many
    tabs left of its place the highlight still is."""
    header, width = (TITLED, W) if task else (PLAIN, NARROW)
    img = Image.new("RGB", (width * SCALE, (header + 14 + ROWS * ROW + 16) * SCALE), color["window"])
    d = ImageDraw.Draw(img)
    tab, top = 78, (header - 32) / 2
    left = W - PAD - 2 * tab - 6 if task else (width - 2 * tab - 6) / 2
    if task:
        d.text(xy(PAD, 27), task, color["bright"], TITLE, anchor="lm")
        d.text(xy(PAD, 49), pane.note, color["muted"], NOTE, anchor="lm")
    else:
        for n in range(3):  # window buttons
            box(img, PAD + n * 17, header / 2 - 5, 10, 10, 5, "line")
    box(img, left, top, 2 * tab + 6, 32, 9, "panel")
    place = [name for name, _ in TABS].index(pane.name) - slide
    box(img, left + 3 + place * tab, top + 3, tab, 26, 6.5, "pill")
    for n, (name, accent) in enumerate(TABS):
        x, shown = left + 3 + n * tab, name == pane.name
        d.text(xy(x + tab / 2, top + 16), name, color[accent if shown else "muted"], TAB, anchor="mm")
    if task:
        d.line(xy(0, header, W, header), color["line"], SCALE)
    rows = [row for line in pane.lines for row in wrap_command(line, pane.cols)][-ROWS:]
    for n, row in enumerate(rows):
        draw_line(d, PAD, header + 14 + (n + 0.5) * ROW, *row)
    if pane.typing and rows:
        box(img, PAD + (rows[-1][3] - rows[-1][2]) * CELL + 1, header + 14 + (len(rows) - 1) * ROW + 2, CELL, ROW - 4, 1.5, "muted")
    if pane.bucket:
        draw_bucket(img, W - PAD - 94, header + 22, pane)
    return img


# --- the stories ------------------------------------------------------------------
class Film:
    def __init__(self, task: str):
        self.task = task
        self.frames: list[Image.Image] = []
        self.times: list[int] = []
        self.pane: Pane

    def shot(self, ms: int, slide: float = 0) -> None:
        self.frames.append(draw(self.task, self.pane, slide))
        self.times.append(ms)

    def start(self, pane: Pane) -> None:
        self.pane = pane
        if self.frames and not self.task:
            for slide in (0.85, 0.55, 0.3, 0.12, 0.03):
                self.shot(40, slide)
        self.shot(500 if not self.task else 900)

    def run(self, command: str, output: str = "", *, prompt: str = "$ ",
            at_once: int = 100) -> None:
        """Type `command`, then print `output`, `at_once` lines a frame."""
        pane = self.pane
        if pane.lines and pane.lines[-1][1] == 0:
            pane.lines.append(("", 0))
        pane.lines.append((prompt, len(prompt)))
        pane.typing = True
        for end in range(0, len(command) + 3, 3):
            pane.lines[-1] = (prompt + command[:end], len(prompt))
            self.shot(60)
        self.shot(250)
        pane.typing = False
        lines = [part for line in output.expandtabs().splitlines()
                 for part in (textwrap.wrap(line, pane.cols, break_on_hyphens=False) if len(line) > pane.cols else [line])]
        for i in range(0, len(lines), at_once):
            pane.lines += [(line, 0) for line in lines[i:i + at_once]]
            self.shot(60)

    def drop(self, *names: str) -> None:
        for lift in (70, 45, 20, 0, 6, 0):
            self.pane.chips.update(dict.fromkeys(names, lift))
            self.shot(50)

    def save(self, name: str) -> None:
        """Write name.gif, and name.png for readers who asked for less motion."""
        self.frames[-1].save(HERE / f"{name}.png", optimize=True)
        frames = to_palette(self.frames)
        path = HERE / f"{name}.gif"
        frames[0].save(path, save_all=True, append_images=frames[1:], duration=self.times, loop=0, optimize=True)
        print(f"{path.name}: {len(frames)} frames, {sum(self.times) / 1000:.1f} s, {path.stat().st_size / 1024:.0f} KB")

    def save_video(self, name: str) -> None:
        """Write name.mp4, in the H.264 that every browser plays."""
        path, fps = HERE / f"{name}.mp4", 50
        width, height = self.frames[0].size
        # Leave out repeated frames, but keep one a second so the last one is held as long as it should be.
        filters = (f"mpdecimate=hi=1:lo=1:frac=0:max={fps},"
                   "scale=out_color_matrix=bt709:out_range=tv:flags=accurate_rnd+full_chroma_int,format=yuv420p")
        ffmpeg = subprocess.Popen(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-v", "error",
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(fps), "-i", "-",
             "-vf", filters, "-fps_mode", "vfr", "-c:v", "libx264", "-preset", "veryslow", "-tune", "animation",
             "-crf", "25", "-bf", "0", "-g", "9999", "-colorspace", "bt709", "-color_primaries", "bt709",
             "-color_trc", "bt709", "-movflags", "+faststart",
             "-threads", "1",  # more of them limit how far x264 follows scrolling text, for a bigger file
             str(path)], stdin=subprocess.PIPE)
        at = 0
        for frame, ms in zip(self.frames, self.times, strict=True):
            pixels, repeats = frame.tobytes(), round((at + ms) * fps / 1000) - round(at * fps / 1000)
            at += ms
            for _ in range(repeats):
                ffmpeg.stdin.write(pixels)
        ffmpeg.stdin.close()
        if ffmpeg.wait():
            raise SystemExit(f"ffmpeg could not write {path.name}")
        print(f"{path.name}: {at / 1000:.1f} s, {path.stat().st_size / 1024:.0f} KB")


def browse() -> Film:
    film = Film("")
    film.start(Pane("AWS CLI", 76))
    for command, output in AWS_LISTS:
        film.run(command, output)
        film.shot(700)
    film.shot(2200)

    film.start(Pane("CloudFS", 76))
    for prompt, command, output in cloudfs(
            account.setup, "ls", "ll ec2/instances", "ls ec2/instances/i-0a1b2c3d", "ls sqs", "ls s3", "cd lambda/functions", "ls",
            catalog=True, explorer=True, budget=200, service_apis="all"):
        film.run(command, output, prompt=prompt)
        film.shot(2600 if " -> " in output else 1100 if output else 200)
    film.shot(4000)
    return film


def bucket() -> Film:
    listing, tree = cloudfs(pilot_data, "ls -l s3/pilot-data", "tree -a s3/pilot-data")
    film = Film("What is in my S3 bucket?")
    aws = Pane("AWS CLI", 72, "Old versions and uploads each need their own command", bucket=True)
    film.start(aws)
    film.run("aws s3 ls s3://pilot-data")
    aws.caption = "looks empty"
    film.shot(1600)
    film.run("aws s3api list-object-versions --bucket pilot-data", AWS_VERSIONS, at_once=3)
    aws.caption = "1 old version"
    film.drop("ledger.csv")
    film.shot(1300)
    film.run("aws s3api list-multipart-uploads --bucket pilot-data", AWS_UPLOADS, at_once=3)
    aws.caption = "1 old version, 1 upload"
    film.drop("export.bin")
    film.shot(1800)

    cfs = Pane("CloudFS", 72, "Old versions and uploads are directories in the bucket", bucket=True)
    film.start(cfs)
    film.run(listing[1], listing[2], prompt=listing[0])
    film.shot(1800)
    film.run(tree[1], tree[2], prompt=tree[0])
    cfs.caption = "1 old version, 1 upload"
    film.drop("ledger.csv", "export.bin")
    film.shot(5000)
    return film


if __name__ == "__main__":
    for theme, colors in THEMES.items():
        color.update(colors)
        use_scale(2)
        browse().save(f"demo-browse-{theme}")
        bucket().save(f"demo-bucket-{theme}")
        use_scale(VIDEO_SCALE)
        browse().save_video(f"demo-browse-{theme}")
