"""S3 service against an in-memory fake that follows the real API's paging and
delimiter semantics: a bucket is a directory of its files, with hidden
.metadata.json, .versions/ and .uploads/; directory buckets; home region.

Listings are checked through the VFS (not the shell's text), so these tests
hold however the display is rendered."""

from __future__ import annotations

import datetime as dt
import json

import pytest

from cloudfs import paths
from cloudfs.model import Kind, Status
from cloudfs.services import s3 as s3svc
from fakes import RequestLog, cached_count, cc_schema, client_error, make_shell

T0 = dt.datetime(2026, 11, 3, 22, 10, tzinfo=dt.timezone.utc)


class FakeS3:
    """Buckets: name -> {region, directory, objects: {key: meta}, versions: [..], uploads: [..]}."""

    def __init__(self):
        self.buckets: dict[str, dict] = {}
        self.policies: dict[str, dict] = {}  # bucket -> its policy document (AWS::S3::BucketPolicy)
        self.table_buckets: dict[tuple[str, str], dict] = {}  # (region, name) -> {namespaces: {ns: {table: meta}}}

    def table_bucket(self, name, region="us-east-1", namespaces=None):
        self.table_buckets[(region, name)] = {"namespaces": namespaces or {}}
        return self

    @staticmethod
    def _tarn(region, name):
        return f"arn:aws:s3tables:{region}:123456789012:bucket/{name}"

    def _tb(self, arn, op):
        region, name = arn.split(":")[3], arn.rsplit("/", 1)[-1]
        if (region, name) not in self.table_buckets:
            raise client_error("NotFoundException", "The specified bucket does not exist.", op, 404)
        return region, name, self.table_buckets[(region, name)]

    def list_table_buckets(self, region, p):
        return {"tableBuckets": [{"arn": self._tarn(r, n), "name": n, "ownerAccountId": "123456789012",
                                  "createdAt": T0, "tableBucketId": f"id-{n}", "type": "customer"}
                                 for (r, n) in sorted(self.table_buckets) if r == region]}

    def get_table_bucket(self, region, p):
        r, n, _ = self._tb(p["tableBucketARN"], "GetTableBucket")
        return {"arn": self._tarn(r, n), "name": n, "ownerAccountId": "123456789012", "createdAt": T0,
                "tableBucketId": f"id-{n}", "type": "customer"}

    def list_namespaces(self, region, p):
        _, _, tb = self._tb(p["tableBucketARN"], "ListNamespaces")
        return {"namespaces": [{"namespace": [ns], "createdAt": T0, "createdBy": "123456789012",
                                "ownerAccountId": "123456789012", "namespaceId": f"ns-{ns}"}
                               for ns in sorted(tb["namespaces"]) if ns.startswith(p.get("prefix", ""))]}

    def list_tables(self, region, p):
        _, _, tb = self._tb(p["tableBucketARN"], "ListTables")
        tables = tb["namespaces"].get(p["namespace"], {})
        return {"tables": [{"namespace": [p["namespace"]], "name": t, "type": "customer",
                            "tableARN": f"{p['tableBucketARN']}/table/{t}", "createdAt": T0,
                            "modifiedAt": T0 + dt.timedelta(hours=1)} for t in sorted(tables)]}

    def get_table(self, region, p):
        _, _, tb = self._tb(p["tableBucketARN"], "GetTable")
        if p["name"] not in tb["namespaces"].get(p["namespace"], {}):
            raise client_error("NotFoundException", "The specified table does not exist.", "GetTable", 404)
        return {"name": p["name"], "type": "customer", "tableARN": f"{p['tableBucketARN']}/table/{p['name']}",
                "namespace": [p["namespace"]], "versionToken": "vt1", "metadataLocation": "s3://meta/loc.json",
                "warehouseLocation": "s3://wh-bucket", "createdAt": T0, "createdBy": "123456789012",
                "modifiedAt": T0, "modifiedBy": "123456789012", "ownerAccountId": "123456789012",
                "format": "ICEBERG"}

    def bucket(self, name, region="us-east-1", versioning=None, directory=False):
        self.buckets[name] = {"region": region, "objects": {}, "versions": [], "uploads": [],
                              "versioning": versioning, "directory": directory}
        return self

    def put(self, bucket, key, size=10, when=T0, storage="STANDARD", ctype="text/plain", meta=None):
        self.buckets[bucket]["objects"][key] = {"Size": size, "LastModified": when, "ETag": f'"etag-{key}"',
                                                "StorageClass": storage, "ContentType": ctype,
                                                "Metadata": meta or {}}
        return self

    def version(self, bucket, key, vid, latest=False, delete_marker=False, size=10, when=T0):
        self.buckets[bucket]["versions"].append({"Key": key, "VersionId": vid, "IsLatest": latest,
                                                 "DeleteMarker": delete_marker, "Size": size,
                                                 "LastModified": when, "ETag": f'"etag-{vid}"'})
        return self

    def upload(self, bucket, key, uid, when=T0):
        self.buckets[bucket]["uploads"].append({"Key": key, "UploadId": uid, "Initiated": when,
                                                "StorageClass": "STANDARD"})
        return self

    # --- API -----------------------------------------------------------
    def _b(self, name, op="ListObjectsV2"):
        if name not in self.buckets:
            raise client_error("NoSuchBucket", "The specified bucket does not exist", op, 404)
        return self.buckets[name]

    @staticmethod
    def _group(keys, prefix, delimiter):
        """Ordered (sort key, kind, value) items as S3 rolls them up."""
        seen, items = set(), []
        for k in sorted(keys):
            if not k.startswith(prefix):
                continue
            rest = k[len(prefix):]
            if delimiter and delimiter in rest:
                cp = prefix + rest[: rest.index(delimiter) + 1]
                if cp not in seen:
                    seen.add(cp)
                    items.append((cp, "cp", cp))
            else:
                items.append((k, "key", k))
        return items

    def list_buckets(self, region, p):
        return {"Buckets": [{"Name": n, "CreationDate": T0, "BucketRegion": b["region"],
                             "BucketArn": f"arn:aws:s3:::{n}"}
                            for n, b in sorted(self.buckets.items())
                            if b["region"] == p.get("BucketRegion") and not b["directory"]]}

    def list_directory_buckets(self, region, p):
        return {"Buckets": [{"Name": n, "CreationDate": T0, "BucketRegion": b["region"]}
                            for n, b in sorted(self.buckets.items()) if b["region"] == region and b["directory"]]}

    def head_bucket(self, region, p):
        if p["Bucket"] not in self.buckets:
            raise client_error("404", "Not Found", "HeadBucket", 404)
        return {"BucketRegion": self.buckets[p["Bucket"]]["region"]}

    def get_bucket_versioning(self, region, p):
        v = self._b(p["Bucket"], "GetBucketVersioning")["versioning"]
        return {"Status": v} if v else {}

    def list_objects_v2(self, region, p):
        b = self._b(p["Bucket"])
        items = self._group(b["objects"], p.get("Prefix", ""), p.get("Delimiter"))
        start = 0
        if p.get("ContinuationToken"):
            start = [i for i, it in enumerate(items) if it[0] == p["ContinuationToken"]][0] + 1
        page = items[start:start + p.get("MaxKeys", 1000)]
        out = {"Contents": [dict(Key=v, **{k: b["objects"][v][k] for k in ("Size", "LastModified", "ETag",
                                                                         "StorageClass")})
                            for _, kind, v in page if kind == "key"],
               "CommonPrefixes": [{"Prefix": v} for _, kind, v in page if kind == "cp"],
               "IsTruncated": start + len(page) < len(items), "KeyCount": len(page)}
        if out["IsTruncated"]:
            out["NextContinuationToken"] = page[-1][0]
        return {k: v for k, v in out.items() if v != []}

    def list_object_versions(self, region, p):
        b = self._b(p["Bucket"], "ListObjectVersions")
        prefix, delim = p.get("Prefix", ""), p.get("Delimiter")
        groups = self._group({v["Key"] for v in b["versions"]}, prefix, delim)
        items = []
        for _, kind, v in groups:
            if kind == "cp":
                items.append(("cp", v, None))
            else:
                for ver in sorted((x for x in b["versions"] if x["Key"] == v),
                                  key=lambda x: -x["LastModified"].timestamp()):
                    items.append(("v", ver["Key"], ver))
        start = 0
        if p.get("KeyMarker"):
            for i, (kind, key, ver) in enumerate(items):
                if key == p["KeyMarker"] and (ver is None or ver["VersionId"] == p.get("VersionIdMarker")):
                    start = i + 1
        page = items[start:start + p.get("MaxKeys", 1000)]
        out = {"Versions": [], "DeleteMarkers": [], "CommonPrefixes": []}
        for kind, key, ver in page:
            if kind == "cp":
                out["CommonPrefixes"].append({"Prefix": key})
            elif ver["DeleteMarker"]:
                out["DeleteMarkers"].append({k: ver[k] for k in ("Key", "VersionId", "IsLatest", "LastModified")})
            else:
                out["Versions"].append({k: ver[k] for k in ("Key", "VersionId", "IsLatest", "LastModified",
                                                            "Size", "ETag")} | {"StorageClass": "STANDARD"})
        out = {k: v for k, v in out.items() if v}
        out["IsTruncated"] = start + len(page) < len(items)
        if out["IsTruncated"]:
            last = page[-1]
            out["NextKeyMarker"] = last[1]
            if last[2] is not None:
                out["NextVersionIdMarker"] = last[2]["VersionId"]
        return out

    def list_multipart_uploads(self, region, p):
        b = self._b(p["Bucket"], "ListMultipartUploads")
        prefix, delim = p.get("Prefix", ""), p.get("Delimiter")
        items = []
        seen = set()
        for u in sorted(b["uploads"], key=lambda u: (u["Key"], u["UploadId"])):
            if not u["Key"].startswith(prefix):
                continue
            rest = u["Key"][len(prefix):]
            if delim and delim in rest:
                cp = prefix + rest[: rest.index(delim) + 1]
                if cp not in seen:
                    seen.add(cp)
                    items.append(("cp", cp, None))
            else:
                items.append(("u", u["Key"], u))
        start = 0
        if p.get("KeyMarker"):
            start = [i for i, (_, k, u) in enumerate(items) if u is not None and (k, u["UploadId"]) ==
                     (p["KeyMarker"], p.get("UploadIdMarker"))][0] + 1
        page = items[start:start + p.get("MaxUploads", 1000)]
        out = {"Uploads": [u for kind, _, u in page if kind == "u"],
               "CommonPrefixes": [{"Prefix": k} for kind, k, _ in page if kind == "cp"],
               "IsTruncated": start + len(page) < len(items)}
        if out["IsTruncated"]:
            last = [u for kind, _, u in page if kind == "u"][-1]
            out["NextKeyMarker"], out["NextUploadIdMarker"] = last["Key"], last["UploadId"]
        return {k: v for k, v in out.items() if v != []}

    def head_object(self, region, p):
        b = self._b(p["Bucket"], "HeadObject")
        if p.get("VersionId"):
            for v in b["versions"]:
                if v["Key"] == p["Key"] and v["VersionId"] == p["VersionId"]:
                    if v["DeleteMarker"]:
                        raise client_error("405", "Method Not Allowed", "HeadObject", 405)
                    return {"ContentLength": v["Size"], "LastModified": v["LastModified"], "ETag": v["ETag"],
                            "VersionId": v["VersionId"], "ContentType": "text/plain", "Metadata": {}}
            raise client_error("404", "Not Found", "HeadObject", 404)
        o = b["objects"].get(p["Key"])
        if o is None:
            raise client_error("404", "Not Found", "HeadObject", 404)
        out = {"ContentLength": o["Size"], "LastModified": o["LastModified"], "ETag": o["ETag"],
               "ContentType": o["ContentType"], "Metadata": o["Metadata"], "ServerSideEncryption": "AES256"}
        if o["StorageClass"] != "STANDARD":
            out["StorageClass"] = o["StorageClass"]
        return out

    def cc_get(self, region, p):
        name = p["Identifier"]
        if p["TypeName"] == "AWS::S3::BucketPolicy":
            if name not in self.policies:
                raise client_error("ResourceNotFoundException", f"{name} has no bucket policy", "GetResource")
            # Cloud Control hands the document over as a JSON string.
            props = {"Bucket": name, "PolicyDocument": json.dumps(self.policies[name])}
            return {"ResourceDescription": {"Identifier": name, "Properties": json.dumps(props)}}
        if name not in self.buckets:
            raise client_error("ResourceNotFoundException", "Bucket not found", "GetResource")
        props = {"BucketName": name, "Arn": f"arn:aws:s3:::{name}", "TypeName": p["TypeName"]}
        if self.buckets[name]["versioning"]:
            props["VersioningConfiguration"] = {"Status": self.buckets[name]["versioning"]}
        return {"ResourceDescription": {"Identifier": name, "Properties": json.dumps(props)}}

    def install(self, f):
        for op, fn in (("ListBuckets", self.list_buckets), ("ListDirectoryBuckets", self.list_directory_buckets),
                       ("HeadBucket", self.head_bucket), ("GetBucketVersioning", self.get_bucket_versioning),
                       ("ListObjectsV2", self.list_objects_v2), ("ListObjectVersions", self.list_object_versions),
                       ("ListMultipartUploads", self.list_multipart_uploads), ("HeadObject", self.head_object)):
            f.on("s3", op, fn)
        for op, fn in (("ListTableBuckets", self.list_table_buckets), ("GetTableBucket", self.get_table_bucket),
                       ("ListNamespaces", self.list_namespaces), ("ListTables", self.list_tables),
                       ("GetTable", self.get_table)):
            f.on("s3tables", op, fn)
        f.on("cloudcontrol", "GetResource", self.cc_get)
        f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("BucketName"))


