"""Signed bucket acceleration settings, including restart and Raft recovery."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from benchmark import deployment, docker, ready
from keys_test import command, scoped
from public_access_test import expect
from recovery_bench import seed
from s3 import bucket, server


def status(client, expected=None):
    result = client.get_bucket_accelerate_configuration(
        Bucket=bucket, RequestPayer="requester"
    )
    assert result.get("Status") == expected
    assert ("Status" in result) == (expected is not None)
    assert "RequestCharged" not in result


def put(client, state):
    response = client.put_bucket_accelerate_configuration(
        Bucket=bucket,
        AccelerateConfiguration={"Status": state},
        ChecksumAlgorithm="SHA256",
    )
    assert response["ResponseMetadata"]["HTTPStatusCode"] == 200


def prepare(client):
    get = client.get_bucket_accelerate_configuration
    write = client.put_bucket_accelerate_configuration
    enabled = {"AccelerateConfiguration": {"Status": "Enabled"}}
    expect(404, "NoSuchBucket", get, Bucket=bucket)
    expect(404, "NoSuchBucket", write, Bucket=bucket, **enabled)
    client.create_bucket(Bucket=bucket)
    status(client)
    expect(403, "AccessDenied", get, Bucket=bucket, ExpectedBucketOwner="wrong")
    expect(
        403,
        "AccessDenied",
        write,
        Bucket=bucket,
        ExpectedBucketOwner="wrong",
        **enabled,
    )
    credentials = command(client, "user-add", "writer", bucket, "write")
    writer = scoped(client, credentials)
    expect(
        403, "AccessDenied", writer.get_bucket_accelerate_configuration, Bucket=bucket
    )
    expect(
        403,
        "AccessDenied",
        writer.put_bucket_accelerate_configuration,
        Bucket=bucket,
        **enabled,
    )
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Principal": "writer",
                "Effect": effect,
                "Resource": f"arn:aws:s3:::{bucket}",
                "Action": f"s3:{verb}AccelerateConfiguration",
            }
            for effect, verb in [("Allow", "Get"), ("Allow", "Put"), ("Deny", "Put")]
        ],
    }
    client.put_bucket_policy(Bucket=bucket, Policy=json.dumps(policy))
    status(writer)
    put(client, "Enabled")
    expect(
        400,
        "MalformedXML",
        write,
        Bucket=bucket,
        AccelerateConfiguration={"Status": "Disabled"},
    )
    status(writer, "Enabled")
    return credentials


def suspend(client, credentials):
    writer = scoped(client, credentials)
    status(writer, "Enabled")
    expect(
        403,
        "AccessDenied",
        writer.put_bucket_accelerate_configuration,
        Bucket=bucket,
        AccelerateConfiguration={"Status": "Suspended"},
    )
    status(client, "Enabled")
    put(client, "Suspended")
    status(writer, "Suspended")


def reset(client):
    status(client, "Suspended")
    client.delete_bucket(Bucket=bucket)
    client.create_bucket(Bucket=bucket)
    status(client)


def standalone(root):
    store = root / "store"
    with server(str(store)) as (client, _):
        credentials = prepare(client)
        client.create_bucket(Bucket="dotted.bucket")
        expect(
            400,
            "InvalidRequest",
            client.put_bucket_accelerate_configuration,
            Bucket="dotted.bucket",
            AccelerateConfiguration={"Status": "Enabled"},
        )
    with server(str(store)) as (client, _):
        suspend(client, credentials)
    snapshot = root / "snapshot"
    recovered = root / "recovered"
    for cmd, data in [("backup", store), ("restore", recovered)]:
        subprocess.run(
            ["./kooler", cmd, str(snapshot)],
            check=True,
            env=dict(os.environ, KOOLER_DATA=str(data)),
        )
    with server(str(recovered)) as (client, _):
        reset(client)
    print(
        "Acceleration: unset, scoped policy, restart, suspended snapshot and recreation passed"
    )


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
        credentials = prepare(client)
        docker("kill", nodes[leader])
        successor = int(ready(client.meta.endpoint_url).split("-")[-1])
        assert successor != leader
        suspend(client, credentials)
        docker("start", nodes[leader])
        clients, _ = connect()
        ready(clients[leader].meta.endpoint_url)
        docker("kill", nodes[successor])
        ready(clients[leader].meta.endpoint_url)
        reset(clients[leader])
    print(
        "Acceleration: enabled and suspended settings recovered across two encrypted HA leader failures"
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        (ha if "--ha" in sys.argv else standalone)(Path(directory))
