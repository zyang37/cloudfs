"""--aws-emu: a session on the local AWS Emulator (cloudfs/emulator.py, aws.Boto3Factory).
No AWS and no emulator: a stub HTTP server on this machine stands in for one."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fakes import make_shell
from typer.testing import CliRunner

from cloudfs import emulator
from cloudfs.aws import AwsSession, Boto3Factory
from cloudfs.cli import app, default_index_path
from cloudfs.guard import Guard
from cloudfs.write.schema import load

KEY, SECRET = "EMULATOR0123456789AB", "0" * 40
IDENTITY = ("<GetCallerIdentityResponse xmlns='https://sts.amazonaws.com/doc/2011-06-15/'><GetCallerIdentityResult>"
            "<Arn>arn:aws:iam::000000000000:root</Arn><UserId>000000000000</UserId><Account>000000000000</Account>"
            "</GetCallerIdentityResult></GetCallerIdentityResponse>")
ACCESS_POINTS = ("<ListAccessPointsResult xmlns='http://awss3control.amazonaws.com/doc/2018-08-20/'>"
                 "<AccessPointList/></ListAccessPointsResult>")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home directory no emulator has published in, and none chosen by its port."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(emulator.PORT_ENV, raising=False)
    return tmp_path


def publish(home, port=emulator.DEFAULT_PORT, *, url=None, keys=True, region="us-east-1"):
    """What a running emulator writes under ~/.aws/emulator/<port>/."""
    folder = home / ".aws" / "emulator" / str(port)
    folder.mkdir(parents=True)
    url = url or f"https://127.0.0.1:{port}"
    ca = ""
    if url.startswith("https"):
        (folder / "ca.pem").write_text("")
        ca = f"ca_bundle = {folder / 'ca.pem'}\n"
    (folder / "config").write_text(
        f"[default]\nregion = {region}\nendpoint_url = {url}\n{ca}s3 =\n  signature_version = s3v4\n")
    if keys:
        (folder / "emulator_credentials").write_text(
            f"[default]\naws_access_key_id = {KEY}\naws_secret_access_key = {SECRET}\n")
    return folder


@pytest.fixture
def stub(home):
    """A server that answers as the emulator would, published in `home`;
    `stub.seen`: (method, path, Host, Authorization) of every request."""
    seen: list[tuple[str, str, str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.command, self.path, self.headers.get("Host", ""), self.headers.get("Authorization", "")))
            body = ("ok" if self.path == emulator.HEALTH_PATH
                    else ACCESS_POINTS if "accesspoint" in self.path else IDENTITY).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = answer

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.seen = seen
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    publish(home, url=server.url)
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def an_aws_setup_of_ones_own(monkeypatch, tmp_path):
    """The environment of someone who also works on a real account: none of it may reach the session."""
    for name, value in (("AWS_PROFILE", "no-such-profile"), ("AWS_ACCESS_KEY_ID", "AKIAREALREALREALREAL"),
                        ("AWS_SECRET_ACCESS_KEY", "real"), ("AWS_SESSION_TOKEN", "real-token"),
                        ("AWS_ENDPOINT_URL", "https://example.invalid"), ("AWS_ENDPOINT_URL_STS", "https://example.invalid"),
                        ("AWS_IGNORE_CONFIGURED_ENDPOINT_URLS", "true"), ("AWS_CONFIG_FILE", str(tmp_path / "none")),
                        ("AWS_DEFAULT_REGION", "eu-west-1")):
        monkeypatch.setenv(name, value)


# --- finding the emulator -------------------------------------------------
def test_find_reads_what_the_emulator_published(home):
    folder = publish(home, region="us-west-2")
    emu = emulator.find()
    assert (emu.port, emu.endpoint_url, emu.region) == (9297, "https://127.0.0.1:9297", "us-west-2")
    assert (emu.access_key, emu.secret_key, emu.ca_bundle) == (KEY, SECRET, str(folder / "ca.pem"))
    assert emu.config_file == folder / "config" and emu.name == "AWS Emulator at https://127.0.0.1:9297"


def test_an_emulator_started_without_authentication_publishes_no_keys(home):
    publish(home, keys=False)
    emu = emulator.find()
    assert emu.access_key and emu.secret_key  # placeholders to sign with: it accepts any


def test_no_emulator_running_says_how_to_start_one(home):
    with pytest.raises(emulator.EmulatorError, match="no AWS Emulator is running .*start one with `aws-emulator`"):
        emulator.find()
    (home / ".aws" / "emulator" / "9297").mkdir(parents=True)  # a stopped one removed its files, not its folder
    assert emulator.running() == []


def test_which_of_several_emulators_is_browsed(home, monkeypatch):
    publish(home, 4000)
    assert emulator.find().port == 4000                       # the only one
    publish(home, 5000)
    with pytest.raises(emulator.EmulatorError, match=r"several .*ports 4000, 5000.*EMULATOR_DATA_PORT"):
        emulator.find()
    publish(home)
    assert emulator.find().port == 9297                       # the one on the default port
    monkeypatch.setenv(emulator.PORT_ENV, "5000")
    assert emulator.find().port == 5000                       # the one asked for
    monkeypatch.setenv(emulator.PORT_ENV, "6000")
    with pytest.raises(emulator.EmulatorError, match="no AWS Emulator is running on port 6000"):
        emulator.find()


def test_check_tells_a_running_emulator_from_files_left_behind(home, stub):
    emulator.check(emulator.find())
    assert stub.seen == [("GET", emulator.HEALTH_PATH, stub.url.removeprefix("http://"), "")]
    stub.shutdown()
    stub.server_close()
    with pytest.raises(emulator.EmulatorError, match="does not answer"):
        emulator.check(emulator.find(), timeout=1)


# --- the clients ----------------------------------------------------------
def test_every_request_goes_to_the_emulator_whatever_the_environment_says(stub, an_aws_setup_of_ones_own):
    guard = Guard(allowlist=frozenset({("sts", "GetCallerIdentity"), ("s3control", "ListAccessPoints")}))
    factory = Boto3Factory(guard, emulator=emulator.find())
    aws = AwsSession(factory, guard)
    assert aws.emulated and aws.account() == "000000000000"
    # S3 Control's endpoint rules put the account id before the host: a name no local address answers to.
    assert aws.client("s3control", "us-west-2").list_access_points(AccountId="000000000000")["AccessPointList"] == []
    host = stub.url.removeprefix("http://")
    assert [(method, path.split("?")[0], at) for method, path, at, _ in stub.seen] == [
        ("POST", "/", host), ("GET", "/v20180820/accesspoint", host)]
    assert all(f"Credential={KEY}/" in auth for *_, auth in stub.seen)  # signed with the emulator's keys


def test_a_profile_session_is_made_as_before():
    assert not AwsSession(make_shell()[1], Guard()).emulated
    with pytest.raises(ValueError, match="no profile"):
        Boto3Factory(Guard(), profile="dev", emulator=object())


# --- the index and the schemas --------------------------------------------
def test_each_start_of_the_emulator_has_an_index_of_its_own(home, tmp_path):
    publish(home)
    cache = tmp_path / "xdg-cache" / "cloudfs"  # conftest: every test's own cache
    first = default_index_path(None, emulator.find())
    assert first.parent == cache and first.name == f"aws-emu-9297-{emulator.find().instance}.sqlite"
    cache.mkdir(parents=True)
    for name in (first.name, first.name + "-wal", "aws-emu-9297-1.sqlite", "aws-emu-9297-1.sqlite.lock",
                 "aws-emu-4000-1.sqlite", "default.sqlite"):
        (cache / name).write_text("")
    assert default_index_path(None, emulator.find()) == first
    # An emulator starts empty: what an earlier start held is not shown as this one's.
    assert sorted(p.name for p in cache.iterdir()) == sorted(
        [first.name, first.name + "-wal", "aws-emu-4000-1.sqlite", "default.sqlite"])


def test_write_schema_uses_emulator_response_and_leaves_live_cache_alone(tmp_path):
    sh, f, _ = make_shell()
    f.emulator = object()
    raw = {"typeName": "AWS::SQS::Queue", "properties": {}}
    f.on("cloudformation", "DescribeType", lambda r, p: {"Schema": json.dumps(raw)})
    s = load(sh.ctx, "us-east-1", raw["typeName"], cache=tmp_path)
    assert s.raw == raw and not s.has("create")
    assert not list(tmp_path.iterdir())


# --- the command line -----------------------------------------------------
def test_the_shell_banner_names_the_emulator(stub, an_aws_setup_of_ones_own):
    r = CliRunner().invoke(app, ["shell", "--aws-emu", "--prefetch", "off"], input="exit\n")
    assert r.exit_code == 0, r.exception
    assert r.stdout.splitlines()[0] == (
        f"cloudfs: AWS Emulator at {stub.url}, account 000000000000, home /eu-west-1. "
        "Read-only. Type help for commands."
    )


def test_the_cli_opens_a_session_on_the_emulator_without_a_profile(stub, an_aws_setup_of_ones_own, tmp_path):
    run = CliRunner().invoke
    r = run(app, ["exec", "--aws-emu", "pwd"])
    assert r.exit_code == 0, r.output
    startup, pwd = map(json.loads, r.stdout.splitlines())
    session = startup["output"]["session_id"]
    assert startup["output"]["account"] == "000000000000"
    assert pwd["output"]["path"] == "/eu-west-1"
    assert [path for _, path, _, _ in stub.seen] == [emulator.HEALTH_PATH, "/"]
    assert run(app, ["exec", "--aws-emu", "--session", session, "cd /"]).exit_code == 0
    resumed = run(app, ["exec", "--aws-emu", "--session", session, "--text", "pwd"])
    assert resumed.exit_code == 0 and resumed.stdout.strip() == "/"
    for unknown in ("last", str(tmp_path / "s.json"), "00000000-0000-4000-8000-000000000000"):
        bad = run(app, ["exec", "--aws-emu", "--session", unknown, "pwd"])
        assert bad.exit_code == 2 and "Unknown session ID" in bad.output


def test_the_cli_offers_it_everywhere_and_rejects_a_profile(home):
    for command in ("shell", "exec", "serve"):
        r = CliRunner().invoke(app, [command, "--help"], color=False, terminal_width=200, env={"COLUMNS": "200"})
        assert r.exit_code == 0 and "--aws-emu" in r.output, command
    r = CliRunner().invoke(app, ["exec", "--aws-emu", "--profile", "dev", "ls"])
    assert r.exit_code == 2 and "--aws-emu cannot be combined with --profile" in r.output
    r = CliRunner().invoke(app, ["exec", "--aws-emu", "ls"])
    assert r.exit_code == 2 and "no AWS Emulator is running" in r.output
