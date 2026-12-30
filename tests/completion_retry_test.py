"""A lost completion reply must never roll back a later PUT."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from public_access_test import expect
from s3 import server

BUCKET = "retry-source"
QUEUE = "retry-events"
OBJ = {"Bucket": BUCKET, "Key": "report"}
OLD = b"original multipart bytes"
NEW = b"new"


def usage(root, size, count=1):
    uri = (root / ".catalog.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        assert db.execute(
            "SELECT bytes,live FROM usage WHERE bucket=?", (BUCKET,)
        ).fetchone() == (size, count)
        assert not db.execute(
            "SELECT 1 FROM pending WHERE bucket=?", (BUCKET,)
        ).fetchall()


def prepare(s3, root=None, versioned=True):
    s3.create_bucket(Bucket=BUCKET)
    s3.create_bucket(Bucket=QUEUE)
    if versioned:
        s3.put_bucket_versioning(
            Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
        )
    s3.put_bucket_notification_configuration(
        Bucket=BUCKET,
        NotificationConfiguration={
            "QueueConfigurations": [
                {
                    "QueueArn": f"arn:kooler:sqs:us-east-1:local:{QUEUE}",
                    "Events": ["s3:ObjectCreated:CompleteMultipartUpload"],
                }
            ]
        },
    )
    return complete(s3, root)


def complete(s3, root=None):
    uid = s3.create_multipart_upload(**OBJ)["UploadId"]
    part = s3.upload_part(**OBJ, UploadId=uid, PartNumber=1, Body=OLD)
    request = dict(
        **OBJ,
        UploadId=uid,
        MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
    )
    if root:
        folder = root / BUCKET / f"upload-{uid}"
        shutil.copytree(folder, root.parent / "parts")
    result = s3.complete_multipart_upload(**request, IfNoneMatch="*")
    if root:
        # Reproduce the disk state after publication but before parts cleanup.
        shutil.copytree(root.parent / "parts", folder)
    return request, result


def overwrite(s3, saved):
    request, result = saved
    [message] = s3.list_objects_v2(Bucket=QUEUE)["Contents"]
    [record] = json.load(s3.get_object(Bucket=QUEUE, Key=message["Key"])["Body"])[
        "Records"
    ]
    assert record["eventName"] == "ObjectCreated:CompleteMultipartUpload"
    assert record["s3"]["object"].get("versionId") == result.get("VersionId")
    s3.delete_object(Bucket=QUEUE, Key=message["Key"])
    # A different completion body must fail even if the old parts survived.
    changed = {
        "Parts": [
            {
                "PartNumber": 1,
                "ETag": request["MultipartUpload"]["Parts"][0]["ETag"].strip('"'),
            }
        ]
    }
    expect(
        404,
        "NoSuchUpload",
        s3.complete_multipart_upload,
        **{**request, "MultipartUpload": changed},
    )
    return s3.put_object(**OBJ, Body=NEW).get("VersionId")


def verify(s3, root, saved, new):
    request, result = saved
    usage(root, len(NEW))
    assert not s3.list_multipart_uploads(Bucket=BUCKET).get("Uploads")
    if new:
        expect(
            404,
            "NoSuchUpload",
            s3.complete_multipart_upload,
            **{
                **request,
                "MultipartUpload": {"Parts": [{"PartNumber": 1, "ETag": '"changed"'}]},
            },
        )
        expect(
            404,
            "NoSuchUpload",
            s3.complete_multipart_upload,
            **{**request, "Key": "different"},
        )
        for condition in ({"IfNoneMatch": "*"}, {}):
            retry = s3.complete_multipart_upload(**request, **condition)
            for field in (
                "VersionId",
                "ETag",
                "ChecksumType",
                "ChecksumCRC64NVME",
                "ServerSideEncryption",
            ):
                assert retry.get(field) == result.get(field), (field, retry, result)
        expect(
            400, "BadDigest", s3.complete_multipart_upload, **request, MpuObjectSize=1
        )
        usage(root, len(NEW))
        assert s3.get_object(**OBJ, VersionId=result["VersionId"])["Body"].read() == OLD
        versions = s3.list_object_versions(Bucket=BUCKET)["Versions"]
        assert [(v["VersionId"], v["IsLatest"]) for v in versions] == [
            (new, True),
            (result["VersionId"], False),
        ]
        marker = s3.delete_object(**OBJ)["VersionId"]
        assert (
            s3.complete_multipart_upload(**request)["VersionId"] == result["VersionId"]
        )
        [row] = s3.list_object_versions(Bucket=BUCKET)["DeleteMarkers"]
        assert row["IsLatest"] and row["VersionId"] == marker
        usage(root, 0, 0)
        s3.delete_object(**OBJ, VersionId=marker)
        s3.delete_object(**OBJ, VersionId=result["VersionId"])
    expect(404, "NoSuchUpload", s3.complete_multipart_upload, **request)
    assert s3.get_object(**OBJ)["Body"].read() == NEW
    assert s3.list_objects_v2(Bucket=QUEUE)["KeyCount"] == 0
    usage(root, len(NEW))


def failover(root):
    from benchmark import deployment, docker, ready
    from recovery_bench import seed

    key = root / "key"
    key.write_bytes(os.urandom(32))
    volumes = seed(root, 0)
    with deployment("kooler:local", True, 4, True, volumes, key) as (connect, nodes):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        saved = prepare(clients[0])
        assert saved[1]["ServerSideEncryption"] == "AES256"
        new = overwrite(clients[0], saved)
        docker("kill", nodes[leader])
        other = clients[(leader + 1) % 3]
        successor = int(ready(other.meta.endpoint_url).split("-")[-1])
        assert successor != leader
        verify(other, volumes[successor] / ".work", saved, new)
        active = clients[successor]
        active.delete_object(**OBJ)
        request, original = complete(active)

        def replay_count():
            return (
                subprocess.check_output(
                    ["docker", "logs", nodes[successor]],
                    stderr=subprocess.STDOUT,
                    timeout=15,
                )
                .splitlines()
                .count(b"ha_us replay")
            )

        replays = replay_count()
        for retained in (False, True):
            if retained:
                active.put_object(**OBJ, Body=NEW)
            state = volumes[successor] / ".raft/state"
            before = state.read_bytes()
            retry = active.complete_multipart_upload(**request)
            assert retry["VersionId"] == original["VersionId"]
            assert state.read_bytes() == before
            assert not (volumes[successor] / ".work/.changes").exists()
        assert replay_count() == replays + 2
        docker("kill", nodes[3 - leader - successor])
        expect(503, "ServiceUnavailable", active.complete_multipart_upload, **request)
        assert replay_count() == replays + 2
        print(
            f"Encrypted HA {leader}->{successor}: history, usage, one notification and minority rejection passed"
        )


if __name__ == "__main__":
    if "--ha" in sys.argv:
        with tempfile.TemporaryDirectory() as tmp:
            failover(Path(tmp))
    else:
        for versioned in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "store"
                with server(str(root)) as (s3, _):
                    saved = prepare(s3, root, versioned)
                with server(str(root)) as (s3, _):
                    new = overwrite(s3, saved)
                with server(str(root)) as (s3, _):
                    verify(s3, root, saved, new)
                print(
                    f"Standalone versioned={versioned}: stale parts, two restarts, usage and one notification passed"
                )
