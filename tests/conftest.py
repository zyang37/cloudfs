import functools
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
PERF = Path(__file__).parent / "perf"

# Typer renders help and usage errors as if on a terminal, with ANSI styles,
# when GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS is set, whatever CliRunner's
# color=False says. The styles split option names, so tests that look for
# "--write" in help text pass locally and fail in CI. Typer reads this at
# import, so it is set here, before any test module imports cloudfs.cli.
os.environ["_TYPER_FORCE_DISABLE_TERMINAL"] = "1"


@pytest.fixture(autouse=True)
def _own_cache(tmp_path, monkeypatch):
    """Every test gets a cache directory of its own, so nothing reads or
    leaves anything under the real ~/.cache/cloudfs (the default index, the
    type schemas write mode caches, a shell's action-state directory)."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))

def pytest_addoption(parser):
    parser.addoption("--online", action="store_true", help="Include read-only AWS registry checks")
    parser.addoption("--update-golden", action="store_true", help="Save what the regression cases print as the expected output")
    parser.addoption("--perf", action="store_true", help="Run the performance tests")
    parser.addoption("--update-baseline", action="store_true", help="Save what the performance tests measure as the baseline")


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--perf"):
        skipped = pytest.mark.skip(reason="requires --perf")
        for item in items:
            if PERF in item.path.parents:
                item.add_marker(skipped)
    if config.getoption("--online"):
        return
    offline = pytest.mark.skip(reason="requires --online and AWS registry access")
    for item in items:
        if item.get_closest_marker("online"):
            item.add_marker(offline)


@pytest.fixture
def update_golden(request):
    return request.config.getoption("--update-golden")


@pytest.fixture(scope="session")
def registry_schema():
    import boto3

    from cloudfs.registry import document
    from cloudfs.write.schema import Schema

    client = boto3.client("cloudformation")

    @functools.cache
    def fetch(type_name):
        response = client.describe_type(Type="RESOURCE", TypeName=type_name)
        return Schema(document(type_name, response["Schema"]), f"DescribeType in {client.meta.region_name}")

    return fetch


@pytest.fixture
def fixture_exec(tmp_path):
    """Run the public CLI in a separate process with only its AWS transport replaced."""
    root = Path(__file__).resolve().parents[1]

    def run(*args):
        source = f"""
from cloudfs import cli
from support.fixture_client import FixtureClientFactory

def transport(guard, **kwargs):
    return FixtureClientFactory({str(root / "tests" / "fixtures" / "browsing.json")!r}, on_call=guard.check)

cli.Boto3Factory = transport
cli.app()
"""
        return subprocess.run(
            [sys.executable, "-c", source, "exec", "--region", "us-east-1", "--service-apis", "off", *args],
            env={**os.environ, "NO_COLOR": "1", "TERM": "dumb", "PYTHONPATH": os.pathsep.join((str(root / "src"), str(root / "tests")))},
            capture_output=True, text=True, timeout=30, cwd=tmp_path,
        )

    return run
