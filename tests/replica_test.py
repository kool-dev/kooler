import json
import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from s3 import bucket, obj, server


def send(directory, urls, success=True, resync=False):
    peers = [{"url": url, "access": "local", "secret": "test-secret"} for url in urls]
    env = dict(os.environ, KOOLER_DATA=directory, KOOLER_PEERS=json.dumps(peers))
    if resync:
        env["KOOLER_RESYNC"] = "1"
    status = subprocess.run(
        ["./kooler", "replicate", "--once"], env=env, check=False, timeout=30
    )
    assert (status.returncode == 0) == success


with (
    tempfile.TemporaryDirectory() as src,
    tempfile.TemporaryDirectory() as dst,
    tempfile.TemporaryDirectory() as third,
):
    with server(src) as (primary, _), server(dst) as (replica, url):
        primary.create_bucket(Bucket=bucket)
        for i in range(16):
            primary.put_object(Bucket=bucket, Key=f"temporary-{i}", Body=b"x")
            primary.delete_object(Bucket=bucket, Key=f"temporary-{i}")
        primary.put_object(
            **obj, Body=b"replicated", Metadata={"original": "yes"}, Tagging="a=b%20c"
        )
        with sqlite3.connect(Path(src, ".catalog.sqlite")) as db:
            assert db.execute("SELECT COUNT(*) FROM queue").fetchone() == (0,)
        send(src, [url])
        assert replica.get_object(**obj)["Body"].read() == b"replicated"
        assert replica.head_object(**obj)["Metadata"]["original"] == "yes"
        assert replica.get_object_tagging(**obj)["TagSet"] == [
            {"Key": "a", "Value": "b c"}
        ]
        replica.delete_object(**obj)
        send(src, [url], resync=True)
        assert replica.get_object(**obj)["Body"].read() == b"replicated"
        replica.put_bucket_versioning(
            Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
        )
        with server(third) as (node, address):
            send(src, [url, address])
            assert node.get_object(**obj)["Body"].read() == b"replicated"
            assert len(replica.list_object_versions(Bucket=bucket)["Versions"]) == 1
        primary.put_object(**obj, Body=b"second")
        send(src, [url, address], success=False)
        assert replica.get_object(**obj)["Body"].read() == b"second"
        send(src, [address, url], success=False)
        assert len(replica.list_object_versions(Bucket=bucket)["Versions"]) == 2
        with sqlite3.connect(Path(src, ".catalog.sqlite")) as db:
            assert db.execute("SELECT COUNT(*) FROM queue").fetchone() == (1,)
            assert db.execute("SELECT COUNT(*) FROM receipts").fetchone() == (1,)
        primary.put_object(**obj, Body=b"third")
        send(src, [url, address], success=False)
        assert replica.get_object(**obj)["Body"].read() == b"third"
        assert len(replica.list_object_versions(Bucket=bucket)["Versions"]) == 3
    with (
        server(src) as (primary, _),
        server(dst) as (replica, url),
        server(third) as (node, address),
    ):
        send(src, [url, address])
        assert node.get_object(**obj)["Body"].read() == b"third"
        primary.delete_object(**obj)
        with sqlite3.connect(Path(src, ".catalog.sqlite")) as db:
            assert db.execute("SELECT COUNT(*) FROM queue").fetchone() == (1,)
        send(src, [url, address])
        assert not node.list_objects_v2(Bucket=bucket).get("Contents")
        assert not replica.list_objects_v2(Bucket=bucket).get("Contents")
        with sqlite3.connect(Path(src, ".catalog.sqlite")) as db:
            assert db.execute("SELECT COUNT(*) FROM receipts").fetchone() == (0,)
print("Durable replication passed")

with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
    with server(dst) as (replica, url):
        peers = [
            {"url": address, "access": "local", "secret": "test-secret"}
            for address in (url, "http://127.0.0.1:1")
        ]
        settings = {"KOOLER_PEERS": json.dumps(peers), "KOOLER_WRITE_QUORUM": "2"}
        replica.create_bucket(Bucket=bucket)
        replica.put_bucket_versioning(
            Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
        )
        with server(src, **settings) as (primary, _):
            primary.create_bucket(Bucket=bucket)
            primary.put_object(**obj, Body=b"quorum")
            assert replica.get_object(**obj)["Body"].read() == b"quorum"
            send(src, [url, "http://127.0.0.1:1"], success=False)
            assert len(replica.list_object_versions(Bucket=bucket)["Versions"]) == 1
    with server(src, **settings) as (primary, _):
        try:
            primary.put_object(**obj, Body=b"pending")
            raise AssertionError("write acknowledged with no replicas")
        except primary.exceptions.ClientError as error:
            assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 503
        assert primary.get_object(**obj)["Body"].read() == b"pending"
print("Write quorum passed")
