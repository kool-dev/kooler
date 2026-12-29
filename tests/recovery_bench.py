"""Local Linux Docker: benchmark promotion from a synthetic committed checkpoint."""

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from benchmark import BUCKET, deployment, docker, sample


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
                    "etag": "d41d8cd98f00b204e9800998ecf8427e",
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
    commits, routes = {}, {}
    while time.monotonic() - start < 900:
        now = time.monotonic() - start
        peak = list(map(max, peak, sample([groups[i] for i in active])[2:]))
        for i in active:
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


def main(count):
    if shutil.disk_usage(".").free < 10 * 1024**3 + count * 20000:
        raise RuntimeError("Insufficient free space")
    image = docker("image", "inspect", "--format", "{{.Id}}", "kooler:local")
    print(image, flush=True)
    with tempfile.TemporaryDirectory(dir=".") as tmp:
        volumes = seed(Path(tmp).resolve(), count)
        print("Seeded", count, flush=True)
        with deployment(image, True, 2, False, volumes) as (
            clients,
            groups,
            nodes,
        ):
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
                    marker = volumes[i] / ".raft/applied"
                    deadline = time.monotonic() + 900
                    while not marker.exists() or marker.read_text() != "5":
                        if time.monotonic() > deadline:
                            raise TimeoutError(f"Follower {i} did not apply commit 5")
                        time.sleep(0.1)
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
            finally:
                for n in nodes:
                    docker("logs", "--timestamps", "--tail", "10", n)


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 1_000_000)
