"""Exercise signed S3 conditions and response headers on the wire."""

import base64
import hashlib
import sys
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from http.client import HTTPConnection
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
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


def repeated(client, path, condition, tag, status, *, method="PUT", omit_second=False):
    # Preserve separate field lines through signing and transmission.
    req = AWSRequest(method, client.meta.endpoint_url + path, data=b"")
    req.headers["Content-Length"] = "0"
    name = f"if-{condition}"
    if method == "PUT":
        req.headers["x-amz-copy-source"] = f"/{bucket}/source"
        name = f"x-amz-copy-source-{name}"
    req.headers.add_header(name, '"old,other"')
    req.headers.add_header(name, tag)
    S3SigV4Auth(client._request_signer._credentials, "s3", "us-east-1").add_auth(req)
    conn = HTTPConnection(urlsplit(req.url).netloc, timeout=5)
    try:
        conn.putrequest(method, path)
        for field, value in req.headers.items():
            if omit_second and field == name and value == tag:
                continue
            conn.putheader(field, value)
        conn.endheaders()
        response = conn.getresponse()
        body = response.read()
        assert response.status == status, (method, response.status, body)
        if method == "GET" and status == 200:
            assert body == b"original"
        if status == 412 and method != "HEAD":
            assert ET.fromstring(body).findtext("Code") == "PreconditionFailed"
    finally:
        conn.close()


def copy_conditions(client):
    source = {"Bucket": bucket, "Key": "source"}
    tag = client.put_object(**source, Body=b"original")["ETag"]
    for method in ("GET", "HEAD"):
        path = f"/{bucket}/source"
        repeated(client, path, "match", tag, 403, method=method, omit_second=True)
        repeated(client, path, "match", tag, 200, method=method)
        repeated(client, path, "match", f"W/{tag}", 412, method=method)
        repeated(client, path, "none-match", f"W/{tag}", 304, method=method)
    dest = {"Bucket": bucket, "Key": "conditional"}
    upload = {"Bucket": bucket, "Key": "conditional-part"}
    upload["UploadId"] = client.create_multipart_upload(**upload)["UploadId"]
    query = urlencode({"partNumber": 1, "uploadId": upload["UploadId"]})
    paths = [f"/{bucket}/conditional", f"/{bucket}/conditional-part?{query}"]
    for path in paths:
        repeated(client, path, "match", tag, 403, omit_second=True)
        repeated(client, path, "match", tag, 200)
    changed = client.put_object(**source, Body=b"replacement")["ETag"]
    for path in paths:
        repeated(client, path, "match", tag, 412)
        repeated(client, path, "none-match", f"W/{changed}", 412)
    assert client.get_object(**dest)["Body"].read() == b"original"
    parts = client.list_parts(**upload)["Parts"]
    assert len(parts) == 1 and parts[0]["ETag"] == tag
    client.abort_multipart_upload(**upload)


owner = "123456789012"
wrong = "999999999999"
past = datetime(2000, 1, 1, tzinfo=UTC)
future = datetime(2100, 1, 1, tzinfo=UTC)
with (
    tempfile.TemporaryDirectory() as data,
    server(data, KOOLER_OWNER_ID=owner) as (s3, _),
):
    s3.create_bucket(Bucket=bucket)
    digest = base64.b64encode(hashlib.md5(b"hello").digest()).decode()
    tag = s3.put_object(
        **obj, Body=b"hello", ContentMD5=digest, ExpectedBucketOwner=owner
    )["ETag"]
    for md5 in ["", "YWJj", "!" * 22 + "==", digest[:-3] + "B==", digest]:
        error = failure(400, s3.put_object, **obj, Body=b"changed", ContentMD5=md5)
        assert error["Error"]["Code"] == (
            "BadDigest" if md5 == digest else "InvalidDigest"
        ), error

    def invalid_date(request, **kwargs):
        request.headers["X-Amz-Date"] = b"20260229T000000Z"

    event = "before-send.s3.PutObject"
    s3.meta.events.register(event, invalid_date)
    try:
        error = failure(403, s3.put_object, **obj, Body=b"changed")
        assert error["Error"]["Code"] == "AccessDenied", error
    finally:
        s3.meta.events.unregister(event, invalid_date)
    for when in (past, future):
        with patch("botocore.auth.get_current_datetime", return_value=when):
            error = failure(403, s3.put_object, **obj, Body=b"changed")
            assert error["Error"]["Code"] == "RequestTimeTooSkewed", error

    link = s3.generate_presigned_url("get_object", Params=obj)
    date = parse_qs(urlsplit(link).query)["X-Amz-Date"][0]
    try:
        urllib.request.urlopen(link.replace(date, "bad-date"), timeout=5)
    except urllib.error.HTTPError as exc:
        assert exc.code == 400
        assert (
            ET.fromstring(exc.read()).findtext("Code")
            == "AuthorizationQueryParametersError"
        )
    else:
        raise AssertionError("accepted malformed presigned date")
    assert s3.get_object(**obj)["Body"].read() == b"hello"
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
    copy_conditions(s3)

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

if "--ha" in sys.argv:
    from benchmark import deployment, ready

    with deployment("kooler:local", True, 4, False) as (clients, _, _):
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        follower = clients[(leader + 1) % 3]
        follower.create_bucket(Bucket=bucket)
        copy_conditions(follower)
        assert (
            clients[leader].get_object(Bucket=bucket, Key="conditional")["Body"].read()
            == b"original"
        )
        print("Repeated signed conditions survived HA forwarding")
