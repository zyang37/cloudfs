"""ACM: certificates of every key type are listed, by ACM itself (offline)."""

from __future__ import annotations

import json

from fakes import ACCOUNT, client_error, make_shell

CERTS = {  # uuid -> (domain, key algorithm, status)
    "1111": ("sample-payments.internal.example", "RSA_2048", "ISSUED"),
    "2222": ("sample-checkout.internal.example", "RSA_4096", "ISSUED"),
    "3333": ("sample-api.internal.example", "EC_prime256v1", "PENDING_VALIDATION"),
}


def arn(region: str, uuid: str) -> str:
    return f"arn:aws:acm:{region}:{ACCOUNT}:certificate/{uuid}"


def acm_world(f):
    def list_certificates(r, p):
        # ACM's own default: without Includes.keyTypes only RSA_1024/RSA_2048 come back.
        wanted = set((p.get("Includes") or {}).get("keyTypes") or ["RSA_1024", "RSA_2048"])
        return {"CertificateSummaryList": [
            {"CertificateArn": arn(r, u), "DomainName": d, "KeyAlgorithm": k, "Status": s, "Type": "AMAZON_ISSUED"}
            for u, (d, k, s) in sorted(CERTS.items()) if k in wanted]}

    def get(r, p):
        uuid = p["Identifier"].rsplit("/", 1)[-1]
        if p["TypeName"] != "AWS::CertificateManager::Certificate" or uuid not in CERTS:
            raise client_error("ResourceNotFoundException", "no such certificate", "GetResource")
        d, k, s = CERTS[uuid]
        props = {"CertificateArn": p["Identifier"], "DomainName": d, "KeyAlgorithm": k, "Tags": []}
        return {"ResourceDescription": {"Identifier": p["Identifier"], "Properties": json.dumps(props)}}

    f.on("acm", "ListCertificates", list_certificates)
    f.on("cloudcontrol", "GetResource", get)
    f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": []})


def test_every_key_type_is_listed_by_acm_itself():
    sh, f, _ = make_shell(acm_world, start="/us-east-1")
    sh.startup()
    res = sh.run("ls -l acm/certificates")
    assert res.ok, res.error
    names = [e["name"] for e in res.output["entries"]] if isinstance(res.output, dict) else None
    text = res.text
    assert text.count("certificate%2F") == 3, text
    assert "sample-checkout.internal.example; RSA_4096" in text
    assert "sample-api.internal.example; EC_prime256v1; PENDING_VALIDATION" in text
    sent = [(s, o, p) for s, _, o, p in f.calls if s in ("acm", "cloudcontrol")]
    assert [(s, o) for s, o, _ in sent] == [("acm", "ListCertificates")], sent
    assert set(sent[0][2]["Includes"]["keyTypes"]) >= {"RSA_2048", "RSA_4096", "EC_prime256v1", "EC_secp521r1"}
    assert names is None or len(names) == 3


def test_a_certificate_is_read_with_get_resource_and_found_by_find():
    sh, f, _ = make_shell(acm_world, start="/us-east-1")
    sh.startup()
    res = sh.run(f"cat 'acm/certificates/{arn('us-east-1', '2222').replace('/', '%2F')}/metadata.json'")
    assert res.ok, res.error
    assert res.output["KeyAlgorithm"] == "RSA_4096"
    res = sh.run("find acm -name '2222'")  # the ARN's resource part answers to -name
    assert res.ok, res.error
    assert res.text.endswith("certificate%2F2222"), res.text
