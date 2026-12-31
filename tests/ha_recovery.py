"""Linux Docker drill: interrupt a follower twice, then recover from backup."""

import fcntl
import hashlib
import json
import os
import re
import signal
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from benchmark import BUCKET, deployment, docker, ready


def wait(check):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.1)
    raise TimeoutError(check)


def sample(node):
    return json.loads(docker("exec", node, "/kooler", "cluster-recovery"))


def converged(node):
    rows = sample(node)
    if all(r["status"] == "current" for r in rows):
        assert len(rows) == 3 and len({r["member"] for r in rows}) == 3
        assert (
            {r["prefix"] for r in rows}
            == {r["commit"] for r in rows}
            == {rows[0]["commit"]}
        )
        return rows[0]["commit"]


def check(client, expected):
    listing = client.list_objects_v2(Bucket=BUCKET)
    assert not listing["IsTruncated"]
    assert {item["Key"] for item in listing["Contents"]} == expected.keys()
    for key, body in expected.items():
        reply = client.get_object(Bucket=BUCKET, Key=key)
        assert reply["Body"].read() == body


def interrupt(volume, node, leader, put, lag):
    work = volume / ".work"
    # Crash after a link, before the catalog transaction. This invalidates
    # the prefix naturally, so the next start must perform a cold rebuild.
    obj = work / BUCKET / (hashlib.sha256(b"linked").hexdigest() + ".obj")
    with closing(sqlite3.connect(work / ".catalog.sqlite")) as db:
        db.execute("BEGIN IMMEDIATE")
        put("linked", b"acknowledged before interruption")
        wait(obj.exists)
        assert not (work / ".resume").exists()
        row = sample(leader)[lag]
        assert row["status"] == "applying" and row["prefix"] == 0, row
        docker("kill", node)

    # A Linux write lease interrupts the cold builder opening the bucket
    # control. A nonblocking open may already have failed by probe time.
    raft = volume / ".raft"
    control = next(
        entry.parent / str(i)
        for entry in raft.glob("e*/entry")
        for i, file in enumerate(json.loads(entry.read_text())["files"])
        if file["name"] == BUCKET + "/.created"
    )
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGIO})
    try:
        with control.open("r+b") as lease:
            fcntl.fcntl(lease, fcntl.F_SETLEASE, fcntl.F_WRLCK)
            docker("start", node)
            if not signal.sigtimedwait({signal.SIGIO}, 10):
                raise TimeoutError("cold rebuild never opened bucket control")
            assert not obj.exists(), "cold rebuild did not discard the old work tree"
            row = sample(leader)[lag]
            assert (
                row["status"] in ("applying", "no-valid-prefix") and row["prefix"] == 0
            ), row
            docker("kill", node)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)
    assert not (work / ".resume").exists()
    assert sample(leader)[lag]["status"] == "unavailable"


def main(root, image):
    vault, key = root / "vault", root / "key"
    vault.mkdir()
    key.write_bytes(os.urandom(32))

    def cluster(name, restore=None):
        volumes = [root / f"{name}-{i}" for i in range(3)]
        for volume in volumes:
            volume.mkdir()
        return volumes, deployment(
            image,
            True,
            2,
            False,
            volumes,
            key,
            vault,
            bootstrap_empty=True,
            restore=restore,
        )

    volumes, source = cluster("source")
    with source as (connect, nodes):
        clients, _ = connect()
        index = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        leader, writer = nodes[index], clients[index]
        lag = (index + 1) % 3
        expected = {}

        def put(name, body):
            writer.put_object(Bucket=BUCKET, Key=name, Body=body)
            expected[name] = body

        writer.create_bucket(Bucket=BUCKET)
        put("overwrite", b"old")
        put("remove", b"delete me")
        wait(lambda: converged(leader))
        interrupt(volumes[lag], nodes[lag], leader, put, lag)
        put("overwrite", os.urandom(65537))
        writer.delete_object(Bucket=BUCKET, Key="remove")
        del expected["remove"]
        put("degraded", b"acknowledged with one voter down")
        check(writer, expected)
        start = time.monotonic()
        docker("start", nodes[lag])
        commit = wait(lambda: converged(leader))
        with closing(
            sqlite3.connect(
                (volumes[lag] / ".work/.catalog.sqlite").as_uri() + "?mode=ro", uri=True
            )
        ) as db:
            assert dict(db.execute("SELECT key,size FROM objects")) == {
                k: len(v) for k, v in expected.items()
            }
        print(f"caught up commit={commit} restart_s={time.monotonic() - start:.3f}")
        result = docker("exec", leader, "/kooler", "cluster-backup", "drill")
        digest = re.search(rf"commit={commit} sha256=([0-9a-f]{{64}})$", result)[1]
        docker("exec", leader, "/kooler", "cluster-verify", "drill", digest)
        saved = expected.copy()
        put("post-cut", b"outside backup")
        check(writer, expected)
        start = time.monotonic()
        docker("kill", *nodes)

    _, recovered = cluster("recovered", "drill:" + digest)
    with recovered as (connect, nodes):
        clients, _ = connect()
        ready(clients[0].meta.endpoint_url)
        check(clients[0], saved)
        probe = {"Bucket": BUCKET, "Key": "write-probe"}
        clients[0].put_object(**probe, Body=b"writable")
        assert clients[0].get_object(**probe)["Body"].read() == b"writable"
        rto = time.monotonic() - start
        wait(lambda: converged(nodes[0]))
        for node in nodes:
            state = json.loads(docker("exec", node, "/kooler", "cluster-status"))
            assert state["generation"] == "restore-" + digest
        print(
            f"verified commit={commit} keys={sorted(saved)} excluded=post-cut "
            f"restore_rto_s={rto:.3f}"
        )


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Drill requires Python assertions")
    with tempfile.TemporaryDirectory(dir=".") as tmp:
        main(Path(tmp).resolve(), sys.argv[1])
