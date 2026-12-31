"""Reconcile live usage and quota admission against acknowledged S3 writes."""

import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from botocore.exceptions import ClientError
from bucket_metrics_test import scrape
from s3 import denied, server

BUCKET = "usage-test"
OTHER = "other-bucket"
QUOTA = 16
SETTINGS = {
    "KOOLER_BUCKET_QUOTA": str(QUOTA),
    "KOOLER_METRICS_TOKEN": "scrape",
    "KOOLER_METRICS_BUCKETS": "1",
}


def reconcile(client, objects):
    lines = scrape(client, "scrape")
    assert f"kooler_bucket_quota_bytes {QUOTA}" in lines
    total = count = 0
    for bucket, expected in objects.items():
        page = client.list_objects_v2(Bucket=bucket)
        assert not page["IsTruncated"]
        sizes = {row["Key"]: row["Size"] for row in page.get("Contents", [])}
        assert sizes == {k: len(v) for k, v in expected.items()}, (sizes, expected)
        for key, body in expected.items():
            assert client.get_object(Bucket=bucket, Key=key)["Body"].read() == body
        for field, value in (("bytes", sum(sizes.values())), ("objects", len(sizes))):
            prefix = f'kooler_bucket_live_{field}{{bucket="{bucket}"}} '
            actual = [line for line in lines if line.startswith(prefix)]
            assert actual == [prefix + str(value)], (actual, prefix, value)
        total += sum(sizes.values())
        count += len(sizes)
    assert f"kooler_storage_live_bytes {total}" in lines
    assert f"kooler_storage_live_objects {count}" in lines


def full(client):
    denied(
        lambda: client.put_object(Bucket=BUCKET, Key="overflow", Body=b"x"),
        "QuotaExceeded",
    )


def prepare(client):
    live = {}
    objects = {BUCKET: live, OTHER: {"independent": b"abc"}}
    for bucket in objects:
        client.create_bucket(Bucket=bucket)
    client.put_object(Bucket=OTHER, Key="independent", Body=b"abc")
    start = Barrier(8, timeout=10)

    def compete(i):
        key, body = f"key-{i}", bytes([i]) * 4
        start.wait()
        try:
            client.put_object(Bucket=BUCKET, Key=key, Body=body)
        except ClientError as exc:
            assert exc.response["Error"]["Code"] == "QuotaExceeded", exc
            return None
        return key, body

    with ThreadPoolExecutor(8) as pool:
        live.update(filter(None, pool.map(compete, range(8))))
    assert len(live) == QUOTA // 4, live
    client.put_object(Bucket=BUCKET, Key="zero", Body=b"")
    live["zero"] = b""
    item = {"Bucket": BUCKET, "Key": "multipart"}
    item["UploadId"] = client.create_multipart_upload(**item)["UploadId"]
    part = client.upload_part(**item, PartNumber=1, Body=b"part")
    item["MultipartUpload"] = {"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]}
    denied(lambda: client.complete_multipart_upload(**item), "QuotaExceeded")
    reconcile(client, objects)
    return objects, item


def resume(client, objects, item):
    reconcile(client, objects)
    full(client)
    live = objects[BUCKET]
    key = min(live)
    client.delete_object(Bucket=BUCKET, Key=key)
    del live[key]
    reconcile(client, objects)
    client.complete_multipart_upload(**item)
    live["multipart"] = b"part"
    full(client)
    reconcile(client, objects)


def restored(client, objects):
    reconcile(client, objects)
    full(client)
    live = objects[BUCKET]
    client.delete_object(Bucket=BUCKET, Key="zero")
    del live["zero"]
    full(client)
    client.put_object(Bucket=BUCKET, Key="multipart", Body=b"")
    live["multipart"] = b""
    reconcile(client, objects)
    client.put_object(Bucket=BUCKET, Key="replacement", Body=b"more")
    live["replacement"] = b"more"
    full(client)
    reconcile(client, objects)
    for key in list(live):
        client.delete_object(Bucket=BUCKET, Key=key)
        del live[key]
    reconcile(client, objects)


def standalone(root):
    store, copy = root / "store", root / "copy"
    with server(str(store), KOOLER_WORKERS="10", **SETTINGS) as (client, _):
        objects, item = prepare(client)
    with server(str(store), **SETTINGS) as (client, _):
        resume(client, objects, item)
    for command, directory in (("backup", store), ("restore", copy)):
        subprocess.run(
            ["./kooler", command, root / "snapshot"],
            env=dict(os.environ, KOOLER_DATA=str(directory), **SETTINGS),
            check=True,
        )
    with server(str(copy), **SETTINGS) as (client, _):
        restored(client, objects)
    for directory, expected in (
        (store, "objects=6 bytes=19"),
        (copy, "objects=1 bytes=3"),
    ):
        result = subprocess.check_output(
            ["./kooler", "check-usage"],
            env=dict(os.environ, KOOLER_DATA=str(directory)),
            text=True,
        )
        assert expected in result, result
    print("Usage and quota passed across concurrent writes, restart and restore")


def ha(root):
    from benchmark import deployment, docker, ready

    key = root / "key"
    key.write_bytes(os.urandom(32))
    backup = root / "backup"
    backup.mkdir()

    def cluster(name, **extra):
        volumes = [root / f"{name}-{i}" for i in range(3)]
        for volume in volumes:
            volume.mkdir()
        return deployment(
            "kooler:local",
            True,
            10,
            False,
            volumes,
            key,
            backup,
            settings={**SETTINGS, **extra},
        )

    with cluster("source") as (connect, nodes):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        client = clients[(leader + 1) % 3]
        objects, item = prepare(client)
        docker("kill", nodes[leader])
        successor = int(ready(client.meta.endpoint_url).split("-")[-1])
        assert successor != leader
        resume(client, objects, item)
        docker("start", nodes[leader])
        clients, _ = connect()
        ready(clients[leader].meta.endpoint_url)
        docker("kill", nodes[successor])
        final = int(ready(clients[leader].meta.endpoint_url).split("-")[-1])
        reconcile(clients[leader], objects)
        result = docker("exec", nodes[final], "/kooler", "cluster-backup", "usage")
        digest = result.split("sha256=")[1].strip()
        docker("exec", nodes[final], "/kooler", "cluster-verify", "usage", digest)
    with cluster("copy", KOOLER_RESTORE=f"usage:{digest}") as (connect, _):
        clients, _ = connect()
        for client in clients:
            ready(client.meta.endpoint_url)
        restored(clients[0], objects)
        winner = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
    result = docker(
        "run",
        "--rm",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "-v",
        f"{root}/copy-{winner}:/data",
        "-v",
        f"{key}:/key:ro",
        "-e",
        "KOOLER_SSE_KEY_FILE=/key",
        "kooler:local",
        "cluster-check-usage",
    )
    assert "objects=1 bytes=3" in result and "commit=" in result, result
    print("Usage and quota passed across two encrypted HA failovers and restore")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        (ha if "--ha" in sys.argv else standalone)(Path(tmp))
