"""Signed archive access, version-specific restores and recovery."""

import base64
import bz2
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote_plus

import notifications_test as events
import visibility_test as public
from benchmark import deployment, docker, ready
from keys_test import command, scoped
from public_access_test import expect
from recovery_bench import seed
from s3 import bucket, obj, server
from select_test import request
from transitions_test import PAST, maintain

DATA = b"alpha,1\n" * 16384
DAY = {"Days": 1, "GlacierJobParameters": {"Tier": "Standard"}}


def restore(client, item, days=1, tier="Standard", status=202):
    before = datetime.now(UTC).date()
    result = client.restore_object(
        **item, RestoreRequest={"Days": days, "GlacierJobParameters": {"Tier": tier}}
    )
    assert result["ResponseMetadata"]["HTTPStatusCode"] == status
    header = client.head_object(**item)["Restore"]
    assert header.startswith('ongoing-request="false", expiry-date="')
    expiry = parsedate_to_datetime(header.split('"')[3])
    assert expiry.hour == expiry.minute == expiry.second == 0
    assert expiry.date() - timedelta(days=days + 1) in (
        before,
        datetime.now(UTC).date(),
    )
    return expiry, result["ResponseMetadata"]["RequestId"]


def subscribe(client, patterns):
    rule = {
        "Id": "restored",
        "QueueArn": events.ARN + events.QUEUE,
        "Events": patterns,
        "Filter": {"Key": {"FilterRules": [{"Name": "suffix", "Value": ".bin"}]}},
    }
    # Expiry scans must consider subscriptions beyond the first queue.
    rules = [rule]
    if patterns == ["s3:ObjectRestore:Delete"]:
        rules.insert(0, {**rule, "Id": "started", "Events": ["s3:ObjectRestore:Post"]})
    client.put_bucket_notification_configuration(
        Bucket=bucket, NotificationConfiguration={"QueueConfigurations": rules}
    )
    config = client.get_bucket_notification_configuration(Bucket=bucket)
    assert config["QueueConfigurations"] == rules


def check_events(client, expected, encrypted=False):
    keys = events.messages(client)
    assert len(keys) == len(expected), keys
    for (expiry, rid), version, etag, size, storage in expected:
        [key] = [k for k in keys if k.endswith(f"-{rid}.json")]
        msg = client.get_object(Bucket=events.QUEUE, Key=key)
        if encrypted:
            assert msg["ServerSideEncryption"] == "AES256"
        rows = json.load(msg["Body"])["Records"]
        if expiry is None:
            [row] = rows
            assert row["eventName"] == "ObjectRestore:Delete"
            assert "glacierEventData" not in row
        else:
            start, row = rows
            assert start["eventName"] == "ObjectRestore:Post"
            assert start["s3"] == row["s3"]
            assert start["responseElements"] == row["responseElements"]
            assert "glacierEventData" not in start
            assert row["eventName"] == "ObjectRestore:Completed"
            data = row["glacierEventData"]["restoreEventData"]
            assert data["lifecycleRestoreStorageClass"] == storage
            assert (
                datetime.fromisoformat(data["lifecycleRestorationExpiryTime"]) == expiry
            )
        assert row["eventVersion"] == "2.3"
        assert row["responseElements"]["x-amz-request-id"] == rid
        assert row["s3"]["configurationId"] == "restored"
        assert row["s3"]["bucket"]["name"] == bucket
        item = row["s3"]["object"]
        assert unquote_plus(item["key"]) == obj["Key"]
        assert item["versionId"] == version and item["size"] == size
        assert item["eTag"] == etag.strip('"')


def locked(client, item):
    head = client.head_object(**item)
    assert "Restore" not in head
    expect(
        403, "InvalidObjectState", client.get_object, **item, IfNoneMatch=head["ETag"]
    )
    expect(403, "InvalidObjectState", client.get_object, **item)
    expect(403, "InvalidObjectState", client.get_object, **item, Range="bytes=1-3")
    expect(
        403,
        "InvalidObjectState",
        client.copy_object,
        Bucket=bucket,
        Key="copy",
        CopySource=item,
    )


