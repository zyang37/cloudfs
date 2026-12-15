"""Draw the home page demos, each a GIF and a still of its last frame, in the
site's light and dark colors: demo-browse (listing an account) and demo-bucket
(a bucket that only looks empty).

    uv run --with pillow python docs/assets/make_demo.py

The CloudFS panes run the real shell on fake AWS answers (tests/fakes.py and
tests/regression/account.py). The AWS CLI panes are what aws-cli 2.25.5 printed
for the same resources, served by a local stand-in for AWS. The font is Menlo,
so run this on macOS.
"""

from __future__ import annotations

import datetime as dt
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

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
SCALE = 2  # every size below is in points; the GIF has twice as many pixels
W, HEADER, FOOTER, ROW, ROWS, SIDE = 824, 38, 42, 17, 14, 204
H = HEADER + ROWS * ROW + 22 + FOOTER
THEMES = {
    "light": {"window": "#ffffff", "bar": "#eef1f5", "line": "#cfd6e0", "text": "#3a4454", "muted": "#667184",
              "bright": "#0d1017", "orange": "#c8430f", "gold": "#8a5b00", "teal": "#0b7570"},
    "dark": {"window": "#161b24", "bar": "#1f2632", "line": "#343f50", "text": "#c9d1dc", "muted": "#8793a5",
             "bright": "#ffffff", "orange": "#ff7a45", "gold": "#f5c451", "teal": "#5cc8c2"},
}
color = dict(THEMES["light"])  # the theme being drawn
FOUND = {"ledger.csv": ("48.3 GB old version", "gold"), "export.bin": ("unfinished upload", "teal")}


