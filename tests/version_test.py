import json
import tempfile
from datetime import UTC, datetime, timedelta

from botocore.exceptions import ClientError
from s3 import bucket, obj, server

with tempfile.TemporaryDirectory() as data:
    with server(data) as (s3, _):
        s3.create_bucket(Bucket=bucket)
        s3.put_bucket_versioning(
            Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
        )
        assert s3.get_bucket_versioning(Bucket=bucket)["Status"] == "Enabled"
        first = s3.put_object(**obj, Body=b"first")["VersionId"]
        second = s3.put_object(**obj, Body=b"second")["VersionId"]
        assert first != second
        copy = s3.copy_object(
            Bucket=bucket, Key="copied", CopySource=dict(**obj, VersionId=first)
        )
        assert copy["CopySourceVersionId"] == first
        assert s3.get_object(Bucket=bucket, Key="copied")["Body"].read() == b"first"
        s3.delete_object(Bucket=bucket, Key="copied", VersionId=copy["VersionId"])
        assert s3.get_object(**obj, VersionId=first)["Body"].read() == b"first"
        marker = s3.delete_object(**obj)
        assert marker["DeleteMarker"]
        assert not s3.list_objects_v2(Bucket=bucket).get("Contents")
    with server(data) as (s3, _):
        listing = s3.list_object_versions(Bucket=bucket)
        assert listing["DeleteMarkers"][0]["IsLatest"]
        pages = s3.get_paginator("list_object_versions").paginate(
            Bucket=bucket, PaginationConfig={"PageSize": 1}
        )
        assert [v["VersionId"] for page in pages for v in page.get("Versions", [])] == [
            second,
            first,
        ]
        assert [v["VersionId"] for v in listing["Versions"]] == [second, first]
        s3.delete_object(**obj, VersionId=marker["VersionId"])
        assert s3.get_object(**obj)["Body"].read() == b"second"
        s3.delete_object(**obj, VersionId=second)
        assert s3.get_object(**obj)["Body"].read() == b"first"
        s3.delete_object(**obj, VersionId=first)
        s3.delete_bucket(Bucket=bucket)
        s3.create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=True)
        assert (
            s3.get_object_lock_configuration(Bucket=bucket)["ObjectLockConfiguration"][
                "ObjectLockEnabled"
            ]
            == "Enabled"
        )
        tags = [{"Key": "group", "Value": "one & two"}]
        s3.put_bucket_tagging(Bucket=bucket, Tagging={"TagSet": tags})
        assert s3.get_bucket_tagging(Bucket=bucket)["TagSet"] == tags
        put = s3.put_object(
            **obj,
            Body=b"old",
            ObjectLockLegalHoldStatus="ON",
            Tagging="group=one%20%26%20two",
        )
        version = dict(**obj, VersionId=put["VersionId"])
        assert s3.get_object_tagging(**version)["TagSet"] == tags
        s3.put_object(**obj, Body=b"new")
        try:
            s3.delete_object(**version)
            raise AssertionError("removed held version")
        except ClientError as error:
            assert error.response["Error"]["Code"] == "AccessDenied"
        temporary = s3.put_object(Bucket=bucket, Key="temporary", Body=b"unlocked")
        batch = s3.delete_objects(
            Bucket=bucket,
            Delete={
                "Quiet": True,
                "Objects": [
                    {"Key": obj["Key"], "VersionId": put["VersionId"]},
                    {"Key": "temporary", "VersionId": temporary["VersionId"]},
                ],
            },
        )
        assert "Deleted" not in batch
        assert batch["Errors"] == [
            {
                "Key": obj["Key"],
                "VersionId": put["VersionId"],
                "Code": "AccessDenied",
                "Message": "Access Denied",
            }
        ]
        assert "Versions" not in s3.list_object_versions(
            Bucket=bucket, Prefix="temporary"
        )
        s3.put_object_legal_hold(**version, LegalHold={"Status": "OFF"})
        s3.delete_object(**version)
        s3.put_object_tagging(**obj, Tagging={"TagSet": tags})
        assert s3.get_object_tagging(**obj)["TagSet"] == tags
        s3.delete_object_tagging(**obj)
        assert not s3.get_object_tagging(**obj)["TagSet"]
        until = datetime.now(UTC) + timedelta(days=1)
        s3.put_object_retention(
            **obj, Retention={"Mode": "COMPLIANCE", "RetainUntilDate": until}
        )
        assert s3.get_object_retention(**obj)["Retention"]["Mode"] == "COMPLIANCE"
        try:
            s3.delete_object(**obj, VersionId=s3.head_object(**obj)["VersionId"])
            raise AssertionError("deleted retained version")
        except ClientError as error:
            assert error.response["Error"]["Code"] == "AccessDenied"