POLICY = {"Version": "2012-10-17", "Statement": [{"Sid": "DenyInsecureTransport", "Effect": "Deny", "Principal": "*",
                                                  "Action": "s3:*", "Resource": "arn:aws:s3:::logs-bkt/*"}]}


def world():
    s = FakeS3()
    s.bucket("logs-bkt", versioning="Enabled")
    s.put("logs-bkt", "logs/app.log", size=1_250_000)
    s.put("logs-bkt", "logs/2026-10/a.log").put("logs-bkt", "logs/2026-11/b.log")
    s.put("logs-bkt", "a//b").put("logs-bkt", "folder/", size=0).put("logs-bkt", "folder/inner.txt")
    s.put("logs-bkt", "dup").put("logs-bkt", "dup/child")
    s.put("logs-bkt", "50%off/x").put("logs-bkt", "top.txt", storage="GLACIER")
    s.put("logs-bkt", ".versions/real.txt").put("logs-bkt", ".metadata.json")
    s.version("logs-bkt", "doc.txt", "v2", latest=True, when=T0 + dt.timedelta(hours=1))
    s.version("logs-bkt", "doc.txt", "v1", when=T0)
    s.version("logs-bkt", "gone.txt", "dm1", latest=True, delete_marker=True, when=T0 + dt.timedelta(hours=2))
    s.version("logs-bkt", "gone.txt", "g1", when=T0)
    s.version("logs-bkt", "dir/nested.txt", "n1", latest=True)
    s.upload("logs-bkt", "records/big.bin", "UP1longuploadidAAAA")
    s.upload("logs-bkt", "records/twice.bin", "UPaaaaaaaa1")
    s.upload("logs-bkt", "records/twice.bin", "UPaaaaaaaa2")
    s.policies["logs-bkt"] = POLICY
    s.bucket("empty-bkt")
    s.bucket("west-bkt", region="us-west-2")
    s.bucket("work--use1-az4--x-s3", directory=True)
    s.put("work--use1-az4--x-s3", "data/one.csv").put("work--use1-az4--x-s3", "data/two.csv")
    return s


