"""Run with `uv run --with boto3 python tests/s3.py` after building ./kooler."""

import io
import os
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from unittest.mock import patch

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


def denied(call, code="AccessDenied"):
    try:
        call()
    except ClientError as error:
        assert error.response["Error"]["Code"] == code, error
    else:
        raise AssertionError(f"expected {code}")


def tls_settings(root):
    cert = str(root / "cert.pem")
    key = str(root / "key.pem")
    subprocess.run(
        [
            "openssl",
            "req",
            "-new",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-x509",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=test.invalid",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            key,
            "-out",
            cert,
        ],
        check=True,
    )
    return {"KOOLER_TLS_CERT": cert, "KOOLER_TLS_KEY": key}


@contextmanager
def server(directory, *, processes=None, **extra):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(
        os.environ,
        KOOLER_DATA=directory,
        KOOLER_PORT=str(port),
        KOOLER_DOMAIN="storage.test",
        KOOLER_CORS_ORIGIN="https://app.test",
        KOOLER_ACCESS_KEY="local",
        KOOLER_SECRET_KEY="test-secret",
    )
    env.update(extra)
    proc = subprocess.Popen(["./kooler"], env=env)
    if processes is not None:
        processes.append(proc)
    try:
        for _ in range(100):
            if proc.poll() is not None:
                raise RuntimeError("server exited")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.02)
        tls = extra.get("KOOLER_TLS_CERT")
        url = f"{'https' if tls else 'http'}://127.0.0.1:{port}"
        client = boto3.client(
            "s3",
            endpoint_url=url,
            verify=tls or True,
            region_name="us-east-1",
            aws_access_key_id="local",
            aws_secret_access_key="test-secret",
            config=Config(
                signature_version="s3v4",
                retries={"max_attempts": 0},
                s3={"addressing_style": "path"},
            ),
        )
        yield client, url
    finally:
        proc.terminate()
        proc.wait(timeout=5)


bucket = "kooler-test"
key = "folder/α + &.bin"
obj = {"Bucket": bucket, "Key": key}
body = b"\x00hello\xff"


