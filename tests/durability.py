"""Check every acknowledged encrypted version across crashes and rolling upgrades."""

import argparse
import hashlib
import json
import os
import random
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from benchmark import BUCKET, deployment, docker, ready
from botocore.exceptions import ClientError, EndpointConnectionError, HTTPClientError


def converge(nodes, clients):
    leaders = {ready(client.meta.endpoint_url) for client in clients}
    if len(nodes) == 1:
        return 0
    assert len(leaders) == 1 and None not in leaders, leaders
    end = time.monotonic() + 60
    while time.monotonic() < end:
        samples = json.loads(docker("exec", nodes[0], "/kooler", "cluster-recovery"))
        if len(samples) == 3 and all(s["status"] == "current" for s in samples):
            return int(leaders.pop().rsplit("-", 1)[1])
        time.sleep(0.25)
    raise AssertionError(samples)


def write(client, seed, count, started):
    rng = random.Random(seed)
    accepted = []
    for i in range(count):
        key = f"history/{rng.randrange(4)}"
        payload = rng.randbytes(rng.choice([17, 4096, 65537, 262144]))
        try:
            result = client.put_object(Bucket=BUCKET, Key=key, Body=payload)
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 503:
                raise
        except (HTTPClientError, EndpointConnectionError):
            pass  # An interrupted request has an unknown outcome.
        else:
            version = result["VersionId"]
            assert version and version != "null"
            accepted.append((key, version, hashlib.sha256(payload).hexdigest()))
            if i >= 1:
                started.set()
        time.sleep(0.02)
    return accepted


def verify(client, history):
    for key, version, expected in history:
        obj = client.get_object(Bucket=BUCKET, Key=key, VersionId=version)
        assert obj["VersionId"] == version
        assert hashlib.sha256(obj["Body"].read()).hexdigest() == expected, (
            key,
            version,
        )


def run(args, root):
    volumes = [root / str(i) for i in range(1 if args.standalone else 3)]
    for volume in volumes:
        volume.mkdir()
    key = root / "key"
    key.write_bytes(os.urandom(32))
    with deployment(
        args.previous or args.image,
        not args.standalone,
        8,
        False,
        volumes,
        key,
        bootstrap_empty=True,
        rolling=True,
    ) as (connect, nodes, replace):
        clients, _ = connect()
        leader = converge(nodes, clients)
        clients[0].create_bucket(Bucket=BUCKET)
        clients[0].put_bucket_versioning(
            Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
        )
        history = write(clients[0], args.seed, 4, Event())
        assert len(history) == 4
        targets = [args.image, args.previous, args.image] if args.previous else []
        for step, target in enumerate(targets):
            for i in range(len(nodes)):
                replace(i, target)
                clients, _ = connect()
                leader = converge(nodes, clients)
                verify(clients[i], history)
                batch = write(clients[i], args.seed + 10 + step * 3 + i, 2, Event())
                assert len(batch) == 2
                history.extend(batch)
            print(target, "rolling transition verified", len(history), flush=True)
        rng = random.Random(args.seed)
        with ThreadPoolExecutor(3) as pool:
            for cycle in range(args.cycles):
                victim = leader
                if cycle % 2 and len(nodes) > 1:
                    victim = (leader + rng.choice([1, 2])) % 3
                started = Event()
                futures = [
                    pool.submit(
                        write,
                        clients[i % len(nodes)],
                        rng.getrandbits(64),
                        args.writes,
                        started,
                    )
                    for i in range(3)
                ]
                assert started.wait(30), "no writes before crash"
                docker("kill", nodes[victim])
                for future in futures:
                    history.extend(future.result())
                if len(nodes) > 1:
                    survivor = clients[(victim + 1) % 3]
                    ready(survivor.meta.endpoint_url)
                    verify(survivor, history)
                docker("start", nodes[victim])
                clients, _ = connect()
                leader = converge(nodes, clients)
                verify(clients[victim], history)
                print(
                    "cycle",
                    cycle,
                    "killed",
                    victim,
                    "verified",
                    len(history),
                    flush=True,
                )
        assert len({(k, v) for k, v, _ in history}) == len(history)
        for client in clients:
            verify(client, history)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int, default=2)
    parser.add_argument("--writes", type=int, default=12)
    parser.add_argument("--seed", type=int, default=190)
    parser.add_argument("--image", default="kooler:local")
    parser.add_argument("--previous")
    parser.add_argument("--standalone", action="store_true")
    args = parser.parse_args()
    if args.cycles < 1 or args.writes < 3:
        parser.error("use at least one cycle and three writes per worker")
    with tempfile.TemporaryDirectory() as tmp:
        run(args, Path(tmp))
