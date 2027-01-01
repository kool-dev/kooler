"""Signed queue configuration and S3 event records, shared with the HA suite."""

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote_plus

from public_access_test import expect
from s3 import server

SOURCE = "photo-source"
QUEUE = "photo-events"
ARN = "arn:kooler:sqs:us-east-1:local:"
RULE = {
    "Id": 'photos & "previews"',
    "QueueArn": ARN + QUEUE,
    "Events": ["s3:ObjectCreated:*", "s3:ObjectRemoved:*"],
    "Filter": {
        "Key": {
            "FilterRules": [
                {"Name": "prefix", "Value": "my+photos/"},
                {"Name": "suffix", "Value": ".jpg"},
            ]
        }
    },
}
CONFIG = {"QueueConfigurations": [RULE]}
OBJ = {"Bucket": SOURCE, "Key": "my photos/café + 1.jpg"}


def configure(client, config=CONFIG):
    client.put_bucket_notification_configuration(
        Bucket=SOURCE, NotificationConfiguration=config
    )
    check(client, config)


def check(client, config=CONFIG):
    result = client.get_bucket_notification_configuration(Bucket=SOURCE)
    result.pop("ResponseMetadata")
    assert result == config, result


def messages(client, queue=QUEUE):
    return [
        o["Key"]
        for o in client.list_objects_v2(Bucket=queue, Prefix="events/").get(
            "Contents", []
        )
    ]


def put(client):
    return client.put_object(**OBJ, Body=b"photo")["ResponseMetadata"]["RequestId"]


def start(client):
    for bucket in [SOURCE, QUEUE]:
        client.create_bucket(Bucket=bucket)
    check(client, {})
    configure(client)
    return put(client)


def receive(client, request, event="ObjectCreated:Put", encrypted=False):
    rid = (
        request
        if isinstance(request, str)
        else request["ResponseMetadata"]["RequestId"]
    )
    [key] = [k for k in messages(client) if k.endswith(f"-{rid}.json")]
    msg = client.get_object(Bucket=QUEUE, Key=key)
    assert msg["ContentType"] == "application/json"
    if encrypted:
        assert msg["ServerSideEncryption"] == "AES256"
    rows = json.load(msg["Body"])["Records"]
    assert rows
    for row in rows:
        assert row["responseElements"]["x-amz-request-id"] == rid
        assert row["eventName"] == event
        assert row["s3"]["configurationId"] == RULE["Id"]
        assert row["s3"]["bucket"]["name"] == SOURCE
    return [row["s3"]["object"] for row in rows]


def disable(client):
    configure(client, {})
    before = messages(client)
    put(client)
    assert messages(client) == before


