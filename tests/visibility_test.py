"""Object ACLs on a dedicated assets bucket, using signed and bare requests."""

import json
import os
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

import keys_test as keys
from public_access_test import DEFAULTS, expect
from s3 import server

BUCKET = "public-assets"
OBJ = {"Bucket": BUCKET, "Key": "avatars/first + ü.png"}
DATA = b"image-data"
FLAGS = {**DEFAULTS, "BlockPublicAcls": False, "IgnorePublicAcls": False}


def read(client, status=200, *, obj=OBJ, method="GET", query="", **headers):
    url = f"{client.meta.endpoint_url}/{obj['Bucket']}/{quote(obj['Key'])}{query}"
    req = urllib.request.Request(url, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            assert response.status == status
            assert response.headers["Cache-Control"] == "no-store"
            assert "sandbox" in response.headers["Content-Security-Policy"]
            assert "x-amz-meta-internal" not in response.headers
            return response.read()
    except urllib.error.HTTPError as exc:
        assert exc.code == status, exc
        return exc.read()


def visible(client):
    grants = client.get_object_acl(**OBJ)["Grants"]
    assert len(grants) == 2 and grants[1]["Permission"] == "READ"
    assert (
        grants[1]["Grantee"]["URI"] == "http://acs.amazonaws.com/groups/global/AllUsers"
    )
    assert read(client) == DATA
    assert read(client, method="HEAD") == b""
    assert read(client, 206, Range="bytes=1-3") == DATA[1:4]


def private(client):
    assert len(client.get_object_acl(**OBJ)["Grants"]) == 1
    read(client, 403)
    read(client, 403, method="HEAD")
    assert client.get_object(**OBJ)["Body"].read() == DATA


def block(client, **changes):
    client.put_public_access_block(
        Bucket=BUCKET, PublicAccessBlockConfiguration={**FLAGS, **changes}
    )


def start(client):
    client.create_bucket(Bucket=BUCKET, ObjectOwnership="BucketOwnerPreferred")
    expect(403, "AccessDenied", client.put_object, **OBJ, Body=DATA, ACL="public-read")
    block(client)
    client.put_object(
        **OBJ, Body=DATA, Metadata={"internal": "hidden"}, ACL="public-read"
    )
    visible(client)


def unchanged(path):
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def upgrade():
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp, "store")
        with server(str(data)) as (client, _):
            start(client)
            client.put_object_acl(**OBJ, ACL="private")
        # Before separate ACL records the grant lived in the object header.
        (path,) = (data / BUCKET).glob("*.obj")
        with path.open("r+b") as f:
            header = json.loads(f.readline())
            del header["acl_id"]
            header["public_read"] = True
            f.seek(0)
            f.write((json.dumps(header) + "\n").encode().ljust(16384))
        before = unchanged(path)
        with server(str(data)) as (client, _):
            visible(client)
            client.put_object_acl(**OBJ, ACL="private")
            private(client)
            assert unchanged(path) == before
        key = Path(tmp, "key")
        key.write_bytes(os.urandom(32))
        with server(str(data), KOOLER_SSE_KEY_FILE=str(key)) as (client, _):
            private(client)
            client.put_object_tagging(
                **OBJ, Tagging={"TagSet": [{"Key": "kind", "Value": "photo"}]}
            )
            private(client)
            client.put_object_acl(**OBJ, ACL="public-read")
            visible(client)
            client.put_object_acl(**OBJ, ACL="private")
            private(client)
    print(
        "Legacy public ACL revocation survived restart and encryption during tag update"
    )


def generations():
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp, "store")
        root = data / BUCKET
        records = root / ".acls"
        with server(str(data)) as (client, _):
            start(client)
            (path,) = root.glob("*.obj")
            before = unchanged(path)
            client.put_object_acl(**OBJ, ACL="private")
            private(client)
            assert not list(records.iterdir())
            client.put_object_acl(**OBJ, ACL="public-read")
            assert unchanged(path) == before
            (old,) = records.iterdir()
            stale = old.read_bytes()
            client.put_object(**OBJ, Body=DATA)
            assert not old.exists()
            old.write_bytes(stale)  # simulate interrupted cleanup
            private(client)
            old.unlink()
            client.put_object_acl(**OBJ, ACL="public-read")
        key = Path(tmp, "key")
        key.write_bytes(os.urandom(32))
        settings = {"KOOLER_SSE_KEY_FILE": str(key)}
        for cmd in ["encrypt", "verify"]:
            subprocess.run(
                ["./kooler", cmd],
                check=True,
                env=dict(os.environ, KOOLER_DATA=str(data), **settings),
            )
        with server(str(data), **settings) as (client, _):
            visible(client)
            before = unchanged(path)
            client.put_object_acl(**OBJ, ACL="private")
            private(client)
            client.put_object_acl(**OBJ, ACL="public-read")
            visible(client)
            assert unchanged(path) == before
            (record,) = records.iterdir()
            sealed = record.read_bytes()
            assert len(sealed) == 16384 and sealed.startswith(b"!")
            # Keep the public bit intact so only authentication rejects it.
            record.write_bytes(sealed.replace(b'"sha256":"e3', b'"sha256":"03'))
            assert record.read_bytes() != sealed
            read(client, 403)
            record.write_bytes(sealed)
            client.delete_object(**OBJ)
            assert not list(records.iterdir())
            client.delete_bucket(Bucket=BUCKET)
    print(
        "ACL updates left plaintext and encrypted payloads unchanged; stale and corrupt grants rejected"
    )


