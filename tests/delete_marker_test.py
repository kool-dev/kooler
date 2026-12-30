"""Signed requests for current and historical delete markers."""

import os
import sys
import tempfile
from email.utils import parsedate_to_datetime
from pathlib import Path

from botocore.exceptions import ClientError
from s3 import server

BUCKET = "marker-test"
SOURCE = {"Bucket": BUCKET, "Key": "source"}
DEST = {"Bucket": BUCKET, "Key": "dest"}


def rejected(call, status, code, **args):
    try:
        call(**args)
    except ClientError as exc:
        info = exc.response["ResponseMetadata"]
        assert info["HTTPStatusCode"] == status, exc
        if code:
            assert exc.response["Error"]["Code"] == code, exc
        return info["HTTPHeaders"]
    raise AssertionError((call, args))


def prepare(s3):
    s3.create_bucket(Bucket=BUCKET)
    s3.put_bucket_versioning(
        Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
    )
    old = s3.put_object(**SOURCE, Body=b"original")["VersionId"]
    marker = s3.delete_object(**SOURCE)["VersionId"]
    upload = s3.create_multipart_upload(**DEST)["UploadId"]
    return old, marker, upload


def verify(s3, old, marker, upload):
    [row] = s3.list_object_versions(Bucket=BUCKET)["DeleteMarkers"]
    assert row["VersionId"] == marker and row["IsLatest"]
    named = dict(**SOURCE, VersionId=marker)
    part = dict(**DEST, UploadId=upload, PartNumber=1)
    for latest in (True, False):
        for read in (s3.get_object, s3.head_object):
            if latest:
                headers = rejected(
                    read, 404, "NoSuchKey" if read == s3.get_object else None, **SOURCE
                )
                assert headers["x-amz-delete-marker"] == "true"
                assert headers["x-amz-version-id"] == marker
            headers = rejected(
                read,
                405,
                "MethodNotAllowed" if read == s3.get_object else None,
                **named,
            )
            assert headers["x-amz-delete-marker"] == "true"
            assert headers["x-amz-version-id"] == marker
            assert parsedate_to_datetime(headers["last-modified"]) == row[
                "LastModified"
            ].replace(microsecond=0)
        for copy, args in ((s3.copy_object, DEST), (s3.upload_part_copy, part)):
            if latest:
                rejected(copy, 404, "NoSuchKey", **args, CopySource=SOURCE)
            rejected(copy, 400, "InvalidRequest", **args, CopySource=named)
        if latest:
            s3.put_object(**SOURCE, Body=b"new")
    assert not s3.list_parts(**DEST, UploadId=upload).get("Parts")
    assert not s3.list_object_versions(Bucket=BUCKET, Prefix="dest").get("Versions")
    s3.abort_multipart_upload(**DEST, UploadId=upload)
    s3.copy_object(**DEST, CopySource=dict(**SOURCE, VersionId=old))
    assert s3.get_object(**DEST)["Body"].read() == b"original"
    assert s3.get_object(**SOURCE)["Body"].read() == b"new"


def failover(root):
    from benchmark import deployment, docker, ready
    from recovery_bench import seed

    key = root / "key"
    key.write_bytes(os.urandom(32))
    with deployment("kooler:local", True, 4, True, seed(root, 0), key) as (
        connect,
        nodes,
    ):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        saved = prepare(clients[0])
        docker("kill", nodes[leader])
        other = clients[(leader + 1) % 3]
        assert int(ready(other.meta.endpoint_url).split("-")[-1]) != leader
        verify(other, *saved)


with tempfile.TemporaryDirectory() as data:
    if "--ha" in sys.argv:
        failover(Path(data))
        print("Delete marker reads and copies passed after encrypted HA failover")
    else:
        with server(data) as (client, _):
            saved = prepare(client)
        with server(data) as (client, _):
            verify(client, *saved)
        print("Delete marker reads and copies passed after standalone restart")
