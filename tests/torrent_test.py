"""Compare signed GetObjectTorrent results byte for byte with BEP 3 metainfo."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import bucket_metrics_test as metrics
from benchmark import deployment, docker, ready
from directory_test import BUCKET, CONFIG
from keys_test import command, scoped
from public_access_test import expect
from recovery_bench import seed
from s3 import bucket, obj, server

PIECE = 256 * 1024
DATA = os.urandom(PIECE * 2 + 17)


def expected(item, data):
    name = item["Key"].split("/")[-1].encode()
    hashes = b"".join(
        hashlib.sha1(data[i : i + PIECE], usedforsecurity=False).digest()
        for i in range(0, len(data), PIECE)
    )
    return (
        b"d4:infod6:lengthi%de4:name%d:%s12:piece lengthi%de6:pieces%d:%se5:nodeslee"
        % (len(data), len(name), name, PIECE, len(hashes), hashes)
    )


def check(client, item=obj, data=DATA):
    result = client.get_object_torrent(**item, RequestPayer="requester")
    assert "RequestCharged" not in result
    headers = result["ResponseMetadata"]["HTTPHeaders"]
    assert headers["content-type"] == "application/x-bittorrent"
    assert result["Body"].read() == expected(item, data)


def prepare(client):
    client.create_bucket(Bucket=bucket)
    client.put_bucket_versioning(
        Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
    )
    expect(404, "NoSuchKey", client.get_object_torrent, **obj)
    client.put_object(**obj, Body=b"older")
    upload = client.create_multipart_upload(**obj)["UploadId"]
    part = client.upload_part(**obj, UploadId=upload, PartNumber=1, Body=DATA)
    client.complete_multipart_upload(
        **obj,
        UploadId=upload,
        MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
    )
    expect(
        403,
        "AccessDenied",
        client.get_object_torrent,
        **obj,
        ExpectedBucketOwner="wrong",
    )
    reader = command(client, "user-add", "reader", bucket, "read")
    check(scoped(client, reader))
    other = command(client, "user-add", "other", "private-bucket", "write")
    expect(403, "AccessDenied", scoped(client, other).get_object_torrent, **obj)
    client.put_bucket_policy(
        Bucket=bucket,
        Policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": {
                    "Principal": "reader",
                    "Action": "s3:GetObject",
                    "Effect": "Deny",
                    "Resource": f"arn:aws:s3:::{bucket}/*",
                },
            }
        ),
    )
    check(client)
    return reader


def recovered(client, reader):
    check(client)
    expect(403, "AccessDenied", scoped(client, reader).get_object_torrent, **obj)
    client.delete_bucket_policy(Bucket=bucket)
    check(scoped(client, reader))
    client.delete_object(**obj)
    expect(404, "NoSuchKey", client.get_object_torrent, **obj)
    client.put_object(**obj, Body=DATA[:PIECE], StorageClass="GLACIER")
    expect(403, "InvalidObjectState", client.get_object_torrent, **obj)
    client.restore_object(**obj, RestoreRequest={"Days": 1})
    check(client, obj, DATA[:PIECE])


def standalone(root, master):
    store = root / "store"
    with server(str(store), KOOLER_METRICS_TOKEN="scrape") as (client, _):
        reader = prepare(client)
        metrics.put(client, bucket, metrics.ALL)
        url = client.generate_presigned_url("get_object_torrent", Params=obj)
        with urlopen(url, timeout=10) as result:
            assert result.read() == expected(obj, DATA)
        metrics.traffic(
            client, bucket, "scrape", "all", (1, 0, len(expected(obj, DATA)))
        )
        for req, status in [
            (Request(url, headers={"Range": "bytes=1-3"}), 400),
            (url.split("?")[0] + "?torrent", 403),
        ]:
            try:
                urlopen(req, timeout=10)
            except HTTPError as exc:
                assert exc.code == status, exc
            else:
                raise AssertionError("unexpected torrent access")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration=CONFIG)
        expect(
            400, "InvalidRequest", client.get_object_torrent, Bucket=BUCKET, Key="file"
        )
        empty = {"Bucket": bucket, "Key": "empty"}
        client.put_object(**empty, Body=b"")
        expect(400, "InvalidRequest", client.get_object_torrent, **empty)
        path = (
            store / bucket / (hashlib.sha256(obj["Key"].encode()).hexdigest() + ".obj")
        )
        original = path.read_bytes()
        for offset in (16384 + len(DATA) - 1, -1):
            bad = bytearray(original)
            bad[offset] ^= 1
            path.write_bytes(bad)
            expect(500, "InternalError", client.get_object_torrent, **obj)
            path.write_bytes(original)
    settings = {"KOOLER_SSE_KEY_FILE": str(master)}
    subprocess.run(
        ["./kooler", "encrypt"],
        env=dict(os.environ, KOOLER_DATA=str(store), **settings),
        check=True,
    )
    with server(str(store), **settings) as (client, _):
        check(client)
        original = path.read_bytes()
        for offset in (16368, 16384, -1):
            bad = bytearray(original)
            bad[offset] ^= 1
            path.write_bytes(bad)
            expect(500, "InternalError", client.get_object_torrent, **obj)
            path.write_bytes(original)
        recovered(client, reader)
    for action, folder in [("backup", store), ("restore", root / "restored")]:
        subprocess.run(
            ["./kooler", action, str(root / "snapshot")],
            env=dict(os.environ, KOOLER_DATA=str(folder), **settings),
            check=True,
        )
    with server(str(root / "restored"), **settings) as (client, _):
        check(client, obj, DATA[:PIECE])
    print(
        "GetObjectTorrent: exact pieces, scoped access, corruption, encrypted migration and snapshot recovery passed"
    )


def ha(root, master):
    backup = root / "backup"
    backup.mkdir()
    with deployment("kooler:local", True, 4, True, seed(root, 0), master, backup) as (
        connect,
        nodes,
    ):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        client = clients[(leader + 1) % 3]
        reader = prepare(client)
        docker("kill", nodes[leader])
        successor = int(ready(client.meta.endpoint_url).split("-")[-1])
        recovered(client, reader)
        docker("start", nodes[leader])
        clients, _ = connect()
        ready(clients[leader].meta.endpoint_url)
        docker("kill", nodes[successor])
        final = int(ready(clients[leader].meta.endpoint_url).split("-")[-1])
        check(clients[leader], obj, DATA[:PIECE])
        result = docker("exec", nodes[final], "/kooler", "cluster-backup", "torrent")
        docker(
            "exec",
            nodes[final],
            "/kooler",
            "cluster-verify",
            "torrent",
            result.split("sha256=")[1].strip(),
        )
    print(
        "GetObjectTorrent: encrypted multipart, policy and restored archive survived two HA leader failures and backup verification"
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        key = root / "master"
        key.write_bytes(os.urandom(32))
        (ha if "--ha" in sys.argv else standalone)(root, key)
