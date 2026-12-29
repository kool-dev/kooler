import itertools
import os
import subprocess
import tempfile
from pathlib import Path

from s3 import bucket, obj, server


def run(*args, success=True, **settings):
    env = dict(os.environ, **settings)
    result = subprocess.run(["./kooler", *args], env=env, timeout=30, check=False)
    assert (result.returncode == 0) == success


with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp)
    root, backup = base / "data", base / "snapshot"
    key = base / "key"
    key.write_bytes(os.urandom(32))
    settings = {"KOOLER_SSE_KEY_FILE": str(key)}
    payload = os.urandom(327681)
    with server(str(root), **settings) as (client, _):
        client.create_bucket(Bucket=bucket)
        client.put_bucket_versioning(
            Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
        )
        version = client.put_object(**obj, Body=payload)["VersionId"]
        client.put_object(**obj, Body=b"")
        run("backup", backup, KOOLER_DATA=str(root), **settings)
    shards = [base / f"shard-{i}" for i in range(3)]
    run("split", backup, *shards)
    run("recover", shards[0], shards[0], base / "duplicate", success=False)
    for i, (a, b) in enumerate(itertools.combinations(shards, 2)):
        recovered = base / f"recovered-{i}"
        restored = base / f"store-{i}"
        run("recover", b, a, recovered)
        assert (recovered / ".snapshot").read_bytes() == (
            backup / ".snapshot"
        ).read_bytes()
        run("restore", recovered, KOOLER_DATA=str(restored), **settings)
        with server(str(restored), **settings) as (client, _):
            assert client.get_object(**obj)["Body"].read() == b""
            assert client.get_object(**obj, VersionId=version)["Body"].read() == payload
    damaged = next(shards[2].rglob("*.ver"))
    with damaged.open("r+b") as f:
        f.seek(32768)
        value = f.read(1)[0]
        f.seek(32768)
        f.write(bytes([value ^ 1]))
    run("recover", shards[1], shards[2], base / "broken", success=False)
    assert not (base / "broken").exists()
    run("recover", shards[0], shards[1], base / "last")
print(
    "All three shard pairs restored with encrypted history; duplicate and damaged shards rejected"
)
