"""Exercise signed S3 conditions and response headers on the wire."""

import tempfile
from datetime import UTC, datetime

from botocore.exceptions import ClientError
from s3 import bucket, obj, server


def failure(status, call, **args):
    try:
        call(**args)
    except ClientError as exc:
        response = exc.response
        assert response["ResponseMetadata"]["HTTPStatusCode"] == status, response
        return response
    raise AssertionError(f"{call.__name__} should have returned {status}")


owner = "123456789012"
wrong = "999999999999"
past = datetime(2000, 1, 1, tzinfo=UTC)
future = datetime(2100, 1, 1, tzinfo=UTC)
with (
    tempfile.TemporaryDirectory() as data,
    server(data, KOOLER_OWNER_ID=owner) as (s3, _),
):
    s3.create_bucket(Bucket=bucket)
    tag = s3.put_object(**obj, Body=b"hello", ExpectedBucketOwner=owner)["ETag"]
    failure(403, s3.list_objects_v2, Bucket=bucket, ExpectedBucketOwner=wrong)
    failure(403, s3.put_object, **obj, Body=b"bad", ExpectedBucketOwner=wrong)
    failure(403, s3.delete_object, **obj, ExpectedBucketOwner=wrong)
    assert s3.get_object(**obj, ExpectedBucketOwner=owner)["Body"].read() == b"hello"
    for read in (s3.get_object, s3.head_object):
        assert (
            read(**obj, IfMatch=f'"other", {tag}', IfUnmodifiedSince=past)["ETag"]
            == tag
        )
        assert read(**obj, IfNoneMatch='"other"', IfModifiedSince=future)["ETag"] == tag
        failure(412, read, **obj, IfMatch=f"W/{tag}")
        failure(412, read, **obj, IfUnmodifiedSince=past, IfNoneMatch=tag)
        cached = failure(304, read, **obj, IfNoneMatch=f"W/{tag}", IfModifiedSince=past)
        headers = cached["ResponseMetadata"]["HTTPHeaders"]
        assert headers["etag"] == tag and headers["last-modified"]
        invalid = failure(416, read, **obj, Range="bytes=10-")
        assert (
            invalid["ResponseMetadata"]["HTTPHeaders"]["content-range"] == "bytes */5"
        )
    copy = {"Bucket": bucket, "Key": "copy", "CopySource": obj}
    failure(403, s3.copy_object, **copy, ExpectedSourceBucketOwner=wrong)
    failure(
        412,
        s3.copy_object,
        **copy,
        CopySourceIfNoneMatch=tag,
        CopySourceIfModifiedSince=past,
    )
    missing = failure(404, s3.get_object, Bucket=bucket, Key="copy")
    assert missing["Error"]["Message"] == "The specified key does not exist."
    s3.copy_object(
        **copy,
        ExpectedSourceBucketOwner=owner,
        CopySourceIfMatch=tag,
        CopySourceIfUnmodifiedSince=past,
    )
    assert s3.get_object(Bucket=bucket, Key="copy")["Body"].read() == b"hello"

    tags = [{"Key": "a", "Value": "1"}, {"Key": "b", "Value": "2"}]
    rule = {
        "ID": "fast / cleanup",
        "Status": "Enabled",
        "Filter": {"And": {"Prefix": "folder/", "Tags": tags}},
        "Expiration": {"Days": 1},
    }
    slow = {**rule, "ID": "slow", "Filter": {"Prefix": ""}, "Expiration": {"Days": 10}}
    s3.put_bucket_lifecycle_configuration(
        Bucket=bucket, LifecycleConfiguration={"Rules": [slow, rule]}
    )
    for subset, expected in [(tags[:1], "slow"), (tags, "fast%20%2F%20cleanup")]:
        s3.put_object_tagging(**obj, Tagging={"TagSet": subset})
        assert s3.get_object(**obj)["Expiration"].endswith(f'rule-id="{expected}"')
    assert s3.head_object(Bucket=bucket, Key="copy")["Expiration"].endswith(
        'rule-id="slow"'
    )
print(
    "Signed owner checks, read and copy conditions, error headers and lifecycle rules passed"
)
