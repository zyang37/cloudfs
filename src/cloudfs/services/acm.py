"""acm/: certificates (Cloud Control AWS::CertificateManager::Certificate; the
identifier is the certificate ARN).

/<region>/acm/certificates/<arn>/
    metadata.json        Cloud Control property model

Listed with ACM's own ListCertificates, asked for every key type. ACM returns
only RSA_1024 and RSA_2048 certificates unless `Includes.keyTypes` names the
others, and Cloud Control's list handler inherits that default, so a listing
by Cloud Control alone can omit RSA_4096 and EC certificates.
"""

from __future__ import annotations

from typing import Any

from ..model import Page
from ..nodes import ResourceDef, ServiceDef, metadata_file

OPERATIONS = frozenset({("acm", "ListCertificates")})

# Every key type ListCertificates knows (acm.ListCertificates.Includes.keyTypes).
KEY_TYPES = ["RSA_1024", "RSA_2048", "RSA_3072", "RSA_4096",
             "EC_prime256v1", "EC_secp384r1", "EC_secp521r1"]


def list_certificates(ctx, region: str, token: str | None) -> Page:
    kwargs: dict[str, Any] = {"Includes": {"keyTypes": KEY_TYPES}, "MaxItems": 1000}
    if token:
        kwargs["NextToken"] = token
    resp = ctx.call("acm", region, "list_certificates", **kwargs)
    entries = [CERTIFICATES.entry_for(ctx, region, c["CertificateArn"], c)
               for c in resp.get("CertificateSummaryList", []) if c.get("CertificateArn")]
    return Page(entries, resp.get("NextToken"))


def summarize(props: dict[str, Any] | None) -> dict[str, Any]:
    if not props:
        return {}
    keep = ("DomainName", "KeyAlgorithm", "Status", "Type", "InUse", "NotAfter")
    return {k: props[k] for k in keep if k in props}


def note_of(summary: dict[str, Any]) -> str | None:
    """`ls -l`: the domain, the key type, and the status unless it is ISSUED."""
    parts = [str(summary[k]) for k in ("DomainName", "KeyAlgorithm") if summary.get(k)]
    status = summary.get("Status")
    if status and status != "ISSUED":
        parts.append(str(status))
    return "; ".join(parts) or None


CERTIFICATES = ResourceDef(
    service="acm", category="certificates", type_name="AWS::CertificateManager::Certificate",
    children=[metadata_file()],
    arn_of=lambda ctx, region, name, props: name,
    summarize=summarize,
    note_of=note_of,
    list_page=list_certificates,
    type_check=False,
)

SERVICE = ServiceDef("acm", [CERTIFICATES], operations=OPERATIONS)