def prepare(client):
    client.create_bucket(Bucket=bucket)
    client.create_bucket(Bucket=events.QUEUE)
    subscribe(client, ["s3:ObjectRestore:Post", "s3:ObjectRestore:Completed"])
    client.put_bucket_versioning(
        Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
    )
    expect(404, "NoSuchKey", client.restore_object, **obj, RestoreRequest=DAY)
    first = client.put_object(
        **obj, Body=DATA, StorageClass="GLACIER", ChecksumAlgorithm="SHA256"
    )
    old = dict(obj, VersionId=first["VersionId"])
    locked(client, obj)
    expect(
        403,
        "InvalidObjectState",
        client.select_object_content,
        **request("SELECT * FROM S3Object", {"CSV": {}}),
    )
    dest = {"Bucket": bucket, "Key": "parts"}
    upload = client.create_multipart_upload(**dest)["UploadId"]
    expect(
        403,
        "InvalidObjectState",
        client.upload_part_copy,
        **dest,
        UploadId=upload,
        PartNumber=1,
        CopySource=obj,
    )
    client.abort_multipart_upload(**dest, UploadId=upload)
    writer = scoped(client, command(client, "user-add", "writer", bucket, "write"))
    expect(403, "AccessDenied", writer.restore_object, **obj, RestoreRequest=DAY)
    statement = {
        "Principal": "writer",
        "Action": "s3:RestoreObject",
        "Resource": f"arn:aws:s3:::{bucket}/*",
        "Effect": "Allow",
    }
    client.put_bucket_policy(
        Bucket=bucket,
        Policy=json.dumps({"Version": "2012-10-17", "Statement": statement}),
    )
    completion = restore(writer, obj, tier="Expedited")
    expiry = completion[0]
    expected = [(completion, old["VersionId"], first["ETag"], len(DATA), "GLACIER")]
    listing = client.list_objects_v2(
        Bucket=bucket, OptionalObjectAttributes=["RestoreStatus"]
    )
    assert listing["Contents"][0]["RestoreStatus"] == {
        "IsRestoreInProgress": False,
        "RestoreExpiryDate": expiry,
    }
    statement["Effect"] = "Deny"
    client.put_bucket_policy(
        Bucket=bucket,
        Policy=json.dumps({"Version": "2012-10-17", "Statement": statement}),
    )
    expect(403, "AccessDenied", writer.restore_object, **obj, RestoreRequest=DAY)
    expect(
        400, "InvalidRequest", client.restore_object, **old, RestoreRequest={"Days": 0}
    )
    assert restore(client, old, days=2, tier="Bulk", status=200)[0] > expiry
    upload = client.create_multipart_upload(**obj, StorageClass="DEEP_ARCHIVE")[
        "UploadId"
    ]
    part = dict(obj, UploadId=upload, PartNumber=1)
    tag = client.upload_part(**part, Body=b"deep")["ETag"]
    second = client.complete_multipart_upload(
        **obj,
        UploadId=upload,
        MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": tag}]},
    )
    locked(client, obj)
    expect(403, "InvalidObjectState", client.get_part, **part)
    expect(
        400,
        "InvalidRequest",
        client.restore_object,
        **obj,
        RestoreRequest={"Days": 1, "GlacierJobParameters": {"Tier": "Expedited"}},
    )
    check_events(client, expected)
    return old, first, part, second["VersionId"], expected


