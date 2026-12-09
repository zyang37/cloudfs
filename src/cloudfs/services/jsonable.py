"""API responses as JSON documents: datetimes as text, ResponseMetadata dropped."""

from __future__ import annotations

import datetime as dt
from typing import Any


def iso(value: Any) -> str | None:
    """A datetime as "2026-11-04T02:23:00Z" (UTC, to the second; a naive one
    is taken as UTC); None stays None; anything else as text."""
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def jsonable(value: Any) -> Any:
    """A response (or part of one) as JSON: datetimes in ISO 8601 as the API
    gives them (offset and all), ResponseMetadata left out."""
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items() if k != "ResponseMetadata"}
    if isinstance(value, list):
        return [jsonable(v) for v in value]
    if isinstance(value, dt.datetime):
        return value.isoformat()
    return value
