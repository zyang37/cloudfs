"""Retrieve CloudFormation resource schemas for a session's native reads and writes."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .index import cache_root
from .model import NodeError

CACHE_TTL = 24 * 3600.0


@dataclass
class RetrievedSchema:
    raw: dict
    source: str
    expires_at: float


class NoSchema(NodeError):
    """The registry did not supply a usable schema for the resource type."""


def cache_dir() -> Path:
    return cache_root() / "type-schemas"


def document(type_name: str, text: str) -> dict:
    """Decode a registry response and verify it belongs to the requested type."""
    raw = json.loads(text)
    if not isinstance(raw, dict) or raw.get("typeName") != type_name:
        raise ValueError(f"DescribeType returned an invalid schema for {type_name}")
    return raw


def fetch(ctx, region: str, type_name: str) -> tuple[dict, str]:
    """Fetch from the session endpoint, subject to its guard and request budget."""
    response = ctx.call("cloudformation", region, "describe_type", Type="RESOURCE", TypeName=type_name)
    return document(type_name, response["Schema"]), f"DescribeType in {region}"


def load(ctx, region: str, type_name: str, *, cache: Path | None = None) -> RetrievedSchema:
    """Load the endpoint's schema. Only regular AWS sessions share the regional disk cache."""
    factory = getattr(ctx.aws, "factory", None)
    isolated = ctx.aws.emulated or getattr(factory, "isolate_schema_cache", False)
    path = None
    if not isolated:
        directory = cache if cache is not None else cache_dir()
        if ctx.cache_namespace is not None:
            directory = directory / ctx.cache_namespace
        path = directory / region / (type_name.replace("::", "-") + ".json")
        try:
            expires_at = path.stat().st_mtime + CACHE_TTL
            if time.time() < expires_at:
                return RetrievedSchema(document(type_name, path.read_text()), f"DescribeType in {region} (cached)", expires_at)
        except (OSError, ValueError, TypeError):
            pass

    try:
        raw, source = fetch(ctx, region, type_name)
    except (NodeError, KeyError, TypeError, ValueError) as exc:
        if ctx.aws.emulated:
            raise NoSchema(f"no schema for {type_name} from the emulator: {exc}") from exc
        code = getattr(exc, "code", None)
        if code == "TypeNotFoundException":
            raise NoSchema(f"{type_name} is not a type Cloud Control offers in {region}") from exc
        reason = code or type(exc).__name__
        raise NoSchema(f"no schema for {type_name}: the region's own could not be read ({reason})") from exc

    if path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(raw))
            tmp.replace(path)
        except OSError:
            pass
    return RetrievedSchema(raw, source, time.time() + CACHE_TTL)
