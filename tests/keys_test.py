"""Signed key administration through the same endpoint as the console."""

import hashlib
import json
import os
import subprocess
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import boto3
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from public_access_test import expect
from s3 import server


def command(client, *args, status=200):
    body = json.dumps(args).encode() if args else b""
    url = client.meta.endpoint_url + "/.kooler/keys"
    method = "POST" if args else "GET"
    req = AWSRequest(method, url, data=body)
    S3SigV4Auth(client._request_signer._credentials, "s3", "us-east-1").add_auth(req)
    assert req.headers["X-Amz-Content-SHA256"] == hashlib.sha256(body).hexdigest()
    try:
        with urlopen(
            Request(url, body, dict(req.headers), method=method), timeout=15
        ) as response:
            assert status == response.status
            assert response.headers["Cache-Control"] == "no-store"
            return json.load(response)
    except HTTPError as error:
        if error.code != status:
            raise


def scoped(client, key):
    return boto3.client(
        "s3",
        endpoint_url=client.meta.endpoint_url,
        region_name="us-east-1",
        config=Config(signature_version="s3v4"),
        aws_access_key_id=key["access"],
        aws_secret_access_key=key["secret"],
    )


def standalone():
    with tempfile.TemporaryDirectory() as data:

        def cli(*args):
            return json.loads(
                subprocess.check_output(
                    ["./kooler", *args],
                    env=dict(os.environ, KOOLER_DATA=data, KOOLER_ACCESS_KEY="local"),
                )
            )

        with server(data) as (admin, _):
            for name in ["alpha", "bravo", "charlie"]:
                admin.create_bucket(Bucket=name)
            key = cli("user-add", "viewer", "alpha,charlie", "read")
            reader = scoped(admin, key)
            writer = scoped(admin, command(admin, "user-add", "writer", "*", "write"))
            admin.create_bucket(Bucket="future")
            target = {"Bucket": "alpha", "Key": "hello"}
            writer.put_object(**target, Body=b"test")
            writer.put_object(Bucket="future", Key="hello", Body=b"test")
            assert reader.get_object(**target)["Body"].read() == b"test"
            page = reader.list_buckets(MaxBuckets=1)
            assert [b["Name"] for b in page["Buckets"]] == ["alpha"]
            page = reader.list_buckets(ContinuationToken=page["ContinuationToken"])
            assert [b["Name"] for b in page["Buckets"]] == ["charlie"]
            expect(403, "AccessDenied", reader.put_object, **target, Body=b"bad")
            expect(403, "AccessDenied", reader.delete_object, **target)
            expect(403, "AccessDenied", reader.list_objects_v2, Bucket="bravo")
            expect(403, "AccessDenied", writer.delete_bucket, Bucket="bravo")
            for client in [reader, writer]:
                command(client, status=403)
                command(client, "user-add", "evil", "*", "write", status=403)
            for args in [
                ("user-add", "local", "*", "read"),
                ("user-add", "viewer", "*", "write"),
                ("user-add", "bad", "alpha,*", "read"),
                ("user-add", "Condition", "*", "read"),
                ("user-set", "viewer", "alpha", "admin"),
            ]:
                command(admin, *args, status=400)
            assert command(admin) == cli("user-list")
            assert all(
                set(k) == {"access", "expires", "Statement"} for k in command(admin)
            )
            command(admin, "user-set", "viewer", "bravo", "write")
            expect(403, "AccessDenied", reader.get_object, **target)
            reader.put_object(Bucket="bravo", Key="hello", Body=b"ok")
            cli("user-set", "writer", "*", "read")
            expect(403, "AccessDenied", writer.delete_object, **target)
        with server(data) as (admin, _):
            reader = scoped(admin, key)
            reader.delete_object(Bucket="bravo", Key="hello")
            command(admin, "user-remove", "viewer")
            expect(403, "SignatureDoesNotMatch", reader.list_buckets)
            assert [k["access"] for k in cli("user-list")] == ["writer"]
    print(
        "Scoped keys: CLI, signed administration, filtered pagination, read/write, restart and revocation passed"
    )


if __name__ == "__main__":
    standalone()
