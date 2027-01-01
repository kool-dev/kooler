"""Check live and degraded CLI reports without opening the catalog for writes."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

from benchmark import BUCKET, deployment, docker, ready
from durability import converge


def report(node, *args, success=True):
    result = subprocess.run(
        ["docker", "exec", *args, node, "/kooler", "doctor"],
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    assert (result.returncode == 0) == success, result
    data = json.loads(result.stdout)
    assert bool(data["issues"]) != success, data
    return data


def run(folder, ha):
    volumes = [folder / str(i) for i in range(3 if ha else 1)]
    for volume in volumes:
        volume.mkdir()
    with deployment("kooler:local", ha, 4, False, volumes) as (connect, nodes):
        clients, _ = connect()
        leader = converge(nodes, clients)
        data = report(nodes[leader])
        assert data["ready"] and data["hot_available_bytes"] > 0
        assert json.loads(docker("exec", nodes[leader], "/kooler", "status"))["ready"]
        if ha:
            assert data["mode"] == "ha" and data["leader"].endswith(f"-{leader}")
            lost = (leader + 1) % 3
            docker("kill", nodes[lost])
            ready(clients[leader].meta.endpoint_url)
            degraded = report(nodes[leader], success=False)
            assert (
                degraded["ready"]
                and degraded["voters"][lost]["status"] == "unavailable"
            )
        else:
            assert data["mode"] == "standalone" and not data["voters"]
            reserve = "KOOLER_MIN_FREE_BYTES=18446744073709551615"
            assert report(nodes[0], "-e", reserve, success=False)["ready"]
            clients[0].create_bucket(Bucket=BUCKET)
            clients[0].put_object(Bucket=BUCKET, Key="size", Body=b"hello")
    if not ha:
        env = dict(os.environ, KOOLER_DATA=str(volumes[0]))
        usage = subprocess.check_output(["./kooler", "usage"], env=env, text=True)
        assert "objects=1 bytes=5" in usage


for cluster in (False, True):
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp), cluster)
