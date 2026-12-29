"""Signed S3 website configuration tests shared with the HA suite."""

import tempfile

from public_access_test import expect
from s3 import server

BUCKET = "website-settings"
REDIRECT = {"RedirectAllRequestsTo": {"HostName": "example.org", "Protocol": "https"}}
INDEX = {"IndexDocument": {"Suffix": "index.html"}}
RULE = {
    "Condition": {"KeyPrefixEquals": "old & new/"},
    "Redirect": {"ReplaceKeyPrefixWith": "docs/", "HttpRedirectCode": "301"},
}
SITE = {
    **INDEX,
    "ErrorDocument": {"Key": "errors/é & <404>.html"},
    "RoutingRules": [
        RULE,
        {
            "Condition": {"HttpErrorCodeReturnedEquals": "404"},
            "Redirect": {
                "HostName": "example.org",
                "Protocol": "https",
                "ReplaceKeyWith": "missing.html",
            },
        },
    ],
}


def check(client, config=SITE):
    result = client.get_bucket_website(Bucket=BUCKET)
    result.pop("ResponseMetadata")
    assert result == config, result


def configure(client, config=SITE):
    response = client.put_bucket_website(Bucket=BUCKET, WebsiteConfiguration=config)
    assert response["ResponseMetadata"]["HTTPStatusCode"] == 200
    check(client, config)


def absent(client):
    expect(404, "NoSuchWebsiteConfiguration", client.get_bucket_website, Bucket=BUCKET)


def start(client):
    client.create_bucket(Bucket=BUCKET)
    absent(client)
    configure(client)


def remove(client):
    result = client.delete_bucket_website(Bucket=BUCKET)
    assert result["ResponseMetadata"]["HTTPStatusCode"] == 204
    absent(client)


def standalone():
    with tempfile.TemporaryDirectory() as data:
        with server(data) as (client, _):
            for call, kwargs in [
                (client.get_bucket_website, {}),
                (client.delete_bucket_website, {}),
                (client.put_bucket_website, {"WebsiteConfiguration": SITE}),
            ]:
                expect(404, "NoSuchBucket", call, Bucket=BUCKET, **kwargs)
            start(client)
            for call, kwargs in [
                (client.get_bucket_website, {}),
                (client.delete_bucket_website, {}),
                (client.put_bucket_website, {"WebsiteConfiguration": REDIRECT}),
            ]:
                expect(
                    403,
                    "AccessDenied",
                    call,
                    Bucket=BUCKET,
                    ExpectedBucketOwner="wrong",
                    **kwargs,
                )
            invalid = [
                {},
                {**REDIRECT, **INDEX},
                {"IndexDocument": {"Suffix": "a/b"}},
                {"ErrorDocument": {"Key": "404.html"}},
                {"RedirectAllRequestsTo": {"HostName": "https://example.org"}},
                {
                    "RedirectAllRequestsTo": {
                        "HostName": "example.org",
                        "Protocol": "ftp",
                    }
                },
                {**INDEX, "RoutingRules": [RULE] * 51},
            ]
            for redirect in [
                {},
                {"ReplaceKeyWith": "a", "ReplaceKeyPrefixWith": "b"},
                {"HttpRedirectCode": "200"},
            ]:
                invalid.append({**INDEX, "RoutingRules": [{"Redirect": redirect}]})
            for config in invalid:
                expect(
                    400,
                    "MalformedXML",
                    client.put_bucket_website,
                    Bucket=BUCKET,
                    WebsiteConfiguration=config,
                )
            check(client)
            assert client.list_objects_v2(Bucket=BUCKET)["KeyCount"] == 0
            assert all(
                client.get_public_access_block(Bucket=BUCKET)[
                    "PublicAccessBlockConfiguration"
                ].values()
            )
        with server(data) as (client, _):
            check(client)
            configure(client, {**INDEX, "RoutingRules": [RULE] * 50})
            configure(client, REDIRECT)
            expect(404, "NoSuchKey", client.get_object, Bucket=BUCKET, Key="missing")
            remove(client)
            remove(client)
            configure(client, INDEX)
            client.delete_bucket(Bucket=BUCKET)
            client.create_bucket(Bucket=BUCKET)
            absent(client)
    print(
        "Signed website configuration, ordered routing, validation, restart and bucket recreation passed"
    )


if __name__ == "__main__":
    standalone()
