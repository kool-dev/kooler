"""Signed bucket logging requests and ordinary S3 reads of delivered records."""

import json
import re
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from botocore.exceptions import ClientError
from public_access_test import expect
from s3 import server

SOURCE = "log-source"
DEST = "log-target"
PREFIX = "events & data/"
CONFIG = {
    "TargetBucket": DEST,
    "TargetPrefix": PREFIX,
    "TargetObjectKeyFormat": {"SimplePrefix": {}},
}
OBJ = {"Bucket": SOURCE, "Key": 'folder/ü + "abc"'}


def configure(client, config=CONFIG):
    client.put_bucket_logging(
        Bucket=SOURCE, BucketLoggingStatus={"LoggingEnabled": config}
    )
    assert client.get_bucket_logging(Bucket=SOURCE)["LoggingEnabled"] == config


def keys(client):
    records = client.list_objects_v2(Bucket=DEST, Prefix=PREFIX)
    return [o["Key"] for o in records.get("Contents", [])]


def record(client, request_id, operation, status, encrypted=False):
    matches = [k for k in keys(client) if k.endswith("-" + request_id)]
    assert len(matches) == 1, matches
    result = client.get_object(Bucket=DEST, Key=matches[0])
    if encrypted:
        assert result["ServerSideEncryption"] == "AES256"
    line = result["Body"].read().decode()
    assert line.count("\n") == 1 and line.endswith("\n")
    assert f" {SOURCE} [" in line and f" {request_id} REST.{operation} " in line, line
    assert f'HTTP/1.1" {status} ' in line, line
    assert "X-Amz-" not in line and "test-secret" not in line and "?" not in line
    return line


def start(client):
    for name in [SOURCE, DEST]:
        client.create_bucket(Bucket=name)
    assert "LoggingEnabled" not in client.get_bucket_logging(Bucket=SOURCE)
    configure(client)
    return client.put_object(**OBJ, Body=b"hello")["ResponseMetadata"]["RequestId"]


def read(client):
    response = client.get_object(**OBJ)
    assert response["Body"].read() == b"hello"
    return response["ResponseMetadata"]["RequestId"]


def disable(client):
    client.put_bucket_logging(Bucket=SOURCE, BucketLoggingStatus={})
    assert "LoggingEnabled" not in client.get_bucket_logging(Bucket=SOURCE)
    before = keys(client)
    read(client)
    assert keys(client) == before


def standalone():
    with tempfile.TemporaryDirectory() as data:
        with server(data) as (client, _):
            first = start(client)
            assert quote(OBJ["Key"], safe="") in record(
                client, first, "PUT.OBJECT", 200
            )
            for invalid in (SOURCE, "missing-bucket"):
                expect(
                    400,
                    "InvalidTargetBucketForLogging",
                    client.put_bucket_logging,
                    Bucket=SOURCE,
                    BucketLoggingStatus={
                        "LoggingEnabled": {**CONFIG, "TargetBucket": invalid}
                    },
                )
            expect(
                403,
                "AccessDenied",
                client.put_bucket_logging,
                Bucket=SOURCE,
                ExpectedBucketOwner="wrong",
                BucketLoggingStatus={},
            )
            assert client.get_bucket_logging(Bucket=SOURCE)["LoggingEnabled"] == CONFIG
            url = client.generate_presigned_url("get_object", Params=OBJ)
            with urllib.request.urlopen(url, timeout=5) as response:
                assert response.read() == b"hello"
                request_id = response.headers["x-amz-request-id"]
            assert "200 - 5 " in record(client, request_id, "GET.OBJECT", 200)
            try:
                client.get_object(Bucket=SOURCE, Key="absent")
                raise AssertionError("unexpected object")
            except ClientError as exc:
                failed = exc.response["ResponseMetadata"]["RequestId"]
            assert "404 NoSuchKey " in record(client, failed, "GET.OBJECT", 404)
            assert len(keys(client)) == 3
        with server(data) as (client, _):
            assert client.get_bucket_logging(Bucket=SOURCE)["LoggingEnabled"] == CONFIG
            with ThreadPoolExecutor(4) as pool:
                ids = list(pool.map(read, [client] * 8))
            assert len(set(ids)) == 8 and len(keys(client)) == 11
            for request_id in ids:
                record(client, request_id, "GET.OBJECT", 200)
            for date in ("EventTime", "DeliveryTime"):
                configure(
                    client,
                    {
                        **CONFIG,
                        "TargetObjectKeyFormat": {
                            "PartitionedPrefix": {"PartitionDateSource": date}
                        },
                    },
                )
                request_id = read(client)
                [key] = [k for k in keys(client) if k.endswith(request_id)]
                assert re.search(r"/us-east-1/log-source/\d{4}/\d\d/\d\d/", key)
                if date == "EventTime":
                    assert "-00-00-00-" in key
            # Destination policy changes must take effect before the next write.
            client.put_bucket_policy(
                Bucket=DEST,
                Policy=json.dumps(
                    {
                        "Version": "2012-10-17",
                        "Statement": [
                            {
                                "Effect": "Deny",
                                "Principal": "*",
                                "Action": "s3:PutObject",
                                "Resource": f"arn:aws:s3:::{DEST}/*",
                            }
                        ],
                    }
                ),
            )
            before = keys(client)
            read(client)
            assert keys(client) == before
            client.delete_bucket_policy(Bucket=DEST)
            disable(client)
            configure(client)
            for key in keys(client):
                client.delete_object(Bucket=DEST, Key=key)
            client.delete_bucket(Bucket=DEST)
            client.create_bucket(Bucket=DEST)
            read(client)
            assert not keys(client)
            client.delete_object(**OBJ)
            client.delete_bucket(Bucket=SOURCE)
    print(
        "Signed log delivery, redaction, concurrency, partitioning, revocation and destination recreation passed"
    )


if __name__ == "__main__":
    standalone()
