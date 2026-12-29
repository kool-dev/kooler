"""Signed S3 Object Ownership tests for the single-account storage model."""

import tempfile

from public_access_test import expect
from s3 import bucket, server

ENFORCED = "BucketOwnerEnforced"
PREFERRED = "BucketOwnerPreferred"
WRITER = "ObjectWriter"
FULL = "bucket-owner-full-control"


def controls(mode):
    return {"Rules": [{"ObjectOwnership": mode}]}


def configure(client, name, mode):
    client.put_bucket_ownership_controls(Bucket=name, OwnershipControls=controls(mode))


def check(client, name, mode):
    response = client.get_bucket_ownership_controls(Bucket=name)
    assert response["OwnershipControls"] == controls(mode)


def missing(client, name):
    expect(
        404,
        "OwnershipControlsNotFoundError",
        client.get_bucket_ownership_controls,
        Bucket=name,
    )


def enforced(client, name):
    check(client, name, ENFORCED)
    obj = {"Bucket": name, "Key": "ownership-probe"}
    expect(
        400,
        "AccessControlListNotSupported",
        client.put_object,
        **obj,
        Body=b"blocked",
        ACL="private",
    )
    expect(
        400,
        "AccessControlListNotSupported",
        client.create_multipart_upload,
        **obj,
        ACL="private",
    )
    expect(
        400,
        "AccessControlListNotSupported",
        client.put_bucket_acl,
        Bucket=name,
        ACL="private",
    )
    assert client.list_objects_v2(Bucket=name, Prefix=obj["Key"])["KeyCount"] == 0


def private_acl_headers(client, obj):
    # Ceph's raw response and canned ACL cases assume private ACLs are
    # accepted on new buckets. Exercise those paths with ACLs enabled.
    for acl in ("public-read", "public-read-write", "authenticated-read"):
        expect(403, "AccessDenied", client.put_object, **obj, Body=b"blocked", ACL=acl)
    client.put_object(**obj, Body=b"saved", ACL="private")
    response = client.get_object(
        **obj,
        ResponseCacheControl="no-cache",
        ResponseContentDisposition="attachment",
        ResponseContentEncoding="aaa",
        ResponseContentLanguage="esperanto",
        ResponseContentType="foo/bar",
    )
    headers = response["ResponseMetadata"]["HTTPHeaders"]
    assert response["Body"].read() == b"saved"
    assert headers["content-type"] == "foo/bar"
    assert headers["content-disposition"] == "attachment"
    assert headers["content-language"] == "esperanto"
    assert headers["content-encoding"] == "aaa"
    assert headers["cache-control"] == "no-cache"


def standalone():
    with tempfile.TemporaryDirectory() as data:
        with server(data) as (client, _):
            expect(
                404, "NoSuchBucket", client.get_bucket_ownership_controls, Bucket=bucket
            )
            expect(
                400,
                "InvalidArgument",
                client.create_bucket,
                Bucket=bucket,
                ObjectOwnership="Unknown",
            )
            expect(
                400,
                "InvalidBucketAclWithObjectOwnership",
                client.create_bucket,
                Bucket=bucket,
                ObjectOwnership=ENFORCED,
                ACL="public-read",
            )
            client.create_bucket(Bucket=bucket)
            enforced(client, bucket)
            obj = {"Bucket": bucket, "Key": "private"}
            client.put_object(**obj, Body=b"saved", ACL=FULL)
            expect(
                400,
                "AccessControlListNotSupported",
                client.put_object_acl,
                **obj,
                ACL=FULL,
            )
            expect(
                400,
                "AccessControlListNotSupported",
                client.copy_object,
                Bucket=bucket,
                Key="copy",
                CopySource=obj,
                ACL="private",
            )
            client.copy_object(Bucket=bucket, Key="copy", CopySource=obj, ACL=FULL)
            owner = client.get_bucket_acl(Bucket=bucket)["Owner"]
            assert client.get_object_acl(**obj)["Owner"] == owner
            for mode in [PREFERRED, WRITER]:
                configure(client, bucket, mode)
                check(client, bucket, mode)
                private_acl_headers(client, obj)
                client.put_object_acl(**obj, ACL="private")
                client.put_bucket_acl(Bucket=bucket, ACL="private")
                assert client.get_object_acl(**obj)["Owner"] == owner
            expect(
                403,
                "AccessDenied",
                client.delete_bucket_ownership_controls,
                Bucket=bucket,
                ExpectedBucketOwner="wrong",
            )
            for invalid in [
                controls("Invalid"),
                {"Rules": controls(WRITER)["Rules"] * 2},
            ]:
                expect(
                    400,
                    "MalformedXML",
                    client.put_bucket_ownership_controls,
                    Bucket=bucket,
                    OwnershipControls=invalid,
                )
            check(client, bucket, WRITER)
            client.create_bucket(Bucket="explicit-mode", ObjectOwnership=PREFERRED)
            client.create_bucket(Bucket="explicit-mode")
            check(client, "explicit-mode", PREFERRED)
            client.delete_bucket(Bucket="explicit-mode")
        with server(data) as (client, _):
            check(client, bucket, WRITER)
            configure(client, bucket, ENFORCED)
            enforced(client, bucket)
            assert client.get_object(**obj)["Body"].read() == b"saved"
            client.delete_bucket_ownership_controls(Bucket=bucket)
            client.delete_bucket_ownership_controls(Bucket=bucket)
            missing(client, bucket)
            client.put_object(**obj, Body=b"legacy", ACL="private")
        with server(data) as (client, _):
            missing(client, bucket)
            assert client.get_object(**obj)["Body"].read() == b"legacy"
    print(
        "Signed ownership controls, ACL enforcement, copy, multipart, restart and deletion passed"
    )


if __name__ == "__main__":
    standalone()
