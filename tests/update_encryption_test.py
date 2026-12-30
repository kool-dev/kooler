"""Signed UpdateObjectEncryption requests against standalone and encrypted HA."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from benchmark import deployment, docker, ready
from keys_test import command, scoped
from public_access_test import expect
from recovery_bench import seed
from s3 import bucket, obj, server

FIRST = "arn:aws:kms:us-east-1:123456789012:key/first"
SECOND = FIRST.replace("first", "second")
DATA = os.urandom(5 * 1024 * 1024 + 17)


def filename(directory, arn):
    return directory / (hashlib.sha256(arn.encode()).hexdigest() + ".key")


def target(arn, enabled=False):
    return {"SSEKMS": {"KMSKeyArn": arn, "BucketKeyEnabled": enabled}}


def update(client, item, arn):
    result = client.update_object_encryption(
        **item, ObjectEncryption=target(arn), ChecksumAlgorithm="SHA256"
    )
    assert result["ResponseMetadata"]["HTTPStatusCode"] == 200


def stable(client, item):
    head = client.head_object(**item, ChecksumMode="ENABLED")
    return {
        k: head[k]
        for k in (
            "VersionId",
            "ETag",
            "LastModified",
            "ContentLength",
            "Metadata",
            "ChecksumSHA256",
            "ContentType",
        )
    }


def check(client, saved, arn, restored=False):
    old, before, part, current, credentials = saved
    assert stable(client, old) == before
    head = client.head_object(**old)
    assert head["ServerSideEncryption"] == "aws:kms" and head["SSEKMSKeyId"] == arn
    assert head["BucketKeyEnabled"] is False
    assert (
        client.get_object(**old, Range="bytes=65529-65543")["Body"].read()
        == DATA[65529:65544]
    )
    assert client.get_object(**old)["Body"].read() == DATA + b"tail"
    assert client.get_part(**part)["Body"].read() == b"tail"
    assert (
        client.get_object_annotation(**old, AnnotationName="note")[
            "AnnotationPayload"
        ].read()
        == b"kept"
    )
    assert client.get_object_tagging(**old)["TagSet"] == [
        {"Key": "team", "Value": "blue"}
    ]
    assert client.head_object(**obj)["VersionId"] == current
    assert client.head_object(**obj)["SSEKMSKeyId"] == FIRST
    expect(403, "InvalidObjectState", client.get_object, **obj)
    versions = client.list_object_versions(Bucket=bucket, Prefix=obj["Key"])["Versions"]
    assert [v["VersionId"] for v in versions] == [current, old["VersionId"]]
    expect(
        403,
        # Snapshots intentionally exclude credentials. A restored store must
        # reject the original signature before policy evaluation.
        "SignatureDoesNotMatch" if restored else "AccessDenied",
        scoped(client, credentials).update_object_encryption,
        **old,
        ObjectEncryption=target(FIRST),
    )


def prepare(client):
    client.create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=True)
    call = client.update_object_encryption
    expect(404, "NoSuchKey", call, **obj, ObjectEncryption=target(FIRST))
    upload = client.create_multipart_upload(
        **obj,
        Metadata={"owner": "test"},
        ContentType="text/plain",
        ChecksumAlgorithm="SHA256",
    )["UploadId"]
    parts = []
    for number, data in enumerate([DATA, b"tail"], 1):
        part = dict(obj, UploadId=upload, PartNumber=number)
        result = client.upload_part(**part, Body=data, ChecksumAlgorithm="SHA256")
        parts.append(
            {
                "PartNumber": number,
                "ETag": result["ETag"],
                "ChecksumSHA256": result["ChecksumSHA256"],
            }
        )
    result = client.complete_multipart_upload(
        **obj, UploadId=upload, MultipartUpload={"Parts": parts}
    )
    old = dict(obj, VersionId=result["VersionId"])
    client.put_object_annotation(
        **old, AnnotationName="note", AnnotationPayload=b"kept"
    )
    before = stable(client, old)
    update(client, obj, SECOND)
    retry = client.complete_multipart_upload(
        **obj, UploadId=upload, MultipartUpload={"Parts": parts}
    )
    assert retry["VersionId"] == old["VersionId"] and retry["SSEKMSKeyId"] == SECOND
    assert stable(client, old) == before
    current = client.put_object(**obj, Body=b"archived", StorageClass="GLACIER")[
        "VersionId"
    ]
    expect(
        404,
        "NoSuchVersion",
        call,
        **obj,
        VersionId="a" * 32,
        ObjectEncryption=target(FIRST),
    )
    expect(
        403,
        "AccessDenied",
        call,
        **obj,
        ExpectedBucketOwner="wrong",
        ObjectEncryption=target(FIRST),
    )
    expect(
        400,
        "BadDigest",
        call,
        **obj,
        ContentMD5="AAAAAAAAAAAAAAAAAAAAAA==",
        ObjectEncryption=target(FIRST),
    )
    expect(
        403, "AccessDenied", call, **obj, ObjectEncryption=target(FIRST + "-unknown")
    )
    expect(400, "InvalidRequest", call, **obj, ObjectEncryption=target(FIRST, True))
    assert client.head_object(**obj)["ServerSideEncryption"] == "AES256"
    update(client, obj, FIRST)
    credentials = command(client, "user-add", "writer", bucket, "write")
    writer = scoped(client, credentials)
    expect(
        403,
        "AccessDenied",
        writer.update_object_encryption,
        **old,
        ObjectEncryption=target(FIRST),
    )
    statement = {
        "Principal": "writer",
        "Effect": "Allow",
        "Resource": f"arn:aws:s3:::{bucket}/*",
        "Action": "s3:UpdateObjectEncryption",
    }
    for effect in ["Allow", "Deny"]:
        statement["Effect"] = effect
        client.put_bucket_policy(
            Bucket=bucket,
            Policy=json.dumps({"Version": "2012-10-17", "Statement": statement}),
        )
        if effect == "Allow":
            update(writer, old, FIRST)
    client.put_object_tagging(
        **old, Tagging={"TagSet": [{"Key": "team", "Value": "blue"}]}
    )
    return old, before, part, current, credentials


def standalone(root, master, keys):
    store = root / "store"
    settings = {"KOOLER_SSE_KEY_FILE": str(master), "KOOLER_KMS_KEY_DIR": str(keys)}
    with server(str(store)) as (client, _):
        client.create_bucket(Bucket="plain-bucket")
        client.put_object(Bucket="plain-bucket", Key="empty", Body=b"")
    with server(str(store), **settings) as (client, _):
        expect(
            400,
            "InvalidRequest",
            client.update_object_encryption,
            Bucket="plain-bucket",
            Key="empty",
            ObjectEncryption=target(FIRST),
        )
        saved = prepare(client)
        check(client, saved, FIRST)
        for name, lock in [
            ("held", {"ObjectLockLegalHoldStatus": "ON"}),
            (
                "retained",
                {
                    "ObjectLockMode": "COMPLIANCE",
                    "ObjectLockRetainUntilDate": datetime.now(UTC) + timedelta(days=1),
                },
            ),
        ]:
            client.put_object(Bucket=bucket, Key=name, Body=b"locked", **lock)
            expect(
                403,
                "AccessDenied",
                client.update_object_encryption,
                Bucket=bucket,
                Key=name,
                ObjectEncryption=target(FIRST),
            )
        item = {"Bucket": "plain-bucket", "Key": "zero"}
        client.put_object(**item, Body=b"")
        update(client, item, SECOND)
        assert client.get_object(**item)["Body"].read() == b""
        client.copy_object(Bucket=bucket, Key="copy", CopySource=saved[0])
        copy = client.get_object(Bucket=bucket, Key="copy")
        assert (
            copy["ServerSideEncryption"] == "AES256"
            and copy["Body"].read() == DATA + b"tail"
        )
    path = next((store / bucket).glob("history-*/*.ver"))
    original = path.read_bytes()
    with server(str(store), **settings) as (client, _):
        check(client, saved, FIRST)
        update(client, saved[0], FIRST)
        assert path.read_bytes() == original
        for offset in [100, 16390, -1]:
            damaged = bytearray(original)
            damaged[offset] ^= 1
            path.write_bytes(damaged)
            expect(
                500,
                "InternalError",
                client.update_object_encryption,
                **saved[0],
                ObjectEncryption=target(SECOND),
            )
            assert path.read_bytes() == damaged
            path.write_bytes(original)
        update(client, saved[0], SECOND)
        assert path.read_bytes()[16384:] != original[16384:]
        check(client, saved, SECOND)
    snap = root / "snapshot"
    recovered = root / "restored"
    for cmd, data in [("backup", store), ("restore", recovered)]:
        subprocess.run(
            ["./kooler", cmd, str(snap)],
            env=dict(os.environ, KOOLER_DATA=str(data), **settings),
            check=True,
        )
    with server(str(recovered), **settings) as (client, _):
        check(client, saved, SECOND, restored=True)
        key = filename(keys, SECOND)
        raw = key.read_bytes()
        key.unlink()
        expect(500, "InternalError", client.get_object, **saved[0])
        key.write_bytes(os.urandom(32))
        expect(500, "InternalError", client.get_object, **saved[0])
        key.write_bytes(raw)
        check(client, saved, SECOND, restored=True)
        client.restore_object(**obj, RestoreRequest={"Days": 1})
        assert client.get_object(**obj)["Body"].read() == b"archived"
        marker = client.delete_object(**obj)
        expect(
            405,
            "NoSuchKey",
            client.update_object_encryption,
            **obj,
            VersionId=marker["VersionId"],
            ObjectEncryption=target(SECOND),
        )
    print(
        "UpdateObjectEncryption: integrity, authorization, locks, key rotation, standalone restart and snapshot recovery passed"
    )


def ha(root, master, keys):
    backup = root / "backup"
    backup.mkdir()
    with deployment(
        "kooler:local", True, 4, True, seed(root, 0), master, backup, keys
    ) as (connect, nodes):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        client = clients[(leader + 1) % 3]
        saved = prepare(client)
        docker("kill", nodes[leader])
        successor = int(ready(client.meta.endpoint_url).split("-")[-1])
        assert successor != leader
        check(client, saved, FIRST)
        update(client, saved[0], SECOND)
        docker("start", nodes[leader])
        clients, _ = connect()
        ready(clients[leader].meta.endpoint_url)
        docker("kill", nodes[successor])
        final = int(ready(clients[leader].meta.endpoint_url).split("-")[-1])
        check(clients[leader], saved, SECOND)
        result = docker("exec", nodes[final], "/kooler", "cluster-backup", "rotated")
        docker(
            "exec",
            nodes[final],
            "/kooler",
            "cluster-verify",
            "rotated",
            result.split("sha256=")[1].strip(),
        )
    print(
        "UpdateObjectEncryption: multipart version, archive, checksums, permissions and verified backup survived two HA leader failures"
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        master = root / "master"
        master.write_bytes(os.urandom(32))
        keys = root / "keys"
        keys.mkdir()
        for arn in [FIRST, SECOND]:
            filename(keys, arn).write_bytes(os.urandom(32))
        (ha if "--ha" in sys.argv else standalone)(root, master, keys)
