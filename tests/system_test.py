"""Exercise storage invariants and failure cases against real local processes."""

import base64
import hashlib
import http.client
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

from botocore.exceptions import ClientError
from s3 import denied as failure
from s3 import server

bucket = "system-test"
obj = {"Bucket": bucket, "Key": "streamed"}


def replicate(source, target, *options):
    env = os.environ.copy()
    for role, url in [("SOURCE", source), ("TARGET", target)]:
        env.update(
            {
                f"KOOLER_{role}_URL": url,
                f"KOOLER_{role}_ACCESS_KEY": "local",
                f"KOOLER_{role}_SECRET_KEY": "test-secret",
            }
        )
    return subprocess.check_output(
        [sys.executable, "tools/replicate.py", bucket, *options], env=env, text=True
    )


def race(n):
    try:
        client.put_object(
            Bucket=bucket, Key="race", Body=str(n).encode(), IfNoneMatch="*"
        )
        return True
    except ClientError as error:
        assert error.response["Error"]["Code"] == "PreconditionFailed"
        return False


def read_hash(response):
    digest = hashlib.sha256()
    for block in response["Body"].iter_chunks(262144):
        digest.update(block)
    return digest.digest()


with (
    tempfile.TemporaryDirectory() as primary,
    tempfile.TemporaryDirectory() as secondary,
):
    staging = Path(primary, ".staging")
    staging.mkdir()
    orphan = staging / "0.partial"
    orphan.write_bytes(b"orphan")
    processes = []
    with server(primary, processes=processes, KOOLER_METRICS_TOKEN="test-token") as (
        client,
        url,
    ):
        assert not orphan.exists()
        parsed = urllib.parse.urlsplit(url)
        env = dict(os.environ, KOOLER_DATA=primary, KOOLER_PORT=str(parsed.port))
        subprocess.run(["./kooler", "health"], env=env, check=True)
        client.create_bucket(Bucket=bucket)
        with ThreadPoolExecutor(max_workers=12) as pool:
            assert sum(pool.map(race, range(24))) == 1
        client.delete_object(Bucket=bucket, Key="race")
        client.put_object(**obj, Body=b"original")
        link = urllib.parse.urlsplit(
            client.generate_presigned_url("put_object", Params=obj)
        )
        path = f"{link.path}?{link.query}"
        with socket.create_connection((parsed.hostname, parsed.port)) as slow:
            slow.sendall(
                f"PUT {path} HTTP/1.1\r\nHost: {link.netloc}\r\nContent-Length: 9999999\r\nExpect: 100-continue\r\n\r\n".encode()
            )
            assert b"100 Continue" in slow.recv(256)
            slow.sendall(b"unfinished")
            assert client.get_object(**obj)["Body"].read() == b"original"
        assert client.get_object(**obj)["Body"].read() == b"original"
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=10)
        conn.request("PUT", path, body=iter([b"chunk", b"ed"]), encode_chunked=True)
        assert conn.getresponse().status == 200
        conn.close()
        assert client.get_object(**obj)["Body"].read() == b"chunked"
        failure(
            lambda: client.put_object(**obj, Body=b"x", ChecksumSHA256="AAAA"),
            "BadDigest",
        )
        assert client.get_object(**obj)["Body"].read() == b"chunked"
        block = bytes(range(256)) * 32768
        body = block * 3
        digest = hashlib.sha256(body).digest()
        client.put_object(
            **obj,
            Body=body,
            Metadata={"sample": "yes"},
            ChecksumSHA256=base64.b64encode(digest).decode(),
        )
        snapshot = client.get_object(**obj)
        client.put_object(**obj, Body=b"overwritten")
        assert read_hash(snapshot) == digest
        client.put_object(**obj, Body=body, Metadata={"sample": "yes"})
        with server(secondary) as (target, target_url):
            assert "copied=1" in replicate(url, target_url)
            assert read_hash(target.get_object(**obj)) == digest
            assert target.head_object(**obj)["Metadata"]["sample"] == "yes"
            assert "copied=0" in replicate(url, target_url)
        client.put_object(**obj, Body=b"changed while replica offline")
        with server(secondary) as (target, target_url):
            assert "copied=1" in replicate(url, target_url)
            assert (
                target.get_object(**obj)["Body"].read()
                == b"changed while replica offline"
            )
            client.delete_object(**obj)
            assert "deleted=0" in replicate(url, target_url)
            assert "deleted=1" in replicate(url, target_url, "--mirror")
        # 136 MiB, beyond the previous multipart limit. Exercise UploadPartCopy
        # and ensure a single range crossing two parts is served correctly.
        source = {"Bucket": bucket, "Key": "source"}
        client.put_object(**source, Body=block)
        upload = dict(**obj, UploadId=client.create_multipart_upload(**obj)["UploadId"])
        other = client.create_multipart_upload(**source)
        uploads = client.get_paginator("list_multipart_uploads").paginate(
            Bucket=bucket, PaginationConfig={"PageSize": 1}
        )
        assert [p["Uploads"][0]["Key"] for p in uploads] == ["source", "streamed"]
        client.abort_multipart_upload(**source, UploadId=other["UploadId"])
        prefix = "pending +%/"
        pending = [
            {
                "Key": prefix + suffix,
                "UploadId": client.create_multipart_upload(
                    Bucket=bucket, Key=prefix + suffix
                )["UploadId"],
            }
            for suffix in ("a/1", "a/2", "b", "b", "b", "c/1")
        ]
        pages = client.get_paginator("list_multipart_uploads").paginate(
            Bucket=bucket,
            Prefix=prefix,
            Delimiter="/",
            PaginationConfig={"PageSize": 1},
        )
        seen = []
        for page in pages:
            if "CommonPrefixes" in page:
                seen.append(page["CommonPrefixes"][0]["Prefix"])
            else:
                row = page["Uploads"][0]
                seen.append(row["UploadId"])
                client.abort_multipart_upload(
                    Bucket=bucket, Key=row["Key"], UploadId=row["UploadId"]
                )
        assert seen == [
            prefix + "a/",
            *(p["UploadId"] for p in pending[2:5]),
            prefix + "c/",
        ]
        for item in pending[:2] + pending[5:]:
            client.abort_multipart_upload(Bucket=bucket, **item)
        parts = []
        expected = hashlib.sha256()
        for n in range(1, 18):
            result = client.upload_part_copy(
                **upload,
                PartNumber=n,
                CopySource=source,
                CopySourceRange=f"bytes=0-{len(block) - 1}",
            )
            parts.append({"PartNumber": n, "ETag": result["CopyPartResult"]["ETag"]})
            expected.update(block)
        pages = client.get_paginator("list_parts").paginate(
            **upload, PaginationConfig={"PageSize": 8}
        )
        assert [len(p["Parts"]) for p in pages] == [8, 8, 1]
        client.complete_multipart_upload(**upload, MultipartUpload={"Parts": parts})
        assert read_hash(client.get_object(**obj)) == expected.digest()
        boundary = client.get_object(
            **obj, Range=f"bytes={len(block) - 3}-{len(block) + 2}"
        )
        assert boundary["Body"].read() == block[-3:] + block[:3]
        response = client.delete_objects(
            Bucket=bucket, Delete={"Objects": [{"Key": "missing"}], "Quiet": True}
        )
        assert not response.get("Deleted")
        request = urllib.request.Request(
            url + "/.kooler/metrics", headers={"Authorization": "Bearer test-token"}
        )
        text = urllib.request.urlopen(request).read()
        assert b"kooler_http_5xx_total 0\n" in text

        # Hold seven workers in separate PUTs. The eighth must see every
        # accepted connection in the shared mapping, including its own.
        def connections(body):
            return int(body.split(b"\nkooler_connections_total ")[1].splitlines()[0])

        link = urllib.parse.urlsplit(
            client.generate_presigned_url("put_object", Params=obj)
        )
        with ExitStack() as stack:
            for _ in range(7):
                conn = stack.enter_context(
                    socket.create_connection((link.hostname, link.port), timeout=5)
                )
                conn.sendall(
                    f"PUT {link.path}?{link.query} HTTP/1.1\r\nHost: {link.netloc}\r\n"
                    "Content-Length: 10\r\nExpect: 100-continue\r\n\r\n".encode()
                )
                assert (
                    stack.enter_context(conn.makefile("rb")).readline()
                    == b"HTTP/1.1 100 Continue\r\n"
                )
            with urllib.request.urlopen(request, timeout=5) as response:
                assert connections(response.read()) == connections(text) + 8
        print("Shared connection count verified across eight workers")
        assert "objects=2" in subprocess.check_output(
            ["./kooler", "stats"], env=env, text=True
        )
        subprocess.run(["./kooler", "verify"], env=env, check=True)
        pid = processes[0].pid
        children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
        assert len(children) == 8
        peaks = [
            int(line.split()[1])
            for child in children
            for line in Path(f"/proc/{child}/status").read_text().splitlines()
            if line.startswith("VmHWM:")
        ]
        print("Peak per worker:", max(peaks), "KiB")
        assert max(peaks) < 65536

        # Leave a partially received PUT on disk by killing the worker handling it.
        link = urllib.parse.urlsplit(
            client.generate_presigned_url("put_object", Params=obj)
        )
        with socket.create_connection((parsed.hostname, parsed.port)) as slow:
            slow.sendall(
                f"PUT {link.path}?{link.query} HTTP/1.1\r\nHost: {link.netloc}\r\n"
                "Content-Length: 999999\r\nExpect: 100-continue\r\n\r\n".encode()
            )
            assert b"100 Continue" in slow.recv(256)
            slow.sendall(b"interrupted" * 8192)
            for _ in range(100):
                pending = list(staging.glob("*.partial"))
                if pending and pending[0].stat().st_size > 16384:
                    break
                time.sleep(0.01)
            else:
                raise AssertionError("no staged body found")
            for child in children:
                handles = Path(f"/proc/{child}/fd")
                if any(fd.resolve() == pending[0] for fd in handles.iterdir()):
                    os.kill(int(child), signal.SIGKILL)
                    break
            else:
                raise AssertionError("upload worker not found")
            assert processes[0].wait(timeout=5) != 0
    with server(primary) as (client, _):
        assert not list(staging.glob("*.partial"))
        assert read_hash(client.get_object(**obj)) == expected.digest()
    file = Path(
        primary, bucket, hashlib.sha256(obj["Key"].encode()).hexdigest() + ".obj"
    )
    for position in (16384, file.stat().st_size - 1):
        with file.open("r+b") as damaged:
            damaged.seek(position)
            original = damaged.read(1)
            damaged.seek(position)
            damaged.write(bytes([original[0] ^ 1]))
        result = subprocess.run(
            ["./kooler", "verify"], env=env, capture_output=True, check=False
        )
        assert result.returncode != 0 and b"Failed integrity check" in result.stderr
        assert (b"multipart index" in result.stderr) == (position != 16384)
        with file.open("r+b") as repaired:
            repaired.seek(position)
            repaired.write(original)
print("Storage, concurrency, monitoring and replication passed")