def shell(s=None, **kw):
    s = s or world()
    sh, f, out = make_shell(s.install, **kw)
    sh.startup()
    return sh, f, s


def ops_since(f, n):
    return [c[2] for c in f.calls[n:]]


def ls(sh, path, mode="visit"):
    node = sh.vfs.resolve(paths.normalize(path, sh.cwd), "dir")
    return sh.vfs.listing(node, mode)


def names(lst, hidden=False):
    return [e.name for e in lst.entries if hidden or not e.hidden]


def by_name(lst):
    out = {}
    for e in lst.entries:
        out.setdefault(e.name, e)
    return out


def cat(sh, path):
    return sh.vfs.reader.read(sh.vfs.resolve(paths.normalize(path, sh.cwd), "file"), {})


B = "/us-east-1/s3/logs-bkt"
D = "/us-east-1/s3/work--use1-az4--x-s3"


# --- buckets ----------------------------------------------------------------------
def test_buckets_listed_directly_under_s3_in_their_home_region():
    sh, f, _ = shell()
    lst = ls(sh, "/us-east-1/s3")
    assert names(lst) == ["empty-bkt", "logs-bkt", "work--use1-az4--x-s3"]
    assert by_name(lst)["logs-bkt"].note == "created 2026-11-03"
    assert by_name(lst)["work--use1-az4--x-s3"].note == "directory bucket; created 2026-11-03"
    assert by_name(lst)["work--use1-az4--x-s3"].summary["BucketType"] == "Directory"
    assert names(ls(sh, "/us-west-2/s3")) == ["west-bkt"]
    assert "ListDirectoryBuckets" in ops_since(f, 0)


def test_directory_bucket_listing_failure_is_a_note_not_a_failure():
    s = world()
    sh, f, _ = make_shell(s.install)

    def denied(region, p):
        raise client_error("AccessDenied", "no", "ListDirectoryBuckets", 403)

    f.on("s3", "ListDirectoryBuckets", denied)
    sh.startup()
    lst = ls(sh, "/us-east-1/s3")
    assert lst.status == Status.OK and "logs-bkt" in names(lst)
    assert "directory buckets not listed" in (lst.note or "")


def test_wrong_region_bucket_is_not_found_with_hint():
    sh, f, _ = shell()
    res = sh.run("cd /us-west-2/s3/logs-bkt")
    assert not res.ok and "homed in us-east-1" in res.why and "/us-east-1/s3/logs-bkt" in res.error
    res = sh.run("cd /us-west-2/s3/logs-bkt/logs")
    assert not res.ok and "homed in us-east-1" in res.why


def test_missing_buckets_say_so_plainly():
    sh, f, _ = shell()
    res = sh.run("cd /us-east-1/s3/nope-bkt")
    assert not res.ok and "no such bucket: nope-bkt" in res.why
    res = sh.run("cd /us-east-1/s3/nope--use1-az4--x-s3")
    assert not res.ok and "no such directory bucket in us-east-1" in res.why


