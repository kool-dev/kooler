"""Interrupt encrypted Raft transfers on isolated local Docker volumes."""

import hashlib
import json
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from benchmark import BUCKET, MIB, deployment, docker, ready
from large_ha_bench import log
from recovery_bench import seed


def wait_for(check):
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.005)
    raise AssertionError("timed out waiting for " + str(check))


def manifest(path, name):
    root = hashlib.sha256(
        f"kooler-chunks-v1:{path.stat().st_size}:{len(name)}:{name}".encode()
    )
    with path.open("rb") as stream:
        while chunk := stream.read(4 * MIB):
            root.update(hashlib.sha256(chunk).hexdigest().encode())
    return root.hexdigest()


def main(root):
    key = root / "key"
    key.write_bytes(os.urandom(32))
    os.environ["KOOLER_HA_CHUNKS"] = "1"
    volumes = seed(root, 0)
    raft = [v / ".raft" for v in volumes]
    with deployment("kooler:local", True, 4, True, volumes, key) as (connect, nodes):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        lag = (leader + 1) % 3
        other = (leader + 2) % 3
        item = {"Bucket": BUCKET, "Key": "resume"}
        body = os.urandom(128 * MIB + 17)
        partial = raft[lag] / "incoming"
        with ThreadPoolExecutor(1) as pool:
            write = pool.submit(clients[leader].put_object, **item, Body=body)
            wait_for(lambda: partial.exists() and partial.stat().st_size >= 12 * MIB)
            docker("kill", nodes[lag])
            write.result(timeout=30)
        saved = partial.stat().st_size
        assert 12 * MIB <= saved < len(body), saved
        with partial.open("r+b") as stream:
            stream.seek(5 * MIB)
            byte = stream.read(1)[0]
            stream.seek(-1, 1)
            stream.write(bytes([byte ^ 1]))
        index = json.loads((raft[leader] / "state").read_text())["commit"]
        docker("start", nodes[lag])
        wait_for(
            lambda: json.loads((raft[lag] / "state").read_text())["commit"] >= index
        )
        reused = (saved // (4 * MIB) - 1) * 4 * MIB
        assert f"ha_ms chunks reused={reused}\n" in log(nodes[lag])
        assert not partial.exists()
        roots = set()
        for directory in raft:
            entry = directory / f"e{index}"
            files = json.loads((entry / "entry").read_text())["files"]
            for i, file in enumerate(files):
                if file["name"].endswith(".obj"):
                    assert file["chunks"] == manifest(entry / str(i), file["name"])
                    roots.add(file["chunks"])
                    break
            else:
                raise AssertionError(files)
        assert len(roots) == 1
        print(
            f"Commit {index}: saved {saved}, reused {reused}, repaired damaged chunk; three matching manifests"
        )
        clients, _ = connect()  # Docker may reassign the restarted voter's port.
        for n in range(128):
            clients[leader].put_object(
                Bucket=BUCKET, Key="padding", Body=str(n).encode()
            )
        state = json.loads((raft[leader] / "state").read_text())
        assert state["base"] >= index
        checkpoint = raft[leader] / f"s{state['base']}"
        files = json.loads((checkpoint / "entry").read_text())["files"]
        assert [f["chunks"] for f in files if f.get("chunks")] == list(roots)
        print(f"Checkpoint {state['base']} preserved the manifest")
        docker("kill", nodes[leader])
        successor = int(ready(clients[other].meta.endpoint_url).split("-")[-1])
        assert successor != leader
        assert clients[lag].get_object(**item)["Body"].read() == body
        print("Leader lost: encrypted payload verified through recovered voter")
        survivor = other if successor == lag else lag
        partial = raft[survivor] / "incoming"
        with ThreadPoolExecutor(1) as pool:
            write = pool.submit(clients[successor].put_object, **item, Body=body[::-1])
            wait_for(lambda: partial.exists() and partial.stat().st_size >= 4 * MIB)
            docker("kill", nodes[successor])
            assert write.exception(timeout=30) is not None
        assert partial.stat().st_size < len(body)
        docker("start", nodes[leader])
        ready(clients[survivor].meta.endpoint_url)
        assert clients[survivor].get_object(**item)["Body"].read() == body
        print("Leader lost during overwrite: previous committed payload survived")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        main(Path(tmp))
