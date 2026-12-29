"""Opt-in disk test. Needs curl and at least 10 GiB free on the project filesystem."""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from s3 import bucket, obj, server

size = 2**32 + 17
if shutil.disk_usage(".").free < 10 * 2**30:
    raise RuntimeError("large-object test requires 10 GiB free")
with tempfile.TemporaryDirectory(dir=".") as scratch:
    src, dest = (str(Path(scratch, name)) for name in ("primary", "peer"))
    path = Path(scratch, "body")
    with path.open("wb") as f:
        f.seek(size - 4)
        f.write(b"tail")
    with server(src) as (client, _), server(dest) as (peer, url):
        client.create_bucket(Bucket=bucket)
        target = client.generate_presigned_url("put_object", Params=obj, ExpiresIn=600)
        subprocess.run(
            ["curl", "-fsS", "-T", str(path), target], check=True, timeout=600
        )
        peers = [{"url": url, "access": "local", "secret": "test-secret"}]
        env = dict(os.environ, KOOLER_DATA=src, KOOLER_PEERS=json.dumps(peers))
        subprocess.run(
            ["./kooler", "replicate", "--once"], env=env, check=True, timeout=600
        )
        for node in (client, peer):
            assert node.head_object(**obj)["ContentLength"] == size
            assert node.get_object(**obj, Range="bytes=-4")["Body"].read() == b"tail"
        assert peer.head_object(**obj)["ETag"] == client.head_object(**obj)["ETag"]
print("4 GiB boundary upload and replication passed")
