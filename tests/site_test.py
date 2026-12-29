"""HTTP website origin checks shared with the encrypted HA suite."""

import http.client
import json
import tempfile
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


def verify(client):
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
