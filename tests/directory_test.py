"""Exercise directory operations with explicit SigV4 and automatic S3 Express auth."""

import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
from benchmark import deployment, docker, ready
from botocore.config import Config
from keys_test import command, scoped
from public_access_test import expect
from recovery_bench import seed
from s3 import server

BUCKET = "photos--use1-az1--x-s3"
OTHER = "private--use1-az1--x-s3"
CONFIG = {
    "Location": {"Type": "AvailabilityZone", "Name": "use1-az1"},
    "Bucket": {"DataRedundancy": "SingleAvailabilityZone", "Type": "Directory"},
}
DATA = os.urandom(131079)
MOVE = {
    "Bucket": BUCKET,
    "Key": "new",
    "RenameSource": "old%20file",
    "ClientToken": "attempt1",
}


def session(client, credentials=None):
    keys = client._request_signer._credentials
    return boto3.client(
        "s3",
        endpoint_url=client.meta.endpoint_url,
        region_name="us-east-1",
        aws_access_key_id=credentials["AccessKeyId"]
        if credentials
        else keys.access_key,
        aws_secret_access_key=credentials["SecretAccessKey"]
        if credentials
        else keys.secret_key,
        aws_session_token=credentials["SessionToken"] if credentials else None,
        config=Config(
            signature_version="s3v4" if credentials else None,
            s3={"addressing_style": "path"},
            retries={"max_attempts": 0},
        ),
    )


def prepare(client):
    client.create_bucket(Bucket="ordinary")
    for name in [BUCKET, OTHER]:
        client.create_bucket(Bucket=name, CreateBucketConfiguration=CONFIG)
    expect(
        400,
        "InvalidRequest",
        client.create_bucket,
        Bucket="wrong--use1-az2--x-s3",
        CreateBucketConfiguration=CONFIG,
    )
    expect(400, "InvalidBucketType", client.create_session, Bucket="ordinary")
    expect(
        400, "InvalidBucketType", client.rename_object, **dict(MOVE, Bucket="ordinary")
    )
    expect(
        400,
        "InvalidRequest",
        client.put_bucket_versioning,
        Bucket=BUCKET,
        VersioningConfiguration={"Status": "Enabled"},
    )
    ordinary = {b["Name"] for b in client.list_buckets()["Buckets"]}
    assert "ordinary" in ordinary and not ordinary.intersection({BUCKET, OTHER})
    auto = session(client)
    assert [b["Name"] for b in auto.list_directory_buckets()["Buckets"]] == [
        BUCKET,
        OTHER,
    ]
    first = auto.list_directory_buckets(MaxDirectoryBuckets=1)
    assert not auto.list_directory_buckets(MaxDirectoryBuckets=0).get("Buckets")
    expect(
        400, "InvalidArgument", auto.list_directory_buckets, MaxDirectoryBuckets=1001
    )
    cursor = first["ContinuationToken"]
    assert first["Buckets"][0]["Name"] == BUCKET
    writer = scoped(client, command(client, "user-add", "writer", BUCKET, "write"))
    assert [
        b["Name"]
        for b in writer.list_directory_buckets(MaxDirectoryBuckets=10)["Buckets"]
    ] == [BUCKET]
    expect(403, "AccessDenied", writer.create_session, Bucket=BUCKET)
    statement = {
        "Effect": "Allow",
        "Principal": "writer",
        "Action": "s3express:CreateSession",
        "Resource": f"arn:aws:s3:::{BUCKET}",
    }
    policy = {"Version": "2012-10-17", "Statement": [statement]}
    client.put_bucket_policy(Bucket=BUCKET, Policy=json.dumps(policy))
    credentials = writer.create_session(Bucket=BUCKET)["Credentials"]
    readonly = client.create_session(Bucket=BUCKET, SessionMode="ReadOnly")[
        "Credentials"
    ]
    read = session(client, readonly)
    write = session(client, credentials)
    obj = {"Bucket": BUCKET, "Key": "old file"}
    auto.put_object(
        **obj, Body=DATA, Metadata={"owner": "sample"}, ChecksumAlgorithm="SHA256"
    )
    head = read.head_object(**obj, ChecksumMode="ENABLED")
    assert head["StorageClass"] == "EXPRESS_ONEZONE"
    expect(403, "AccessDenied", read.rename_object, **MOVE)
    expect(403, "AccessDenied", read.put_object, **obj, Body=b"bad")
    expect(
        403, "AccessDenied", write.put_object, Bucket=OTHER, Key="private", Body=b"bad"
    )
    expect(403, "AccessDenied", write.delete_bucket, Bucket=BUCKET)
    expect(403, "AccessDenied", write.create_session, Bucket=BUCKET)
    expect(
        412, "PreconditionFailed", write.rename_object, **MOVE, SourceIfMatch='"wrong"'
    )
    write.put_object(Bucket=BUCKET, Key="new", Body=b"previous")
    expect(
        412,
        "PreconditionFailed",
        write.rename_object,
        **MOVE,
        DestinationIfNoneMatch="*",
    )
    assert read.get_object(Bucket=BUCKET, Key="new")["Body"].read() == b"previous"
    policy["Statement"].append(
        dict(
            statement,
            Effect="Deny",
            Action="s3:DeleteObject",
            Resource=f"arn:aws:s3:::{BUCKET}/*",
        )
    )
    client.put_bucket_policy(Bucket=BUCKET, Policy=json.dumps(policy))
    expect(403, "AccessDenied", write.rename_object, **MOVE)
    policy["Statement"].pop()
    client.put_bucket_policy(Bucket=BUCKET, Policy=json.dumps(policy))
    write.rename_object(**MOVE, SourceIfMatch=head["ETag"])
    return credentials, head, cursor


