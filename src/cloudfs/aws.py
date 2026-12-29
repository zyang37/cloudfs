"""AWS access: one boto3 session per CloudFS session, clients created lazily per
(service, region) and reused, every client guarded by the read-only allowlist.
The session is a profile's, or the local AWS Emulator's (`--aws-emu`: emulator.py)."""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from botocore.config import Config

from .guard import Guard

# Cloud Control shares its request limit across regions. Cap concurrent calls
# across the session so discovery can make progress without excessive throttling.
CLOUD_CONTROL_IN_FLIGHT = 4


def client_config(parallel: int = 1) -> Config:
    """Settings for every client of a session that runs up to `parallel` calls
    at once. botocore keeps 10 connections per client by default; more calls
    in flight than that would queue for a connection. With calls in parallel,
    adaptive retries add client-side rate limiting once AWS throttles (Cloud
    Control ListResources and CloudFormation DescribeType are rate-limited);
    one call at a time keeps the standard mode it always had."""
    return Config(
        retries={"max_attempts": 3, "mode": "adaptive" if parallel > 1 else "standard"},
        max_pool_connections=max(10, parallel),
        connect_timeout=5,
        read_timeout=20,
        user_agent_extra="cloudfs/0.1",
    )


class ClientFactory(Protocol):
    def client(self, service: str, region: str) -> Any: ...


class Boto3Factory:
    """Real clients from a boto3 session (profile), each with the guard attached.

    With `emulator` (emulator.Emulator) the clients are the local AWS
    Emulator's instead of a profile's: its endpoint, certificate and keys are
    given to each one explicitly, the session reads the emulator's own config
    file and no profile, and every request is addressed to the emulator
    before it is signed (`_to_emulator`). Nothing in the environment or
    ~/.aws (AWS_PROFILE, key variables, endpoint settings) can send a call
    to AWS."""

    def __init__(self, guard: Guard, profile: str | None = None, parallel: int = 1,
                 emulator: Any = None):
        import boto3

        self.guard = guard
        self.emulator = emulator
        self.config = client_config(parallel)
        self._extra: dict[str, Any] = {}  # what every client is made with, beyond its service and region
        if emulator is None:
            self.session = boto3.Session(profile_name=profile)
        else:
            if profile:
                raise ValueError("an emulator session has no profile")
            import botocore.session

            core = botocore.session.Session(profile="default")  # named, so AWS_PROFILE is not read
            core.set_config_variable("config_file", str(emulator.config_file))
            core.set_credentials(emulator.access_key, emulator.secret_key)
            self.session = boto3.Session(botocore_session=core)
            self.config = self.config.merge(Config(s3={"addressing_style": "path"}))  # no <bucket>.<host>
            self._extra = {"endpoint_url": emulator.endpoint_url, "verify": emulator.ca_bundle or True}
            self._address = urlsplit(emulator.endpoint_url)[:2]  # scheme, host:port
        self.profile = self.session.profile_name if emulator is None else None
        self._lock = threading.Lock()  # a boto3 Session is not thread-safe; its clients are

    def client(self, service: str, region: str) -> Any:
        with self._lock:
            c = self.session.client(service, region_name=region, config=self.config, **self._extra)
        if self.emulator is not None:
            c.meta.events.register("before-sign", self._to_emulator)
        self.guard.attach(c, service, region)
        return c


    def _to_emulator(self, request: Any, **_: Any) -> None:
        """Address `request` to the emulator, whatever host the SDK worked
        out. The SDK puts a label before the host for some operations
        (S3 Control: <account>.<host>; IoT SiteWise: api.<host>), a name no
        local address answers to, so those calls would never arrive."""
        parts = urlsplit(request.url)
        if tuple(parts[:2]) != tuple(self._address):
            request.url = urlunsplit((*self._address, *parts[2:]))


def _own(name: str) -> bool:
    """A name a client wrapper never forwards: its `_client`, which reaches
    __getattr__ only when the instance has none (asking the client for it
    would recurse), and dunder names (copy and pickle probe for them)."""
    return name == "_client" or (name.startswith("__") and name.endswith("__"))


class _Limited:
    """A client whose calls at most `sem` threads make at once; the rest wait
    (the guard is attached to the client underneath)."""

    def __init__(self, client: Any, sem: threading.BoundedSemaphore):
        self._client, self._sem = client, sem

    def __getattr__(self, name: str) -> Any:
        if _own(name):   # missing from an instance made without __init__ (copy.copy, pickle)
            raise AttributeError(name)
        attr = getattr(self._client, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            with self._sem:
                return attr(*args, **kwargs)

        return call


class AwsSession:
    """Lazily created, reused clients; the account the session browses.
    Cloud Control clients share one in-flight limit (CLOUD_CONTROL_IN_FLIGHT)."""

    def __init__(self, factory: ClientFactory, guard: Guard, profile: str | None = None,
                 home_region: str = "us-east-1"):
        self.factory = factory
        self.guard = guard
        self.profile = profile
        self.home_region = home_region  # region for global calls (sts)
        self._clients: dict[tuple[str, str], Any] = {}
        self._lock = threading.Lock()
        self._making: dict[tuple[str, str], threading.Lock] = {}
        self._identity: dict | None = None
        self._account_lock = threading.Lock()
        self._cloudcontrol = threading.BoundedSemaphore(CLOUD_CONTROL_IN_FLIGHT)  # per account: one cap

    @property
    def emulated(self) -> bool:
        """Whether this is the local AWS Emulator and not an AWS account (--aws-emu)."""
        return getattr(self.factory, "emulator", None) is not None

    def client(self, service: str, region: str) -> Any:
        """One client per (service, region), made once even when several
        threads ask at the same time; asking for another one does not wait."""
        key = (service, region)
        c = self._clients.get(key)
        if c is not None:
            return c
        with self._lock:
            making = self._making.setdefault(key, threading.Lock())
        with making:
            c = self._clients.get(key)
            if c is None:
                c = self.factory.client(service, region)
                if service == "cloudcontrol":
                    c = _Limited(c, self._cloudcontrol)
                self._clients[key] = c
            return c

    def _caller_identity(self) -> dict:
        with self._account_lock:
            if self._identity is None:
                self._identity = self.client("sts", self.home_region).get_caller_identity()
            return self._identity

    def account(self) -> str:
        return self._caller_identity()["Account"]

    def cache_identity(self) -> str:
        """Key persistent data by the verified principal, across sessions of the same role."""
        identity = self._caller_identity()
        account, arn, principal = (identity[field] for field in ("Account", "Arn", "UserId"))
        if not all((account, arn, principal)):
            raise ValueError("Incomplete STS caller identity")
        if ":assumed-role/" in arn:
            # STS appends the session name to both the role ARN and the unique role ID.
            arn = arn.rsplit("/", 1)[0]
            principal = principal.split(":", 1)[0]
        return hashlib.sha256(json.dumps([account, arn, principal]).encode()).hexdigest()
