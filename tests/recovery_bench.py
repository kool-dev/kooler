"""Local Linux Docker: benchmark promotion from a synthetic committed checkpoint."""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from benchmark import BUCKET, deployment, docker, sample
from botocore.exceptions import ClientError, ConnectionClosedError


def seed(root, count):
    # Share immutable checkpoint inodes only. Each voter owns its log and work tree.
    volumes = [root / str(i) for i in range(3)]
    dirs = [v / ".raft/s1" for v in volumes]
    for d in dirs:
        d.mkdir(parents=True)
        (d / "term").write_text("1")
    stamp = "2026-01-01T00:00:00Z"
    with (dirs[0] / "entry").open("w") as out:
        out.write('{"epoch":1,"files":[')
        for i in range(count + 1):
            path = dirs[0] / str(i)
            if i == 0:
                name = ".created"
                path.write_text(stamp)
            else:
                key = f"k{i:08}"
                name = hashlib.sha256(key.encode()).hexdigest() + ".obj"
                meta = {
                    "key": key,
                    "size": 0,
                    "etag": '"d41d8cd98f00b204e9800998ecf8427e"',
                    "media": "application/octet-stream",
                    "modified": stamp,
                    "headers": {},
                }
                with path.open("w") as f:
                    f.write(json.dumps(meta) + "\n")
                    f.truncate(16384)
                out.write(",")
            out.write(
                json.dumps(
                    {"name": f"{BUCKET}/{name}", "size": 16384 if i else len(stamp)}
                )
            )
            for d in dirs[1:]:
                os.link(path, d / str(i))
        out.write("]}")
    for d in dirs[1:]:
        os.link(dirs[0] / "entry", d / "entry")
    return volumes