print("Version history passed")

with tempfile.TemporaryDirectory() as data, server(data) as (s3, _):
    s3.create_bucket(Bucket=bucket)
    s3.put_bucket_versioning(
        Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
    )
    old = s3.put_object(**obj, Body=b"old")
    current = s3.put_object(**obj, Body=b"current")
    target = {**obj, "VersionId": old["VersionId"]}
    stale = {"IfMatch": current["ETag"], "IfMatchSize": 3}
    try:
        s3.delete_object(**target, **stale)
        raise AssertionError("current ETag authorized deletion of an older version")
    except ClientError as error:
        assert error.response["Error"]["Code"] == "PreconditionFailed"
    assert s3.get_object(**target)["Body"].read() == b"old"
    # One failing predicate must leave that generation intact even in
    # quiet mode. Other matching entries in the batch still succeed.
    batch = [
        {
            "Key": obj["Key"],
            "VersionId": old["VersionId"],
            "ETag": old["ETag"],
            "Size": 7,
        },
        {
            "Key": obj["Key"],
            "VersionId": current["VersionId"],
            "ETag": current["ETag"],
            "Size": 7,
        },
    ]
    result = s3.delete_objects(Bucket=bucket, Delete={"Objects": batch, "Quiet": True})
    assert "Deleted" not in result
    assert len(result["Errors"]) == 1
    assert result["Errors"][0]["VersionId"] == old["VersionId"]
    assert result["Errors"][0]["Code"] == "PreconditionFailed"
    assert s3.get_object(**obj)["Body"].read() == b"old"
    assert len(s3.list_object_versions(Bucket=bucket)["Versions"]) == 1
print("Archived conditional delete and mixed quiet batch passed")


def forbidden(operation, **params):
    try:
        operation(**params)
    except ClientError as error:
        assert error.response["Error"]["Code"] == "AccessDenied", error
    else:
        raise AssertionError("mutation of protected version succeeded")


with tempfile.TemporaryDirectory() as data:
    with server(data) as (s3, _):
        s3.create_bucket(Bucket=bucket)
        s3.put_bucket_versioning(
            Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
        )
        config = {
            "ObjectLockEnabled": "Enabled",
            "Rule": {"DefaultRetention": {"Mode": "GOVERNANCE", "Days": 2}},
        }
        s3.put_object_lock_configuration(Bucket=bucket, ObjectLockConfiguration=config)
        saved = s3.put_object(**obj, Body=b"protected")
        version = dict(**obj, VersionId=saved["VersionId"])
        head = s3.head_object(**version)
        assert head["ObjectLockMode"] == "GOVERNANCE"
        assert head["ObjectLockRetainUntilDate"] - head["LastModified"] >= timedelta(
            days=2
        )
        copied = s3.copy_object(Bucket=bucket, Key="copy", CopySource=version)
        assert (
            s3.head_object(Bucket=bucket, Key="copy", VersionId=copied["VersionId"])[
                "ObjectLockMode"
            ]
            == "GOVERNANCE"
        )
        s3.put_bucket_policy(
            Bucket=bucket,
            Policy=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Deny",
                            "Principal": "*",
                            "Action": "s3:BypassGovernanceRetention",
                            "Resource": f"arn:aws:s3:::{bucket}/*",
                        }
                    ],
                }
            ),
        )
        forbidden(s3.delete_object, **version, BypassGovernanceRetention=True)
        forbidden(
            s3.delete_objects,
            Bucket=bucket,
            Delete={"Objects": [{"Key": obj["Key"], "VersionId": saved["VersionId"]}]},
            BypassGovernanceRetention=True,
        )
        forbidden(
            s3.put_object_retention,
            **version,
            Retention={},
            BypassGovernanceRetention=True,
        )
        s3.delete_bucket_policy(Bucket=bucket)
        s3.put_object_legal_hold(**version, LegalHold={"Status": "ON"})
        forbidden(s3.delete_object, **version, BypassGovernanceRetention=True)
        s3.put_object_legal_hold(**version, LegalHold={"Status": "OFF"})
        s3.put_object_retention(**version, Retention={}, BypassGovernanceRetention=True)
        s3.delete_object(**version)
        config["Rule"]["DefaultRetention"] = {"Mode": "COMPLIANCE", "Years": 1}
        s3.put_object_lock_configuration(Bucket=bucket, ObjectLockConfiguration=config)
    with server(data) as (s3, _):
        assert (
            s3.get_object_lock_configuration(Bucket=bucket)["ObjectLockConfiguration"]
            == config
        )
        result = s3.put_object(**obj, Body=b"cannot shorten")
        version = dict(**obj, VersionId=result["VersionId"])
        assert s3.head_object(**version)["ObjectLockMode"] == "COMPLIANCE"
        forbidden(
            s3.put_object_retention,
            **version,
            Retention={},
            BypassGovernanceRetention=True,
        )
        forbidden(s3.delete_object, **version, BypassGovernanceRetention=True)
