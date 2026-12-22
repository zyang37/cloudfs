"""Botocore errors as the errors nodes report (model.NodeError and its kinds).

`classify` maps one botocore exception to Denied / Unavailable / NotFound /
NodeError by its code and message, for every service CloudFS calls: `Ctx.call`
applies it to each request, and a service's own `_call` may refine the result
with codes of its own (s3tables, sns). Denied and unavailable are never shown
as empty.
"""

from __future__ import annotations

import re

from botocore.exceptions import BotoCoreError, ClientError, EndpointConnectionError

from .guard import GuardError
from .model import Denied, NodeError, NotFound, Unavailable

DENIED_CODES = {
    "AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "UnauthorizedException",
    "AuthorizationError", "AuthFailure", "Forbidden", "403", "InvalidClientTokenId",
    "UnrecognizedClientException", "ExpiredToken", "ExpiredTokenException", "OptInRequired",
}
UNAVAILABLE_CODES = {
    "UnsupportedActionException", "TypeNotFoundException", "InvalidAction",
    "UnsupportedOperation", "NotImplemented", "UnknownOperationException",
}
# Codes that say "not now" rather than "no": a throttle, a server-side failure, a timeout.
TRANSIENT_CODES = {
    "ThrottlingException", "Throttling", "ThrottledException", "TooManyRequestsException", "RequestLimitExceeded",
    "SlowDown", "RequestThrottled", "ServiceUnavailable", "ServiceUnavailableException", "InternalServerException",
    "InternalFailure", "InternalError", "RequestTimeout", "RequestTimeoutException",
    "ReadTimeoutError", "ConnectTimeoutError",
}
NOT_FOUND_CODES = {
    "ResourceNotFoundException", "NotFoundException", "NotFound", "NoSuchBucket", "NoSuchKey", "404",
    "AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist", "InvalidInstanceID.NotFound",
    "InvalidInstanceID.Malformed", "InvalidVolume.NotFound", "InvalidVolumeID.Malformed",
    "InvalidGroup.NotFound", "InvalidGroupId.Malformed", "ResourceNotFound",
}


# IAM's name for a service where it is not the service's signing name.
IAM_PREFIX = {"cloudcontrolapi": "cloudformation", "monitoring": "cloudwatch"}


def iam_action(service: str, operation: str) -> str | None:
    """The IAM action a request needs: cloudcontrol's ListResources is
    cloudformation:ListResources, cloudwatch's DescribeAlarms cloudwatch:DescribeAlarms."""
    import botocore.session

    try:
        signing = botocore.session.get_session().get_service_model(service).signing_name
    except Exception:  # noqa: BLE001 - an unknown service: no action to name
        return None
    return f"{IAM_PREFIX.get(signing, signing)}:{operation}"


NEEDS = re.compile(r" \(needs ([\w-]+:\w+)\)$")  # how a denied error carries the IAM action it lacked