def test_bucket_is_its_key_tree_with_hidden_entries():
    sh, f, _ = shell()
    n = len(f.calls)
    lst = ls(sh, B)
    # deep jump: home check + one listing; no Cloud Control read
    assert ops_since(f, n) == ["HeadBucket", "ListObjectsV2", "ListMultipartUploads"]
    assert names(lst) == ["%00.metadata.json", "%00.versions", "50%25off", "a", "dup", "dup", "folder", "logs",
                          "top.txt"]
    hidden = [e.name for e in lst.entries if e.hidden]
    assert hidden == [".metadata.json", ".policy.json", ".versions", ".uploads", ".notifications"]
    top = by_name(lst)["top.txt"]
    assert top.kind == Kind.FILE and top.target == "s3://logs-bkt/top.txt"
    assert top.note == "10 B  2026-11-03 22:10  GLACIER"
    assert top.summary == {"Key": "top.txt", "Size": 10, "LastModified": "2026-11-03T22:10:00Z",
                           "ETag": '"etag-top.txt"', "StorageClass": "GLACIER"}
    assert by_name(lst)["logs"].kind == Kind.DIR and by_name(lst)["logs"].note is None


def test_bucket_visit_from_listing_is_one_call():
    sh, f, _ = shell()
    ls(sh, "/us-east-1/s3")
    n = len(f.calls)
    ls(sh, B)
    assert ops_since(f, n) == ["ListObjectsV2", "ListMultipartUploads"]


def test_metadata_json_is_bucket_configuration():
    sh, f, _ = shell()
    out = cat(sh, f"{B}/.metadata.json")
    assert out["BucketName"] == "logs-bkt" and out["TypeName"] == "AWS::S3::Bucket"
    st = sh.vfs.stat(f"{B}/.metadata.json")
    assert st["kind"] == "file" and st["cached"] is True


def test_policy_json_is_the_bucket_policy_and_no_policy_is_an_answer():
    """One Cloud Control read of AWS::S3::BucketPolicy; the document is JSON,
    not the string Cloud Control returns, so grep matches its fields. A
    bucket without a policy says so instead of failing."""
    sh, f, _ = shell()
    ls(sh, "/us-east-1/s3")
    n = len(f.calls)
    out = cat(sh, f"{B}/.policy.json")
    assert out == {"Bucket": "logs-bkt", "PolicyDocument": POLICY}
    assert [(c[2], c[3]["TypeName"]) for c in f.calls[n:]] == [("GetResource", "AWS::S3::BucketPolicy")]
    assert sh.run(f"grep -c DenyInsecureTransport {B}/.policy.json").ok
    assert cat(sh, "/us-east-1/s3/empty-bkt/.policy.json") == {"Bucket": "empty-bkt", "PolicyDocument": None}
    res = sh.run("cat /us-east-1/s3/no-such-bkt/.policy.json")
    assert not res.ok and "No such file or directory" in res.error
    # A real key of that name stays reachable, like the other reserved names.
    s = world().put("logs-bkt", ".policy.json", size=7)
    sh, f, _ = shell(s)
    assert cat(sh, f"{B}/%00.policy.json")["Key"] == ".policy.json"
    assert cat(sh, f"{B}/.policy.json")["Bucket"] == "logs-bkt"


def test_directory_and_table_buckets_have_no_policy_json():
    sh, f, _ = shell(world().table_bucket("sample-warehouse", namespaces={"sales": {"orders": {}}}))
    ls(sh, "/us-east-1/s3")
    for bucket in (D, "/us-east-1/s3/sample-warehouse"):
        assert ".policy.json" not in names(ls(sh, bucket), hidden=True)
        res = sh.run(f"cat {bucket}/.policy.json")
        assert not res.ok and "No such file or directory" in res.error


def test_real_keys_named_like_hidden_entries_stay_reachable():
    sh, f, _ = shell()
    assert names(ls(sh, f"{B}/%00.versions")) == ["real.txt"]
    assert f.calls[-1][3]["Prefix"] == ".versions/"
    assert cat(sh, f"{B}/%00.metadata.json")["Key"] == ".metadata.json"
    assert cat(sh, f"{B}/.metadata.json")["BucketName"] == "logs-bkt"


# --- objects ----------------------------------------------------------------------------
def test_cat_object_is_metadata_with_uri_and_no_body():
    sh, f, _ = shell()
    ls(sh, f"{B}/logs")
    n = len(f.calls)
    out = cat(sh, f"{B}/logs/app.log")
    assert ops_since(f, n) == ["HeadObject"]
    assert out["URI"] == "s3://logs-bkt/logs/app.log" and out["Size"] == 1_250_000
    assert out["Body"] == "not shown: cfs reads metadata only"
    assert "Fetch" not in out and out["StorageClass"] == "STANDARD" and out["ContentType"] == "text/plain"
    assert all(c[2] != "GetObject" for c in f.calls)


def test_cat_storage_class_from_listing_and_head():
    sh, f, _ = shell()
    ls(sh, B)
    assert cat(sh, f"{B}/top.txt")["StorageClass"] == "GLACIER"


def test_deep_jump_scans_only_destination_prefix():
    sh, f, _ = shell()
    n = len(f.calls)
    res = sh.run(f"cd {B}/logs/2026-11")
    assert res.ok, res.error
    assert ops_since(f, n) == ["HeadBucket", "ListObjectsV2"]
    req = f.calls[-1][3]
    assert req["Prefix"] == "logs/2026-11/" and req["Delimiter"] == "/"
    assert names(ls(sh, f"{B}/logs/2026-11")) == ["b.log"]


def test_empty_prefix_fails_cd():
    sh, f, _ = shell()
    sh.run(f"cd {B}")
    res = sh.run("cd nothing-here")
    assert not res.ok and "no keys with this prefix" in res.why
    assert sh.cwd == B


def test_empty_bucket_shows_only_hidden_entries():
    sh, f, _ = shell()
    lst = ls(sh, "/us-east-1/s3/empty-bkt")
    assert lst.status == Status.OK and lst.complete and names(lst) == []
    assert names(lst, hidden=True) == [".metadata.json", ".policy.json", ".versions", ".uploads", ".notifications"]


def test_awkward_keys_escape_and_keep_exact_targets():
    sh, f, _ = shell()
    assert names(ls(sh, f"{B}/a")) == ["%"]  # the empty segment of "a//b"
    lst = ls(sh, f"{B}/a/%")
    e = lst.entries[0]
    assert e.name == "b" and e.target == "s3://logs-bkt/a//b"
    assert f.calls[-1][3]["Prefix"] == "a//"
    lst = ls(sh, f"{B}/folder")
    marker = by_name(lst)["%"]
    assert marker.kind == Kind.FILE and marker.target == "s3://logs-bkt/folder/"
    assert "folder marker" in marker.note
    assert cat(sh, f"{B}/folder/%")["Key"] == "folder/"
    ls(sh, f"{B}/50%25off")
    assert f.calls[-1][3]["Prefix"] == "50%off/"


