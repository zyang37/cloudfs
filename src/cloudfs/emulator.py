"""`--aws-emu`: the AWS Emulator running on this machine as the account a
session browses, with no profile.

A running emulator publishes how to reach it in `~/.aws/emulator/<port>/`
(its default port is 9297) and removes the files when it stops:

    config                 region, endpoint_url, ca_bundle (shared config format)
    ca.pem                 the certificate its HTTPS endpoint is signed with
    emulator_credentials   the keys it accepts (absent when started with --auth off)

`find()` reads them, and `Boto3Factory(emulator=...)` (aws.py) gives every
client that endpoint, that certificate and those keys explicitly. Nothing of
the session comes from the environment or `~/.aws/config` (AWS_PROFILE,
AWS_ACCESS_KEY_ID, AWS_ENDPOINT_URL, AWS_IGNORE_CONFIGURED_ENDPOINT_URLS),
so a session started with `--aws-emu` cannot send a request to AWS.

Calls: one GET of the emulator's health route when the session starts (not
an AWS call, so not on the guard's allowlist or in its count).
"""

from __future__ import annotations

import configparser
import os
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PORT = 9297
PORT_ENV = "EMULATOR_DATA_PORT"  # the emulator's own variable for its port
HEALTH_PATH = "/__admin/health"
START = "start one with `aws-emulator`"


class EmulatorError(Exception):
    """No emulator to browse: none running, several and none chosen, or one that does not answer."""


@dataclass(frozen=True)
class Emulator:
    port: int
    endpoint_url: str
    ca_bundle: str | None
    region: str
    access_key: str
    secret_key: str
    config_file: Path
    instance: str  # differs for every start of the emulator (its state is in memory)

    @property
    def name(self) -> str:
        """What the banner calls the account."""
        return f"AWS Emulator at {self.endpoint_url}"


def home() -> Path:
    """Where emulators publish their files: one folder per port."""
    return Path.home() / ".aws" / "emulator"


def running(root: Path | None = None) -> list[int]:
    """The ports of the emulators that published a config, lowest first."""
    root = root or home()
    if not root.is_dir():
        return []
    return sorted(int(d.name) for d in root.iterdir() if d.name.isdigit() and (d / "config").is_file())


def _port(ports: list[int]) -> int:
    """The emulator a session opens: $EMULATOR_DATA_PORT when set, the only
    one running, or the one on the default port."""
    chosen = os.environ.get(PORT_ENV)
    if chosen:
        if not chosen.isdigit() or int(chosen) not in ports:
            raise EmulatorError(f"no AWS Emulator is running on port {chosen} (${PORT_ENV}); {START}")
        return int(chosen)
    if not ports:
        raise EmulatorError(f"no AWS Emulator is running (nothing published under {home()}); {START}")
    if len(ports) == 1 or DEFAULT_PORT in ports:
        return ports[0] if len(ports) == 1 else DEFAULT_PORT
    listed = ", ".join(map(str, ports))
    raise EmulatorError(f"several AWS Emulators are running (ports {listed}); set {PORT_ENV} to the one to browse")


def _section(path: Path) -> dict[str, str]:
    """The [default] section of a shared config or credentials file."""
    parser = configparser.RawConfigParser()
    try:
        parser.read(path)
    except configparser.Error as exc:
        raise EmulatorError(f"cannot read {path}: {exc}") from exc
    return dict(parser["default"]) if parser.has_section("default") else {}


def find(root: Path | None = None) -> Emulator:
    """The running emulator, from the files it published. No request."""
    root = root or home()
    port = _port(running(root))
    folder = root / str(port)
    config = _section(folder / "config")
    if not config.get("endpoint_url"):
        raise EmulatorError(f"{folder / 'config'} names no endpoint_url; restart the emulator")
    # Started with --auth off, the emulator publishes no keys and accepts any.
    keys = _section(folder / "emulator_credentials") if (folder / "emulator_credentials").is_file() else {}
    return Emulator(
        port=port, endpoint_url=config["endpoint_url"].rstrip("/"), ca_bundle=config.get("ca_bundle") or None,
        region=config.get("region") or "us-east-1",
        access_key=keys.get("aws_access_key_id") or "emulator",
        secret_key=keys.get("aws_secret_access_key") or "emulator",
        config_file=folder / "config", instance=str((folder / "config").stat().st_mtime_ns))


def check(emu: Emulator, timeout: float = 3.0) -> None:
    """Raise unless the emulator answers its health route. Files left behind
    by an emulator that was killed look like a running one until asked."""
    url = emu.endpoint_url + HEALTH_PATH
    try:
        context = ssl.create_default_context(cafile=emu.ca_bundle) if url.startswith("https") else None
        with urllib.request.urlopen(url, timeout=timeout, context=context) as resp:  # noqa: S310 - the emulator's URL
            if resp.status == 200:
                return
            reason = f"HTTP {resp.status}"
    except (OSError, ssl.SSLError, urllib.error.URLError, ValueError) as exc:
        reason = str(getattr(exc, "reason", exc))
    raise EmulatorError(f"the AWS Emulator at {emu.endpoint_url} does not answer ({reason}); {START}")


def index_path(emu: Emulator, cache: Path) -> Path:
    """The metadata index of this start of the emulator, in `cache`. An
    emulator starts empty, so the index of an earlier start is removed
    instead of being shown as what the new one holds."""
    path = cache / f"aws-emu-{emu.port}-{emu.instance}.sqlite"
    if cache.is_dir():
        for old in cache.glob(f"aws-emu-{emu.port}-*.sqlite*"):
            if not old.name.startswith(path.name):  # keeps this one's -wal and -shm
                old.unlink(missing_ok=True)
    return path
