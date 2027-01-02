"""Count follower state syncs while replaying an already committed suffix."""

import argparse
import json
import subprocess
import tempfile
import time
from pathlib import Path

from benchmark import BUCKET, deployment, docker
from durability import converge


def trial(image, count, root):
    identity = docker("image", "inspect", image, "--format", "{{.Id}}")
    volumes = [root / str(i) for i in range(3)]
    for path in volumes:
        path.mkdir()
    with deployment(identity, True, 4, True, volumes) as (connect, nodes):
        clients, _ = connect()
        leader = converge(nodes, clients)
        client = clients[leader]
        client.create_bucket(Bucket=BUCKET)
        assert converge(nodes, clients) == leader
        lag = (leader + 1) % 3
        docker("kill", nodes[lag])
        suffix = []
        for i in range(count):
            body = bytes([i]) * 65537
            name = f"key-{i}"
            client.put_object(Bucket=BUCKET, Key=name, Body=body)
            suffix.append((name, body))
        target = json.loads((volumes[leader] / ".raft/state").read_text())
        since = time.time()
        start = time.monotonic()
        docker("start", nodes[lag])
        started = time.monotonic()
        while True:
            state = json.loads((volumes[lag] / ".raft/state").read_text())
            if state["commit"] == target["commit"]:
                break
            if time.monotonic() - start > 60:
                raise TimeoutError(state)
            time.sleep(0.01)
        done = time.monotonic()
        assert state["term"] == target["term"] and state["base"] == target["base"]
        clients, _ = connect()
        assert converge(nodes, clients) == leader
        logs = subprocess.check_output(
            ["docker", "logs", "--since", f"{since:.6f}", nodes[lag]],
            stderr=subprocess.STDOUT,
            text=True,
        )
        syncs = logs.count("ha_ms state file_sync=")
        entries = logs.count("ha_ms follower bytes=")
        assert entries == count and syncs >= entries, (entries, syncs)
        for name, body in suffix:
            obj = clients[lag].get_object(Bucket=BUCKET, Key=name)
            assert obj["Body"].read() == body
        print(
            json.dumps(
                {
                    "image": image,
                    "image_id": identity,
                    "entries": entries,
                    "state_syncs": syncs,
                    "docker_ms": round(1000 * (started - start)),
                    "commit_ms": round(1000 * (done - start)),
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", nargs="+", default=["kooler:local"])
    parser.add_argument("--trials", type=int, default=4)
    parser.add_argument("--writes", type=int, default=24)
    args = parser.parse_args()
    if not 1 <= args.writes <= 100 or args.trials < 1:
        parser.error("Use 1–100 writes to stay below compaction and at least one trial")
    for _ in range(args.trials):
        for tag in args.images:
            with tempfile.TemporaryDirectory() as folder:
                trial(tag, args.writes, Path(folder))
        args.images.reverse()