def standalone():
    import requests

    with tempfile.TemporaryDirectory() as data:
        with server(data) as (client, _):
            first = start(client)
            [obj] = receive(client, first)
            assert unquote_plus(obj["key"]) == OBJ["Key"]
            assert obj["size"] == 5 and obj["eTag"] == client.head_object(**OBJ)[
                "ETag"
            ].strip('"')
            for arn in [ARN + SOURCE, ARN + "absent"]:
                expect(
                    400,
                    "InvalidArgument",
                    client.put_bucket_notification_configuration,
                    Bucket=SOURCE,
                    NotificationConfiguration={
                        "QueueConfigurations": [{**RULE, "QueueArn": arn}]
                    },
                )
            for config in [
                {"EventBridgeConfiguration": {}},
                {
                    "QueueConfigurations": [
                        {**RULE, "QueueArn": "arn:aws:sqs:us-east-1:123456789012:queue"}
                    ]
                },
            ]:
                expect(
                    501,
                    "NotImplemented",
                    client.put_bucket_notification_configuration,
                    Bucket=SOURCE,
                    NotificationConfiguration=config,
                )
            expect(
                400,
                "InvalidArgument",
                client.put_bucket_notification_configuration,
                Bucket=SOURCE,
                NotificationConfiguration={"QueueConfigurations": [RULE, RULE]},
            )
            expect(
                403,
                "AccessDenied",
                client.put_bucket_notification_configuration,
                Bucket=SOURCE,
                ExpectedBucketOwner="other",
                NotificationConfiguration={},
            )
            check(client)
            for key in ["my photos/other.png", "other/photo.jpg"]:
                client.put_object(Bucket=SOURCE, Key=key, Body=b"x")
            expect(
                412,
                "PreconditionFailed",
                client.put_object,
                **OBJ,
                Body=b"x",
                IfNoneMatch="*",
            )
            client.delete_object(Bucket=SOURCE, Key="my photos/absent.jpg")
            assert len(messages(client)) == 1
        with server(data) as (client, _):
            check(client)
            copy = {**OBJ, "Key": "my photos/second.jpg"}
            receive(
                client, client.copy_object(**copy, CopySource=OBJ), "ObjectCreated:Copy"
            )
            form = client.generate_presigned_post(SOURCE, OBJ["Key"])
            response = requests.post(
                form["url"],
                data=form["fields"],
                files={"file": ("photo", b"post")},
                timeout=5,
            )
            assert response.status_code == 204
            receive(client, response.headers["x-amz-request-id"], "ObjectCreated:Post")
            upload = {
                **OBJ,
                "UploadId": client.create_multipart_upload(**OBJ)["UploadId"],
            }
            part = client.upload_part(**upload, PartNumber=1, Body=b"part")
            assert len(messages(client)) == 3
            parts = {"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]}
            finish = client.complete_multipart_upload(**upload, MultipartUpload=parts)
            receive(client, finish, "ObjectCreated:CompleteMultipartUpload")
            client.complete_multipart_upload(**upload, MultipartUpload=parts)
            assert len(messages(client)) == 4
            batch = client.delete_objects(
                Bucket=SOURCE,
                Delete={
                    "Quiet": True,
                    "Objects": [{"Key": item["Key"]} for item in [OBJ, copy]],
                },
            )
            assert len(receive(client, batch, "ObjectRemoved:Delete")) == 2
            client.put_bucket_versioning(
                Bucket=SOURCE, VersioningConfiguration={"Status": "Enabled"}
            )
            saved = client.put_object(**OBJ, Body=b"version")
            assert receive(client, saved)[0]["versionId"] == saved["VersionId"]
            marker = client.delete_object(**OBJ)
            assert (
                receive(client, marker, "ObjectRemoved:DeleteMarkerCreated")[0][
                    "versionId"
                ]
                == marker["VersionId"]
            )
            deleted = client.delete_object(**OBJ, VersionId=saved["VersionId"])
            receive(client, deleted, "ObjectRemoved:Delete")
            disable(client)
            client.put_bucket_notification(
                Bucket=SOURCE,
                NotificationConfiguration={
                    "QueueConfiguration": {
                        "Queue": ARN + QUEUE,
                        "Event": "s3:ObjectCreated:Put",
                    }
                },
            )
            legacy = client.get_bucket_notification(Bucket=SOURCE)["QueueConfiguration"]
            assert legacy["Queue"] == ARN + QUEUE and legacy["Id"]
            for key in messages(client):
                client.delete_object(Bucket=QUEUE, Key=key)
            client.delete_bucket(Bucket=QUEUE)
            client.create_bucket(Bucket=QUEUE)
            put(client)
            assert not messages(client)
    print(
        "Signed event filters, copy, POST, multipart retries, batch deletes, version markers and destination recreation passed"
    )


OTHER = "photo-other"


def route(name, queue, suffix):
    return {
        "Id": name,
        "QueueArn": ARN + queue,
        "Events": ["s3:ObjectRemoved:Delete"],
        "Filter": {
            "Key": {
                "FilterRules": [
                    {"Name": "prefix", "Value": "my+photos/"},
                    {"Name": "suffix", "Value": suffix},
                ]
            }
        },
    }


ROUTES = [
    route("jpeg", QUEUE, ".jpg"),
    route("png", OTHER, ".png"),
    route("raw", OTHER, ".raw"),
]
MULTI = {"QueueConfigurations": ROUTES}


def batch(client):
    items = [{"Key": "my photos/a" + ext} for ext in [".jpg", ".png", ".raw", ".txt"]]
    for item in items:
        client.put_object(Bucket=SOURCE, **item, Body=b"x")
    result = client.delete_objects(Bucket=SOURCE, Delete={"Objects": items})
    return result["ResponseMetadata"]["RequestId"]


def verify_batch(client, rid, encrypted, missing=False):
    found = {}
    for queue in [OTHER] if missing else [QUEUE, OTHER]:
        for key in messages(client, queue):
            if not key.endswith(f"-{rid}.json"):
                continue
            msg = client.get_object(Bucket=queue, Key=key)
            if encrypted:
                assert msg["ServerSideEncryption"] == "AES256"
            [row] = json.load(msg["Body"])["Records"]
            assert row["responseElements"]["x-amz-request-id"] == rid
            assert row["eventName"] == "ObjectRemoved:Delete"
            name = row["s3"]["configurationId"]
            assert name not in found
            found[name] = (queue, unquote_plus(row["s3"]["object"]["key"]))
    expected = {"raw": (OTHER, "my photos/a.raw"), "png": (OTHER, "my photos/a.png")}
    if not missing:
        expected["jpeg"] = (QUEUE, "my photos/a.jpg")
    assert found == expected, found


def prepare_multi(client):
    for bucket in [SOURCE, QUEUE, OTHER]:
        client.create_bucket(Bucket=bucket)
    configure(client, MULTI)
    overlap = route("overlap", OTHER, "jpg")
    overlap["Events"] = ["s3:ObjectRemoved:*"]
    overlap["Filter"]["Key"]["FilterRules"][0]["Value"] = "my%20photos%2Fnew/"
    for bad in [
        overlap,
        route("png", QUEUE, ".gif"),
        route("absent", "missing-queue", ".gif"),
    ]:
        expect(
            400,
            "InvalidArgument",
            client.put_bucket_notification_configuration,
            Bucket=SOURCE,
            NotificationConfiguration={"QueueConfigurations": [*ROUTES, bad]},
        )
        check(client, MULTI)
    return batch(client)


def queue_limit(client):
    rules = [route(str(i), OTHER, f".{i:03d}") for i in range(101)]
    full = {"QueueConfigurations": rules[:100]}
    configure(client, full)
    expect(
        400,
        "InvalidArgument",
        client.put_bucket_notification_configuration,
        Bucket=SOURCE,
        NotificationConfiguration={"QueueConfigurations": rules},
    )
    check(client, full)


def independent(client, first, encrypted=False):
    check(client, MULTI)
    verify_batch(client, first, encrypted)
    for key in messages(client):
        client.delete_object(Bucket=QUEUE, Key=key)
    client.delete_bucket(Bucket=QUEUE)
    second = batch(client)
    verify_batch(client, second, encrypted, missing=True)
    return second


def deny_queue(client):
    client.put_bucket_policy(
        Bucket=QUEUE,
        Policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Deny",
                        "Principal": "*",
                        "Action": "s3:PutObject",
                        "Resource": f"arn:aws:s3:::{QUEUE}/*",
                    }
                ],
            }
        ),
    )


