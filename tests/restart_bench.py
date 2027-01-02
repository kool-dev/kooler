"""Time full encrypted HA restarts on the same volumes, checking every version."""

import argparse
import hashlib
import json
import os
import random
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from benchmark import BUCKET, deployment, docker, ready
from durability import converge, verify


def events(nodes, since):
    timeline = []
    for i, node in enumerate(nodes):
        logs = subprocess.check_output(
            ["docker", "logs", "--timestamps", "--since", f"{since:.6f}", node],
            text=True,
            stderr=subprocess.STDOUT,
        )
        for line in logs.splitlines():
            stamp, _, message = line.partition(" Kooler: ")
            if message.startswith(
                ("campaign ", "elected ", "leader ", "checkpoint ", "resuming ")
            ):
                dt = datetime.fromisoformat(stamp)
                timeline.append((round(dt.timestamp() - since, 3), i, message))
    return sorted(timeline)


def trial(image, rounds, writes, root):
    identity = docker("image", "inspect", image, "--format", "{{.Id}}")
    key = root / "key"
    key.write_bytes(os.urandom(32))
    volumes = [root / str(i) for i in range(3)]
    for path in volumes:
        path.mkdir()
    with deployment(identity, True, 4, True, volumes, key) as (connect, nodes):
        clients, _ = connect()
        converge(nodes, clients)
        clients[0].create_bucket(Bucket=BUCKET)
        clients[0].put_bucket_versioning(
            Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
        )
        history = []
        for cycle in range(rounds):
            # Cross the first checkpoint, then leave a new delta on each cycle.
            for _ in range(writes if not cycle else 1):
                name = f"restart/{len(history) % 8}"
                body = random.Random(len(history)).randbytes(65537)
                result = clients[0].put_object(Bucket=BUCKET, Key=name, Body=body)
                assert result["ServerSideEncryption"] == "AES256"
                history.append(
                    (name, result["VersionId"], hashlib.sha256(body).hexdigest())
                )
            docker("kill", *nodes)
            since = time.time()
            start = time.monotonic()
            docker("start", *nodes)
            started = time.monotonic()
            clients, _ = connect()
            with ThreadPoolExecutor(3) as pool:
                leaders = set(pool.map(ready, [c.meta.endpoint_url for c in clients]))
            serving = time.monotonic()
            assert len(leaders) == 1 and None not in leaders
            leader = converge(nodes, clients)
            current = time.monotonic()
            timeline = events(nodes, since)
            verify(clients[(leader + 1) % 3], history)
            print(
                json.dumps(
                    {
                        "image": image,
                        "image_id": identity,
                        "cycle": cycle,
                        "leader": leader,
                        "started_s": round(started - start, 3),
                        "ready_s": round(serving - start, 3),
                        "current_s": round(current - start, 3),
                        "verified": len(history),
                        "events": timeline,
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="kooler:local")
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--writes", type=int, default=130)
    args = parser.parse_args()
    if min(args.rounds, args.writes) < 1:
        parser.error("rounds and writes must be positive")
    with tempfile.TemporaryDirectory() as folder:
        trial(args.image, args.rounds, args.writes, Path(folder))