@pytest.mark.parametrize("key", ["a//b", "folder/", "50%off/x", "x/./y", "x/../y", "trail//", "/lead", "sp ace/é"])
def test_key_paths_round_trip(key):
    segs = key.split("/")
    escaped = [paths.escape(s) for s in segs]
    assert "/".join(paths.unescape(s) for s in escaped) == key
    assert all("/" not in s and s not in (".", "..", "") for s in escaped)


def test_root_display_round_trips():
    for seg in [".versions", ".uploads", ".metadata.json", "\x00x", "plain", ".hidden"]:
        assert s3svc.root_real(s3svc.root_display(seg)) == seg
    assert s3svc.root_display(".hidden") == ".hidden"


def test_prefix_and_object_with_same_name():
    sh, f, _ = shell()
    lst = ls(sh, B)
    dups = [e for e in lst.entries if e.name == "dup"]
    assert sorted(e.kind.value for e in dups) == ["dir", "file"]
    assert cat(sh, f"{B}/dup")["Key"] == "dup"            # cat wants the object
    assert names(ls(sh, f"{B}/dup")) == ["child"]          # cd/ls want the prefix


def test_cd_into_object_and_cat_prefix_are_errors():
    sh, f, _ = shell()
    sh.run(f"cd {B}")
    res = sh.run("cd top.txt")
    assert not res.ok and "not a directory" in res.why
    res = sh.run("cat logs")
    assert not res.ok and "is a directory" in res.why


def test_cat_missing_object():
    sh, f, _ = shell()
    sh.run(f"cd {B}")
    res = sh.run("cat missing.txt")
    assert not res.ok and "no such object" in res.why


def test_pagination_and_lower_bound_counts(monkeypatch):
    monkeypatch.setattr(s3svc, "PAGE", 3)
    s = FakeS3().bucket("big")
    for i in range(7):
        s.put("big", f"p/k{i}")
    sh, f, _ = shell(s, lookahead=5)
    sh.run("cd /us-east-1/s3/big")  # look-ahead counts one page of p/
    rec = sh.ctx.index.get_scan("/us-east-1/s3/big/p")
    assert rec is not None and rec.count == 3 and not rec.complete
    lst = ls(sh, "/us-east-1/s3/big/p")
    assert lst.count == 3 and not lst.complete
    lst = ls(sh, "/us-east-1/s3/big/p", "next")
    lst = ls(sh, "/us-east-1/s3/big/p", "next")
    assert lst.complete and names(lst) == [f"k{i}" for i in range(7)]


def test_lookahead_counts_prefixes_but_not_hidden_entries():
    sh, f, _ = shell(lookahead=5)
    sh.run(f"cd {B}")
    looks = [r for r in sh.ctx.aws.factory.requests if r.phase == "lookahead" and r.sent]
    assert looks and all(r.operation == "ListObjectsV2" for r in looks)
    assert sh.ctx.index.get_scan(f"{B}/.versions") is None and sh.ctx.index.get_scan(f"{B}/.uploads") is None


def test_revisit_makes_no_calls():
    sh, f, _ = shell()
    sh.run(f"cd {B}")
    sh.run("cd logs")
    n = len(f.calls)
    sh.run("cd ..")
    sh.run("cd logs")
    sh.run("ls")
    assert len(f.calls) == n


def test_index_keeps_only_viewed_pages(monkeypatch):
    monkeypatch.setattr(s3svc, "PAGE", 5)
    s = FakeS3().bucket("big")
    for i in range(50):
        s.put("big", f"k{i:03d}")
    sh, f, _ = shell(s)
    before = cached_count(sh, "entries")
    ls(sh, "/us-east-1/s3/big")
    assert cached_count(sh, "entries") - before == 5 + 5  # the viewed page plus the hidden entries


def test_denied_is_not_empty():
    s = world()

    def denied(region, p):
        raise client_error("AccessDenied", "Access Denied", "ListObjectsV2", 403)

    sh, f, _ = make_shell(s.install)
    f.on("s3", "ListObjectsV2", denied)
    sh.startup()
    lst = ls(sh, B)
    assert lst.status == Status.DENIED


def test_stat_object_from_index_only():
    sh, f, _ = shell()
    ls(sh, f"{B}/logs")
    n = len(f.calls)
    st = sh.vfs.stat(f"{B}/logs/app.log")
    assert len(f.calls) == n
    assert st["kind"] == "file" and st["uri"] == "s3://logs-bkt/logs/app.log"
    assert st["record"]["Size"] == 1_250_000


# --- .versions/ -------------------------------------------------------------------------
def test_versions_is_a_key_tree_of_version_directories():
    sh, f, _ = shell()
    n = len(f.calls)
    lst = ls(sh, f"{B}/.versions")
    assert ops_since(f, n) == ["HeadBucket", "GetBucketVersioning", "ListObjectVersions"]
    assert lst.note == "versioning: Enabled"
    by = by_name(lst)
    assert names(lst) == ["dir", "doc.txt", "gone.txt"]
    assert all(e.kind == Kind.DIR for e in lst.entries)
    assert by["doc.txt"].note == "2 versions; latest 2026-11-03 23:10"
    assert by["gone.txt"].note == "2 versions; deleted 2026-11-04 00:10"
    assert by["dir"].note is None  # a prefix
    n = len(f.calls)
    lst = ls(sh, f"{B}/.versions/doc.txt")
    assert ops_since(f, n) == ["ListObjectVersions"]  # the cached parent says: a key, not a prefix
    assert names(lst) == ["v2", "v1"]
    v2 = by_name(lst)["v2"]
    assert v2.kind == Kind.FILE and v2.target == "s3://logs-bkt/doc.txt?versionId=v2"
    assert v2.note == "latest  10 B  2026-11-03 23:10"
    assert by_name(lst)["v1"].note == "10 B  2026-11-03 22:10"
    gone = ls(sh, f"{B}/.versions/gone.txt")
    assert by_name(gone)["dm1"].note == "latest  delete marker  2026-11-04 00:10"
    assert names(ls(sh, f"{B}/.versions/dir")) == ["nested.txt"]
    assert names(ls(sh, f"{B}/.versions/dir/nested.txt")) == ["n1"]


def test_unversioned_bucket_says_never_enabled():
    sh, f, _ = shell()
    assert ls(sh, "/us-east-1/s3/empty-bkt/.versions").note == "versioning: never enabled"


