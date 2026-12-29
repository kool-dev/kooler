"""Opt-in disk test. Needs curl and at least 10 GiB free on the project filesystem."""

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from s3 import bucket, obj, server
from visibility_test import FLAGS, read, unchanged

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
        client.create_bucket(Bucket=bucket, ObjectOwnership="BucketOwnerPreferred")
        client.put_public_access_block(
            Bucket=bucket, PublicAccessBlockConfiguration=FLAGS
        )
        target = client.generate_presigned_url("put_object", Params=obj, ExpiresIn=600)
        subprocess.run(
            ["curl", "-fsS", "-T", str(path), target], check=True, timeout=600
        )
        folder = Path(src, bucket)
        (payload,) = folder.glob("*.obj")
        before = unchanged(payload)
        timings = []
        for _ in range(5):
            start = time.perf_counter()
            client.put_object_acl(**obj, ACL="public-read")
            timings.append(time.perf_counter() - start)
            (record,) = (folder / ".acls").iterdir()
            length = record.stat().st_size
            assert length <= 16384
            assert read(client, 206, obj=obj, Range="bytes=-4") == b"tail"
            start = time.perf_counter()
            client.put_object_acl(**obj, ACL="private")
            timings.append(time.perf_counter() - start)
            read(client, 403, obj=obj)
            assert unchanged(payload) == before
        print(
            f"4 GiB + 17: 10 ACL calls, mean {1000 * sum(timings) / len(timings):.2f} ms, max {1000 * max(timings):.2f} ms; {length} byte grant, unchanged payload"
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