def classify(exc: Exception, service: str | None = None) -> NodeError:
    """Map a botocore error to the node error the display understands. The
    result is marked `api = True`: its text is the raw API error, for JSON
    `detail` only; the operation, code, message and HTTP status are kept on it.
    `service`: the client's, so a denied request says which IAM action it needed."""
    if isinstance(exc, NodeError):
        return exc
    err = _classify(exc)
    if isinstance(err, Denied) and service and isinstance(exc, ClientError):
        action = iam_action(service, exc.operation_name)
        if action:
            err.args = (f"{err.args[0]} (needs {action})", *err.args[1:])
    err.api = True
    if isinstance(exc, ClientError):
        e = exc.response.get("Error", {})
        err.operation = exc.operation_name
        err.code = str(e.get("Code", ""))
        err.message = e.get("Message") or err.code
        err.http_status = (exc.response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    else:
        err.code = type(exc).__name__
        err.message = str(exc)
    return err


def _classify(exc: Exception) -> NodeError:
    if isinstance(exc, ClientError):
        err = exc.response.get("Error", {})
        code = str(err.get("Code", ""))
        msg = err.get("Message") or code
        op = exc.operation_name
        text = f"{op}: {code}: {msg}" if msg != code else f"{op}: {code}"
        if code in DENIED_CODES or "AccessDenied" in code or "Unauthorized" in code:
            return Denied(text)
        if code in UNAVAILABLE_CODES:
            return Unavailable(text)
        if code in NOT_FOUND_CODES or code.endswith(".NotFound") or code.endswith("NotFound"):
            return NotFound(text)
        if code == "InvalidRequestException" and "not supported" in msg.lower():
            return Unavailable(text)
        # Cloud Control reports a missing or malformed identifier this way.
        if code in ("InvalidRequestException", "GeneralServiceException") and any(
                s in msg for s in ("Invalid id", "does not exist", "HandlerErrorCode: NotFound", ".NotFound",
                                   "not found")):
            return NotFound(f"not found: {text}")
        # A GetResource whose identifier fails the handler's validation (not an
        # ARN, too short, wrong pattern) names nothing: no such resource. Only
        # for a read of one resource: a listing's bad request stays an error,
        # so a failure never reads as "empty".
        if op == "GetResource" and code in ("InvalidRequestException", "GeneralServiceException") and any(
                s in msg for s in ("validation error", "failed to satisfy constraint", "is not a valid",
                                   "HandlerErrorCode: InvalidRequest")):
            return NotFound(f"not found: {text}")
        return NodeError(text)
    if isinstance(exc, EndpointConnectionError):
        return Unavailable(f"no endpoint: {exc}")
    if isinstance(exc, BotoCoreError):
        return NodeError(str(exc))
    return NodeError(f"{type(exc).__name__}: {exc}")


def transient(exc: Exception) -> bool:
    """Whether a failed request may well succeed if sent again soon: a
    throttle, a 5xx, a timeout (after botocore's own retries gave up)."""
    err = classify(exc) if not isinstance(exc, (NodeError, GuardError)) else exc
    status = getattr(err, "http_status", None)
    if getattr(err, "code", None) in TRANSIENT_CODES:
        return True
    return isinstance(status, int) and (status == 429 or status >= 500)


def as_node_error(exc: Exception) -> Exception:
    """Guard errors stay as they are; anything else becomes a NodeError with a
    status (denied / unavailable / not found / error)."""
    if isinstance(exc, (NodeError, GuardError)):
        return exc
    return classify(exc)


SIGN_IN = "sign in with `aws login` or `aws configure`, choose a profile with --profile NAME, or use --aws-emu"
SIGN_IN_AGAIN = "sign in again with `aws login` (or `aws sso login`), or choose another profile with --profile NAME"


def credential_hint(exc: Exception) -> str | None:
    """What to do when the account cannot be identified for want of credentials:
    none found, or a sign-in that expired. None for every other failure."""
    from botocore import exceptions as bx

    text = str(exc).lower()
    if isinstance(exc, bx.ProfileNotFound):
        return "check --profile or AWS_PROFILE against the profiles in ~/.aws/config"
    if isinstance(exc, (bx.NoCredentialsError, bx.PartialCredentialsError)):
        return SIGN_IN
    expired = ("expired" in text or "reauthenticate" in text
               or isinstance(exc, (bx.TokenRetrievalError, bx.SSOTokenLoadError, bx.UnauthorizedSSOTokenError,
                                   bx.LoginTokenLoadError)))
    if isinstance(exc, ClientError):
        expired = expired or exc.response.get("Error", {}).get("Code") in ("ExpiredToken", "ExpiredTokenException")
    return SIGN_IN_AGAIN if expired else None


def identify_error(exc: Exception) -> str:
    """The startup error when the account cannot be identified, with what to do
    about missing or expired credentials."""
    hint = credential_hint(exc)
    return f"cannot identify the account: {exc}" + (f" ({hint})" if hint else "")
