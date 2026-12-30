"""HTTP website origin checks shared with the encrypted HA suite."""

import http.client
import json
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import website_test as settings
from public_access_test import DEFAULTS, expect
from s3 import server

BUCKET = settings.BUCKET
HOST = "pages.example.test"
ENDPOINT = f"{HOST}/{BUCKET}"
OPEN = {**DEFAULTS, "BlockPublicPolicy": False, "RestrictPublicBuckets": False}
HOME = b"<html>Public index</html>"
ERROR = b"Custom error"
ARN = f"arn:aws:s3:::{BUCKET}/"
GRANT = {
    "Effect": "Allow",
    "Principal": "*",
    "Action": "s3:GetObject",
    "Resource": ARN + "*",
}
DENY = {**GRANT, "Effect": "Deny", "Resource": ARN + "private/*"}


def request(client, path="/", status=200, *, method="GET", host=HOST, **headers):
    conn = http.client.HTTPConnection(
        urlsplit(client.meta.endpoint_url).netloc, timeout=10
    )
    try:
        conn.request(method, path, headers={"Host": host, **headers})
        response = conn.getresponse()
        data = response.read()
        assert response.status == status, (path, response.status, data[:100])
        return data, response.headers
    finally:
        conn.close()


def policy(*statements):
    return json.dumps({"Version": "2012-10-17", "Statement": statements})


def block(client, flags):
    client.put_public_access_block(Bucket=BUCKET, PublicAccessBlockConfiguration=flags)


def publish(client):
    request(client, status=403)
    for key, body in [
        ("index.html", HOME),
        ("docs/index.html", b"Docs"),
        ("private/index.html", b"Secret"),
        (settings.SITE["ErrorDocument"]["Key"], ERROR),
    ]:
        client.put_object(
            Bucket=BUCKET,
            Key=key,
            Body=body,
            ContentType="text/html",
            Metadata={"private": "no"},
        )
    document = policy(GRANT, DENY)
    expect(
        403, "AccessDenied", client.put_bucket_policy, Bucket=BUCKET, Policy=document
    )
    block(client, OPEN)
    request(client, status=403)
    client.put_bucket_policy(Bucket=BUCKET, Policy=document)
    assert client.get_bucket_policy(Bucket=BUCKET)["Policy"] == document
    assert client.get_bucket_policy_status(Bucket=BUCKET)["PolicyStatus"]["IsPublic"]
    verify(client)


def retired_operations(client):
    body, _ = request(
        client, "/WriteGetObjectResponse", 501, method="POST", host="s3.example.test"
    )
    assert b"<Code>NotImplemented</Code>" in body
    expect(
        501,
        "NotImplemented",
        client.get_object_torrent,
        Bucket=BUCKET,
        Key="index.html",
    )
    expect(501, "NotImplemented", client.get_bucket_request_payment, Bucket=BUCKET)
    expect(
        501, "NotImplemented", client.get_bucket_accelerate_configuration, Bucket=BUCKET
    )
    expect(
        501,
        "NotImplemented",
        client.put_bucket_request_payment,
        Bucket=BUCKET,
        RequestPaymentConfiguration={"Payer": "Requester"},
    )
    expect(
        501,
        "NotImplemented",
        client.put_bucket_accelerate_configuration,
        Bucket=BUCKET,
        AccelerateConfiguration={"Status": "Enabled"},
    )


def verify(client):
    retired_operations(client)
    body, headers = request(client, "/?versionId=ignored&website&tagging")
    assert body == HOME and headers["Content-Type"] == "text/html"
    assert (
        "x-amz-meta-private" not in headers and "Content-Security-Policy" not in headers
    )
    assert request(client, "/docs/")[0] == b"Docs"
    assert request(client, "/docs", 302)[1]["Location"] == f"//{HOST}/docs/"
    assert request(client, "/private/", 403)[0] == ERROR
    assert (
        request(client, "/old%20%26%20new/a%20b", 301)[1]["Location"]
        == f"//{HOST}/docs/a%20b"
    )
    assert (
        request(client, "/missing", 301)[1]["Location"]
        == "https://example.org/missing.html"
    )
    assert (
        request(client, "/.kooler/ready", 301)[1]["Location"]
        == "https://example.org/missing.html"
    )
    assert request(client, "/", 206, Range="bytes=1-4")[0] == HOME[1:5]
    assert request(client, "/", 304, **{"If-None-Match": headers["ETag"]})[0] == b""
    body, head = request(client, method="HEAD")
    assert not body and int(head["Content-Length"]) == len(HOME)
    assert (
        "sandbox"
        in client.get_object(Bucket=BUCKET, Key="index.html")["ResponseMetadata"][
            "HTTPHeaders"
        ]["content-security-policy"]
    )


