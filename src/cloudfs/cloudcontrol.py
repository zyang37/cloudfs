"""The one generic backend: Cloud Control list/get plus CloudFormation type schemas.

Cloud Control identifiers are kept separately from display names, paths, ARNs
and service-specific IDs: callers get `(identifier, properties)` pairs and decide
the rest from the resource definition.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .errors import classify
from .guard import GuardError
from .model import NotFound, Unavailable


@dataclass
class TypeInfo:
    """What CloudFS keeps from a type schema: identifiers and handlers."""

    type_name: str
    region: str
    primary_identifier: list[str] = field(default_factory=list)  # e.g. ["/properties/QueueUrl"]
    handlers: list[str] = field(default_factory=list)            # e.g. ["create", "read", "list", ...]
    read_only_properties: list[str] = field(default_factory=list)
    version_id: str | None = None
    schema_hash: str | None = None
    available: bool = True
    error: str | None = None

    def to_json(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> TypeInfo:
        return cls(**d)


def parse_props(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    try:
        out = json.loads(value)
    except (TypeError, ValueError):
        return None
    return out if isinstance(out, dict) else None


class CloudControl:
    def __init__(self, aws, index=None, schema_ttl: float = 24 * 3600):
        self.aws = aws
        self.index = index
        self.schema_ttl = schema_ttl
        self._schemas: dict[tuple[str, str], TypeInfo] = {}
        self._lock = threading.Lock()
        self._loading: dict[tuple[str, str], threading.Lock] = {}

    def cached(self, region: str, type_name: str) -> bool:
        """Whether type_info would answer without a request."""
        if (region, type_name) in self._schemas:
            return True
        hit = self.index.get_schema(region, type_name) if self.index is not None else None
        return bool(hit and time.time() - hit[1] < self.schema_ttl)

    def type_info(self, region: str, type_name: str) -> TypeInfo:
        """The type's schema facts in `region`, loaded once per region and cached
        (in memory and in the index, with its version id and hash). Parallel
        callers asking for the same type wait for one DescribeType."""
        key = (region, type_name)
        if key in self._schemas:
            return self._schemas[key]
        with self._lock:
            loading = self._loading.setdefault(key, threading.Lock())
        with loading:
            return self._load_type_info(key)

    def ensure(self, region: str, type_name: str, handler: str) -> None:
        """Raise Unavailable unless `region` offers the type with a `handler`
        ("list" or "read"), by its schema (`type_info`: one DescribeType per
        region and type, cached a day), so a listing or read that cannot work
        here says precisely why instead of failing its first request.

        A schema that declares no handlers at all says nothing about which
        the type has (the AWS Emulator's registry serves schemas without
        them, for types its Cloud Control reads): the request is left to
        answer for itself."""
        info = self.type_info(region, type_name)
        if not info.available:
            raise Unavailable(f"{type_name} is not available in {region}: {info.error}")
        if info.handlers and handler not in info.handlers:
            raise Unavailable(f"{type_name} has no {handler} handler in {region}")

    def _load_type_info(self, key: tuple[str, str]) -> TypeInfo:
        region, type_name = key
        if key in self._schemas:
            return self._schemas[key]
        if self.index is not None:
            hit = self.index.get_schema(region, type_name)
            if hit and time.time() - hit[1] < self.schema_ttl:
                info = self._schemas[key] = TypeInfo.from_json(hit[0])
                return info
        try:
            resp = self.aws.client("cloudformation", region).describe_type(Type="RESOURCE", TypeName=type_name)
        except GuardError:
            raise
        except Exception as exc:  # noqa: BLE001 - classified below
            err = classify(exc, "cloudformation")
            if not isinstance(err, (Unavailable, NotFound)):
                # Could not read the schema (denied, throttled, network): don't
                # cache the failure, let the list try.
                raise err  # noqa: B904 - may be `exc` itself
            info = TypeInfo(type_name, region, available=False, error=str(err))
            self._schemas[key] = info
            return info
        schema_text = resp.get("Schema") or "{}"
        schema = parse_props(schema_text) or {}
        handlers = sorted((schema.get("handlers") or {}).keys())
        info = TypeInfo(
            type_name=type_name, region=region,
            primary_identifier=list(schema.get("primaryIdentifier") or []),
            handlers=handlers,
            read_only_properties=list(schema.get("readOnlyProperties") or []),
            version_id=resp.get("DefaultVersionId") or resp.get("VersionId"),
            schema_hash=hashlib.sha256(schema_text.encode()).hexdigest()[:16],
        )
        self._schemas[key] = info
        if self.index is not None:
            self.index.put_schema(region, type_name, info.to_json())
        return info

    def list_page(self, region: str, type_name: str, token: str | None = None,
                  model: dict[str, Any] | None = None
                  ) -> tuple[list[tuple[str, dict[str, Any] | None]], str | None]:
        """One page of `list_resources`. Does not pass MaxResults (reserved).
        `model`: the input a type's list handler requires (its ResourceModel:
        `{"Scope": "REGIONAL"}` for a WAF web ACL), which every page of that
        listing must carry, the token alone is refused."""
        kwargs: dict[str, Any] = {"TypeName": type_name}
        if model:
            kwargs["ResourceModel"] = json.dumps(model, sort_keys=True)
        if token:
            kwargs["NextToken"] = token
        try:
            resp = self.aws.client("cloudcontrol", region).list_resources(**kwargs)
        except GuardError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise classify(exc, "cloudcontrol") from exc
        items = [(d["Identifier"], parse_props(d.get("Properties"))) for d in resp.get("ResourceDescriptions", [])]
        return items, resp.get("NextToken")

    def get(self, region: str, type_name: str, identifier: str) -> dict[str, Any]:
        try:
            resp = self.aws.client("cloudcontrol", region).get_resource(TypeName=type_name, Identifier=identifier)
        except GuardError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise classify(exc, "cloudcontrol") from exc
        desc = resp.get("ResourceDescription") or {}
        return parse_props(desc.get("Properties")) or {}