def recover(client, saved, encrypted=False):
    old, first, part, version, expected = saved
    check_events(client, expected, encrypted)
    subscribe(
        client,
        ["s3:ObjectRestore:*", "s3:ObjectRestore:Completed", "s3:ObjectRestore:Post"],
    )
    locked(client, obj)
    result = client.get_object(**old, ChecksumMode="ENABLED")
    assert (
        result["ETag"] == first["ETag"]
        and result["ChecksumSHA256"] == first["ChecksumSHA256"]
    )
    assert result["StorageClass"] == "GLACIER" and result["Body"].read() == DATA
    if encrypted:
        assert result["ServerSideEncryption"] == "AES256"
    client.copy_object(
        Bucket=bucket, Key="copy", CopySource=old, StorageClass="STANDARD"
    )
    assert client.get_object(Bucket=bucket, Key="copy")["Body"].read() == DATA
    expect(
        403,
        "InvalidObjectState",
        client.restore_object,
        Bucket=bucket,
        Key="copy",
        RestoreRequest=DAY,
    )
    completion = restore(client, dict(obj, VersionId=version), tier="Bulk")
    expected.append(
        (completion, version, client.head_object(**obj)["ETag"], 4, "DEEP_ARCHIVE")
    )
    filtered = {"Bucket": bucket, "Key": "skip.txt"}
    client.put_object(**filtered, StorageClass="GLACIER", Body=b"skip")
    restore(client, filtered)
    client.delete_object(
        **filtered, VersionId=client.head_object(**filtered)["VersionId"]
    )
    check_events(client, expected, encrypted)
    assert client.get_part(**part)["Body"].read() == b"deep"
    assert client.get_object(**obj, Range="bytes=1-3")["Body"].read() == b"eep"
    versions = client.list_object_versions(
        Bucket=bucket, Prefix=obj["Key"], OptionalObjectAttributes=["RestoreStatus"]
    )["Versions"]
    assert len(versions) == 2 and all(
        not v["RestoreStatus"]["IsRestoreInProgress"] for v in versions
    )
    client.delete_object(**old)
    expect(404, "NoSuchVersion", client.restore_object, **old, RestoreRequest=DAY)


def standalone(root):
    with server(str(root)) as (client, _):
        saved = prepare(client)
    with server(str(root)) as (client, _):
        recover(client, saved)
    # Simulate an elapsed window on the disposable plaintext store, offline.
    (record,) = (root / bucket / ".restores").iterdir()
    data = json.loads(record.read_bytes())
    data["until"] = "2000-01-01T00:00:00Z"
    record.write_text(json.dumps(data) + "\n")
    with server(str(root)) as (client, _):
        subscribe(client, ["s3:ObjectRestore:Delete"])
        before = set(events.messages(client))
    maintain(root, {"KOOLER_ACCESS_KEY": ""}, 0)
    assert record.exists()
    for _ in range(2):
        maintain(root, {"KOOLER_ACCESS_KEY": "local"}, 0)
    with server(str(root)) as (client, _):
        [expired] = set(events.messages(client)) - before
        rid = expired.rsplit("-", 1)[1].removesuffix(".json")
        saved[4].append(((None, rid), *saved[4][-1][1:]))
        check_events(client, saved[4])
        subscribe(client, ["s3:ObjectRestore:*"])
        locked(client, obj)
        expect(403, "InvalidObjectState", client.get_part, **saved[2])
        completion = restore(client, obj)
        saved[4].append(
            (completion, saved[3], client.head_object(**obj)["ETag"], 4, "DEEP_ARCHIVE")
        )
        check_events(client, saved[4])
        public.start(client)
        client.put_object(
            **public.OBJ, Body=DATA, ACL="public-read", StorageClass="GLACIER"
        )
        public.read(client, 403)
        path = next((root / public.BUCKET).glob("*.obj"))
        before = public.unchanged(path)
        restore(client, public.OBJ)
        assert public.unchanged(path) == before and public.read(client) == DATA
        client.put_object(
            **public.OBJ, Body=DATA, ACL="public-read", StorageClass="GLACIER"
        )
        public.read(client, 403)
        assert not list((root / public.BUCKET / ".restores").iterdir())
        restore(client, public.OBJ)
        client.put_bucket_lifecycle_configuration(
            Bucket=public.BUCKET,
            LifecycleConfiguration={
                "Rules": [
                    {
                        "ID": "colder",
                        "Status": "Enabled",
                        "Filter": {"Prefix": "avatars/"},
                        "Transitions": [{"Date": PAST, "StorageClass": "DEEP_ARCHIVE"}],
                    }
                ]
            },
        )
    maintain(root, {}, 1)
    key = root.parent / "sse"
    key.write_bytes(os.urandom(32))
    settings = {"KOOLER_SSE_KEY_FILE": str(key)}
    for cmd in ["encrypt", "verify"]:
        subprocess.run(
            ["./kooler", cmd],
            env=dict(os.environ, KOOLER_DATA=str(root), **settings),
            check=True,
        )
    with server(str(root), **settings) as (client, _):
        check_events(client, saved[4], True)
        assert client.get_object(**obj)["Body"].read() == b"deep"
        assert client.head_object(**public.OBJ)["StorageClass"] == "DEEP_ARCHIVE"
        locked(client, public.OBJ)
    print(
        "Archives: initiation, completion and one expiry across repeated scans, restart and encryption migration passed"
    )


