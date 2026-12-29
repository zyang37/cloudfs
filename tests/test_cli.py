"""The public startup options, including options the parser accepts but help could hide."""

import json
import resource

import pytest
from typer.main import get_command
from typer.testing import CliRunner

from cloudfs.cli import app


@pytest.mark.parametrize(("command", "specific"), [
    ("exec", {"--text", "--session"}),
    ("shell", {"--json", "--prefetch", "--prefetch-rate"}),
    ("serve", {"--json", "--prefetch", "--prefetch-rate", "--session", "--socket"}),
])
def test_public_options(command, specific):
    common = {"--profile", "--region", "--aws-emu", "--service-apis", "--ttl", "--budget",
              "--debug", "--write", "--action-state"}
    parser = get_command(app).commands[command]
    options = {name for param in parser.params for name in param.opts if name.startswith("--")}
    assert options == common | specific

    help_result = CliRunner().invoke(app, [command, "--help"], color=False, terminal_width=200)
    assert help_result.exit_code == 0
    for option in options | {"--help"}:
        assert option in help_result.stdout


@pytest.mark.parametrize(("env", "args", "expected"), [
    ({}, [], "default"),
    ({"AWS_PROFILE": "dev"}, [], "dev"),
    ({"AWS_DEFAULT_PROFILE": "legacy", "AWS_PROFILE": "dev"}, [], "legacy"),
    ({"AWS_DEFAULT_PROFILE": "legacy", "AWS_PROFILE": "dev"}, ["--profile", "audit"], "audit"),
])
def test_shell_banner_shows_the_selected_profile(env, args, expected, tmp_path, monkeypatch):
    from fakes import ACCOUNT, FakeFactory

    from cloudfs.aws import Boto3Factory

    config = tmp_path / "config"
    config.write_text("[profile dev]\n[profile legacy]\n[profile audit]\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(Boto3Factory, "client", lambda self, service, region: FakeFactory(self.guard).client(service, region))

    result = CliRunner().invoke(app, ["shell", "--region", "us-east-1", "--prefetch", "off", *args], input="exit\n")

    assert result.exit_code == 0, result.exception
    assert result.stdout.splitlines()[0] == (
        f"cloudfs: account {ACCOUNT} ({expected}), home /us-east-1. Read-only. Type help for commands."
    )


@pytest.mark.parametrize("command", ["shell", "serve"])
@pytest.mark.parametrize("policy", [None, "near", "learned", "off", "heat"])
def test_prefetch_selection(command, policy, tmp_path, monkeypatch):
    from fakes import FakeFactory

    from cloudfs import cli
    from cloudfs.serve import Server

    monkeypatch.setattr(cli, "default_index_path", lambda *_: ":memory:")
    monkeypatch.setattr(cli, "Boto3Factory", lambda guard, **kwargs: FakeFactory(guard))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    observed = []

    def check(sh):
        observed.append((sh.lookahead.policy, sh.lookahead.enabled))

    def serve(server, open_shell, greeting):
        with open_shell() as sh:
            check(sh)

    monkeypatch.setattr(cli, "repl", check)
    monkeypatch.setattr(Server, "run", serve)
    args = [command, "--region", "us-east-1", "--prefetch-rate", "0"]
    if command == "serve":
        monkeypatch.chdir(tmp_path)
        args.extend(["--socket", "cfs.sock"])
    if policy is not None:
        args.extend(["--prefetch", policy])
    result = CliRunner().invoke(app, args)
    if policy == "heat":  # the old name: rejected like any value --prefetch does not take
        assert result.exit_code == 2
        assert "near" in result.output and "learned" in result.output and "off" in result.output
        assert not observed
    else:
        assert result.exit_code == 0, result.exception
        assert observed == [(policy or "near", False)]


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_exec_stops_on_startup_error(monkeypatch, tmp_path, text):
    from botocore.exceptions import NoCredentialsError
    from fakes import FakeFactory

    from cloudfs import cli

    def missing_credentials(region, params):
        raise NoCredentialsError()

    def factory(guard, **kwargs):
        fake = FakeFactory(guard)
        fake.on("sts", "GetCallerIdentity", missing_credentials)
        return fake

    monkeypatch.setattr(cli, "Boto3Factory", factory)
    args = ["exec", "--region", "us-east-1"]
    if text:
        args.append("--text")
    result = CliRunner().invoke(app, [*args, "pwd", "help"])

    assert result.exit_code == 2
    assert not (tmp_path / "xdg-cache/cloudfs/identities").exists()
    message = ("cannot identify the account: Unable to locate credentials (sign in with `aws login` or "
               "`aws configure`, choose a profile with --profile NAME, or use --aws-emu)")
    if text:
        assert result.stdout.strip() == f"cloudfs: {message}"
    else:
        startup = json.loads(result.stdout)
        assert startup["command"] == "startup" and startup["ok"] is False
        assert startup["error"] == message


def test_exec_cache_follows_aws_identity_across_profile_switches(monkeypatch, tmp_path):
    import os

    from fakes import FakeFactory

    from cloudfs import cli

    profiles = {
        "dev": ("111111111111", "reader", "first"),
        "dev-alias": ("111111111111", "reader", "renewed"),
        "prod": ("222222222222", "reader", "first"),
        "audit": ("111111111111", "auditor", "first"),
    }

    config = tmp_path / "config"
    config.write_text("".join(f"[profile {name}]\nregion=us-east-1\n" for name in profiles))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))

    def factory(guard, profile, **kwargs):
        selected = profile or os.environ["AWS_PROFILE"]
        account, role, session = profiles[selected]
        fake = FakeFactory(guard)
        fake.on("sts", "GetCallerIdentity", lambda r, p: {
            "Account": account, "Arn": f"arn:aws:sts::{account}:assumed-role/{role}/{session}",
            "UserId": f"{role}:{session}",
        })
        fake.on("sqs", "ListQueues", lambda r, p: {
            "QueueUrls": [f"https://sqs.{r}.amazonaws.com/{account}/{selected}"],
        })
        return fake

    monkeypatch.setattr(cli, "Boto3Factory", factory)

    def invoke(*args):
        return CliRunner().invoke(app, ["exec", "--region", "us-east-1", "--ttl", "3600",
                                        "--service-apis", "off", *args, "ls sqs"])

    def listing(*args):
        result = invoke(*args)
        assert result.exit_code == 0, result.output
        startup, output = map(json.loads, result.stdout.splitlines())
        names = [entry["name"] for entry in output["output"]["entries"]]
        return startup["output"]["session_id"], names

    monkeypatch.setenv("AWS_PROFILE", "dev")
    session_id, queues = listing()
    assert queues == ["dev"]
    monkeypatch.setenv("AWS_PROFILE", "prod")
    assert listing()[1] == ["prod"]
    assert listing("--profile", "audit")[1] == ["audit"]
    assert listing("--profile", "dev-alias")[1] == ["dev"]

    wrong_identity = invoke("--session", session_id)
    assert wrong_identity.exit_code == 2
    assert "current AWS identity" in json.loads(wrong_identity.stdout)["error"]


