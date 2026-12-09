"""How a resource type is read from its service's own API: the two entry formats.

CloudFS reads most types through Cloud Control (`ListResources`,
`GetResource`). A type's `ResourceDef` may also say how the service itself
answers the same two questions: `native_list`, a `Lister`, and `native_read`,
a `Reader`. With --service-apis the session's read path (cloudfs/service_apis) asks
those first and falls back to Cloud Control whenever there is a doubt.

These are plain descriptions: nothing here decides when an entry is used.
Requests go through `ctx.call`, like every service module's, so the guard's
allowlist, request budgets, debug output and per-service rate limits apply.
"""

from __future__ import annotations

import contextlib
import functools
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Mapping

from botocore import xform_name

from .model import NodeError

if TYPE_CHECKING:
    from .vfs import Ctx

Item = tuple[str, dict[str, Any]]  # (identifier, properties): what cloudcontrol.CloudControl.list_page gives

DESCRIBED_PAGES = 20  # of a listing, read at most to find one resource in it (Lister.described)

# Some records can be built from service data only on the emulator.
# Scope that decision to the current read, including concurrent reads.
_trusting: ContextVar[bool] = ContextVar("cloudfs_native_trusting", default=False)


@contextlib.contextmanager
def trusting(on: bool = True):
    token = _trusting.set(on)
    try:
        yield
    finally:
        _trusting.reset(token)


def trusted() -> bool:
    return _trusting.get()


@functools.lru_cache(maxsize=None)
def paging(service: str, operation: str) -> dict[str, Any] | None:
    """How botocore says the operation pages (its paginator model: the token
    it takes, the token it returns, a "there is more" flag); None when it
    answers in one response."""
    try:
        return _session().get_paginator_model(service).get_paginator(operation)
    except Exception:  # noqa: BLE001 - no paginator file, or the operation is not in it
        return None


@functools.lru_cache(maxsize=1)
def _session():
    import botocore.session

    return botocore.session.get_session()


def dig(value: Any, path: str) -> Any:
    """`dig(resp, "OriginAccessControlList.Items")`: down a dotted path, None where it ends early."""
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def each(value: Any, path: str) -> list[Any]:
    """The items of the list at the end of a dotted path, where a part
    ending in `[]` is a list each of whose items the rest of the path goes
    into: `each(resp, "Reservations[].Instances")` is every instance of
    every reservation. Nothing where the path ends early."""
    lists = [value]
    for part in path.split("."):
        name = part.removesuffix("[]")
        found = [v.get(name) if isinstance(v, dict) else None for v in lists]
        lists = [x for v in found for x in (v or [])] if part.endswith("[]") else found
    return [x for v in lists for x in (v or [])]