def ha(root):
    key = root / "key"
    key.write_bytes(os.urandom(32))
    volumes = seed(root, 0)
    with deployment("kooler:local", True, 4, True, volumes, key) as (connect, nodes):
        clients, _ = connect()
        elected = ready(clients[0].meta.endpoint_url)
        leader = int(elected.split("-")[-1])
        other = (leader + 1) % 3
        # Each gateway learns its own route. Check the one used for the
        # first write before relying on the elected leader's identity.
        assert ready(clients[other].meta.endpoint_url) == elected
        saved = prepare(clients[other])
        docker("kill", nodes[leader])
        successor = int(ready(clients[other].meta.endpoint_url).split("-")[-1])
        assert successor != leader
        recover(clients[other], saved, True)
        docker("start", nodes[leader])
        clients, _ = connect()
        ready(clients[leader].meta.endpoint_url)
        docker("kill", nodes[successor])
        ready(clients[leader].meta.endpoint_url)
        assert clients[leader].get_part(**saved[2])["Body"].read() == b"deep"
        check_events(clients[leader], saved[4], True)
        expect(
            404,
            "NoSuchVersion",
            clients[leader].restore_object,
            **saved[0],
            RestoreRequest=DAY,
        )
    print(
        "Archives: encrypted restores, completion events, multipart access and deletion survived two leader losses"
    )


def queue_job(client, storage):
    client.create_bucket(Bucket=bucket)
    client.create_bucket(Bucket=events.QUEUE)
    client.put_bucket_versioning(
        Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
    )
    subscribe(client, ["s3:ObjectRestore:*"])
    v = client.put_object(**obj, Body=DATA, StorageClass=storage)["VersionId"]
    old = dict(obj, VersionId=v)
    bulk = {"Days": 1, "GlacierJobParameters": {"Tier": "Bulk"}}
    response = client.restore_object(**obj, RestoreRequest=bulk)
    assert response["ResponseMetadata"]["HTTPStatusCode"] == 202
    assert client.head_object(**old)["Restore"] == 'ongoing-request="true"'
    expect(
        409,
        "RestoreAlreadyInProgress",
        client.restore_object,
        **old,
        RestoreRequest=bulk,
    )
    expect(403, "InvalidObjectState", client.get_object, **old)
    listing = client.list_objects_v2(
        Bucket=bucket, OptionalObjectAttributes=["RestoreStatus"]
    )
    assert listing["Contents"][0]["RestoreStatus"] == {"IsRestoreInProgress": True}
    client.put_object(**obj, Body=DATA, StorageClass=storage)
    versions = client.list_object_versions(
        Bucket=bucket, OptionalObjectAttributes=["RestoreStatus"]
    )["Versions"]
    assert [
        v["VersionId"]
        for v in versions
        if v.get("RestoreStatus", {}).get("IsRestoreInProgress")
    ] == [old["VersionId"]]
    upgrade = client.restore_object(**old, RestoreRequest=DAY)
    assert upgrade["ResponseMetadata"]["HTTPStatusCode"] == 202
    expect(
        409,
        "RestoreAlreadyInProgress",
        client.restore_object,
        **old,
        RestoreRequest=bulk,
    )
    assert len(events.messages(client)) == 1
    assert client.head_object(**old)["Restore"] == 'ongoing-request="true"'
    return old


