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