def await_event(client, rid, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        keys = [k for k in messages(client) if k.endswith(f"-{rid}.json")]
        if keys:
            [key] = keys
            return key
        time.sleep(0.15)
    raise AssertionError(f"pending notification {rid} not delivered")


def crash_recovery(root):
    processes = []
    folder = root / SOURCE / ".events"
    with server(str(root), processes=processes) as (client, _):
        start(client)
        deny_queue(client)
        # Block sealing after the source rename, leaving only the synced intent.
        folder.rmdir()
        folder.touch()
        expect(500, "InternalError", client.put_object, **OBJ, Body=b"after rename")
        [intent] = (root / SOURCE / ".intents").iterdir()
        rid = intent.name.split("-")[0]
        processes[-1].kill()
    folder.unlink()
    with server(str(root), processes=processes) as (client, _):
        assert client.get_object(**OBJ)["Body"].read() == b"after rename"
        [pending] = folder.iterdir()
        saved = pending.read_bytes()
        configure(client, {})
        processes[-1].kill()
    # Keep the only worker busy polling on the same persistent connection.
    with server(str(root), KOOLER_WORKERS="1") as (client, _):
        check(client, {})
        client.delete_bucket_policy(Bucket=QUEUE)
        key = await_event(client, rid, timeout=8)
        [obj] = receive(client, rid)
        assert obj["size"] == len(b"after rename")
        assert not list(folder.iterdir())
    # Replay the exact disk state after queue publication and before ack.
    pending.write_bytes(saved)
    with server(str(root)) as (client, _):
        assert not list(folder.iterdir())
        client.delete_object(Bucket=QUEUE, Key=key)
    with server(str(root)) as (client, _):
        assert key not in messages(client)
    print(
        "Standalone: two SIGKILLs, source intent, policy retry and pre-ack recovery passed"
    )


def multi_ha(root):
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
        first = prepare_multi(clients[0])
        deny_queue(clients[0])
        blocked = batch(clients[0])
        verify_batch(clients[0], blocked, True, missing=True)
        assert not any(blocked in k for k in messages(clients[0]))
        docker("kill", nodes[leader])
        other = clients[(leader + 1) % 3]
        successor = int(ready(other.meta.endpoint_url).split("-")[-1])
        assert successor != leader
        other.delete_bucket_policy(Bucket=QUEUE)
        await_event(other, blocked)
        verify_batch(other, blocked, True)
        # Consumed messages must not reappear on another retry or election.
        for queue in (QUEUE, OTHER):
            for key in messages(other, queue):
                if blocked in key:
                    other.delete_object(Bucket=queue, Key=key)
        deny_queue(other)
        second = batch(other)
        verify_batch(other, second, True, missing=True)
        assert not any(second in k for k in messages(other))
        docker("start", nodes[leader])
        clients, _ = connect()
        ready(clients[leader].meta.endpoint_url)
        docker("kill", nodes[successor])
        ready(clients[leader].meta.endpoint_url)
        check(clients[leader], MULTI)
        clients[leader].delete_bucket_policy(Bucket=QUEUE)
        await_event(clients[leader], second)
        verify_batch(clients[leader], second, True)
        for queue in (QUEUE, OTHER):
            assert not any(blocked in k for k in messages(clients[leader], queue))
        independent(clients[leader], first, True)
        configure(clients[leader], {})
    print(
        "Three queue rules: two encrypted failover retries and no replay of consumed messages passed"
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as data:
        if "--ha" in sys.argv:
            multi_ha(Path(data))
        else:
            standalone()
            with tempfile.TemporaryDirectory() as store:
                crash_recovery(Path(store))
            with server(data) as (client, _):
                first = prepare_multi(client)
            with server(data) as (client, _):
                independent(client, first)
                queue_limit(client)
                configure(client, {})
            print(
                "Multiple queues: overlap rejection, restart and independent delivery passed"
            )
