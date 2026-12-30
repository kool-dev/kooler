"""Exercise S3 bucket ABAC through signed requests and retained credentials."""

import json
import os
import sys
import tempfile
from pathlib import Path

from benchmark import deployment, docker, ready
from keys_test import command, scoped
from public_access_test import expect
from recovery_bench import seed
from s3 import bucket, obj, server

TAGS = {"TagSet": [{"Key": "team", "Value": "blue"}]}
ARN = f"arn:aws:s3:::{bucket}"


def status(client, expected):
    assert client.get_bucket_abac(Bucket=bucket)["AbacStatus"] == {"Status": expected}


def configure(client):
    expect(404, "NoSuchBucket", client.get_bucket_abac, Bucket=bucket)
    client.create_bucket(Bucket=bucket)
    status(client, "Disabled")
    client.put_bucket_tagging(Bucket=bucket, Tagging=TAGS)
    client.put_object(**obj, Body=b"protected")
    guest = command(client, "user-add", "guest", "other-bucket", "read")
    reader = command(client, "user-add", "reader", bucket, "read")
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Principal": "guest",
                "Effect": "Allow",
                "Resource": ARN,
                "Action": "s3:GetBucketAbac",
            },
            {
                "Principal": "guest",
                "Effect": "Allow",
                "Resource": ARN + "/*",
                "Action": "s3:GetObject",
                "Condition": {"StringEquals": {"aws:ResourceTag/team": "blue"}},
            },
            {
                "Principal": "reader",
                "Effect": "Deny",
                "Resource": ARN + "/*",
                "Action": "s3:GetObject",
                "Condition": {"StringEquals": {"s3:BucketTag/team": "blue"}},
            },
        ],
    }
    client.put_bucket_policy(Bucket=bucket, Policy=json.dumps(policy))
    viewer = scoped(client, guest)
    status(viewer, "Disabled")
    expect(
        403,
        "AccessDenied",
        viewer.put_bucket_abac,
        Bucket=bucket,
        AbacStatus={"Status": "Enabled"},
    )
    expect(403, "AccessDenied", viewer.get_object, **obj)
    assert scoped(client, reader).get_object(**obj)["Body"].read() == b"protected"
    client.put_bucket_abac(Bucket=bucket, AbacStatus={"Status": "Enabled"})
    expect(
        400,
        "MalformedXML",
        client.put_bucket_abac,
        Bucket=bucket,
        AbacStatus={"Status": "Invalid"},
    )
    expect(
        403,
        "AccessDenied",
        client.get_bucket_abac,
        Bucket=bucket,
        ExpectedBucketOwner="000000000001",
    )
    expect(400, "InvalidRequest", client.delete_bucket_tagging, Bucket=bucket)
    expect(
        400, "InvalidRequest", client.put_bucket_tagging, Bucket=bucket, Tagging=TAGS
    )
    expect(
        400,
        "MalformedPolicy",
        client.put_bucket_policy,
        Bucket=bucket,
        Policy=json.dumps(policy).replace("aws:ResourceTag", "aws:PrincipalTag"),
    )
    check(client, guest, reader)
    return guest, reader


def check(client, guest, reader):
    viewer = scoped(client, guest)
    status(viewer, "Enabled")
    assert client.get_bucket_tagging(Bucket=bucket)["TagSet"] == TAGS["TagSet"]
    assert viewer.get_object(**obj)["Body"].read() == b"protected"
    expect(403, "AccessDenied", scoped(client, reader).get_object, **obj)


def recover(client, guest, reader):
    check(client, guest, reader)
    client.put_bucket_abac(Bucket=bucket, AbacStatus={"Status": "Disabled"})
    status(client, "Disabled")
    expect(403, "AccessDenied", scoped(client, guest).get_object, **obj)
    assert scoped(client, reader).get_object(**obj)["Body"].read() == b"protected"
    client.put_bucket_tagging(
        Bucket=bucket, Tagging={"TagSet": [{"Key": "team", "Value": "red"}]}
    )
    client.put_bucket_abac(Bucket=bucket, AbacStatus={"Status": "Enabled"})
    expect(403, "AccessDenied", scoped(client, guest).get_object, **obj)
    client.delete_object(**obj)
    client.delete_bucket(Bucket=bucket)
    client.create_bucket(Bucket=bucket)
    status(client, "Disabled")


def ha(root):
    key = root / "key"
    key.write_bytes(os.urandom(32))
    with deployment("kooler:local", True, 4, True, seed(root, 0), key) as (
        connect,
        nodes,
    ):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        client = clients[(leader + 1) % 3]
        credentials = configure(client)
        docker("kill", nodes[leader])
        assert int(ready(client.meta.endpoint_url).split("-")[-1]) != leader
        recover(client, *credentials)
        print(
            "ABAC: encrypted HA grants and denies survived leader loss; retag and recreation passed"
        )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        if "--ha" in sys.argv:
            ha(Path(directory))
        else:
            with server(directory) as (client, _):
                credentials = configure(client)
            with server(directory) as (client, _):
                recover(client, *credentials)
            print(
                "ABAC: grants and denies survived standalone restart; retag and recreation passed"
            )