@dataclass(frozen=True)
class Lister:
    """One type's listing, from the service's own list operation.

    `operation`: the API operation as botocore names it (`ListWorkGroups`),
    the one the type's Cloud Control list handler declares in its schema.
    `items`: the member of the response that holds the list (dotted to go
    down; `[]` to go into each item of a list on the way, as EC2's
    `Reservations[].Instances`). `id`: the field of an item that is the Cloud Control identifier
    ("" when the items are plain strings), or `(item, ctx, region) -> str`
    for one that is built (an ARN from an id). `key`: the identifier's
    property name in the type's schema, when it is not the field's name.

    `args`: fixed arguments, or `(ctx, region) -> dict`. `also`: Cloud
    Control property -> item field (dotted to go down: an instance's
    `Placement.AvailabilityZone`), for what the listing shows besides the
    identifier (the `Name` a summary keeps, the `Tags` a Name tag is read
    from).

    Paging is botocore's: the operation's paginator model names its tokens.
    `tokens`: (argument, response member) for an operation that pages but
    has no paginator model. `more`: the response member that says there is
    more, for an operation that gives no token to follow (Firehose); a
    listing that long is not read natively at all.

    A page must be as long as Cloud Control's: `ls` reads a fixed number of
    pages, so longer ones would show more of a long directory. Cloud Control's
    handlers mostly ask the operation for its default page, as an entry
    without a page size in `args` does; where one does not (log groups, ten a
    page), `args` names the size.

    With `confirmed` set, the service listing supplies the directory. Other
    listings can establish emptiness on AWS. If they return entries, Cloud
    Control supplies the directory.

    A `shared` operation lists several resource types together. An empty
    response applies to all of them. The emulator uses `kind(item)` to select
    entries for this type when it displays a shared listing.
    """

    service: str
    operation: str
    items: str
    id: str | Callable[[Any, "Ctx", str], str | None] = ""
    key: str = ""
    args: Mapping[str, Any] | Callable[["Ctx", str], Mapping[str, Any]] = field(default_factory=dict)
    also: Mapping[str, str] = field(default_factory=dict)
    tokens: tuple[str, str] | None = None
    more: str = ""
    confirmed: bool = False
    shared: bool = False
    kind: Callable[[Any], bool] | None = None

    def how_it_pages(self) -> dict[str, Any] | None:
        """The operation's paging: its tokens (and "more" flag), None when it answers in one response."""
        if self.tokens is not None:
            return {"input_token": self.tokens[0], "output_token": self.tokens[1]}
        return paging(self.service, self.operation)

    def id_property(self) -> str:
        """The identifier's property name in the type's schema."""
        return self.key or (self.id if isinstance(self.id, str) else "")

    def operations(self) -> frozenset[tuple[str, str]]:
        return frozenset({(self.service, self.operation)})

    def page(self, ctx: "Ctx", region: str, token: str | None, mine: bool = False) -> tuple[list[Item], str | None]:
        """One page, as Cloud Control's listing gives it: (identifier,
        properties) pairs and the token of the next page. `mine`: only the
        items of this type's `kind` (a shared listing shown as a directory)."""
        from .services.jsonable import jsonable  # not at import: the services import this module

        out: list[Item] = []
        key = self.id_property()
        found, more = self._read(ctx, region, token)
        for ident, item in found:
            if mine and self.kind is not None and not self.kind(item):
                continue
            props = {key: ident} if key else {}
            for name, source in self.also.items():
                value = dig(item, source)
                if value is not None:
                    props[name] = jsonable(value)
            out.append((ident, props))
        return out, more

    def described(self, ctx: "Ctx", region: str, identifier: str, pages: int = DESCRIBED_PAGES) -> dict[str, Any] | None:
        """What the listing itself says of the resource `identifier`: its
        item as the service gives it (as JSON), with the identifier under
        its property name; None when the first `pages` pages do not list it.
        This is the service's description, in the service's words, not the
        record Cloud Control makes of the resource: the read path shows it
        only where neither a reader nor Cloud Control has the record
        on the emulator."""
        from .services.jsonable import jsonable

        token = None
        for _ in range(pages):
            found, token = self._read(ctx, region, token)
            for ident, item in found:
                if ident == identifier:
                    key = self.id_property()
                    return {**({key: ident} if key else {}), **(jsonable(item) if isinstance(item, dict) else {})}
            if token is None:
                break
        return None

    def _read(self, ctx: "Ctx", region: str, token: str | None) -> tuple[list[tuple[str, Any]], str | None]:
        """One response of the operation: (identifier, item) pairs and the token of the next."""
        kwargs = dict(self.args(ctx, region) if callable(self.args) else self.args)
        how = self.how_it_pages()
        if token:
            if how is None or not isinstance(how.get("input_token"), str):
                raise NodeError(f"{self.service}:{self.operation} does not page: not a token of this listing")
            kwargs[how["input_token"]] = token
        resp = ctx.call(self.service, region, xform_name(self.operation), **kwargs)
        if self.more and resp.get(self.more):  # never a first page shown as the whole listing
            raise NodeError(f"{self.service}:{self.operation}: more than one response, and no token to follow")
        out: list[tuple[str, Any]] = []
        for item in each(resp, self.items):
            if callable(self.id):
                ident = self.id(item, ctx, region)
            else:
                ident = item.get(self.id) if self.id else item
            if not isinstance(ident, str) or not ident:  # never a guessed name
                raise NodeError(f"{self.service}:{self.operation}: an item without {self.id or 'a name'}")
            out.append((ident, item))
        return out, _next(resp, how)


def _next(resp: dict[str, Any], how: dict[str, Any] | None) -> str | None:
    if how is None or not isinstance(how.get("output_token"), str):
        return None
    more = how.get("more_results")
    if more and not dig(resp, more):
        return None
    token = dig(resp, how["output_token"])
    return token if isinstance(token, str) and token else None


class Unsure(Exception):
    """The service response cannot supply this resource's Cloud Control metadata."""


@dataclass(frozen=True)
class Reader:
    """One type's record, built as Cloud Control's read handler builds it.

    `read(ctx, region, identifier)` returns the properties `GetResource`
    returns, from the service's own reads, or raises `Unsure` for a
    resource it cannot vouch for; `operations`: every (boto3 service,
    Operation) it may send, for the guard's allowlist. `beyond`: properties
    Cloud Control's record has that the type's schema does not declare (seen
    on real records: an EventBridge rule's `Id`), which the schema check of a
    built record lets through. `by_name`: properties that share a HashMap
    bucket come by name, not in the order the schema declares them
    (service_apis/order.py): an EC2 instance's handler puts them in that way."""

    read: Callable[["Ctx", str, str], dict[str, Any]]
    operations: frozenset[tuple[str, str]]
    beyond: frozenset[str] = frozenset()
    by_name: bool = False


def reader(service: str, *operations: str, beyond: str = ""
           ) -> Callable[[Callable[["Ctx", str, str], dict[str, Any]]], Reader]:
    """`@reader("ec2", "DescribeKeyPairs")` over a function: the `Reader` it
    is, with the operations of `service` it may send (`beyond`: see Reader;
    names with spaces between)."""
    return lambda read: Reader(read, frozenset((service, name) for name in operations), frozenset(beyond.split()))


__all__ = ["Item", "Lister", "Reader", "Unsure", "reader", "paging", "dig", "each", "trusting", "trusted"]