def resumed_upgrade(client, old, deep):
    # A lost upgrade would accept Standard again. Verify the persisted tier
    # before the background worker opens access.
    expect(
        409,
        "RestoreAlreadyInProgress",
        client.restore_object,
        **old,
        RestoreRequest=DAY,
    )
    fast = {"Days": 1, "GlacierJobParameters": {"Tier": "Expedited"}}
    if deep:
        expect(400, "InvalidRequest", client.restore_object, **old, RestoreRequest=fast)
    else:
        result = client.restore_object(**old, RestoreRequest=fast)
        assert result["ResponseMetadata"]["HTTPStatusCode"] == 202
    expect(403, "InvalidObjectState", client.get_object, **old)
    assert len(events.messages(client)) == 1


def check_job(client, old):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        head = client.head_object(**old)
        if (
            'ongoing-request="false"' in head.get("Restore", "")
            and len(events.messages(client)) == 2
        ):
            break
        time.sleep(0.15)
    else:
        raise AssertionError(head)
    assert head["ServerSideEncryption"] == "AES256"
    expiry = parsedate_to_datetime(head["Restore"].split('"')[3])
    assert client.get_object(**old)["Body"].read() == DATA
    locked(client, obj)
    rows = []
    for key in events.messages(client):
        [row] = json.load(client.get_object(Bucket=events.QUEUE, Key=key)["Body"])[
            "Records"
        ]
        assert row["s3"]["object"]["versionId"] == old["VersionId"]
        if row["eventName"] == "ObjectRestore:Completed":
            data = row["glacierEventData"]["restoreEventData"]
            assert (
                datetime.fromisoformat(data["lifecycleRestorationExpiryTime"]) == expiry
            )
        rows.append(row["eventName"])
    assert sorted(rows) == ["ObjectRestore:Completed", "ObjectRestore:Post"]


def queue_query(client, revoke=False, compressed=False):
    source = {"Bucket": bucket, "Key": "archived.csv"}
    dest = "restore-results"
    client.create_bucket(Bucket=dest)
    client.put_bucket_versioning(
        Bucket=dest, VersioningConfiguration={"Status": "Enabled"}
    )
    body = DATA + b"skip,0\n"
    version = client.put_object(
        **source,
        Body=bz2.compress(body) if compressed else body,
        StorageClass="GLACIER",
    )["VersionId"]
    client.put_object(**source, Body=b"wrong,1\n", StorageClass="GLACIER")
    source["VersionId"] = version
    query = {
        "Type": "SELECT",
        "Tier": "Standard",
        "SelectParameters": {
            "Expression": (
                "SELECT * FROM S3Object s WHERE (s._1='skip' OR s._1='alpha') "
                "AND NOT (s._2 IS NULL OR s._2<>'1') AND s._1 IS NOT NULL"
            ),
            "ExpressionType": "SQL",
            "InputSerialization": {"CSV": {}},
            "OutputSerialization": {"CSV": {}},
        },
        "OutputLocation": {"S3": {"BucketName": dest, "Prefix": "reports/"}},
    }
    if compressed:
        query["SelectParameters"]["InputSerialization"]["CompressionType"] = "BZIP2"
    expect(
        400,
        "InvalidRequest",
        client.restore_object,
        **source,
        RestoreRequest={**query, "Days": 1},
    )
    if revoke:
        reader = scoped(client, command(client, "user-add", "analyst", bucket, "read"))
        for name, action in [
            (bucket, ["s3:RestoreObject", "s3:GetObjectVersion"]),
            (dest, "s3:PutObject"),
        ]:
            policy = {
                "Version": "2012-10-17",
                "Statement": {
                    "Principal": "analyst",
                    "Action": action,
                    "Resource": f"arn:aws:s3:::{name}/*",
                    "Effect": "Allow",
                },
            }
            client.put_bucket_policy(Bucket=name, Policy=json.dumps(policy))
            if name == bucket:
                expect(
                    403,
                    "AccessDenied",
                    reader.restore_object,
                    **source,
                    RestoreRequest=query,
                )
        reader.restore_object(**source, RestoreRequest=query)
        client.delete_bucket_policy(Bucket=dest)
    result = client.restore_object(**source, RestoreRequest=query)
    assert result["ResponseMetadata"]["HTTPStatusCode"] == 202
    path = result["RestoreOutputPath"]
    assert path.startswith(f"s3://{dest}/reports/")
    output = {"Bucket": dest, "Key": path.split("/", 3)[3]}
    expect(404, "NoSuchKey", client.get_object, **output)
    return source, output


