"""Exercise encrypted storage, including mixed stores and authentication failures."""

import hashlib
import json
import os
import socket
import subprocess
import tempfile
import urllib.parse
from pathlib import Path

import bucket_encryption_test as defaults
from botocore.exceptions import ClientError, ResponseStreamingError
from public_access_test import expect
from s3 import bucket, obj, server


def command(root, *args, success=True, **settings):
    env = dict(
        os.environ,
        KOOLER_DATA=str(root),
        KOOLER_ACCESS_KEY="local",
        KOOLER_SECRET_KEY="test-secret",
    )
    env.pop("KOOLER_SSE_KEY_FILE", None)
    result = subprocess.run(
        ["./kooler", *args], env={**env, **settings}, timeout=20, check=False
    )
    assert (result.returncode == 0) == success, args


def object_file(store, key):
    return store / bucket / (hashlib.sha256(key.encode()).hexdigest() + ".obj")


def flip(path, position):
    with path.open("r+b") as f:
        f.seek(position)
        byte = f.read(1)[0]
        f.seek(position)
        f.write(bytes([byte ^ 1]))


with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp)
    root, restored, replica = base / "store", base / "restored", base / "peer"
    key, other = base / "key", base / "other"
    for path in (key, other):
        path.write_bytes(os.urandom(32))
    settings = {"KOOLER_SSE_KEY_FILE": str(key)}
    alternate = {"KOOLER_SSE_KEY_FILE": str(other)}
    with server(str(root)) as (client, _):
        client.create_bucket(Bucket=bucket)
        expect(
            404,
            "ServerSideEncryptionConfigurationNotFoundError",
            client.get_bucket_encryption,
            Bucket=bucket,
        )
        expect(
            501,
            "NotImplemented",
            client.put_bucket_encryption,
            Bucket=bucket,
            ServerSideEncryptionConfiguration={"Rules": [defaults.DEFAULT]},
        )
        assert not (root / bucket / ".encryption").exists()
        client.put_object(Bucket=bucket, Key="legacy", Body=b"legacy")
        migration = {"Bucket": bucket, "Key": "migration"}
        upload = dict(
            **migration,
            UploadId=client.create_multipart_upload(**migration)["UploadId"],
        )
        part = client.upload_part(**upload, PartNumber=1, Body=b"x" * 65535)
        client.complete_multipart_upload(
            **upload,
            MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
        )
        try:
            client.put_object(**obj, Body=b"data", ServerSideEncryption="AES256")
            raise AssertionError("encryption silently ignored")
        except ClientError as exc:
            assert exc.response["ResponseMetadata"]["HTTPStatusCode"] == 501
    path = object_file(root, obj["Key"])
    with server(str(root), **settings) as (client, _):
        command(root, "encrypt", success=False, **settings)
        defaults.check(client, bucket, defaults.DEFAULT)
        defaults.configure(client, bucket, defaults.DEFAULT)
        defaults.check(client, bucket, defaults.DEFAULT)
        unblocked = {
            **defaults.DEFAULT,
            "BlockedEncryptionTypes": {"EncryptionType": ["NONE"]},
        }
        defaults.configure(client, bucket, unblocked)
        defaults.check(client, bucket, unblocked)
        defaults.blocked(client, bucket, 501)
        defaults.configure(client, bucket)
        defaults.rejected(client, bucket)
        defaults.blocked(client, bucket)
        client.create_bucket(Bucket="other-bucket")
        defaults.check(client, "other-bucket", defaults.DEFAULT)
        defaults.blocked(client, "other-bucket", 501)
        defaults.configure(client, "other-bucket")
        client.delete_bucket(Bucket="other-bucket")
        assert (
            client.get_object(Bucket=bucket, Key="legacy")["Body"].read() == b"legacy"
        )
        for size in (0, 1, 65535, 65536, 65537, 262144):
            data = os.urandom(size)
            result = client.put_object(**obj, Body=data, ServerSideEncryption="AES256")
            assert result["ServerSideEncryption"] == "AES256"
            assert (
                result["ETag"]
                == f'"{hashlib.md5(data, usedforsecurity=False).hexdigest()}"'
            )
            assert client.get_object(**obj)["Body"].read() == data
            assert path.stat().st_size == 16384 + size + ((size + 65535) // 65536) * 16
        assert (
            client.get_object(**obj, Range="bytes=65530-131077")["Body"].read()
            == data[65530:131078]
        )
        old = path.read_bytes()
        link = urllib.parse.urlsplit(
            client.generate_presigned_url("put_object", Params=obj)
        )
        with socket.create_connection((link.hostname, link.port), timeout=5) as conn:
            conn.sendall(
                f"PUT {link.path}?{link.query} HTTP/1.1\r\nHost: {link.netloc}\r\nContent-Length: 999999\r\nExpect: 100-continue\r\n\r\n".encode()
            )
            assert b"100 Continue" in conn.recv(256)
            conn.sendall(data)
            for partial in (root / ".staging").glob("*.partial"):
                assert data[:32] not in partial.read_bytes()
        assert client.get_object(**obj)["Body"].read() == data
        assert client.put_object(**obj, Body=data)["ServerSideEncryption"] == "AES256"
        assert data[:32] not in path.read_bytes()
        assert old[16384:] != path.read_bytes()[16384:]
        assert data[:32] not in old
        client.put_bucket_versioning(
            Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
        )
        copied = client.copy_object(Bucket=bucket, Key="copy", CopySource=obj)
        assert copied["ServerSideEncryption"] == "AES256"
        assert client.get_object(Bucket=bucket, Key="copy")["Body"].read() == data
        client.put_object_tagging(
            **obj, Tagging={"TagSet": [{"Key": "tag", "Value": "a"}]}
        )
        assert client.get_object(**obj)["Body"].read() == data
        start = client.create_multipart_upload(**obj)
        assert start["ServerSideEncryption"] == "AES256"
        upload = dict(**obj, UploadId=start["UploadId"])
        body = os.urandom(5242881)
        part = client.upload_part(**upload, PartNumber=1, Body=body)
        assert (
            body[:32]
            not in (root / bucket / ("upload-" + start["UploadId"]) / "1").read_bytes()
        )
        tail = client.upload_part_copy(
            **upload,
            PartNumber=2,
            CopySource={"Bucket": bucket, "Key": "copy"},
            CopySourceRange="bytes=65530-65541",
        )
        parts = [
            {"PartNumber": 1, "ETag": part["ETag"]},
            {"PartNumber": 2, "ETag": tail["CopyPartResult"]["ETag"]},
        ]
        result = client.complete_multipart_upload(
            **upload, MultipartUpload={"Parts": parts}
        )
        assert result["ServerSideEncryption"] == "AES256"
        expected = body + data[65530:65542]
        client.put_object_tagging(
            **obj, Tagging={"TagSet": [{"Key": "tag", "Value": "multipart"}]}
        )
        assert (
            client.get_object(**obj, PartNumber=2)["Body"].read() == data[65530:65542]
        )
        client.copy_object(Bucket=bucket, Key="flat", CopySource=obj)
        flat = client.get_object_attributes(
            Bucket=bucket, Key="flat", ObjectAttributes=["ObjectParts", "ObjectSize"]
        )
        assert "ObjectParts" not in flat and flat["ObjectSize"] == len(expected)
        assert client.get_object(**obj)["Body"].read() == expected
        assert client.get_object(**obj, VersionId="null")["Body"].read() == data
        command(root, "backup", str(base / "backup"), **settings)
        command(restored, "restore", str(base / "backup"), **settings)
        with server(str(replica), **alternate) as (peer, address):
            peers = [{"url": address, "access": "local", "secret": "test-secret"}]
            command(
                root, "replicate", "--once", KOOLER_PEERS=json.dumps(peers), **settings
            )
            assert peer.get_object(**obj)["Body"].read() == expected
            assert (
                object_file(replica, obj["Key"]).read_bytes()[16384:]
                != path.read_bytes()[16384:]
            )
    command(root, "serve", success=False)
    command(root, "serve", success=False, **alternate)
    marker = restored / ".sse-key-id"
    saved_marker = marker.read_bytes()
    marker.unlink()
    command(restored, "serve", success=False)
    command(restored, "serve", success=False, **alternate)
    marker.write_bytes(saved_marker)
    command(restored, "verify", success=False, **alternate)
    command(restored, "verify", **settings)
    command(restored, "encrypt", **settings)
    command(restored, "encrypt", **settings)
    with server(str(restored), **settings) as (client, _):
        defaults.check(client, bucket)
        defaults.blocked(client, bucket)
        client.delete_bucket_encryption(Bucket=bucket)
        client.delete_bucket_encryption(Bucket=bucket)
        defaults.check(client, bucket, defaults.DEFAULT)
        defaults.blocked(client, bucket, 501)
        assert (
            client.put_object(
                Bucket=bucket, Key="after-delete", Body=b"kept encrypted"
            )["ServerSideEncryption"]
            == "AES256"
        )
        print(
            "Bucket encryption default, SSE-C blocking, key checks, restore and encrypted fallback passed"
        )
        legacy = client.get_object(Bucket=bucket, Key="legacy")
        assert legacy["ServerSideEncryption"] == "AES256"
        assert legacy["Body"].read() == b"legacy"
        migrated = client.get_object(**migration, PartNumber=1)
        assert migrated["ServerSideEncryption"] == "AES256"
        assert migrated["PartsCount"] == 1 and migrated["Body"].read() == b"x" * 65535
        assert client.get_object(**obj)["Body"].read() == expected
        assert client.get_object(**obj, PartNumber=1)["Body"].read() == body
    command(root, "reindex", **settings)
    flip(path, 16400)
    command(root, "verify", success=False, **settings)
    with server(str(root), **settings) as (client, _):
        defaults.check(client, bucket)
        try:
            client.get_object(**obj)["Body"].read()
            raise AssertionError("corrupted ciphertext was returned")
        except (ResponseStreamingError, ClientError):
            pass
    flip(path, 16400)
    # Damage only the second record's tag. A one-byte read must still
    # authenticate that entire record, even when the first one is valid.
    second_tag = 16384 + 65536 + 16 + 65536
    flip(path, second_tag)
    with server(str(root), **settings) as (client, _):
        first = client.get_object(**obj, Range="bytes=65535-65535")
        assert first["Body"].read() == expected[65535:65536]
        try:
            client.get_object(**obj, Range="bytes=65536-65536")["Body"].read()
            raise AssertionError("served a byte from an unauthenticated block")
        except (ResponseStreamingError, ClientError):
            pass
    flip(path, second_tag)
    flip(path, 16383)
    command(root, "verify", success=False, **settings)
    flip(path, 16383)
    command(root, "verify", **settings)
print(
    "Encrypted ranges, copies, versions, multipart, backup, replication and corruption tests passed"
)
