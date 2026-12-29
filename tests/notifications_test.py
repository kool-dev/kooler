"""Signed queue configuration and S3 event records, shared with the HA suite."""

import json
import tempfile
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


def messages(client):
    return [
        o["Key"]
        for o in client.list_objects_v2(Bucket=QUEUE, Prefix="events/").get(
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


if __name__ == "__main__":
    standalone()
