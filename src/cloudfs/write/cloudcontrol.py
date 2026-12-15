"""Writes through Cloud Control: create, update (a JSON Patch), delete, the wait,
and what a refusal means.

Every Cloud Control write is asynchronous. The call answers at once with a
ProgressEvent (OperationStatus PENDING | IN_PROGRESS | SUCCESS | FAILED |
CANCEL_IN_PROGRESS | CANCEL_COMPLETE, a RequestToken, the Identifier once
known, and for FAILED an ErrorCode and StatusMessage);
GetResourceRequestStatus with the token answers the current event, and
RetryAfter says when to ask again. A request's status is kept seven days; a
ClientToken makes a retry the same request for 36 hours.

    create   DesiredState: the properties, as JSON text, valid against the type schema
    update   PatchDocument: RFC 6902 operations against the current properties;
             Cloud Control applies them to what the read handler returns and
             hands the result to the update handler. A failed update is not rolled back.
    delete   the identifier

The caller supplies the client token (the engine saves it before sending).
Calls go through `ctx.call` for budget enforcement and debug output. The
guard permits these writes only inside a write scope (guard.py).

A send has three outcomes, and the engine must not confuse the last two
(`outcome`): accepted; refused, where Cloud Control answered that it will not
do it, so no request exists; and unknown, where no answer came back (a
dropped connection, a timeout, a 5xx), so a request may exist. Only the saved
client token makes the retry of an unknown one safe.
"""

from __future__ import annotations

import datetime
import json
import re
import time
from collections.abc import Callable
from typing import Any

from botocore import xform_name

from ..errors import TRANSIENT_CODES
from ..model import Denied, NodeError, NotFound, Unavailable

OPERATIONS = {"create": "CreateResource", "update": "UpdateResource", "delete": "DeleteResource"}
DONE = "SUCCESS"
FAILED = ("FAILED", "CANCEL_COMPLETE")
ENDED = (DONE, *FAILED)
POLL_MIN, POLL_MAX = 1.0, 10.0
TICK = 1.0   # seconds between two progress calls while waiting for the next poll


# --------------------------------------------------------------------------
# The calls
# --------------------------------------------------------------------------
def create_args(type_name: str, desired: dict[str, Any], client_token: str) -> dict[str, Any]:
    return {"TypeName": type_name, "DesiredState": json.dumps(desired), "ClientToken": client_token}


def update_args(type_name: str, identifier: str, patch: list[dict[str, Any]], client_token: str) -> dict[str, Any]:
    return {"TypeName": type_name, "Identifier": identifier, "PatchDocument": json.dumps(patch),
            "ClientToken": client_token}


def delete_args(type_name: str, identifier: str, client_token: str) -> dict[str, Any]:
    return {"TypeName": type_name, "Identifier": identifier, "ClientToken": client_token}


def send(ctx, region: str, op: str, args: dict[str, Any]) -> dict[str, Any]:
    """Send one write (`op`: create | update | delete) with the exact keyword
    arguments; the first ProgressEvent. Anything else raises, classified."""
    resp = ctx.call("cloudcontrol", region, xform_name(OPERATIONS[op]), **args)
    return resp.get("ProgressEvent") or {}


def status(ctx, region: str, token: str) -> dict[str, Any]:
    resp = ctx.call("cloudcontrol", region, "get_resource_request_status", RequestToken=token)
    return resp.get("ProgressEvent") or {}


def ended(event: dict[str, Any] | None) -> bool:
    return bool(event) and event.get("OperationStatus") in ENDED


def _retry_after(event: dict[str, Any], default: float) -> float:
    """Seconds to wait before the next status request: what Cloud Control
    says (RetryAfter, a timestamp), else `default`."""
    ra = event.get("RetryAfter")
    if isinstance(ra, datetime.datetime):
        now = datetime.datetime.now(ra.tzinfo) if ra.tzinfo else datetime.datetime.now()
        return max(0.2, (ra - now).total_seconds())
    return default