def font(size: float, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", round(size * SCALE), index=int(bold))


BODY, BODY_BOLD, HEAD, SMALL, TINY = font(13), font(13, True), font(16, True), font(12, True), font(10.5)


@dataclass
class Pane:
    name: str
    accent: str
    note: str  # what to notice, beside the name
    cols: int  # where its text wraps
    bucket: bool = False  # draw the bucket beside the text
    lines: list[tuple[str, str, int]] = field(default_factory=list)  # (text, color, length of its prompt)
    caption: str = ""
    chips: dict[str, float] = field(default_factory=dict)  # name -> how far above its place it still is


def xy(*points: float) -> list[int]:
    return [round(p * SCALE) for p in points]


def draw_line(d: ImageDraw.ImageDraw, x: float, y: float, text: str, tone: str, prompt: int) -> None:
    if prompt:
        d.text(xy(x, y), text[:prompt], color["muted"], BODY)
        d.text((x * SCALE + BODY.getlength(text[:prompt]), y * SCALE), text[prompt:], color["bright"], BODY_BOLD)
        return
    d.text(xy(x, y), text, color[tone], BODY)
    for name, (_, accent) in FOUND.items():  # the two names worth finding keep one color everywhere
        if name in text:
            d.text((x * SCALE + BODY.getlength(text[:text.index(name)]), y * SCALE), name, color[accent], BODY_BOLD)


def draw_bucket(d: ImageDraw.ImageDraw, cx: float, top: float, pane: Pane) -> None:
    top += 24
    wide, narrow, deep = 94, 78, 144
    d.polygon(xy(cx - wide, top, cx + wide, top, cx + narrow, top + deep, cx - narrow, top + deep), color["bar"])
    d.line(xy(cx - wide, top, cx - narrow, top + deep, cx + narrow, top + deep, cx + wide, top), color["muted"],
           2 * SCALE, "curve")
    for slot, (name, lift) in enumerate(pane.chips.items()):
        note, accent = FOUND[name]
        y = top + deep - 54 - slot * 50 - lift
        d.rounded_rectangle(xy(cx - 70, y, cx + 70, y + 44), 6 * SCALE, color["window"], color[accent], SCALE)
        d.text(xy(cx, y + 14), name, color[accent], SMALL, anchor="mm")
        d.text(xy(cx, y + 31), note, color["text"], TINY, anchor="mm")
    d.ellipse(xy(cx - wide, top - 9, cx + wide, top + 9), outline=color["muted"], width=2 * SCALE)
    d.text(xy(cx, top + deep + 22), pane.caption, color["text"], SMALL, anchor="mm")


def theme_palette() -> Image.Image:
    """The theme's colors, and the steps between each and its background that smooth the text."""
    steps = []
    for ground in (color["window"], color["bar"]):
        back = ImageColor.getrgb(ground)
        for value in color.values():
            ink = ImageColor.getrgb(value)
            steps += [round(b + (f - b) * step / 5) for step in range(1, 6) for b, f in zip(back, ink, strict=True)]
    palette = Image.new("P", (1, 1))
    palette.putpalette(steps)
    return palette


def draw(task: str, pane: Pane) -> Image.Image:
    """The interface and a note on top, its terminal text, and the task at the bottom."""
    img = Image.new("RGB", (W * SCALE, H * SCALE), color["window"])
    d = ImageDraw.Draw(img)
    for top, bottom, edge in ((0, HEADER, HEADER), (H - FOOTER, H, H - FOOTER)):
        d.rectangle(xy(0, top, W, bottom), color["bar"])
        d.line(xy(0, edge, W, edge), color["line"], SCALE)
    d.text(xy(16, HEADER / 2), pane.name, color[pane.accent], HEAD, anchor="lm")
    d.text((16 * SCALE + HEAD.getlength(pane.name + " ") + 6 * SCALE, HEADER / 2 * SCALE), pane.note, color["text"], BODY,
           anchor="lm")
    d.text(xy(W / 2, H - FOOTER / 2), task, color["bright"], HEAD, anchor="mm")
    for row, (text, tone, prompt) in enumerate(pane.lines[-ROWS:]):
        draw_line(d, 16, HEADER + 10 + row * ROW, text, tone, prompt)
    if pane.bucket:
        draw_bucket(d, W - SIDE / 2, HEADER + 6, pane)
    return img


# --- the stories ------------------------------------------------------------------
class Film:
    def __init__(self, task: str):
        self.task = task
        self.frames: list[Image.Image] = []
        self.times: list[int] = []
        self.pane: Pane

    def shot(self, ms: int) -> None:
        self.frames.append(draw(self.task, self.pane))
        self.times.append(ms)

    def start(self, pane: Pane) -> None:
        self.pane = pane
        self.shot(900)

    def run(self, command: str, output: str = "", *, prompt: str = "$ ",
            at_once: int = 100) -> None:
        """Type `command`, then print `output`, `at_once` lines a frame."""
        pane = self.pane
        if pane.lines and pane.lines[-1][2] == 0:
            pane.lines.append(("", "text", 0))
        pane.lines.append((prompt, "bright", len(prompt)))
        for end in range(0, len(command) + 3, 3):
            pane.lines[-1] = (prompt + command[:end], "bright", len(prompt))
            self.shot(60)
        self.shot(250)
        lines = [part for line in output.expandtabs().splitlines()
                 for part in (textwrap.wrap(line, pane.cols, break_on_hyphens=False) if len(line) > pane.cols else [line])]
        for i in range(0, len(lines), at_once):
            pane.lines += [(line, "text", 0) for line in lines[i:i + at_once]]
            self.shot(60)

    def drop(self, *names: str) -> None:
        for lift in (70, 45, 20, 0, 6, 0):
            self.pane.chips.update(dict.fromkeys(names, lift))
            self.shot(50)

    def save(self, name: str) -> None:
        """Write name.gif, and name.png for readers who asked for less motion."""
        self.frames[-1].save(HERE / f"{name}.png", optimize=True)
        palette = theme_palette()
        frames = [f.quantize(palette=palette, dither=Image.Dither.NONE) for f in self.frames]
        path = HERE / f"{name}.gif"
        frames[0].save(path, save_all=True, append_images=frames[1:], duration=self.times, loop=0, optimize=True)
        print(f"{path.name}: {len(frames)} frames, {sum(self.times) / 1000:.1f} s, {path.stat().st_size / 1024:.0f} KB")


def browse() -> Film:
    film = Film("Browsing through your cloud infrastructure")
    film.start(Pane("AWS CLI", "bright", "1000+ service- and resource-specific commands", 96))
    for command, output in AWS_LISTS:
        film.run(command, output)
        film.shot(700)
    film.shot(2200)

    film.start(Pane("CloudFS", "orange", "commands coding agents and programmers already know", 96))
    for prompt, command, output in cloudfs(
            account.setup, "ls", "ll ec2/instances", "ls sqs", "ls s3", "cd lambda/functions", "ls",
            catalog=True, explorer=True, budget=200, service_apis="all"):
        film.run(command, output, prompt=prompt)
        film.shot(1100 if output else 200)
    film.shot(4000)
    return film


def bucket() -> Film:
    listing, tree = cloudfs(pilot_data, "ls -l s3/pilot-data", "tree -a s3/pilot-data")
    film = Film("What is in my S3 bucket?")
    aws = Pane("AWS CLI", "bright", "old versions and uploads each need their own command", 72, bucket=True)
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

    cfs = Pane("CloudFS", "orange", "old versions and uploads are directories in the bucket", 72, bucket=True)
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
        browse().save(f"demo-browse-{theme}")
        bucket().save(f"demo-bucket-{theme}")