def redirect(client):
    assert (
        request(client, "/hello%20world", 301)[1]["Location"]
        == "https://example.org/hello%20world"
    )
    request(client, "/private/", 403)


LOCAL = "/docs/a%20b?rev=2#part"
EXTERNAL = "https://example.org:8443/new?q=a%2Bb#top"
SOURCE = {"Bucket": BUCKET, "Key": "legacy"}
COPY = {"Bucket": BUCKET, "Key": "copy"}
MULTI = {"Bucket": BUCKET, "Key": "multi"}


def begin_redirects(client):
    client.put_object(**SOURCE, Body=b"original", WebsiteRedirectLocation=LOCAL)
    client.copy_object(**COPY, CopySource=SOURCE, WebsiteRedirectLocation=EXTERNAL)
    client.copy_object(Bucket=BUCKET, Key="plain", CopySource=SOURCE)
    upload = client.create_multipart_upload(**MULTI, WebsiteRedirectLocation=EXTERNAL)
    params = dict(**MULTI, UploadId=upload["UploadId"])
    part = client.upload_part_copy(**params, PartNumber=1, CopySource=SOURCE)
    return dict(
        **params,
        MultipartUpload={
            "Parts": [{"PartNumber": 1, "ETag": part["CopyPartResult"]["ETag"]}]
        },
    )


def check_redirects(client, *, complete=True, website=True):
    objects = [(SOURCE, LOCAL), (COPY, EXTERNAL)]
    if complete:
        objects.append((MULTI, EXTERNAL))
    for obj, target in objects:
        head = client.head_object(**obj)
        result = client.get_object(**obj)
        assert (
            head["WebsiteRedirectLocation"]
            == result["WebsiteRedirectLocation"]
            == target
        )
        assert result["Body"].read() == b"original"
        assert "location" not in result["ResponseMetadata"]["HTTPHeaders"]
        if website:
            for method in ("GET", "HEAD"):
                body, headers = request(
                    client, "/" + obj["Key"] + "?ignored=1", 301, method=method
                )
                assert not body and headers["Location"] == target
    assert "WebsiteRedirectLocation" not in client.head_object(
        Bucket=BUCKET, Key="plain"
    )
    if website:
        assert request(client, "/plain")[0] == b"original"


def standalone_redirects(client):
    import requests

    finish = begin_redirects(client)
    client.complete_multipart_upload(**finish)
    client.complete_multipart_upload(**finish)
    check_redirects(client)
    for bad in (
        "relative",
        "//example.org",
        "ftp://example.org",
        "/a b",
        "/" + "x" * 2048,
    ):
        expect(
            400,
            "InvalidRedirectLocation",
            client.put_object,
            **SOURCE,
            Body=b"bad",
            WebsiteRedirectLocation=bad,
        )
    expect(
        400,
        "InvalidRedirectLocation",
        client.copy_object,
        **COPY,
        CopySource=SOURCE,
        WebsiteRedirectLocation="https://",
    )
    expect(
        400,
        "InvalidRedirectLocation",
        client.create_multipart_upload,
        **MULTI,
        WebsiteRedirectLocation="data:,x",
    )
    assert not client.list_multipart_uploads(Bucket=BUCKET).get("Uploads")
    check_redirects(client)
    client.copy_object(**COPY, CopySource=COPY, WebsiteRedirectLocation=LOCAL)
    assert request(client, "/copy", 301)[1]["Location"] == LOCAL
    client.copy_object(**COPY, CopySource=SOURCE, MetadataDirective="REPLACE")
    assert request(client, "/copy")[0] == b"original"
    client.copy_object(
        **COPY,
        CopySource=SOURCE,
        MetadataDirective="REPLACE",
        WebsiteRedirectLocation=EXTERNAL,
    )
    client.put_object(
        Bucket=BUCKET,
        Key="private/redirect",
        Body=b"",
        WebsiteRedirectLocation=EXTERNAL,
    )
    assert "Location" not in request(client, "/private/redirect", 403)[1]
    client.put_object(
        Bucket=BUCKET, Key="alias/index.html", Body=b"", WebsiteRedirectLocation=LOCAL
    )
    assert request(client, "/alias/", 301)[1]["Location"] == LOCAL
    client.put_object(
        Bucket=BUCKET, Key="old & new/page", Body=b"", WebsiteRedirectLocation=EXTERNAL
    )
    assert (
        request(client, "/old%20%26%20new/page", 301)[1]["Location"]
        == f"//{HOST}/docs/page"
    )
    fields = {"x-amz-website-redirect-location": LOCAL}
    form = client.generate_presigned_post(
        BUCKET, "posted", Fields=fields.copy(), Conditions=[fields]
    )
    result = requests.post(
        form["url"], data=form["fields"], files={"file": ("file", b"post")}, timeout=5
    )
    assert result.status_code == 204
    assert request(client, "/posted", 301)[1]["Location"] == LOCAL
    client.put_bucket_versioning(
        Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
    )
    obj = {"Bucket": BUCKET, "Key": "versioned"}
    old = client.put_object(**obj, Body=b"v1", WebsiteRedirectLocation=LOCAL)
    client.put_object(**obj, Body=b"v2")
    assert request(client, "/versioned")[0] == b"v2"
    assert (
        client.head_object(**obj, VersionId=old["VersionId"])["WebsiteRedirectLocation"]
        == LOCAL
    )
    print(
        "Signed redirects: PUT, COPY, presigned POST, multipart replay, policy, versions and routing passed"
    )


