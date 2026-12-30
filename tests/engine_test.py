"""Exercise catalog recovery, TLS, quotas, IAM, and HTTP connection reuse."""

import json
import os
import sqlite3
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from s3 import denied as rejected
from s3 import server, tls_settings

with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    tls = tls_settings(root)
    cert = tls["KOOLER_TLS_CERT"]
    settings = {
        **tls,
        "KOOLER_BUCKET_QUOTA": "32",
        "KOOLER_WORKERS": "4",
    }
    bucket = "catalog-test"
    obj = {"Bucket": bucket, "Key": "prefix/a"}
    with server(directory, **settings) as (client, url):
        env = dict(
            os.environ,
            KOOLER_DATA=directory,
            KOOLER_PORT=url.rsplit(":", 1)[1],
            **settings,
        )
        subprocess.run(["./kooler", "health"], env=env, check=True)
        wrong = root / ".other"
        wrong.mkdir()
        pin = tls_settings(wrong)["KOOLER_TLS_CERT"]
        mismatch = subprocess.run(
            ["./kooler", "health"],
            env=dict(env, KOOLER_TLS_CERT=pin),
            timeout=5,
            check=False,
        )
        assert mismatch.returncode > 0
        client.create_bucket(Bucket=bucket)
        client.put_object(**obj, Body=b"hello")
        for name in ["prefix/b", "prefix/c", "one", "two"]:
            client.put_object(Bucket=bucket, Key=name, Body=b"x")
        assert client.get_object(**obj)["Body"].read() == b"hello"
        assert (
            client._endpoint.http_session._manager.connection_from_url(
                url
            ).num_connections
            == 1
        )
        rejected(lambda: client.put_object(**obj, Body=bytes(29)), "QuotaExceeded")
        client.put_object(**obj, Body=bytes(28))
        listing = client.list_objects_v2(Bucket=bucket, Delimiter="/")
        assert [row["Key"] for row in listing["Contents"]] == ["one", "two"]
        assert listing["CommonPrefixes"] == [{"Prefix": "prefix/"}]
        data = json.loads(
            subprocess.check_output(
                ["./kooler", "user-add", "reader", bucket, "read", "3600"], env=env
            )
        )
        reader = boto3.client(
            "s3",
            endpoint_url=url,
            verify=cert,
            aws_access_key_id=data["access"],
            aws_secret_access_key=data["secret"],
            aws_session_token=data["token"],
            region_name="us-east-1",
            config=Config(signature_version="s3v4"),
        )
        assert reader.get_object(**obj)["Body"].read() == bytes(28)
        rejected(lambda: reader.put_object(**obj, Body=b"x"), "AccessDenied")
        rejected(
            lambda: reader.get_object(Bucket="another", Key="x"),
            "AccessDenied",
        )
        subprocess.run(["./kooler", "user-remove", "reader"], env=env, check=True)
        rejected(lambda: reader.get_object(**obj), "SignatureDoesNotMatch")
        subprocess.run(["./kooler", "fence"], env=env, check=True)
        rejected(
            lambda: client.put_object(**obj, Body=b"blocked"), "ServiceUnavailable"
        )
        assert client.get_object(**obj)["Body"].read() == bytes(28)
    with sqlite3.connect(root / ".catalog.sqlite") as db:
        db.execute("delete from objects")
        db.execute("insert into pending values ('catalog-test','prefix/a',0)")
    with server(directory) as (client, url):
        assert client.list_objects_v2(Bucket=bucket)["KeyCount"] == 5
        rejected(lambda: client.delete_object(**obj), "ServiceUnavailable")
        subprocess.run(["./kooler", "unfence"], env=env, check=True)
        client.put_object(**obj, Body=bytes(28))
    subprocess.run(["./kooler", "reindex"], env=env, check=True)
    with tempfile.TemporaryDirectory() as scratch:
        backup = str(Path(scratch, "backup"))
        restored = str(Path(scratch, "restored"))
        subprocess.run(["./kooler", "backup", backup], env=env, check=True)
        subprocess.run(
            ["./kooler", "restore", backup],
            env=dict(env, KOOLER_DATA=restored),
            check=True,
        )
        with server(restored) as (client, _):
            assert client.get_object(**obj)["Body"].read() == bytes(28)
            upload = client.create_multipart_upload(**obj)
            folder = Path(restored, bucket, "upload-" + upload["UploadId"])
            os.utime(folder, (1, 1))
            subprocess.run(
                ["./kooler", "maintain", "--once"],
                env=dict(env, KOOLER_DATA=restored),
                check=True,
            )
            assert not folder.exists()
        assert Path(backup, ".snapshot").read_text().startswith("kooler-v2:")
        missing = next(Path(backup, bucket).glob("*.obj"))
        saved = missing.read_bytes()
        missing.unlink()
        rejected_path = str(Path(scratch, "invalid"))
        for damage in ("missing", "bucket metadata"):
            if damage == "bucket metadata":
                missing.write_bytes(saved)
                Path(backup, bucket, ".created").write_text("2026-01-01T00:00:00Z")
            result = subprocess.run(
                ["./kooler", "restore", backup],
                env=dict(env, KOOLER_DATA=rejected_path),
                check=False,
            )
            assert result.returncode != 0 and not Path(rejected_path).exists()
    with server(directory, KOOLER_MIN_FREE_BYTES=str(2**62)) as (client, url):
        rejected(lambda: client.put_object(**obj, Body=b"x"), "InsufficientStorage")
        assert client.get_object(**obj)["Body"].read() == bytes(28)
print("TLS, permissions, quota, catalog and HTTP reuse passed")

with tempfile.TemporaryDirectory() as directory:
    with server(directory, KOOLER_WORKERS="4", KOOLER_BUCKET_QUOTA="32") as (client, _):
        client.create_bucket(Bucket=bucket)

        def compete(i):
            key = f"item-{i:02}"
            try:
                client.put_object(Bucket=bucket, Key=key, Body=bytes([i]) * 4)
                return key
            except ClientError as exc:
                assert exc.response["Error"]["Code"] == "QuotaExceeded", exc
                return None

        with ThreadPoolExecutor(4) as pool:
            winners = sorted(filter(None, pool.map(compete, range(32))))
        assert len(winners) == 8
        assert [
            o["Key"] for o in client.list_objects_v2(Bucket=bucket)["Contents"]
        ] == winners
    with sqlite3.connect(Path(directory) / ".catalog.sqlite") as db:
        assert db.execute("SELECT count(*) FROM pending").fetchone() == (0,)
        assert db.execute("SELECT bytes,live FROM usage").fetchall() == [(32, 8)]
    with server(directory, KOOLER_WORKERS="1", KOOLER_BUCKET_QUOTA="32") as (client, _):
        for key in winners:
            assert (
                client.get_object(Bucket=bucket, Key=key)["Body"].read()
                == bytes([int(key[-2:])]) * 4
            )
        client.delete_object(Bucket=bucket, Key=winners[0])
        client.put_object(Bucket=bucket, Key="replacement", Body=b"full")
print("Concurrent quota admission, rollback and single-worker restart passed")