def recover(clients, groups, volumes, active, count, start, target):
    peak = [0, 0]
    largest_wal = 0
    commits, routes = {}, {}
    while time.monotonic() - start < 900:
        now = time.monotonic() - start
        peak = list(map(max, peak, sample([groups[i] for i in active])[2:]))
        for i in active:
            try:
                wal = (volumes[i] / ".work/.catalog.sqlite-wal").stat()
                largest_wal = max(largest_wal, wal.st_size)
            except FileNotFoundError:
                pass  # A checkpoint or the last connection close can remove it.
            raft = volumes[i] / ".raft"
            state = json.loads((raft / "state").read_text())
            if state["commit"] > target:
                raise RuntimeError(f"unexpected repeated elections: {state}, {peak}")
            if state["vote"] == i and state["commit"] == target:
                commits.setdefault(i, now)
            if i not in commits or (raft / "route").read_text() != "127.0.0.1":
                continue
            routes.setdefault(i, now)
            client = clients[i]
            try:
                with urllib.request.urlopen(
                    client.meta.endpoint_url + "/.kooler/ready", timeout=1
                ):
                    pass
            except OSError:
                continue
            print(
                {
                    "leader": i,
                    "commit_s": commits[i],
                    "route_s": routes[i],
                    "ready_s": time.monotonic() - start,
                    "peak_anon_mib": peak[0],
                    "peak_total_mib": peak[1],
                    "largest_sampled_voter_wal_mib": largest_wal / 1024**2,
                },
                flush=True,
            )
            for n in (1, count // 2, count):
                key = f"k{n:08}"
                assert client.head_object(Bucket=BUCKET, Key=key)["ContentLength"] == 0
                assert (
                    client.list_objects_v2(Bucket=BUCKET, Prefix=key)["Contents"][0][
                        "Key"
                    ]
                    == key
                )
            return i
        time.sleep(0.1)
    raise TimeoutError((commits, routes, peak))


def wait_prefix(volume, index):
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        try:
            if json.loads((volume / ".work/.resume").read_text())["index"] == index:
                return
        except FileNotFoundError:
            pass
        time.sleep(0.1)
    raise TimeoutError(f"{volume} did not apply commit {index}")


def restart(connect, nodes, volumes, leader, count, item, writer):
    for v in volumes:
        wait_prefix(v, 6)
    stale = (leader + 1) % 3
    docker("kill", nodes[stale])
    writer.put_object(**item, Body=b"last acknowledged")
    wait_prefix(volumes[(leader + 2) % 3], 7)
    docker("kill", nodes[leader], nodes[(leader + 2) % 3])
    start = time.monotonic()
    docker("start", *nodes)
    clients, groups = connect()
    winner = recover(clients, groups, volumes, [0, 1, 2], count, start, 8)
    assert clients[winner].get_object(**item)["Body"].read() == b"last acknowledged"
    for i, v in enumerate(volumes):
        wait_prefix(v, 8)
        logs = subprocess.check_output(
            ["docker", "logs", nodes[i]], stderr=subprocess.STDOUT, text=True
        )
        assert f"resuming local catalog at {6 if i == stale else 7} through" in logs, (
            logs
        )
        assert logs.count("checkpoint 1 total_ms=") == 1, logs
        with closing(
            sqlite3.connect(
                f"{(v / '.work/.catalog.sqlite').as_uri()}?mode=ro", uri=True
            )
        ) as db:
            assert db.execute("SELECT count(*),sum(size) FROM objects").fetchone() == (
                count,
                17,
            )
    print(
        "All three reused their catalogs after SIGKILL; stale voter caught up to commit 8",
        flush=True,
    )
    if "--interrupt" in sys.argv:
        i = (winner + 1) % 3
        interrupt_replay(clients[winner], nodes[i], volumes[i])
        interrupt_writer(clients[winner], nodes[winner], volumes[winner])


def interrupt_writer(writer, node, volume):
    work = volume / ".work"
    # Stop the leader while it holds the publication lock but has yet to
    # reserve quota. A valid older cursor must not override the dirty flag.
    with (
        ThreadPoolExecutor(1) as pool,
        closing(sqlite3.connect(work / ".catalog.sqlite")) as db,
    ):
        db.execute("BEGIN IMMEDIATE")
        pending = pool.submit(
            writer.put_object, Bucket=BUCKET, Key="change", Body=b"unpublished"
        )
        deadline = time.monotonic() + 15
        while not (work / ".changes").exists():
            if time.monotonic() > deadline:
                raise TimeoutError("Missing writer journal")
            time.sleep(0.02)
        assert (work / ".resume").exists()
        docker("kill", node)
        assert isinstance(
            pending.exception(timeout=15), (ConnectionClosedError, ClientError)
        )
    docker("start", node)
    deadline = time.monotonic() + 45
    while (work / ".changes").exists() or not (work / ".resume").exists():
        if time.monotonic() > deadline:
            raise TimeoutError("Dirty writer did not recover")
        time.sleep(0.1)
    path = work / BUCKET / (hashlib.sha256(b"change").hexdigest() + ".obj")
    assert path.read_bytes()[16384:] == b"last acknowledged"
    print(
        "Interrupted writer discarded dirty state and restored acknowledged bytes",
        flush=True,
    )


def interrupt_replay(writer, node, volume):
    # Block the local catalog update after the follower links the committed
    # file. No artificial sleep or crash switch in the server.
    key = "interrupted"
    work = volume / ".work"
    path = work / BUCKET / (hashlib.sha256(key.encode()).hexdigest() + ".obj")
    with closing(sqlite3.connect(work / ".catalog.sqlite")) as db:
        db.execute("BEGIN IMMEDIATE")
        writer.put_object(Bucket=BUCKET, Key=key, Body=b"durable")
        deadline = time.monotonic() + 15
        while not path.exists():
            if time.monotonic() > deadline:
                raise TimeoutError("Follower did not install committed file")
            time.sleep(0.02)
        assert not (work / ".resume").exists()
        assert not db.execute("SELECT 1 FROM objects WHERE key=?", (key,)).fetchone()
        docker("kill", node)
    docker("start", node)
    wait_prefix(volume, 9)
    with closing(sqlite3.connect(work / ".catalog.sqlite")) as db:
        assert db.execute(
            "SELECT size FROM objects WHERE key=?", (key,)
        ).fetchone() == (7,)
        assert db.execute(
            "SELECT bytes FROM usage WHERE bucket=?", (BUCKET,)
        ).fetchone() == (24,)
    assert path.read_bytes()[16384:] == b"durable"
    print(
        "Interrupted replay rebuilt the committed file, catalog and quota", flush=True
    )


def main(count):
    if shutil.disk_usage(".").free < 10 * 1024**3 + count * 20000:
        raise RuntimeError("Insufficient free space")
    image = docker("image", "inspect", "--format", "{{.Id}}", "kooler:local")
    print(image, flush=True)
    with tempfile.TemporaryDirectory(dir=".") as tmp:
        volumes = seed(Path(tmp).resolve(), count)
        print("Seeded", count, flush=True)
        with deployment(image, True, 2, False, volumes) as (connect, nodes):
            clients, groups = connect()
            active = [0, 1, 2]
            try:
                old = recover(
                    clients, groups, volumes, active, count, time.monotonic(), 2
                )
                active.remove(old)
                client = clients[old]
                item = {"Bucket": BUCKET, "Key": "change"}
                client.put_object(**item, Body=b"first")
                client.put_object(**item, Body=b"second")
                client.delete_object(Bucket=BUCKET, Key="k00000002")
                for i in active:
                    wait_prefix(volumes[i], 5)
                    db = volumes[i] / ".work/.catalog.sqlite"
                    conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
                    try:
                        assert conn.execute(
                            "SELECT count(*),sum(size) FROM objects"
                        ).fetchone() == (count, 6)
                        assert conn.execute(
                            "SELECT bytes FROM usage WHERE bucket=?", (BUCKET,)
                        ).fetchone() == (6,)
                    finally:
                        conn.close()
                    print("Verified follower", i, "rows", count, flush=True)
                docker("pause", nodes[old])
                try:
                    new = recover(
                        clients, groups, volumes, active, count, time.monotonic(), 6
                    )
                    assert clients[new].get_object(**item)["Body"].read() == b"second"
                    assert (
                        clients[new].list_objects_v2(Bucket=BUCKET, Prefix="k00000002")[
                            "KeyCount"
                        ]
                        == 0
                    )
                finally:
                    docker("unpause", nodes[old])
                restart(connect, nodes, volumes, new, count, item, clients[new])
            finally:
                for n in nodes:
                    docker("logs", "--timestamps", "--tail", "10", n)


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 1_000_000)