def wait(ctx, region: str, event: dict[str, Any], deadline: float, *, poll: float = POLL_MIN,
         progress: Callable[[dict[str, Any], float], None] | None = None) -> dict[str, Any]:
    """Poll the request `event` belongs to until it ends or `deadline`
    (time.monotonic) passes; the last event either way (ask `ended`). A
    timeout cancels nothing. `poll` is the pace when Cloud Control gives no
    RetryAfter (doubling up to POLL_MAX; tests pass 0). `progress(event,
    elapsed)` is called before each wait and every TICK seconds of it: polls
    are up to ten seconds apart, and a count that stands still that long
    reads as a hang."""
    started = time.monotonic()
    pace = poll
    while not ended(event):
        now = time.monotonic()
        if now >= deadline:
            break
        if progress is not None:
            progress(event, now - started)
        until = now + min(_retry_after(event, pace), max(0.0, deadline - now))
        while (left := until - time.monotonic()) > 0:
            time.sleep(left if progress is None else min(left, TICK))
            if progress is not None and time.monotonic() < until:
                progress(event, time.monotonic() - started)
        pace = min(pace * 2, POLL_MAX) if pace else 0.0
        event = status(ctx, region, event["RequestToken"])
    return event


def summary(event: dict[str, Any]) -> dict[str, Any]:
    """The fields of a ProgressEvent worth keeping, JSON-able."""
    keep = ("Operation", "OperationStatus", "Identifier", "ErrorCode", "StatusMessage", "RequestToken", "EventTime")
    out = {}
    for k in keep:
        v = event.get(k)
        if v is not None:
            out[k] = v.isoformat() if isinstance(v, datetime.datetime) else v
    return out


# --------------------------------------------------------------------------
# What a send's error means
# --------------------------------------------------------------------------
CONFLICT = "ClientTokenConflictException"
_REQUEST_TOKEN = re.compile(r"RequestToken ([0-9A-Za-z-]+)")


def outcome(exc: NodeError) -> str:
    """What a send that raised `exc` left behind:

    "refused"  Cloud Control answered that it will not do it (a 4xx that is
               not a throttle): no request exists under the client token.
    "later"    it answered "not now" (a throttle): no request exists, and the
               same call may be sent again.
    "unknown"  no usable answer (a dropped connection, a timeout, a 5xx): a
               request may exist. Only sending the same client token again
               can tell, and is safe."""
    if isinstance(exc.http_status, int) and 400 <= exc.http_status < 500:
        return "later" if exc.http_status == 429 or exc.code in TRANSIENT_CODES else "refused"
    return "unknown"


def existing_request(exc: NodeError) -> str | None:
    """The RequestToken Cloud Control names when it refuses a client token it
    already knows with other arguments ("ClientToken X is already associated
    with an existing operation with RequestToken Y"): an earlier send under
    that token was accepted."""
    if exc.code != CONFLICT:
        return None
    m = _REQUEST_TOKEN.search(exc.message or "")
    return m.group(1) if m else None


# --------------------------------------------------------------------------
# What a refusal means: file-system words for Cloud Control's and the services' codes
# --------------------------------------------------------------------------
class Exists(NodeError):
    """A create refused because the name is taken (AlreadyExists): EEXIST."""


class NotEmpty(NodeError):
    """Refused because something still depends on the resource
    (DependencyViolation, BucketNotEmpty, DeleteConflict): ENOTEMPTY."""


class Busy(NodeError):
    """Refused because the resource is in use or another operation is in
    flight on it (ResourceInUse, ConcurrentOperation): EBUSY."""


class Invalid(NodeError):
    """A request the API rejected as malformed (ValidationException): EINVAL."""


class NotPermitted(NodeError):
    """Forbidden by the resource's own protection (termination or deletion
    protection, Object Lock, an AWS-managed default): EPERM."""