def standalone():
    with tempfile.TemporaryDirectory() as data:
        with server(data) as (client, _):
            start(client)
            for query in [
                "?acl",
                "?versionId=null",
                "?X-Amz-Signature=invalid",
                "?tagging",
            ]:
                read(client, 403, query=query)
            read(client, 403, Authorization="invalid")
            read(client, 403, method="PUT")
            read(client, 403, obj={"Bucket": BUCKET, "Key": ""})
            for flag in ["BlockPublicAcls", "IgnorePublicAcls"]:
                block(client, **{flag: True})
                read(client, 403)
                block(client)
                visible(client)
            client.put_bucket_request_payment(
                Bucket=BUCKET, RequestPaymentConfiguration={"Payer": "Requester"}
            )
            read(client, 403)
            client.put_bucket_request_payment(
                Bucket=BUCKET, RequestPaymentConfiguration={"Payer": "BucketOwner"}
            )
            client.put_bucket_ownership_controls(
                Bucket=BUCKET,
                OwnershipControls={
                    "Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]
                },
            )
            read(client, 403)
            client.put_bucket_ownership_controls(
                Bucket=BUCKET,
                OwnershipControls={"Rules": [{"ObjectOwnership": "ObjectWriter"}]},
            )
            deny = {
                "Effect": "Deny",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": f"arn:aws:s3:::{BUCKET}/avatars/*",
            }
            client.put_bucket_policy(
                Bucket=BUCKET,
                Policy=json.dumps({"Version": "2012-10-17", "Statement": [deny]}),
            )
            read(client, 403)
            client.delete_bucket_policy(Bucket=BUCKET)
            visible(client)
            writer = keys.scoped(
                client, keys.command(client, "user-add", "writer", BUCKET, "write")
            )
            expect(
                403,
                "AccessDenied",
                writer.put_object,
                **OBJ,
                Body=b"x",
                ACL="public-read",
            )
            expect(403, "AccessDenied", writer.put_object_acl, **OBJ, ACL="public-read")
            grant = {
                "Effect": "Allow",
                "Principal": {"AWS": "writer"},
                "Action": ["s3:GetObjectAcl", "s3:PutObjectAcl"],
                "Resource": f"arn:aws:s3:::{BUCKET}/avatars/*",
            }
            client.put_bucket_policy(
                Bucket=BUCKET,
                Policy=json.dumps({"Version": "2012-10-17", "Statement": [grant]}),
            )
            writer.put_object_acl(**OBJ, ACL="private")
            private(writer)
            writer.put_object(**OBJ, Body=DATA, ACL="public-read")
            visible(writer)
            copy = {"Bucket": BUCKET, "Key": "copy"}
            client.copy_object(**copy, CopySource=OBJ)
            expect(
                403, "AccessDenied", writer.put_object_acl, **copy, ACL="public-read"
            )
            client.delete_bucket_policy(Bucket=BUCKET)
            read(client, 403, obj=copy)
            client.put_bucket_versioning(
                Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
            )
            saved = client.put_object(**OBJ, Body=DATA, ACL="public-read")
            client.put_object(**OBJ, Body=DATA)
            private(client)
            old = dict(**OBJ, VersionId=saved["VersionId"])
            assert len(client.get_object_acl(**old)["Grants"]) == 2
            client.put_object_acl(**old, ACL="private")
            assert len(client.get_object_acl(**old)["Grants"]) == 1
            client.put_object_acl(**OBJ, ACL="public-read")
        with server(data) as (client, _):
            visible(client)
            client.put_object_acl(**OBJ, ACL="private")
            private(client)
            upload = dict(
                **OBJ,
                UploadId=client.create_multipart_upload(**OBJ, ACL="public-read")[
                    "UploadId"
                ],
            )
            tag = client.upload_part(**upload, PartNumber=1, Body=DATA)["ETag"]
            complete = dict(
                **upload, MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": tag}]}
            )
            block(client, BlockPublicAcls=True)
            expect(403, "AccessDenied", client.complete_multipart_upload, **complete)
            block(client)
            client.complete_multipart_upload(**complete)
            visible(client)
            client.delete_object(**OBJ)
            read(client, 403)
    print(
        "Public assets: ACLs, scoped access, anonymous GET/HEAD, ranges, revocation, policy, versioning and multipart passed"
    )


if __name__ == "__main__":
    upgrade()
    generations()
    standalone()
