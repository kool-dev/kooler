import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from s3 import bucket, obj, server, tls_settings


def run(*args, success=True):
    result = subprocess.run(["./kooler", *args], env=env, timeout=30, check=False)
    assert (result.returncode == 0) == success, args


for encrypted in [False, True]:
    with tempfile.TemporaryDirectory() as data, tempfile.TemporaryDirectory() as dst:
        settings = {}
        if encrypted:
            key = Path(data, ".test-key")
            key.write_bytes(os.urandom(32))
            settings["KOOLER_SSE_KEY_FILE"] = str(key)
        path = Path(
            data, bucket, hashlib.sha256(obj["Key"].encode()).hexdigest() + ".obj"
        )
        tls = tls_settings(Path(dst)) if encrypted else {}
        with server(dst, **tls) as (replica, url):
            peers = [{"url": url, "access": "local", "secret": "test-secret"}]
            env = dict(
                os.environ, KOOLER_DATA=data, KOOLER_PEERS=json.dumps(peers), **settings
            )
            payload = os.urandom(524301)
            with server(data, **settings) as (primary, _):
                primary.create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=True)
                version = primary.put_object(
                    **obj,
                    Body=payload,
                    Metadata={"test": "keep"},
                    ObjectLockLegalHoldStatus="ON",
                )["VersionId"]
                if encrypted:
                    env["KOOLER_PEER_CA"] = str(Path(dst, "missing.pem"))
                    run("replicate", "--once", success=False)
                    assert not replica.list_buckets()["Buckets"]
                    env["KOOLER_PEER_CA"] = tls["KOOLER_TLS_CERT"]
                    env["KOOLER_PEERS"] = json.dumps(peers).replace(
                        "127.0.0.1", "localhost"
                    )
                    run("replicate", "--once", success=False)
                    assert not replica.list_buckets()["Buckets"]
                    env["KOOLER_PEERS"] = json.dumps(peers)
                run("replicate", "--once")
                run("repair", success=False)
            path.unlink()
            run("verify", success=False)
            # Resync must never convert primary disk loss into a peer DELETE.
            env["KOOLER_RESYNC"] = "1"
            run("replicate", "--once", success=False)
            del env["KOOLER_RESYNC"]
            assert replica.get_object(**obj)["Body"].read() == payload
            run("repair")
            run("replicate", "--once")
            assert path.exists()
            saved = path.read_bytes()
            with path.open("r+b") as f:
                f.seek(16384)
                f.write(bytes([saved[16384] ^ 1]))
            damaged = path.read_bytes()
            replica.put_object(**obj, Body=bytes(len(payload)))
            run("repair", success=False)
            assert path.read_bytes() == damaged
            assert not list(Path(data, ".staging").glob("*.partial"))
            replica.put_object(**obj, Body=payload)
            run("repair")
            with server(data, **settings) as (primary, _):
                result = primary.get_object(**obj)
                assert result["VersionId"] == version
                assert result["ObjectLockLegalHoldStatus"] == "ON"
                assert result["Metadata"]["test"] == "keep"
                assert result["Body"].read() == payload
            with sqlite3.connect(Path(data, ".catalog.sqlite")) as db:
                db.execute("INSERT INTO pending VALUES(?,?,0)", (bucket, obj["Key"]))
            run("repair", success=False)
print(
    "Missing object, damage, stale replica, encryption, retention and incomplete catalog repair tests passed"
)