def test_cat_version_and_delete_marker():
    sh, f, _ = shell()
    ls(sh, f"{B}/.versions/doc.txt")
    n = len(f.calls)
    out = cat(sh, f"{B}/.versions/doc.txt/v1")
    assert ops_since(f, n) == ["HeadObject"] and f.calls[-1][3]["VersionId"] == "v1"
    assert out["VersionId"] == "v1" and out["URI"] == "s3://logs-bkt/doc.txt?versionId=v1"
    assert out["Body"].startswith("not shown")
    ls(sh, f"{B}/.versions/gone.txt")
    n = len(f.calls)
    out = cat(sh, f"{B}/.versions/gone.txt/dm1")
    assert out["DeleteMarker"] is True and ops_since(f, n) == []


def test_version_deep_jumps_without_cache():
    sh, f, _ = shell()
    out = cat(sh, f"{B}/.versions/gone.txt/dm1")  # HeadObject answers 405 for a delete marker
    assert out["DeleteMarker"] is True
    sh2, f2, _ = shell()
    lst = ls(sh2, f"{B}/.versions/doc.txt")       # unknown: key versions, then the prefix doc.txt/
    assert names(lst) == ["v2", "v1"]
    assert [c[3]["Prefix"] for c in f2.calls if c[2] == "ListObjectVersions"] == ["doc.txt", "doc.txt/"]
    res = sh2.run(f"cd {B}/.versions/nothing")
    assert not res.ok and "no versions" in res.why


def test_versions_paging(monkeypatch):
    monkeypatch.setattr(s3svc, "PAGE", 2)
    s = FakeS3().bucket("v", versioning="Enabled")
    for i in range(5):
        s.version("v", "k", f"v{i}", latest=i == 4, when=T0 + dt.timedelta(minutes=i))
    sh, f, _ = shell(s)
    ls(sh, "/us-east-1/s3/v/.versions")
    lst = ls(sh, "/us-east-1/s3/v/.versions/k")
    assert not lst.complete and lst.count == 2
    ls(sh, "/us-east-1/s3/v/.versions/k", "next")
    lst = ls(sh, "/us-east-1/s3/v/.versions/k", "next")
    assert lst.complete
    assert names(lst) == ["v4", "v3", "v2", "v1", "v0"]


def test_directory_buckets_have_no_versions():
    sh, f, _ = shell()
    lst = ls(sh, D)
    assert [e.name for e in lst.entries if e.hidden] == [".metadata.json", ".uploads"]
    res = sh.run(f"cd {D}/.versions")
    assert not res.ok and "no versions" in res.why


# --- .uploads/ ---------------------------------------------------------------------------
def test_uploads_show_what_objects_hide_as_a_key_tree():
    sh, f, _ = shell()
    assert "records" not in names(ls(sh, B))
    lst = ls(sh, f"{B}/.uploads")
    assert names(lst) == ["records"] and lst.note.startswith("in-progress multipart uploads")
    assert f.calls[-1][3]["Delimiter"] == "/"
    lst = ls(sh, f"{B}/.uploads/records")
    assert names(lst) == ["big.bin", "twice.bin~UPaaaaaaaa1", "twice.bin~UPaaaaaaaa2"]
    big = by_name(lst)["big.bin"]
    assert big.kind == Kind.FILE and big.target == "s3://logs-bkt/records/big.bin?uploadId=UP1longuploadidAAAA"
    assert big.note == "initiated 2026-11-03 22:10  id UP1longuploadidAAAA"  # full id: users act on it
    assert big.summary["UploadId"] == "UP1longuploadidAAAA"
    n = len(f.calls)
    out = cat(sh, f"{B}/.uploads/records/big.bin")
    assert out["UploadId"] == "UP1longuploadidAAAA" and out["Key"] == "records/big.bin" and ops_since(f, n) == []


def test_upload_cat_without_cache_looks_it_up():
    sh, f, _ = shell()
    out = cat(sh, f"{B}/.uploads/records/big.bin")
    assert out["UploadId"] == "UP1longuploadidAAAA"
    assert f.calls[-1][2] == "ListMultipartUploads" and f.calls[-1][3]["Prefix"] == "records/big.bin"
    sh2, f2, _ = shell()
    out = cat(sh2, f"{B}/.uploads/records/twice.bin~UPaaaaaaaa2")
    assert out["UploadId"] == "UPaaaaaaaa2"


def test_uploads_paging(monkeypatch):
    monkeypatch.setattr(s3svc, "PAGE", 2)
    s = FakeS3().bucket("u")
    for i in range(3):
        s.upload("u", f"k{i}", f"U{i}")
    sh, f, _ = shell(s)
    lst = ls(sh, "/us-east-1/s3/u/.uploads")
    assert not lst.complete and lst.count == 2
    lst = ls(sh, "/us-east-1/s3/u/.uploads", "next")
    assert lst.complete and names(lst) == ["k0", "k1", "k2"]
    assert f.calls[-1][3]["KeyMarker"] == "k1" and f.calls[-1][3]["UploadIdMarker"] == "U1"


# --- directory buckets ---------------------------------------------------------------------
def test_directory_bucket_is_browsable_like_any_bucket():
    sh, f, _ = shell()
    ls(sh, "/us-east-1/s3")
    assert names(ls(sh, D)) == ["data"]
    assert names(ls(sh, f"{D}/data")) == ["one.csv", "two.csv"]
    out = cat(sh, f"{D}/data/one.csv")
    assert out["URI"] == "s3://work--use1-az4--x-s3/data/one.csv"
    meta = cat(sh, f"{D}/.metadata.json")
    assert meta["TypeName"] == "AWS::S3Express::DirectoryBucket"
    assert sh.vfs.stat(D)["resource_type"] == "AWS::S3Express::DirectoryBucket"


# --- guard ---------------------------------------------------------------------------------
def test_guard_blocks_get_object_and_allows_express_sessions():
    from cloudfs.guard import OperationNotAllowed, default_allowlist

    assert ("s3", "CreateSession") in default_allowlist() and ("s3", "ListDirectoryBuckets") in default_allowlist()
    sh, f, _ = shell()
    with pytest.raises(OperationNotAllowed):
        sh.ctx.client("s3", "us-east-1").get_object(Bucket="logs-bkt", Key="top.txt")


