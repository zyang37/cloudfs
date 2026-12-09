"""Read resource listings and metadata through service APIs or Cloud Control.

With native reads enabled, CloudFS uses each resource type's Lister and
Reader. A confirmed listing can supply the directory directly. Other listings
can establish that a directory is empty. For a nonempty result, CloudFS asks
Cloud Control which entries belong to that type. Native metadata must fit the
regional CloudFormation schema. When a read fails, CloudFS falls back to Cloud
Control. Write operations always use the Cloud Control client.

The AWS Emulator can implement a service without implementing its Cloud Control
handler. In that case CloudFS can use the native listing, filtering by resource
type for shared APIs, and use the listed properties as a metadata fallback.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..guard import GuardError
from ..model import NodeError
from ..native import Item, Lister, Reader, trusting
from .shape import RegionalShapes, Shape

if TYPE_CHECKING:
    from ..nodes import ResourceDef
    from ..vfs import Ctx

OFF, ALL, TRUST = "off", "all", "trust"
MODES = (OFF, ALL, TRUST)
CLOUD_CONTROL = "cloudcontrol"  # who answers (answered_by) when no service's own API does

# A paging token of a listing read from a service's own API, as CloudFS saves it. Cloud Control's
# tokens never start this way, so neither side is sent the other's.
NATIVE = "native:"


def wrap(token: str | None) -> str | None:
    return None if token is None else NATIVE + json.dumps(token)


def unwrap(token: str | None) -> str | None:
    """The service's own token inside one CloudFS saved for a native listing."""
    return None if token is None else json.loads(token[len(NATIVE):])


@dataclass
class Report:
    """What a session's reads turned away."""

    # Records that failed the schema check and were read from Cloud Control instead: (type, identifier, why).
    rejected: list[tuple[str, str, str]] = field(default_factory=list)
    # (service, region) whose endpoint did not answer: not every service is in every region, and
    # finding out takes seconds. Asked once a session; Cloud Control answers there from then on.
    unreachable: set[tuple[str, str]] = field(default_factory=set)

    def no_endpoint(self, service: str, region: str, exc: NodeError) -> None:
        """Note a service that has no endpoint in the region (errors.classify: EndpointConnectionError)."""
        if exc.code == "EndpointConnectionError":
            self.unreachable.add((service, region))

    def line(self) -> str | None:
        """What went wrong, for the end of a session; None when nothing did."""
        if not self.rejected:
            return None
        types = sorted({t for t, _, _ in self.rejected})
        return (f"service-apis: {len(self.rejected)} record(s) did not fit their type's schema and were read from "
                f"Cloud Control instead ({', '.join(types)}); first: {self.rejected[0][2]}")


def build(reader: Reader, shape: Shape, ctx: "Ctx", region: str, identifier: str) -> dict[str, Any]:
    """The record `reader` builds, its properties in the order Cloud Control gives them in."""
    return shape.ordered(reader.read(ctx, region, identifier), by_name=reader.by_name)