def standalone():
    with tempfile.TemporaryDirectory() as data:
        with server(data) as (client, _):
            settings.start(client)
            request(client, status=403)
            block(client, OPEN)
            expect(
                400,
                "MalformedPolicy",
                client.put_bucket_policy,
                Bucket=BUCKET,
                Policy=policy(GRANT),
            )
            block(client, DEFAULTS)
        with server(data, KOOLER_WEBSITE=ENDPOINT) as (client, _):
            publish(client)
            marker = Path(data) / BUCKET / ".request-payment"
            marker.write_text("Requester")
            request(client, status=403)
            request(client, "/index.html", 403, method="HEAD")
            request(client, "/docs", 403, **{"x-amz-request-payer": "requester"})
            assert (
                client.get_object(Bucket=BUCKET, Key="index.html")["Body"].read()
                == HOME
            )
            marker.unlink()
            verify(client)
            standalone_redirects(client)
            for method in ["PUT", "POST", "DELETE", "OPTIONS"]:
                request(client, "/index.html", 405, method=method)
            for action in (
                "s3:*",
                "s3:PutObject",
                "s3:GetObjectVersion",
                "s3:ListBucket",
            ):
                expect(
                    400,
                    "MalformedPolicy",
                    client.put_bucket_policy,
                    Bucket=BUCKET,
                    Policy=policy({**GRANT, "Action": action}),
                )
            request(client, "/website-settings/index.html", 403, host="storage.test")
            request(client, "/", 400, host=HOST + ".")
            for flag in ("RestrictPublicBuckets", "BlockPublicPolicy"):
                block(client, {**OPEN, flag: True})
                request(client, status=403)
            client.delete_public_access_block(Bucket=BUCKET)
            request(client, status=403)
            block(client, OPEN)
            settings.configure(
                client,
                {**settings.INDEX, "ErrorDocument": settings.SITE["ErrorDocument"]},
            )
            assert request(client, "/missing", 404)[0] == ERROR
            assert request(client, "/missing", 404, method="HEAD")[0] == b""
            client.put_bucket_policy(
                Bucket=BUCKET, Policy=policy({**GRANT, "Resource": ARN + "index.html"})
            )
            assert request(client, "/private/", 403)[0] == b""
            assert request(client, "/")[0] == HOME
            client.put_bucket_policy(
                Bucket=BUCKET,
                Policy=policy(
                    {**GRANT, "Condition": {"Bool": {"aws:SecureTransport": "true"}}}
                ),
            )
            request(client, status=403, **{"X-Forwarded-Proto": "https"})
            client.put_bucket_policy(Bucket=BUCKET, Policy=policy(GRANT, DENY))
            settings.configure(client, settings.REDIRECT)
            redirect(client)
        with server(data, KOOLER_WEBSITE=ENDPOINT) as (client, _):
            redirect(client)
            check_redirects(client, website=False)
            assert (
                request(client, "/legacy", 301)[1]["Location"]
                == "https://example.org/legacy"
            )
            client.delete_bucket_policy(Bucket=BUCKET)
            request(client, status=403)
            client.put_bucket_policy(Bucket=BUCKET, Policy=policy(GRANT, DENY))
            settings.remove(client)
            request(client, status=403)
            settings.configure(client)
        with server(data) as (client, _):
            request(client, status=403)
            settings.check(client)
    print(
        "Website opt-in, host isolation, streaming, index, error, redirects, policy and revocation passed"
    )


if __name__ == "__main__":
    standalone()
