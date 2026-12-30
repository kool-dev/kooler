import json
import os
import subprocess
import tempfile
from pathlib import Path

from botocore.exceptions import ClientError
from s3 import bucket, server

with tempfile.TemporaryDirectory() as data:
    folder = Path(data, bucket)
    with server(data) as (s3, _):
        s3.create_bucket(Bucket=bucket)
        rule = {
            "ID": "temporary",
            "Status": "Enabled",
            "Filter": {"Prefix": "temp/"},
            "Expiration": {"Days": 3},
            "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1},
        }
        s3.put_bucket_lifecycle_configuration(
            Bucket=bucket, LifecycleConfiguration={"Rules": [rule]}
        )
        assert s3.get_bucket_lifecycle_configuration(Bucket=bucket)["Rules"] == [rule]
        try:
            invalid = {**rule, "Filter": {"Tag": {"Key": "expire", "Value": "yes"}}}
            s3.put_bucket_lifecycle_configuration(
                Bucket=bucket, LifecycleConfiguration={"Rules": [invalid]}
            )
            raise AssertionError("unsupported filter accepted")
        except ClientError as error:
            assert error.response["Error"]["Code"] == "InvalidRequest"
        for key in ["temp/old", "keep/old", "temp/recent"]:
            s3.put_object(Bucket=bucket, Key=key, Body=b"data")
        s3.create_multipart_upload(Bucket=bucket, Key="temp/upload")
    for path in [*folder.glob("*.obj"), *folder.glob("upload-*/info")]:
        with path.open("r+b") as f:
            meta = json.loads(f.readline())
            if meta["key"] == "temp/recent":
                continue
            meta["modified"] = "2001-01-01T00:00:00Z"
            f.seek(0)
            f.write(json.dumps(meta).encode() + b"\n")
            if path.name == "info":
                f.truncate()
    subprocess.run(
        ["./kooler", "maintain", "--once"],
        env=dict(os.environ, KOOLER_DATA=data),
        check=True,
    )
    with server(data) as (s3, _):
        assert [v["Key"] for v in s3.list_objects_v2(Bucket=bucket)["Contents"]] == [
            "keep/old",
            "temp/recent",
        ]
        assert not s3.list_multipart_uploads(Bucket=bucket).get("Uploads")
        s3.delete_bucket_lifecycle(Bucket=bucket)
print("Lifecycle passed")

with tempfile.TemporaryDirectory() as data:
    folder = Path(data, bucket)
    with server(data) as (s3, _):
        s3.create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=True)
        rules = [
            {
                "ID": "history",
                "Status": "Enabled",
                "Filter": {"Prefix": "history/"},
                "NoncurrentVersionExpiration": {
                    "NoncurrentDays": 3,
                    "NewerNoncurrentVersions": 1,
                },
            },
            {
                "ID": "markers",
                "Status": "Enabled",
                "Filter": {},
                "Expiration": {"ExpiredObjectDeleteMarker": True},
            },
            {
                "ID": "tag",
                "Status": "Enabled",
                "Filter": {"Tag": {"Key": "expire", "Value": "yes"}},
                "Expiration": {"Date": "2020-01-01"},
            },
            {
                "ID": "size",
                "Status": "Enabled",
                "Filter": {"ObjectSizeGreaterThan": 10},
                "Expiration": {"Date": "2020-01-01"},
            },
            {
                "Status": "Enabled",
                "Filter": {
                    "And": {
                        "Prefix": "range/",
                        "Tags": [{"Key": "job", "Value": "done"}],
                        "ObjectSizeGreaterThan": 3,
                        "ObjectSizeLessThan": 5,
                    }
                },
                "Expiration": {"Date": "2020-01-01"},
            },
        ]
        s3.put_bucket_lifecycle_configuration(
            Bucket=bucket, LifecycleConfiguration={"Rules": rules}
        )
        versions = []
        for i in range(5):
            versions.append(
                s3.put_object(
                    Bucket=bucket,
                    Key="history/key",
                    Body=bytes([i]),
                    ObjectLockLegalHoldStatus="ON" if i == 0 else "OFF",
                )["VersionId"]
            )
        s3.delete_object(Bucket=bucket, Key="orphan")
        s3.put_object(Bucket=bucket, Key="hidden", Body=b"old")
        s3.delete_object(Bucket=bucket, Key="hidden")
        s3.put_object(Bucket=bucket, Key="tagged", Tagging="expire=yes", Body=b"tiny")
        s3.put_object(Bucket=bucket, Key="kept", Tagging="expire=no", Body=b"0" * 10)
        s3.put_object(Bucket=bucket, Key="large", Body=b"0" * 11)
        for name, size in [
            ("range/low", 3),
            ("range/match", 4),
            ("range/high", 5),
            ("other", 4),
        ]:
            s3.put_object(Bucket=bucket, Key=name, Tagging="job=done", Body=bytes(size))
        s3.put_object(
            Bucket=bucket, Key="range/live", Tagging="job=live", Body=bytes(4)
        )
    # Make three archived versions old. Version 2 was superseded just now,
    # so it must survive even though its own LastModified predates the rule.
    for path in folder.glob("history-*/*.ver"):
        with path.open("r+b") as f:
            meta = json.loads(f.readline())
            if meta["version"] not in versions[:3]:
                continue
            meta["modified"] = f"200{versions.index(meta['version'])}-01-01T00:00:00Z"
            f.seek(0)
            f.write(json.dumps(meta).encode() + b"\n")
    for _ in range(2):
        subprocess.run(
            ["./kooler", "maintain", "--once"],
            env=dict(os.environ, KOOLER_DATA=data),
            check=True,
        )
    with server(data) as (s3, _):
        history = s3.list_object_versions(Bucket=bucket)
        assert {m["Key"] for m in history["DeleteMarkers"]} == {
            "hidden",
            "tagged",
            "large",
            "range/match",
        }
        assert [
            v["VersionId"] for v in history["Versions"] if v["Key"] == "history/key"
        ] == [versions[4], versions[3], versions[2], versions[0]]
        assert s3.get_object(Bucket=bucket, Key="kept")["Body"].read() == b"0" * 10
print("Date, size, tag, orphan marker and noncurrent lifecycle safeguards passed")