def test_real_client_create_session_goes_through_the_guard():
    """botocore's own S3 Express CreateSession is an s3 call the guard sees."""
    import boto3
    from botocore.stub import Stubber

    from cloudfs.guard import Guard

    g = Guard()
    requests = RequestLog(g)
    c = boto3.client("s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y")
    g.attach(c, "s3", "us-east-1")
    with Stubber(c) as st:
        st.add_response("create_session", {"Credentials": {
            "AccessKeyId": "a", "SecretAccessKey": "b", "SessionToken": "c",
            "Expiration": dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)}}, {"Bucket": "b--use1-az4--x-s3"})
        c.create_session(Bucket="b--use1-az4--x-s3")
    assert requests[-1].service == "s3" and requests[-1].operation == "CreateSession" and requests[-1].sent


# --- table buckets (S3 Tables) -------------------------------------------------------------
TB = "/us-east-1/s3/sample-warehouse"


def tables_world():
    s = world()
    s.table_bucket("sample-warehouse", namespaces={"sales": {"orders": {}, "refunds": {}}, "empty_ns": {}})
    s.table_bucket("logs-bkt")  # same name as a general bucket
    s.table_bucket("west-tables", region="us-west-2")
    return s


def test_table_buckets_listed_with_general_and_directory_buckets():
    sh, f, _ = shell(tables_world())
    n = len(f.calls)
    lst = ls(sh, "/us-east-1/s3")
    assert ops_since(f, n) == ["ListBuckets", "ListDirectoryBuckets", "ListTableBuckets"]
    assert names(lst) == ["empty-bkt", "logs-bkt", "work--use1-az4--x-s3", "logs-bkt~table", "sample-warehouse"]
    tb = by_name(lst)["sample-warehouse"]
    assert tb.note == "table bucket; created 2026-11-03" and tb.summary["BucketType"] == "Table"
    assert tb.arn == "arn:aws:s3tables:us-east-1:123456789012:bucket/sample-warehouse"
    assert by_name(lst)["logs-bkt~table"].summary["TableBucketName"] == "logs-bkt"
    assert names(ls(sh, "/us-west-2/s3")) == ["west-bkt", "west-tables"]


def test_table_bucket_listing_failure_is_a_note_not_a_failure():
    s = tables_world()
    sh, f, _ = make_shell(s.install)

    def denied(region, p):
        raise client_error("AccessDeniedException", "no", "ListTableBuckets", 403)

    f.on("s3tables", "ListTableBuckets", denied)
    sh.startup()
    lst = ls(sh, "/us-east-1/s3")
    assert lst.status == Status.OK and "logs-bkt" in names(lst) and "sample-warehouse" not in names(lst)
    assert "table buckets not listed" in (lst.note or "")


def test_table_bucket_is_a_directory_of_namespaces_and_tables():
    sh, f, _ = shell(tables_world())
    ls(sh, "/us-east-1/s3")
    n = len(f.calls)
    lst = ls(sh, TB)
    assert ops_since(f, n) == ["ListNamespaces"]
    assert names(lst) == ["empty_ns", "sales"]
    assert [e.name for e in lst.entries if e.hidden] == [".metadata.json"]
    assert by_name(lst)["sales"].kind == Kind.DIR and by_name(lst)["sales"].note == "created 2026-11-03"
    n = len(f.calls)
    tables = ls(sh, f"{TB}/sales")
    assert ops_since(f, n) == ["ListTables"]
    assert names(tables) == ["orders", "refunds"]
    t = by_name(tables)["orders"]
    assert t.kind == Kind.FILE and t.note == "modified 2026-11-03 23:10"
    assert ls(sh, f"{TB}/empty_ns").entries == []


def test_cat_table_and_table_bucket_metadata():
    sh, f, _ = shell(tables_world())
    ls(sh, "/us-east-1/s3")
    n = len(f.calls)
    out = cat(sh, f"{TB}/sales/orders")
    assert ops_since(f, n) == ["GetTable"]
    assert out["Name"] == "orders" and out["Namespace"] == "sales" and out["Format"] == "ICEBERG"
    assert out["MetadataLocation"] == "s3://meta/loc.json" and out["Data"].startswith("not shown")
    assert out["CreatedAt"] == "2026-11-03T22:10:00Z"
    meta = cat(sh, f"{TB}/.metadata.json")
    assert meta["name"] == "sample-warehouse" and meta["arn"].endswith(":bucket/sample-warehouse")
    assert sh.vfs.stat(TB)["resource_type"] == "AWS::S3Tables::TableBucket"


def test_table_bucket_deep_jump_without_listing():
    sh, f, _ = shell(tables_world())
    n = len(f.calls)
    lst = ls(sh, TB)
    # No general bucket of that name, then the table bucket by ARN, then its namespaces.
    assert ops_since(f, n) == ["HeadBucket", "GetTableBucket", "ListNamespaces"]
    assert names(lst) == ["empty_ns", "sales"]
    n = len(f.calls)
    assert names(ls(sh, f"{TB}/sales")) == ["orders", "refunds"]
    assert ops_since(f, n) == ["ListTables"]
    # The colliding table bucket is reached by its ~table name; the plain name stays the general bucket.
    assert names(ls(sh, "/us-east-1/s3/logs-bkt~table")) == []
    assert "logs" in names(ls(sh, "/us-east-1/s3/logs-bkt"))


def test_missing_table_bucket_namespace_and_table_say_so():
    sh, f, _ = shell(tables_world())
    res = sh.run("cd /us-east-1/s3/sample-nothing")
    assert not res.ok and "no such bucket: sample-nothing" in res.why
    res = sh.run("cd /us-east-1/s3/nothing~table")
    assert not res.ok and "no such bucket" in res.why and "NotFoundException" not in res.error
    res = sh.run(f"cd {TB}/nope_ns")
    assert not res.ok and "no such namespace" in res.why
    res = sh.run(f"cat {TB}/sales/nope")
    assert not res.ok and "no such table" in res.why
    res = sh.run(f"cd {TB}/.versions")
    assert not res.ok and "tables, not objects" in res.why


def test_table_bucket_revisit_makes_no_calls():
    sh, f, _ = shell(tables_world())
    ls(sh, "/us-east-1/s3")
    ls(sh, TB)
    ls(sh, f"{TB}/sales")
    n = len(f.calls)
    ls(sh, "/us-east-1/s3")
    ls(sh, TB)
    ls(sh, f"{TB}/sales")
    assert ops_since(f, n) == []



def test_bucket_listing_says_when_uploads_are_in_progress():
    sh, f, _ = shell()
    res = sh.run(f"ls -l {B}")
    assert "in-progress uploads (not objects yet): see .uploads/" in res.text
    assert "in-progress" not in (sh.run(f"ls {B}").text or "")  # plain ls stays a plain listing


