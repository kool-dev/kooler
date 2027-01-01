"""Encrypted mixed S3 traffic with a host ledger and a complete crash/restart."""

import argparse
import hashlib
import json
import os
import random
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event

from benchmark import BUCKET, deployment, docker, sample
from durability import converge, verify


@contextmanager
def diagnostics(nodes):
    try:
        yield
    except Exception:
        for node in nodes:
            subprocess.run(["docker", "exec", node, "/kooler", "status"], check=False)
            subprocess.run(["docker", "logs", "--tail", "40", node], check=False)
        raise


def workload(client, folder, worker, args, deadline, stop):
    rng = random.Random(args.seed + worker)
    latest = {}
    counts = Counter()
    latency = Counter()
    prefix = f"soak/{worker}/"
    with (folder / f"{worker}.jsonl").open("x") as log:
        while not stop.is_set() and time.monotonic() < deadline:
            name = prefix + str(rng.randrange(args.keys))
            item = {"Bucket": BUCKET, "Key": name}
            start = time.monotonic()
            op = rng.choice(["put", "get", "range", "head", "list"])
            if name not in latest:
                op = "put"
            if op == "put":
                seed = rng.getrandbits(64)
                length = rng.choice([4096, 8193, 65537, 262145])
                payload = random.Random(seed).randbytes(length)
                result = client.put_object(**item, Body=payload)
                assert result["ServerSideEncryption"] == "AES256"
                version = result["VersionId"]
                assert version and version != "null"
                digest = hashlib.sha256(payload).hexdigest()
                log.write(json.dumps([name, version, digest]) + "\n")
                latest[name] = (version, seed, length)
                counts["bytes"] += length
            elif op == "list":
                listed = client.list_objects_v2(Bucket=BUCKET, Prefix=prefix)
                assert not listed["IsTruncated"]
                assert {row["Key"] for row in listed["Contents"]} == latest.keys()
            else:
                version, seed, length = latest[name]
                if op == "head":
                    head = client.head_object(**item)
                    assert (
                        head["ContentLength"] == length and head["VersionId"] == version
                    )
                else:
                    expected = random.Random(seed).randbytes(length)
                    if op == "range":
                        offset = rng.randrange(length)
                        item["Range"] = f"bytes={offset}-{offset + 4095}"
                        expected = expected[offset : offset + 4096]
                    obj = client.get_object(**item)
                    assert (
                        obj["VersionId"] == version and obj["Body"].read() == expected
                    )
            latency[op, int((time.monotonic() - start) * 1000)] += 1
            counts[op] += 1
            if args.pause_ms:
                stop.wait(args.pause_ms / 1000)
        log.flush()
        os.fsync(log.fileno())
    assert counts["put"]
    return counts, latency


def p95(histogram):
    cumulative = 0
    target = histogram.total() * 0.95
    for ms, count in sorted(histogram.items()):
        cumulative += count
        if cumulative >= target:
            return ms + 1


def run(args, root):
    key = root / "key"
    key.write_bytes(os.urandom(32))
    volumes = [root / str(i) for i in range(3 if args.ha else 1)]
    for path in volumes:
        path.mkdir()
    with (
        deployment(args.image, args.ha, 8, args.profile, volumes, key) as (
            connect,
            nodes,
        ),
        diagnostics(nodes),
    ):
        clients, groups = connect()
        converge(nodes, clients)
        clients[0].create_bucket(Bucket=BUCKET)
        clients[0].put_bucket_versioning(
            Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
        )
        # Give each client a separate HTTP pool. A shared LIFO pool can
        # hand an idle socket to a different worker as its deadline expires.
        workers = clients.copy()
        while len(workers) < args.clients:
            workers.extend(clients if args.shared_pool else connect()[0])
        counts, latency = Counter(), Counter()
        first = sample(groups)
        peak = first[2]
        deadline = time.monotonic() + args.seconds
        stop = Event()
        with ThreadPoolExecutor(args.clients) as pool:
            jobs = [
                pool.submit(workload, workers[i], root, i, args, deadline, stop)
                for i in range(args.clients)
            ]
            while not all(job.done() for job in jobs):
                try:
                    peak = max(peak, sample(groups)[2])
                    for job in jobs:
                        if job.done():
                            job.result()
                except BaseException:
                    stop.set()
                    raise
                time.sleep(0.1)
            for job in jobs:
                ops, times = job.result()
                counts.update(ops)
                latency.update(times)
        end = sample(groups)
        seconds = end[0] - first[0]
        combined = Counter()
        per_op = {}
        for (op, ms), count in latency.items():
            combined[ms] += count
            per_op.setdefault(op, Counter())[ms] += count
        docker("kill", *nodes)
        before = time.monotonic()
        docker("start", *nodes)
        clients, _ = connect()
        converge(nodes, clients)
        recovered = time.monotonic() - before
        checked = 0
        latest = {}
        for log in root.glob("*.jsonl"):
            with log.open() as rows:
                for line in rows:
                    entry = json.loads(line)
                    verify(clients[checked % len(nodes)], [entry])
                    latest[entry[0]] = entry[1]
                    checked += 1
        assert checked == counts["put"]
        for name, version in latest.items():
            assert (
                clients[0].head_object(Bucket=BUCKET, Key=name)["VersionId"] == version
            )
        print(
            json.dumps(
                {
                    "image": docker("exec", nodes[0], "/kooler", "--version"),
                    "ha": args.ha,
                    "clients": args.clients,
                    "shared_pool": args.shared_pool,
                    "seed": args.seed,
                    "seconds": round(seconds, 2),
                    "operations": dict(counts),
                    "p95_ms_upper": p95(combined),
                    "per_op_p95_ms_upper": {
                        op: p95(times) for op, times in per_op.items()
                    },
                    "ops_sec": round(latency.total() / seconds, 2),
                    "peak_anon_mib": round(peak, 2),
                    "cpu_cores": round((end[1] - first[1]) / 1e6 / seconds, 3),
                    "recovery_seconds": round(recovered, 3),
                    "versions_verified": checked,
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="kooler:local")
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--clients", type=int, default=4)
    parser.add_argument("--keys", type=int, default=16)
    parser.add_argument("--pause-ms", type=int, default=50)
    parser.add_argument("--seed", type=int, default=240)
    parser.add_argument("--ha", action="store_true")
    parser.add_argument("--profile", action="store_true")
    parser.add_argument("--shared-pool", action="store_true")
    args = parser.parse_args()
    if (
        args.seconds < 1
        or not 1 <= args.clients <= 32
        or not 1 <= args.keys <= 1000
        or args.pause_ms < 0
    ):
        parser.error(
            "positive seconds, 1-32 clients, 1-1000 keys, nonnegative pause required"
        )
    with tempfile.TemporaryDirectory(dir=".") as directory:
        run(args, Path(directory).resolve())