def test_the_package_installs_the_command_as_cfs_only():
    from importlib.metadata import distribution
    scripts = {ep.name: ep.value for ep in distribution("cloudfs-cli").entry_points if ep.group == "console_scripts"}
    assert scripts == {"cfs": "cloudfs.cli:main"}


@pytest.mark.parametrize(("soft", "hard", "target"), [
    (256, 131_072, 65_536),
    (256, 4096, 4096),
    (256, resource.RLIM_INFINITY, 65_536),
    (4096, 4096, None),
    (131_072, 131_072, None),
    (resource.RLIM_INFINITY, resource.RLIM_INFINITY, None),
])
def test_cfs_raises_a_low_soft_limit_before_starting_app(monkeypatch, soft, hard, target):
    from cloudfs import cli

    def get_limit(kind):
        assert kind == resource.RLIMIT_NOFILE
        return soft, hard

    changes = []

    def set_limit(kind, limits):
        assert kind == resource.RLIMIT_NOFILE
        changes.append(limits)

    def run_app():
        assert changes == ([(target, hard)] if target is not None else [])

    monkeypatch.setattr(resource, "getrlimit", get_limit)
    monkeypatch.setattr(resource, "setrlimit", set_limit)
    monkeypatch.setattr(cli, "app", run_app)
    cli.main()