WORDS: dict[type, str] = {
    NotFound: "No such file or directory", Denied: "Permission denied", Unavailable: "Not available here",
    Exists: "File exists", NotEmpty: "Directory not empty", Busy: "Device or resource busy",
    Invalid: "Invalid argument", NotPermitted: "Operation not permitted",
}
# By code, or by these words in the message when Cloud Control wraps the
# service's error in a GeneralServiceException.
_KINDS: list[tuple[type[NodeError], set[str], tuple[str, ...]]] = [
    (Exists, {"AlreadyExists", "AlreadyExistsException", "ResourceAlreadyExistsException"}, ()),
    (NotEmpty, {"DependencyViolation", "BucketNotEmpty", "DeleteConflict", "ResourceConflictException"},
     ("DependencyViolation", "BucketNotEmpty", "DeleteConflict", "has a dependent object", "is not empty")),
    (Busy, {"ResourceInUseException", "ResourceInUse", "VolumeInUse", "ConcurrentOperationException",
            "ConcurrentModificationException", "IncorrectState", "IncorrectInstanceState", "InvalidGroup.InUse"},
     ("ResourceInUse", "VolumeInUse", "ConcurrentOperation", "currently in use", "operation is in progress")),
    (NotPermitted, {"OperationNotPermitted", "ObjectLockConfigurationNotFoundError", "CannotDelete"},
     ("OperationNotPermitted", "deletion protection", "termination protection", "DisableApiTermination",
      "Object Lock", "may not be deleted", "cannot be deleted")),
    (Invalid, {"ValidationError", "ValidationException", "InvalidParameterValue", "InvalidParameter",
               "InvalidParameterException", "MalformedPolicyDocument", "InvalidRequest", "NotUpdatable",
               "NotUpdatableException"}, ()),
]


def refusal(code: str | None, message: str | None) -> type[NodeError] | None:
    """The kind a refused or failed write stands for, from its code or from
    the service's words inside a wrapped message; None for anything else."""
    code, text = str(code or ""), f"{code or ''} {message or ''}"
    for kind, codes, words in _KINDS:
        if code in codes or any(w in text for w in words):
            return kind
    return None


def _as(kind: type[NodeError], text: str, operation: str | None, code: str, message: str) -> NodeError:
    err = kind(text)
    err.api, err.operation, err.code, err.message = True, operation, code, message
    return err


def failure(event: dict[str, Any]) -> NodeError:
    """The error a FAILED ProgressEvent stands for, by its handler ErrorCode
    (NotFound, AccessDenied, ResourceConflict, ...) and StatusMessage."""
    code = str(event.get("ErrorCode") or "")
    msg = str(event.get("StatusMessage") or "")
    op = OPERATIONS.get(str(event.get("Operation") or "").lower(), "CloudControl")
    if code == "NotFound":
        kind: type[NodeError] = NotFound
    elif code in ("AccessDenied", "InvalidCredentials", "UnauthorizedTaggingOperation"):
        kind = Denied
    elif code == "UnsupportedTarget":
        kind = Unavailable
    else:
        kind = refusal(code, msg) or NodeError
    return _as(kind, f"{op}: {code or 'FAILED'}: {msg}", op, code or "FAILED", msg or code)


def refused(exc: NodeError) -> NodeError:
    """A write Cloud Control refused at once (`ctx.call` raised `exc`), as
    the kind it stands for. `errors.classify` words reads and leaves a
    refused write a plain NodeError; its code and message say more."""
    kind = refusal(exc.code, exc.message) if type(exc) is NodeError else None
    return exc if kind is None else _as(kind, str(exc), exc.operation, exc.code or "", exc.message or "")


def brief(code: str | None, message: str | None, limit: int = 200) -> str:
    """`Code: message` on one line, the message cut when it is long."""
    text = " ".join(str(message or "").split())
    text = text if len(text) <= limit else text[:limit - 1].rstrip() + "…"
    return f"{code}: {text}" if code and text and text != code else str(code or text)


def explain(err: Exception) -> str:
    """One line for an error from Cloud Control: the file-system words when
    its kind has some, then the API's code and message."""
    detail = brief(getattr(err, "code", None) or type(err).__name__, getattr(err, "message", None) or str(err))
    words = next((w for kind, w in WORDS.items() if isinstance(err, kind)), None)
    return f"{words} ({detail})" if words else detail


__all__ = ["OPERATIONS", "DONE", "FAILED", "ENDED", "CONFLICT", "WORDS", "Exists", "NotEmpty", "Busy", "Invalid",
           "NotPermitted", "create_args", "update_args", "delete_args", "send", "status", "ended", "wait", "summary",
           "outcome", "existing_request", "refusal", "failure", "refused", "brief", "explain"]