print("Default retention, bypass policy, compliance and legal holds passed")

with tempfile.TemporaryDirectory() as data, server(data) as (s3, _):
    s3.create_bucket(Bucket=bucket)
    s3.put_bucket_versioning(
        Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
    )
    prefix = "ü +%&/"
    for name in ["a/1", "a/2", "b", "b", "c/1", "z"]:
        s3.put_object(Bucket=bucket, Key=prefix + name, Body=b"data")
    marker = s3.delete_object(Bucket=bucket, Key=prefix + "b")
    pages = list(
        s3.get_paginator("list_object_versions").paginate(
            Bucket=bucket,
            Prefix=prefix,
            Delimiter="/",
            PaginationConfig={"PageSize": 1},
        )
    )
    assert len(pages) == 6
    assert pages[0]["CommonPrefixes"] == [{"Prefix": prefix + "a/"}]
    assert pages[1]["KeyMarker"] == prefix + "a/"
    assert pages[1]["DeleteMarkers"][0]["VersionId"] == marker["VersionId"]
    assert pages[2]["VersionIdMarker"] == marker["VersionId"]
    assert pages[2]["Versions"][0]["VersionId"] != pages[3]["Versions"][0]["VersionId"]
    assert pages[4]["CommonPrefixes"] == [{"Prefix": prefix + "c/"}]
    assert pages[5]["Versions"][0]["Key"] == prefix + "z"
    assert not pages[5]["IsTruncated"]
    encoded = s3.list_object_versions(Bucket=bucket, Prefix=prefix, EncodingType="url")
    assert encoded["Prefix"] == "%C3%BC%20%2B%25%26/"
    assert encoded["Versions"][0]["Key"] == encoded["Prefix"] + "a/1"
print("Version pagination and URL encoding passed")

with tempfile.TemporaryDirectory() as data:
    with server(data) as (s3, _):
        s3.create_bucket(Bucket=bucket)
        s3.put_bucket_versioning(
            Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
        )
        upload = dict(**obj, UploadId=s3.create_multipart_upload(**obj)["UploadId"])
        etag = s3.upload_part(**upload, PartNumber=1, Body=b"retry")["ETag"]
        body = {"Parts": [{"PartNumber": 1, "ETag": etag}]}
        original = s3.complete_multipart_upload(
            **upload, MultipartUpload=body, IfNoneMatch="*"
        )
    with server(data) as (s3, _):
        retry = s3.complete_multipart_upload(
            **upload, MultipartUpload=body, IfNoneMatch="*"
        )
        assert (
            retry["VersionId"] == original["VersionId"]
            and retry["ETag"] == original["ETag"]
        )
        assert len(s3.list_object_versions(Bucket=bucket)["Versions"]) == 1
        body["Parts"][0]["ETag"] = '"123"'
        try:
            s3.complete_multipart_upload(**upload, MultipartUpload=body)
            raise AssertionError("accepted a different completion body")
        except ClientError as error:
            assert error.response["Error"]["Code"] == "NoSuchUpload"
print("Idempotent multipart completion passed")
