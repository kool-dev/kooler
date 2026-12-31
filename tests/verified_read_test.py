"""Reject damaged generations before serving, copying or voting for them."""

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from benchmark import BUCKET, deployment, docker, ready
from botocore.exceptions import ClientError


def rejected(call, status=500, **options):
    try:
        call(**options)
    except ClientError as exc:
        assert exc.response["ResponseMetadata"]["HTTPStatusCode"] == status, exc
        return
    raise AssertionError("damaged source accepted")


def exercise(root, legacy=False):
    volumes = [root / str(i) for i in range(3)]
    for volume in volumes:
        volume.mkdir()
    image = os.getenv("KOOLER_IMAGE", "kooler:local")
    settings = {"KOOLER_HA_SCRUB_SECONDS": "2"}
    with deployment(image, True, 4, False, volumes, settings=settings) as (
        connect,
        nodes,
    ):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        lagging = (leader + 1) % 3
        s3 = clients[leader]
        s3.create_bucket(Bucket=BUCKET)
        docker("stop", "-t", "2", nodes[lagging])
        item = {"Bucket": BUCKET, "Key": "balance"}
        s3.put_object(**item, Body=b"balance=100")
        raft = volumes[leader] / ".raft"
        commit = json.loads((raft / "state").read_text())["commit"]
        entry = raft / f"e{commit}" / "entry"
        description = json.loads(entry.read_text())
        obj = next(f for f in description["files"] if f["name"].endswith(".obj"))
        assert len(obj["digest"]) == 64
        if legacy:
            del obj["digest"]
            entry.write_text(json.dumps(description))
        path = next((volumes[leader] / ".work" / BUCKET).glob("*.obj"))
        with path.open("r+b") as f:
            f.seek(-3, 2)
            assert f.read() == b"100"
            f.seek(-3, 2)
            f.write(b"9")
        rejected(s3.get_object, **item)
        rejected(s3.get_object, **item, Range="bytes=0-2")
        docker("start", nodes[lagging])
        target = volumes[lagging] / ".raft"
        deadline = time.monotonic() + 15
        marker = (
            "Failed integrity check" if legacy else "rejecting damaged replicated file"
        )
        while marker not in subprocess.check_output(
            ["docker", "logs", nodes[lagging]], text=True, stderr=subprocess.STDOUT
        ):
            assert time.monotonic() < deadline, "missing rejection"
            time.sleep(0.2)
        assert not (target / f"e{commit}").exists()
        # A failed HA mutation aborts publication and yields leadership.
        rejected(s3.copy_object, 503, Bucket=BUCKET, Key="copy", CopySource=item)
        healthy = clients[3 - leader - lagging]
        assert ready(healthy.meta.endpoint_url).endswith(f"-{3 - leader - lagging}")
        deadline = time.monotonic() + 20
        while json.loads((target / "state").read_text())["commit"] < commit:
            assert time.monotonic() < deadline, "lagging voter did not recover"
            time.sleep(0.2)
        assert healthy.get_object(**item)["Body"].read() == b"balance=100"
        assert not healthy.list_objects_v2(Bucket=BUCKET, Prefix="copy")["KeyCount"]
        if legacy:
            return
        deadline = time.monotonic() + 15
        while "damaged=1" not in subprocess.check_output(
            ["docker", "logs", nodes[leader]], text=True, stderr=subprocess.STDOUT
        ):
            assert time.monotonic() < deadline, "missing background scrub result"
            time.sleep(0.2)
        docker("stop", "-t", "5", nodes[leader])
        donor = volumes[3 - leader - lagging]
        result = docker(
            "run",
            "--rm",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "-v",
            f"{volumes[leader]}:/data",
            "-v",
            f"{donor}:/donor:ro",
            image,
            "cluster-repair",
        )
        assert "repaired=1" in result
        docker("start", nodes[leader])
        deadline = time.monotonic() + 30
        while not path.exists() or not path.read_bytes().endswith(b"balance=100"):
            assert time.monotonic() < deadline, "working generation not rebuilt"
            time.sleep(0.2)


if __name__ == "__main__":
    for legacy in (False, True):
        with tempfile.TemporaryDirectory() as folder:
            exercise(Path(folder), legacy)