def test_cat_on_a_bucket_prints_its_configuration_but_not_inside_hidden_dirs():
    sh, f, s = shell(start="/us-east-1", budget=30)
    res = sh.run("cat s3/empty-bkt")
    assert res.ok and res.output == sh.run("cat s3/empty-bkt/.metadata.json").output and res.output
    for d in (".versions", ".uploads"):
        res = sh.run(f"cat s3/logs-bkt/{d}")
        assert res.error == f"/us-east-1/s3/logs-bkt/{d}: Is a directory", res.error


def test_stat_takes_several_paths_and_keeps_going():
    sh, f, s = shell(start="/us-east-1", budget=30)
    res = sh.run("stat s3/empty-bkt s3/no-such-bkt s3/logs-bkt")
    assert not res.ok and res.error == "/us-east-1/s3/no-such-bkt: No such file or directory" + res.error.split(
        "No such file or directory", 1)[1]
    assert [o["path"] for o in res.output] == ["/us-east-1/s3/empty-bkt", "/us-east-1/s3/logs-bkt"]
    assert res.text.count("path: ") == 2


# Direct notifications expose configured routing, never inferred function effects.
def notification_world(sh, f, configs=None):
    response = {"LambdaFunctionConfigurations": configs or [{
        "Id": "release/upload", "LambdaFunctionArn": "arn:aws:lambda:us-east-1:123456789012:function:deploy",
        "Events": ["s3:ObjectCreated:*"],
        "Filter": {"Key": {"FilterRules": [{"Name": "prefix", "Value": "releases/"}]}},
    }]}
    f.on("s3", "GetBucketNotificationConfiguration", lambda r, p: response)
    return response


def test_notifications_lazy_cached_and_preserve_conditions():
    sh, f, _ = shell(catalog=True)
    response = notification_world(sh, f)
    n = len(f.calls)
    ls(sh, B)
    assert "GetBucketNotificationConfiguration" not in ops_since(f, n)
    listing = ls(sh, B + "/.notifications")
    assert listing.complete and listing.status == Status.OK
    path = B + "/.notifications/" + listing.entries[0].name
    details = by_name(ls(sh, path))
    assert details["relationship.json"].kind == Kind.FILE
    assert details["target"].kind == Kind.LINK
    assert details["target"].target == "/us-east-1/lambda/functions/deploy"
    doc = cat(sh, path + "/relationship.json")
    assert doc["configuration"] == response["LambdaFunctionConfigurations"][0]
    assert doc["downstreamChanges"] == "unknown" and doc["deliveryVerified"] is False
    assert doc["fetchedAt"] == listing.scanned_at
    assert sh.vfs.readlink(path + "/target") == "/us-east-1/lambda/functions/deploy"
    assert sh.vfs.resolve(path + "/target").path == "/us-east-1/lambda/functions/deploy"
    ls(sh, B + "/.notifications")
    assert ops_since(f, n).count("GetBucketNotificationConfiguration") == 1


def test_notifications_empty_is_scoped_and_denied_is_not_empty():
    sh, f, _ = shell()
    f.on("s3", "GetBucketNotificationConfiguration", lambda r, p: {
        "QueueConfigurations": [{"Id": "queue"}], "EventBridgeConfiguration": {}})
    listing = ls(sh, B + "/.notifications")
    assert listing.complete and listing.entries == []
    assert "1 SNS/SQS" in listing.note and "EventBridge enabled: true" in listing.note

    def denied(r, p):
        raise client_error("AccessDenied", "denied", "GetBucketNotificationConfiguration", 403)

    f.on("s3", "GetBucketNotificationConfiguration", denied)
    listing = ls(sh, B + "/.notifications", "refresh")
    assert listing.status == Status.DENIED and not listing.complete
    result = sh.run(f"cat {B}/.notifications/missing/relationship.json")
    assert not result.ok and "Permission denied" in result.error


@pytest.mark.parametrize("arn", [
    "arn:aws:lambda:us-east-1:123456789012:function:deploy:live",
    "arn:aws:lambda:us-east-1:999999999999:function:deploy",
])
def test_notifications_preserve_qualified_and_external_targets(arn):
    sh, f, _ = shell()
    notification_world(sh, f, [{"Id": "deploy", "Events": ["s3:ObjectCreated:Put"], "LambdaFunctionArn": arn}])
    listing = ls(sh, B + "/.notifications")
    assert sh.vfs.readlink(B + "/.notifications/" + listing.entries[0].name + "/target") == arn


def test_notifications_refresh_removes_old_targets_and_handles_duplicate_destinations():
    sh, f, _ = shell()
    response = notification_world(sh, f)
    config = response["LambdaFunctionConfigurations"][0]
    response["LambdaFunctionConfigurations"].append({**config, "Id": "another", "Events": ["s3:ObjectRemoved:*"]})
    listing = ls(sh, B + "/.notifications")
    assert len({e.name for e in listing.entries}) == 2
    old = listing.entries[0].name
    response["LambdaFunctionConfigurations"] = []
    assert ls(sh, B + "/.notifications", "refresh").entries == []
    assert not sh.run(f"cat {B}/.notifications/{old}/relationship.json").ok


def test_notification_reserved_key_and_unsupported_buckets():
    s = world().put("logs-bkt", ".notifications", size=71)
    sh, f, _ = shell(s)
    assert cat(sh, B + "/%00.notifications")["Key"] == ".notifications"
    assert not sh.run(f"ls {D}/.notifications").ok
    assert not sh.run("ls /us-east-1/s3/missing/.notifications").ok
    assert "GetBucketNotificationConfiguration" not in ops_since(f, 0)


def test_notification_budget_stop_and_walk_do_not_claim_discovery():
    sh, f, _ = shell(budget=200)
    notification_world(sh, f)
    n = len(f.calls)
    assert sh.run(f"find {B} -maxdepth 2").ok
    assert "GetBucketNotificationConfiguration" not in ops_since(f, n)
    ls(sh, B)
    sh.command_budget = 0
    result = sh.run(f"ls {B}/.notifications")
    assert not result.ok
    assert "GetBucketNotificationConfiguration" not in ops_since(f, n)


def test_notification_table_bucket_is_unsupported():
    sh, f, _ = shell(world().table_bucket("tables"))
    assert not sh.run("ls /us-east-1/s3/tables/.notifications").ok
    assert "GetBucketNotificationConfiguration" not in ops_since(f, 0)
