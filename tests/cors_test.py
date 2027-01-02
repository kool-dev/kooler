"""Browser-style requests against private buckets, also used in the HA tests."""

import tempfile
import urllib.error
import urllib.request

from botocore.exceptions import ClientError
from s3 import bucket, obj, server

ORIGIN = "https://files.example.org"
RULES = [
    {
        "ID": "upload",
        "AllowedOrigins": ["https://*.example.org"],
        "AllowedMethods": ["PUT", "HEAD"],
        "AllowedHeaders": ["Content-Type", "X-Amz-*"],
        "ExposeHeaders": ["ETag", "x-amz-request-id"],
        "MaxAgeSeconds": 120,
    },
    {
        "ID": "download",
        "AllowedOrigins": ["*"],
        "AllowedMethods": ["GET"],
        "ExposeHeaders": ["ETag"],
    },
]


def request(url, method, status, headers, data=None):
    req = urllib.request.Request(url, method=method, headers=headers, data=data)
    try:
        response = urllib.request.urlopen(req, timeout=10)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        body = response.read()
        assert response.status == status, (response.status, body)
        return response.headers, body


def preflight(client, name, status=200):
    url = f"{client.meta.endpoint_url}/{name}/private"
    headers, _ = request(
        url,
        "OPTIONS",
        status,
        {
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "PUT",
            "Access-Control-Request-Headers": "Content-Type, X-AMZ-Meta-Test",
        },
    )
    if status != 200:
        assert "Access-Control-Allow-Origin" not in headers
        return
    assert headers["Access-Control-Allow-Origin"] == ORIGIN
    assert headers["Access-Control-Allow-Credentials"] == "true"
    assert headers["Access-Control-Allow-Methods"] == "PUT, HEAD"
    assert headers["Access-Control-Allow-Headers"] == "content-type, x-amz-meta-test"
    assert headers["Access-Control-Max-Age"] == "120"
    assert "Access-Control-Request-Method" in headers["Vary"]


def missing(client, name):
    try:
        client.get_bucket_cors(Bucket=name)
        raise AssertionError("unexpected CORS configuration")
    except ClientError as exc:
        assert exc.response["Error"]["Code"] == "NoSuchCORSConfiguration"