@pytest.mark.parametrize("error", [OSError, ValueError])
def test_cfs_starts_when_the_os_rejects_the_limit_change(monkeypatch, error):
    from cloudfs import cli

    def reject(kind, limits):
        raise error("cannot raise the limit")

    started = []
    monkeypatch.setattr(resource, "getrlimit", lambda _: (256, 65_536))
    monkeypatch.setattr(resource, "setrlimit", reject)
    monkeypatch.setattr(cli, "app", lambda: started.append(True))
    cli.main()
    assert started == [True]


def test_the_package_brings_awscrt_for_aws_login_credentials():
    # botocore reads credentials from `aws login` only with awscrt; without it every session
    # fails at startup with "Missing Dependency ... pip install botocore[crt]".
    from importlib.metadata import requires
    from importlib.util import find_spec
    assert any(r.replace(" ", "").startswith("boto3[crt]") for r in requires("cloudfs-cli"))
    assert find_spec("awscrt") is not None


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_exec_says_a_profile_that_is_not_configured_instead_of_a_traceback(monkeypatch, tmp_path, text):
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    args = ["exec", "--region", "us-east-1", "--profile", "nope", *(["--text"] if text else []), "pwd"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2
    error = result.stdout.strip() if text else json.loads(result.stdout)["error"]
    assert "The config profile (nope) could not be found" in error
    assert "check --profile or AWS_PROFILE" in error


def test_credential_hints_say_what_to_do_and_only_for_credential_failures():
    from botocore.exceptions import EndpointConnectionError, NoCredentialsError, ProfileNotFound, TokenRetrievalError

    from cloudfs.errors import SIGN_IN, SIGN_IN_AGAIN, credential_hint, identify_error

    assert credential_hint(NoCredentialsError()) == SIGN_IN
    assert credential_hint(TokenRetrievalError(provider="sso", error_msg="x")) == SIGN_IN_AGAIN
    assert credential_hint(Exception("Your session has expired or credentials have changed. "
                                     "Please reauthenticate using 'aws login'.")) == SIGN_IN_AGAIN
    assert "--profile" in credential_hint(ProfileNotFound(profile="nope"))
    assert credential_hint(EndpointConnectionError(endpoint_url="https://sts")) is None   # not about credentials
    assert identify_error(ValueError("boom")) == "cannot identify the account: boom"


def test_version_prints_the_package_version_and_runs_nothing(monkeypatch):
    from cloudfs import __version__, cli

    monkeypatch.setattr(cli, "build", lambda *a, **k: pytest.fail("--version starts no session"))
    result = CliRunner().invoke(app, ["--version"])
    assert result.exit_code == 0 and result.stdout == f"cloudfs {__version__}\n"


def test_the_shell_keeps_its_history_between_sessions_in_the_state_directory(tmp_path):
    readline = pytest.importorskip("readline")
    from cloudfs import cli

    readline.clear_history()
    try:
        path = cli.load_history(readline)       # the first session: nothing saved yet
        assert path == tmp_path / "state" / "cloudfs" / "history" and readline.get_current_history_length() == 0
        readline.add_history("ls ec2")
        readline.add_history("cd sqs/orders")
        cli.save_history(readline, path)
        assert path.stat().st_mode & 0o777 == 0o600   # commands name accounts and resources

        readline.clear_history()                     # the next session
        assert cli.load_history(readline) == path
        items = [readline.get_history_item(i) for i in range(1, readline.get_current_history_length() + 1)]
        assert items == ["ls ec2", "cd sqs/orders"]
        assert readline.get_history_length() == cli.HISTORY_LENGTH
    finally:
        readline.clear_history()


def test_history_that_cannot_be_kept_does_not_stop_the_shell(tmp_path, monkeypatch):
    from cloudfs import cli

    class Readline:
        def read_history_file(self, path):
            raise OSError("unreadable")

        def write_history_file(self, path):
            raise OSError("read-only")

        def set_history_length(self, n):
            pass

    (tmp_path / "state" / "cloudfs").mkdir(parents=True)
    (tmp_path / "state" / "cloudfs" / "history").write_text("x")
    assert cli.load_history(Readline()) is None
    cli.save_history(Readline(), tmp_path / "state" / "cloudfs" / "history")   # no exception
    cli.save_history(Readline(), None)