def check_query(client, source, output):
    deadline = time.monotonic() + 30
    while not client.list_objects_v2(Bucket=output["Bucket"])["KeyCount"]:
        assert time.monotonic() < deadline
        time.sleep(0.2)
    result = client.get_object(**output, ChecksumMode="ENABLED")
    body = result["Body"].read()
    assert body == DATA, (len(body), body[:80])
    assert (
        result["ChecksumSHA256"]
        == base64.b64encode(hashlib.sha256(DATA).digest()).decode()
    )
    assert result["ETag"] == f'"{hashlib.md5(DATA).hexdigest()}"'
    assert result["ServerSideEncryption"] == "AES256"
    assert len(client.list_object_versions(Bucket=output["Bucket"])["Versions"]) == 1
    assert "Restore" not in client.head_object(**source)
    expect(403, "InvalidObjectState", client.get_object, **source)
    print(
        "SELECT restore: one encrypted result, 131072 bytes, SHA-256 and ETag verified; source locked"
    )


def jobs(root, cluster):
    key = root / "job-key"
    key.write_bytes(os.urandom(32))
    if cluster:
        volumes = seed(root, 0)
        with deployment(
            "kooler:local", True, 4, False, volumes, key, restore_seconds=15
        ) as (connect, nodes):
            clients, _ = connect()
            leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
            old = queue_job(clients[leader], "DEEP_ARCHIVE")
            query = queue_query(clients[leader], compressed=True)
            docker("kill", nodes[leader])
            client = clients[(leader + 1) % 3]
            successor = int(ready(client.meta.endpoint_url).split("-")[-1])
            assert successor != leader
            resumed_upgrade(client, old, deep=True)
            check_job(client, old)
            check_query(client, *query)
            docker("start", nodes[leader])
            clients, _ = connect()
            ready(clients[leader].meta.endpoint_url)
            docker("kill", nodes[successor])
            ready(clients[leader].meta.endpoint_url)
            check_job(clients[leader], old)
            check_query(clients[leader], *query)
        print(
            "Encrypted HA: Bulk to Standard survived failover; retained grant survived second leader loss"
        )
    else:
        store = str(root / "jobs")
        procs = []
        with server(
            store,
            processes=procs,
            KOOLER_SSE_KEY_FILE=str(key),
            KOOLER_RESTORE_SECONDS="10",
        ) as (client, _):
            old = queue_job(client, "GLACIER")
            query = queue_query(client, revoke=True)
            procs[0].kill()
            procs[0].wait(timeout=5)
        with server(store, KOOLER_SSE_KEY_FILE=str(key)) as (client, _):
            resumed_upgrade(client, old, deep=False)
            check_job(client, old)
            # The revoked job can be dequeued after the authorized one.
            # Check the result count only once both jobs have been retired.
            pending = Path(store) / bucket / ".restore-jobs"
            deadline = time.monotonic() + 30
            while any(pending.iterdir()):
                assert time.monotonic() < deadline, list(pending.iterdir())
                time.sleep(0.15)
            check_query(client, *query)
        with server(store, KOOLER_SSE_KEY_FILE=str(key)) as (client, _):
            check_job(client, old)
            check_query(client, *query)
        print(
            "Encrypted standalone: Bulk to Standard survived SIGKILL, Expedited completed after restart"
        )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        if "--ha" in sys.argv:
            ha(root)
        else:
            standalone(root / "store")
    with tempfile.TemporaryDirectory() as directory:
        jobs(Path(directory), "--ha" in sys.argv)