def integration(data):
    with server(data) as (s3, endpoint):
        s3.create_bucket(Bucket=bucket)
        s3.head_bucket(Bucket=bucket)
        virtual = boto3.client(
            "s3",
            endpoint_url=endpoint.replace("127.0.0.1", "storage.test"),
            aws_access_key_id="local",
            aws_secret_access_key="test-secret",
            region_name="us-east-1",
            config=Config(
                signature_version="s3v4", proxies={}, s3={"addressing_style": "virtual"}
            ),
        )
        resolve = socket.getaddrinfo
        with patch(
            "socket.getaddrinfo", lambda host, *a, **kw: resolve("127.0.0.1", *a, **kw)
        ):
            virtual.head_bucket(Bucket=bucket)
        assert s3.list_buckets()["Buckets"][0]["Name"] == bucket
        written = s3.put_object(
            **obj, Body=body, ContentType="image/png", Metadata={"test": "yes"}
        )
        assert s3.head_object(**obj)["Metadata"] == {"test": "yes"}
        s3.copy_object(Bucket=bucket, Key="copy", CopySource=obj)
        copied = s3.get_object(Bucket=bucket, Key="copy")
        assert copied["Metadata"] == {"test": "yes"} and copied["Body"].read() == body
        s3.delete_object(Bucket=bucket, Key="copy")
        try:
            s3.get_object(**obj, IfNoneMatch=written["ETag"])
            raise AssertionError("expected 304")
        except ClientError as error:
            assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 304
        assert s3.head_object(**obj)["ContentLength"] == len(body)
        assert s3.get_object(**obj, Range="bytes=1-5")["Body"].read() == b"hello"
        assert s3.list_objects_v2(Bucket=bucket)["Contents"][0]["Key"] == key
        assert s3.list_objects_v2(Bucket=bucket, Delimiter="/")["CommonPrefixes"] == [
            {"Prefix": "folder/"}
        ]
        try:
            s3.delete_bucket(Bucket=bucket)
            raise AssertionError("deleted nonempty bucket")
        except ClientError as error:
            assert error.response["Error"]["Code"] == "BucketNotEmpty"
        link = s3.generate_presigned_url("get_object", Params=obj)
        assert urllib.request.urlopen(link).read() == body
        download = s3.generate_presigned_url(
            "get_object", Params=dict(**obj, ResponseContentDisposition="attachment")
        )
        with urllib.request.urlopen(
            urllib.request.Request(download, headers={"Origin": "https://app.test"})
        ) as response:
            assert response.headers["Access-Control-Allow-Origin"] == "https://app.test"
            assert response.headers["Content-Disposition"] == "attachment"
        with urllib.request.urlopen(
            urllib.request.Request(
                link,
                method="OPTIONS",
                headers={
                    "Origin": "https://app.test",
                    "Access-Control-Request-Method": "PUT",
                },
            )
        ) as response:
            assert "PUT" in response.headers["Access-Control-Allow-Methods"]
        for bad in [link + "0", endpoint, link.replace("folder", "other")]:
            try:
                urllib.request.urlopen(bad)
                raise AssertionError("unauthorized access")
            except urllib.error.HTTPError as error:
                assert error.code == 403
        put = s3.generate_presigned_url("put_object", Params=obj)
        try:
            urllib.request.urlopen(
                urllib.request.Request(
                    put,
                    method="PUT",
                    data=b"",
                    headers={"x-amz-copy-source": "/kooler-test/other"},
                )
            )
            raise AssertionError("accepted unsigned copy header")
        except urllib.error.HTTPError as error:
            assert error.code == 403
        urllib.request.urlopen(
            urllib.request.Request(put, data=body, method="PUT")
        ).close()
        upload = dict(**obj, UploadId=s3.create_multipart_upload(**obj)["UploadId"])
        assert (
            s3.list_multipart_uploads(Bucket=bucket)["Uploads"][0]["UploadId"]
            == upload["UploadId"]
        )
        chunk = b"x" * (5 * 1024 * 1024)
        part = s3.upload_part(**upload, PartNumber=1, Body=chunk)
        assert s3.get_object(**obj)["Body"].read() == body

        def aws(*args):
            return subprocess.run(
                ["aws", "--endpoint-url", endpoint, "s3", *args],
                env=dict(
                    os.environ,
                    AWS_ACCESS_KEY_ID="local",
                    AWS_SECRET_ACCESS_KEY="test-secret",
                    AWS_DEFAULT_REGION="us-east-1",
                    AWS_PAGER="",
                ),
                check=True,
                stdout=subprocess.PIPE,
                text=True,
            ).stdout.strip()

        aws("ls", f"s3://{bucket}/", "--recursive")
        with tempfile.NamedTemporaryFile() as file:
            file.write(chunk * 2)
            file.flush()
            aws("cp", file.name, f"s3://{bucket}/cli", "--only-show-errors")
            assert s3.get_object(Bucket=bucket, Key="cli")["Body"].read() == chunk * 2
            assert (
                urllib.request.urlopen(aws("presign", f"s3://{bucket}/cli")).read()
                == chunk * 2
            )
            aws("rm", f"s3://{bucket}/cli", "--only-show-errors")
    with server(data) as (s3, endpoint):
        assert s3.get_object(**obj)["Body"].read() == body
        assert s3.list_parts(**upload)["Parts"][0]["ETag"] == part["ETag"]
        url = s3.generate_presigned_url(
            "upload_part", Params=dict(**upload, PartNumber=2)
        )
        with urllib.request.urlopen(
            urllib.request.Request(url, data=body, method="PUT")
        ) as response:
            tag = response.headers["ETag"]
        parts = [
            {"PartNumber": 1, "ETag": part["ETag"]},
            {"PartNumber": 2, "ETag": tag},
        ]
        try:
            s3.complete_multipart_upload(
                **upload, MultipartUpload={"Parts": parts[::-1]}
            )
            raise AssertionError("accepted unordered parts")
        except ClientError as error:
            assert error.response["Error"]["Code"] == "InvalidPartOrder"
        result = s3.complete_multipart_upload(
            **upload, MultipartUpload={"Parts": parts}
        )
        assert result["ETag"].endswith('-2"')
        assert s3.get_object(**obj)["Body"].read() == chunk + body
        abort = s3.create_multipart_upload(**obj)
        s3.abort_multipart_upload(**obj, UploadId=abort["UploadId"])
        assert not s3.list_multipart_uploads(Bucket=bucket).get("Uploads")
        s3.upload_fileobj(io.BytesIO(chunk * 2), bucket, "managed")
        assert s3.get_object(Bucket=bucket, Key="managed")["Body"].read() == chunk * 2
        pages = list(
            s3.get_paginator("list_objects_v2").paginate(
                Bucket=bucket, PaginationConfig={"PageSize": 1}
            )
        )
        assert [p["Contents"][0]["Key"] for p in pages] == [key, "managed"]
        s3.delete_objects(
            Bucket=bucket, Delete={"Objects": [{"Key": key}, {"Key": "managed"}]}
        )
        s3.delete_object(**obj)
        s3.delete_bucket(Bucket=bucket)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as data:
        integration(data)
    print("S3 integration passed")