def recovered(client, saved):
    credentials, head, cursor = saved
    write = session(client, credentials)
    write.rename_object(**MOVE, SourceIfMatch=head["ETag"])
    expect(
        400,
        "IdempotentParameterMismatch",
        write.rename_object,
        **dict(MOVE, Key="wrong"),
    )
    expect(404, "NoSuchKey", write.get_object, Bucket=BUCKET, Key="old file")
    result = write.get_object(Bucket=BUCKET, Key="new", ChecksumMode="ENABLED")
    for name in ["ETag", "LastModified", "ChecksumSHA256", "Metadata", "StorageClass"]:
        assert result[name] == head[name], name
    assert result["Body"].read() == DATA
    assert (
        session(client).list_directory_buckets(ContinuationToken=cursor)["Buckets"][0][
            "Name"
        ]
        == OTHER
    )
    session(client).rename_object(Bucket=BUCKET, Key="final", RenameSource="new")
    write.rename_object(**MOVE, SourceIfMatch=head["ETag"])


def check(client):
    assert [
        row["Key"] for row in client.list_objects_v2(Bucket=BUCKET)["Contents"]
    ] == ["final"]
    assert client.get_object(Bucket=BUCKET, Key="final")["Body"].read() == DATA
    stale = client.create_session(Bucket=BUCKET)["Credentials"]
    client.delete_object(Bucket=BUCKET, Key="final")
    client.delete_bucket(Bucket=BUCKET)
    client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration=CONFIG)
    expect(
        403,
        "SignatureDoesNotMatch",
        session(client, stale).list_objects_v2,
        Bucket=BUCKET,
    )


def standalone(root):
    store = root / "store"
    with server(str(store)) as (client, _):
        saved = prepare(client)
        upload = client.create_multipart_upload(Bucket=OTHER, Key="parts")["UploadId"]
        part = client.upload_part(
            Bucket=OTHER, Key="parts", UploadId=upload, PartNumber=1, Body=DATA
        )
        client.complete_multipart_upload(
            Bucket=OTHER,
            Key="parts",
            UploadId=upload,
            MultipartUpload={"Parts": [{"ETag": part["ETag"], "PartNumber": 1}]},
        )

        def compete(key):
            try:
                client.rename_object(Bucket=OTHER, Key=key, RenameSource="parts")
                return key
            except client.exceptions.NoSuchKey:
                return None

        with ThreadPoolExecutor(4) as pool:
            winners = [
                key for key in pool.map(compete, ["one", "two", "three", "four"]) if key
            ]
        assert len(winners) == 1
        assert [
            row["Key"] for row in client.list_objects_v2(Bucket=OTHER)["Contents"]
        ] == winners
        assert (
            client.get_object(Bucket=OTHER, Key=winners[0], PartNumber=1)["Body"].read()
            == DATA
        )
    with server(str(store)) as (client, _):
        recovered(client, saved)
    for cmd, data in [("backup", store), ("restore", root / "copy")]:
        subprocess.run(
            ["./kooler", cmd, str(root / "snapshot")],
            env=dict(os.environ, KOOLER_DATA=str(data)),
            check=True,
        )
    with server(str(root / "copy")) as (client, _):
        check(client)
    print(
        "Directory buckets: automatic sessions, scoped grants, conditional rename, restart and snapshot passed"
    )


def ha(root):
    key = root / "key"
    key.write_bytes(os.urandom(32))
    backup = root / "backup"
    backup.mkdir()
    with deployment("kooler:local", True, 4, True, seed(root, 0), key, backup) as (
        connect,
        nodes,
    ):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        client = clients[(leader + 1) % 3]
        saved = prepare(client)
        docker("kill", nodes[leader])
        successor = int(ready(client.meta.endpoint_url).split("-")[-1])
        recovered(client, saved)
        docker("start", nodes[leader])
        clients, _ = connect()
        ready(clients[leader].meta.endpoint_url)
        docker("kill", nodes[successor])
        final = int(ready(clients[leader].meta.endpoint_url).split("-")[-1])
        result = docker("exec", nodes[final], "/kooler", "cluster-backup", "directory")
        docker(
            "exec",
            nodes[final],
            "/kooler",
            "cluster-verify",
            "directory",
            result.split("sha256=")[1].strip(),
        )
        check(clients[leader])
    print(
        "Directory buckets: sessions, cursor, rename and verified backup survived two encrypted HA leader failures"
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        (ha if "--ha" in sys.argv else standalone)(Path(d))