class Reads:
    """A session's reads of Cloud Control: a type's listing and a resource's record.

    `list_page` and `get` answer what `CloudControl.list_page` and `.get`
    answer. In `mode` "off" they are Cloud Control's; otherwise the service's
    own API is asked first where the type has an entry (see the module's
    text). `report` says what was turned away."""

    def __init__(self, ctx: "Ctx", mode: str = OFF):
        if mode not in MODES:
            raise ValueError(f"service-apis mode is one of {', '.join(MODES)}, not {mode!r}")
        self.ctx = ctx
        self.mode = mode
        self.report = Report()
        self.shapes = RegionalShapes(ctx)
        # type name -> the reader of its record: a record is the same whoever asks for it
        self.readers: dict[str, Reader] = {} if mode == OFF else {
            c.type_name: c.native_read for c in _rdefs(ctx.services) if c.native_read is not None}
        # type name -> the listing that describes its resources, where a record may come from it (`_as_listed`)
        self.describers: dict[str, Lister] = {}
        if mode == TRUST:
            for c in _rdefs(ctx.services):
                lister = self.lister_of(c)
                if lister is not None and self.shown(lister):
                    self.describers.setdefault(c.type_name, lister)

    # --- which entry answers ----------------------------------------------------------------
    def lister_of(self, rdef: "ResourceDef") -> Lister | None:
        """The native listing of `rdef`'s directory in this session (one not
        confirmed is believed only when empty, unless the mode trusts it:
        `shown`); None where Cloud Control lists. A type listed with an
        input (WAF's Scope) stays on Cloud Control."""
        lister = rdef.native_list
        if self.mode == OFF or lister is None or rdef.list_models:
            return None
        return lister

    def shown(self, lister: Lister) -> bool:
        """Whether the service listing can supply the directory entries directly."""
        return lister.confirmed or (self.mode == TRUST and (not lister.shared or lister.kind is not None))

    def reader_of(self, region: str, type_name: str) -> tuple[Reader, Shape] | None:
        """The reader of a type's record and the schema its records are
        checked against; None where Cloud Control reads (no reader, or no
        usable regional schema to check a record with)."""
        reader = self.readers.get(type_name)
        if reader is None:
            return None
        shape = self.shapes.get(region, type_name)
        return (reader, shape) if shape is not None else None

    def operations(self) -> frozenset[tuple[str, str]]:
        """Every (boto3 service, Operation) this session's entries may send, for the guard's allowlist."""
        out: set[tuple[str, str]] = set()
        for rdef in _rdefs(self.ctx.services):
            lister = self.lister_of(rdef)
            if lister is not None:
                out |= lister.operations()
        for reader in self.readers.values():
            out |= reader.operations
        return frozenset(out)

    def answered_by(self, rdef: "ResourceDef", region: str | None, kind: str) -> str:
        """The boto3 service a first read of `kind` ("list" or "read") asks:
        the heat scheduler counts its requests against that service's rate."""
        if kind == "list":
            lister = self.lister_of(rdef)
            if lister is not None and (region is None or self.served(lister.service, region)):
                return lister.service
            return CLOUD_CONTROL
        reader = self.readers.get(rdef.type_name)
        return min(reader.operations)[0] if reader is not None else CLOUD_CONTROL  # of one service (an instance's: most)

    def served(self, service: str, region: str) -> bool:
        """Whether to ask `service` in `region` at all: not where botocore's
        endpoint data says it is not offered, nor where its endpoint did not
        answer earlier in the session. Use Cloud Control in those regions."""
        if (service, region) in self.report.unreachable:
            return False
        offered = self.ctx.service_regions(service)  # Global or new services can lack regional endpoint data.
        return offered is None or region in offered

    # --- a listing --------------------------------------------------------------------------
    def list_page(self, rdef: "ResourceDef", region: str, token: str | None) -> tuple[list[Item], str | None]:
        """One page of what Cloud Control lists of `rdef`'s type, for
        `rdef`'s directory: (identifier, properties) pairs and the token of
        the next page.

        Native listings include the identifier and the properties displayed by
        this directory. Callers that need the full listing use ctx.cc.list_page."""
        lister = self.lister_of(rdef)
        if lister is None:
            return self._cloud_control_page(rdef, region, token)
        if not self.shown(lister):
            return self._probe(rdef, lister, region, token)
        if token is not None and not token.startswith(NATIVE):
            # Cloud Control's own token: a listing whose first page it answered (the service could
            # not be asked then, or the session before this one had no --service-apis) is its to carry on.
            return self._cloud_control_page(rdef, region, token)
        if token is None and not self.served(lister.service, region):
            return self._cloud_control_page(rdef, region, None)
        try:
            items, more = lister.page(self.ctx, region, unwrap(token), mine=lister.shared)
        except NodeError as exc:  # a GuardError (budget, cancelled) is not a NodeError: it passes
            self.report.no_endpoint(lister.service, region, exc)
            if token is None:  # the first page: Cloud Control's listing instead, and its tokens from here on
                return self._cloud_control_page(rdef, region, None)
            raise  # a later page of a native listing has nowhere else to go
        return items, wrap(more)

    def _probe(self, rdef: "ResourceDef", lister: Lister, region: str, token: str | None
               ) -> tuple[list[Item], str | None]:
        """A listing not confirmed yet: believed only when it says "nothing
        here". With anything in it, or when it cannot be asked, the directory
        is read from Cloud Control, whose answer is the one shown (and its
        tokens the ones saved, so later pages are Cloud Control's too)."""
        if token is None and self.served(lister.service, region):
            try:
                items, more = lister.page(self.ctx, region, None)
            except NodeError as exc:
                self.report.no_endpoint(lister.service, region, exc)
            else:
                if items == [] and more is None:
                    return [], None
        return self._cloud_control_page(rdef, region, token)

    def _cloud_control_page(self, rdef: "ResourceDef", region: str, token: str | None
                            ) -> tuple[list[Item], str | None]:
        if token is not None and token.startswith(NATIVE):
            raise NodeError(f"{rdef.service}/{rdef.category}: not a token of this listing (it was listed with "
                            f"--service-apis); ls --refresh")
        cc = self.ctx.cc
        if rdef.type_check:
            cc.ensure(region, rdef.type_name, "list")
        return cc.list_page(region, rdef.type_name, token)

    def list_cost(self, rdef: "ResourceDef", region: str) -> int:
        """Requests one page of `list_page` may take."""
        cc = rdef.scan_calls + (1 if rdef.type_check and not self.ctx.cc.cached(region, rdef.type_name) else 0)
        lister = self.lister_of(rdef)
        if lister is None:
            return cc
        return 1 if self.shown(lister) else 1 + cc  # a listing only probed: the native request, then Cloud Control's

    # --- a record ---------------------------------------------------------------------------
    def get(self, region: str, type_name: str, identifier: str, check: bool = False) -> dict[str, Any]:
        """A resource's record, as Cloud Control's GetResource gives it.
        `check`: before asking Cloud Control, read the type's schema to say
        precisely when the region has no read handler for it (`ensure`).

        Unsupported fields, shape mismatches and failed service reads fall
        back to GetResource. An emulator whose Cloud Control handler cannot
        return the record can supply the service listing as a last resort."""
        one = self.ctx.guard.unit()  # the reader's requests, and Cloud Control's after them: one against the budget
        with one:
            found = self.reader_of(region, type_name)
        if found is not None:
            reader, shape = found
            try:
                with one, trusting(self.mode == TRUST):
                    props = build(reader, shape, self.ctx, region, identifier)
            except GuardError:  # the budget, a cancelled read: not the reader's failure
                raise
            except Exception:  # noqa: BLE001 - Unsure, a failed request, an answer the reader did not expect
                pass  # Fall back to Cloud Control below.
            else:
                problem = shape.problem(props, reader.beyond)
                if problem is None:
                    return props
                self.report.rejected.append((type_name, identifier, f"{type_name} {identifier}: {problem}"))
        cc = self.ctx.cc
        try:
            if check:
                cc.ensure(region, type_name, "read")
            with one:
                return cc.get(region, type_name, identifier)
        except NodeError:  # (the budget, a cancelled read: a GuardError, which passes)
            with one:
                props = self._as_listed(region, type_name, identifier)
            if props is None:
                raise
            return props

    def _as_listed(self, region: str, type_name: str, identifier: str) -> dict[str, Any] | None:
        """The resource as its service's listing describes it, for a session
        that trusts the services (None in any other, and when the listing
        does not have it or cannot be read)."""
        lister = self.describers.get(type_name)
        if lister is None:
            return None
        try:
            return lister.described(self.ctx, region, identifier)
        except NodeError:
            return None


def _rdefs(services) -> list["ResourceDef"]:
    from ..nodes import ResourceDef

    return [c for s in services for c in s.categories if isinstance(c, ResourceDef)]


__all__ = ["OFF", "ALL", "TRUST", "MODES", "CLOUD_CONTROL", "NATIVE", "Reads", "Report", "build", "wrap", "unwrap"]