def standalone():
    with tempfile.TemporaryDirectory() as data:
        with server(data) as (client, endpoint):
            client.create_bucket(Bucket=bucket)
            client.create_bucket(Bucket="other-bucket")
            missing(client, bucket)
            preflight(client, bucket, 403)
            first = {
                **RULES[0],
                "MaxAgeSeconds": 15,
                "AllowedHeaders": ["content-type"],
            }
            client.put_bucket_cors(
                Bucket=bucket, CORSConfiguration={"CORSRules": [first, *RULES]}
            )
            preflight(client, bucket)
            headers, _ = request(
                f"{endpoint}/private",
                "OPTIONS",
                200,
                {
                    "Host": f"{bucket}.storage.test",
                    "Origin": ORIGIN,
                    "Access-Control-Request-Method": "PUT",
                    "Access-Control-Request-Headers": "Content-Type",
                },
            )
            assert headers["Access-Control-Max-Age"] == "15"
            limit = [{**RULES[1], "ID": str(i)} for i in range(100)]
            client.put_bucket_cors(
                Bucket=bucket, CORSConfiguration={"CORSRules": limit}
            )
            assert client.get_bucket_cors(Bucket=bucket)["CORSRules"] == limit
            client.put_bucket_cors(
                Bucket=bucket, CORSConfiguration={"CORSRules": RULES}
            )
            preflight(client, bucket)
            preflight(client, "other-bucket", 403)
            invalid_rules = [
                [{**RULES[0], **invalid}]
                for invalid in [
                    {"AllowedMethods": ["PATCH"]},
                    {"AllowedOrigins": ["*.*"]},
                    {"AllowedHeaders": ["x-amz-**"]},
                    {"ExposeHeaders": ["ETag\nBad"]},
                    {"MaxAgeSeconds": -1},
                    {"AllowedOrigins": ["a" * 65536]},
                ]
            ]
            for rules in [*invalid_rules, [*limit, RULES[0]]]:
                try:
                    client.put_bucket_cors(
                        Bucket=bucket,
                        CORSConfiguration={"CORSRules": rules},
                    )
                    raise AssertionError("invalid configuration accepted")
                except ClientError as exc:
                    assert exc.response["Error"]["Code"] == "MalformedXML"
            assert client.get_bucket_cors(Bucket=bucket)["CORSRules"] == RULES
            plain = f"{endpoint}/{bucket}/private"
            request(plain, "GET", 403, {"Origin": ORIGIN})
            request(plain, "OPTIONS", 400, {"Origin": ORIGIN})
            put = client.generate_presigned_url("put_object", Params=obj)
            request(
                put + "&x-amz-checksum-sha256=AAAA",
                "OPTIONS",
                200,
                {"Origin": ORIGIN, "Access-Control-Request-Method": "PUT"},
            )
            for origin, method, names in [
                ("https://app.test", "PUT", "content-type"),
                (ORIGIN + ".evil", "PUT", "content-type"),
                (ORIGIN, "DELETE", "content-type"),
                (ORIGIN, "PUT", "content-type, x-other"),
                (ORIGIN, "GET", "x-amz-meta-test"),
            ]:
                headers, _ = request(
                    put,
                    "OPTIONS",
                    403,
                    {
                        "Origin": origin,
                        "Access-Control-Request-Method": method,
                        "Access-Control-Request-Headers": names,
                    },
                )
                assert "Access-Control-Allow-Origin" not in headers
            headers, _ = request(put, "PUT", 200, {"Origin": ORIGIN}, b"private")
            assert headers["Access-Control-Expose-Headers"] == "ETag, x-amz-request-id"
            assert headers["Access-Control-Allow-Origin"] == ORIGIN
            get = client.generate_presigned_url("get_object", Params=obj)
            bad = get.replace("X-Amz-Signature=", "X-Amz-Signature=abcd")
            headers, body = request(bad, "GET", 403, {"Origin": ORIGIN})
            assert b"SignatureDoesNotMatch" in body
            assert headers["Access-Control-Allow-Origin"] == "*"
            assert "Origin" in headers["Vary"]
            bad_put = put.replace("X-Amz-Signature=", "X-Amz-Signature=abcd")
            headers, _ = request(bad_put, "PUT", 403, {"Origin": ORIGIN}, b"")
            assert headers["Access-Control-Allow-Origin"] == ORIGIN
            headers, _ = request(
                bad_put, "PUT", 403, {"Origin": "https://other.test"}, b""
            )
            assert "Access-Control-Allow-Origin" not in headers
            options, _ = request(
                get,
                "OPTIONS",
                200,
                {"Origin": ORIGIN, "Access-Control-Request-Method": "GET"},
            )
            assert options["Access-Control-Allow-Origin"] == "*"
            assert options["Access-Control-Allow-Methods"] == "GET"
            headers, body = request(get, "GET", 200, {"Origin": ORIGIN})
            assert body == b"private" and headers["Access-Control-Allow-Origin"] == "*"
            assert "Access-Control-Allow-Credentials" not in headers
            assert "Access-Control-Allow-Origin" not in request(get, "GET", 200, {})[0]
            head = client.generate_presigned_url("head_object", Params=obj)
            assert (
                "Access-Control-Allow-Origin"
                not in request(head, "HEAD", 200, {"Origin": "https://app.test"})[0]
            )
        with server(data) as (client, _):
            assert client.get_bucket_cors(Bucket=bucket)["CORSRules"] == RULES
            preflight(client, bucket)
            client.delete_bucket_cors(Bucket=bucket)
            client.delete_bucket_cors(Bucket=bucket)
            missing(client, bucket)
            preflight(client, bucket, 403)
            get = client.generate_presigned_url("get_object", Params=obj)
            assert (
                request(get, "GET", 200, {"Origin": "https://app.test"})[0][
                    "Access-Control-Allow-Origin"
                ]
                == "https://app.test"
            )
            client.put_bucket_cors(
                Bucket="other-bucket", CORSConfiguration={"CORSRules": RULES}
            )
            client.delete_bucket(Bucket="other-bucket")
            client.create_bucket(Bucket="other-bucket")
            missing(client, "other-bucket")
    print(
        "Bucket CORS: rules, signed transfers, isolation, restart and fallback passed"
    )


if __name__ == "__main__":
    standalone()
