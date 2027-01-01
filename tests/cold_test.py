"""Check local placement, encrypted histories and portable backups on Docker."""

import fcntl
import hashlib
import os
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from benchmark import MIB, deployment, docker, ready
from botocore.exceptions import ClientError
from recovery_bench import wait_prefix

IMAGE = os.environ.get("KOOLER_BENCH_IMAGE", "kooler:local")


def live_move(node, hot, cold, client, item):
    # Hold the first switch until the mover owns the working tree. The
    # coordinator must still receive entries and the gateway must serve.
    with ThreadPoolExecutor(1) as pool:
        with (hot / ".work/.lock").open("a") as gate:
            fcntl.flock(gate, fcntl.LOCK_EX)
            moving = pool.submit(docker, "exec", node, "/kooler", "cluster-tier-live")
            deadline = time.monotonic() + 15
            with (cold / ".tier-lock").open("a") as marker:
                while time.monotonic() < deadline:
                    if moving.done():
                        moving.result()
                        raise AssertionError("mover skipped publication lock")
                    try:
                        fcntl.flock(marker, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        break
                    fcntl.flock(marker, fcntl.LOCK_UN)
                    time.sleep(0.02)
                else:
                    raise TimeoutError("placement never started")
            client.put_object(Bucket=item["Bucket"], Key="during", Body=b"concurrent")
            assert client.get_object(**item)["Body"].read() == b"new"
        moving.result()


def run(root, secondary, ha):
    hot = [root / str(i) for i in range(3)]
    cold = [secondary / str(i) for i in range(3)]
    backup = root / "backup"
    for path in hot + cold + [backup]:
        path.mkdir()
    key = root / "key"
    key.write_bytes(os.urandom(32))
    item = {"Bucket": "cold-test", "Key": "object"}
    data = os.urandom(2 * MIB + 37)
    with deployment(IMAGE, ha, 4, False, hot, key, backup, cold=cold) as (
        connect,
        nodes,
    ):
        clients, _ = connect()
        who = ready(clients[0].meta.endpoint_url)
        leader = int(who.split("-")[-1]) if ha else 0
        c = clients[leader]
        c.create_bucket(Bucket=item["Bucket"])
        c.put_bucket_versioning(
            Bucket=item["Bucket"], VersioningConfiguration={"Status": "Enabled"}
        )
        version = c.put_object(**item, Body=data, StorageClass="STANDARD_IA")[
            "VersionId"
        ]
        c.put_object(**item, Body=b"new", StorageClass="STANDARD_IA")
        if ha:
            import json

            commit = json.loads((hot[leader] / ".raft/state").read_text())["commit"]
            for volume in hot:
                wait_prefix(volume, commit)
            refused = subprocess.run(
                ["docker", "exec", nodes[leader], "/kooler", "cluster-tier-live"],
                capture_output=True,
                check=False,
            )
            assert refused.returncode and not list(
                (cold[leader] / "generations").iterdir()
            )
            # Compare live and stopped placement, then promote a tiered voter.
            for i in range(3):
                if i == leader:
                    continue
                if i == (leader + 1) % 3:
                    pid = docker("inspect", "-f", "{{.State.Pid}}", nodes[i])
                    live_move(nodes[i], hot[i], cold[i], clients[i], item)
                    commit = json.loads((hot[leader] / ".raft/state").read_text())[
                        "commit"
                    ]
                    for volume in hot:
                        wait_prefix(volume, commit)
                    assert docker("inspect", "-f", "{{.State.Pid}}", nodes[i]) == pid
                    assert len(list((cold[i] / "generations").iterdir())) == 2
                    assert (
                        sum(
                            p.stat().st_size == 77
                            for p in (hot[i] / ".work" / item["Bucket"]).glob("*.obj")
                        )
                        == 1
                    )
                    assert ready(clients[i].meta.endpoint_url) == who
                    continue
                docker("kill", nodes[i])
                docker(
                    "run",
                    "--rm",
                    "--user",
                    f"{os.getuid()}:{os.getgid()}",
                    "-v",
                    f"{hot[i]}:/data",
                    "-v",
                    f"{cold[i]}:/cold",
                    "-v",
                    f"{key}:/key:ro",
                    "-e",
                    "KOOLER_SSE_KEY_FILE=/key",
                    "-e",
                    "KOOLER_COLD_DIR=/cold",
                    IMAGE,
                    "cluster-tier",
                )
                assert len(list((cold[i] / "generations").iterdir())) == 2
                docker("start", nodes[i])
                clients, _ = connect()
                ready(clients[i].meta.endpoint_url)
            docker("kill", nodes[leader])
            leader = int(
                ready(clients[(leader + 1) % 3].meta.endpoint_url).split("-")[-1]
            )
            c = clients[leader]
            assert (
                c.get_object(Bucket=item["Bucket"], Key="during")["Body"].read()
                == b"concurrent"
            )
        else:
            # Emulate an interrupted copy and a damaged pre-existing destination.
            staging = cold[0] / ".tier.partial"
            staging.write_bytes(b"unfinished")
            source = next((hot[0] / item["Bucket"]).glob("*.obj"))
            stored = source.read_bytes()
            target = cold[0] / "generations" / hashlib.sha256(stored).hexdigest()
            target.write_bytes(b"damaged")
            result = subprocess.run(
                ["docker", "exec", nodes[0], "/kooler", "tier"],
                check=False,
                capture_output=True,
            )
            assert result.returncode and source.read_bytes() == stored
            assert c.get_object(**item)["Body"].read() == b"new"
            target.unlink()
            docker("exec", nodes[0], "/kooler", "maintain", "--once")
            assert not staging.exists() and source.stat().st_size == 77
        blobs = list((cold[leader] / "generations").iterdir())
        assert len(blobs) == 2, blobs
        assert all(p.read_bytes().startswith(b"!") for p in blobs)
        assert c.get_object(**item)["Body"].read() == b"new"
        assert (
            c.get_object(**item, VersionId=version, Range="bytes=7-93")["Body"].read()
            == data[7:94]
        )
        c.copy_object(
            Bucket=item["Bucket"], Key="copy", CopySource=dict(item, VersionId=version)
        )
        assert c.get_object(Bucket=item["Bucket"], Key="copy")["Body"].read() == data
        if ha:
            result = docker("exec", nodes[leader], "/kooler", "cluster-backup", "cold")
            docker(
                "exec",
                nodes[leader],
                "/kooler",
                "cluster-verify",
                "cold",
                result.split("sha256=")[1].strip(),
            )
            snapshot = backup / "cold"
        else:
            docker("exec", nodes[0], "/kooler", "backup", "/backup/cold")
            snapshot = backup / "cold"
            archive = {"Bucket": item["Bucket"], "Key": "restore"}
            c.put_object(**archive, Body=b"restore", StorageClass="GLACIER")
            docker("exec", nodes[0], "/kooler", "tier")
            assert len(list((cold[0] / "generations").iterdir())) == 3
            try:
                c.get_object(**archive)
                raise AssertionError("archived data was readable")
            except ClientError as e:
                assert e.response["Error"]["Code"] == "InvalidObjectState"
            c.restore_object(**archive, RestoreRequest={"Days": 1})
            docker("exec", nodes[0], "/kooler", "tier")
            assert c.get_object(**archive)["Body"].read() == b"restore"
            marker = cold[0] / ".kooler-tier"
            original = marker.read_bytes()
            marker.write_bytes(b"wrong")
            try:
                c.delete_object(**item)
                raise AssertionError("accepted a different cold volume")
            except ClientError as e:
                assert e.response["ResponseMetadata"]["HTTPStatusCode"] == 503
            finally:
                marker.write_bytes(original)
            assert c.get_object(**item)["Body"].read() == b"new"
            c.delete_object(**item, VersionId=version)
            docker("kill", nodes[0])
            args = [
                "docker",
                "run",
                "--rm",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "-v",
                f"{hot[0]}:/data",
                "-v",
                f"{cold[0]}:/cold",
                "-v",
                f"{key}:/key:ro",
                "-e",
                "KOOLER_SSE_KEY_FILE=/key",
                "-e",
                "KOOLER_COLD_DIR=/cold",
                IMAGE,
            ]
            assert b"Reclaimed 2" in subprocess.check_output([*args, "tier-gc"])
            subprocess.run([*args, "verify"], check=True)
        history = list(snapshot.rglob("*.ver"))
        assert history and all(p.stat().st_size >= 16384 for p in history)
        print("Cold version, range, copy and backup verified, HA:", ha)


if __name__ == "__main__":
    for mode in (False, True):
        with (
            tempfile.TemporaryDirectory(dir=".") as tmp,
            tempfile.TemporaryDirectory() as other,
        ):
            run(Path(tmp).resolve(), Path(other), mode)
