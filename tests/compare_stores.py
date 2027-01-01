"""Compare standalone S3 servers on one Linux Docker host."""

import argparse
import hashlib
import json
import math
import os
import random
import secrets
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path

import boto3
from benchmark import BUCKET, MIB, docker, measure, sample
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

IMAGES = {
    "kooler": "kooler:local",
    "rustfs": "rustfs/rustfs:1.0.1",
    "seaweedfs": "chrislusf/seaweedfs:3.96",
}


@contextmanager
def store(name, root, *, direct=False):
    secret = secrets.token_hex(24)
    port = 9000
    env = dict(os.environ)
    flags = []
    args = []
    data = root / "data"
    data.mkdir()
    if name == "seaweedfs":
        port = 8333
        config = root / "s3.json"
        identity = {
            "name": "bench",
            "credentials": [{"accessKey": "bench", "secretKey": secret}],
            "actions": ["Admin", "Read", "Write", "List", "Tagging"],
        }
        config.write_text(json.dumps({"identities": [identity]}))
        flags = ["-v", f"{config}:/s3.json:ro", "--entrypoint", "/usr/bin/weed"]
        args = [
            "server",
            "-dir=/data",
            "-ip=127.0.0.1",
            "-ip.bind=0.0.0.0",
            "-master.volumeSizeLimitMB=1024",
            "-volume.max=8",
            "-s3",
            "-s3.config=/s3.json",
        ]
    else:
        prefix = name.upper()
        env[f"{prefix}_SECRET_KEY"] = secret
        flags = ["-e", f"{prefix}_ACCESS_KEY=bench", "-e", f"{prefix}_SECRET_KEY"]
        if name == "rustfs":
            flags += ["-e", "RUSTFS_OBS_LOG_DIRECTORY=/tmp"]
    node = docker(
        "run",
        "-d",
        "--no-healthcheck",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "-v",
        f"{data}:/data",
        "-p",
        f"127.0.0.1::{port}",
        *flags,
        IMAGES[name],
        *args,
        env=env,
    )
    try:
        if direct:
            address = docker(
                "inspect",
                "-f",
                "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                node,
            )
            url = f"http://{address}:{port}"
        else:
            url = "http://" + docker("port", node, f"{port}/tcp")
        pid = docker("inspect", "-f", "{{.State.Pid}}", node)
        path = Path(f"/proc/{pid}/cgroup").read_text().strip().removeprefix("0::/")
        if node not in path:
            raise RuntimeError("Expected per-container cgroup v2 counters")
        group = Path("/sys/fs/cgroup") / path
        with closing(
            boto3.client(
                "s3",
                endpoint_url=url,
                region_name="us-east-1",
                aws_access_key_id="bench",
                aws_secret_access_key=secret,
                config=Config(
                    signature_version="s3v4",
                    s3={"addressing_style": "path"},
                    retries={"max_attempts": 0},
                    proxies={},
                    connect_timeout=2,
                    read_timeout=30,
                    request_checksum_calculation="when_required",
                    response_checksum_validation="when_required",
                ),
            )
        ) as client:
            deadline = time.monotonic() + 60
            while True:
                try:
                    client.list_buckets()
                    break
                except (BotoCoreError, ClientError):
                    if (
                        time.monotonic() >= deadline
                        or docker("inspect", "-f", "{{.State.Running}}", node) != "true"
                    ):
                        raise
                    time.sleep(0.25)
            client.create_bucket(Bucket=BUCKET)
            yield client, group
    except Exception:
        docker("logs", "--tail", "12", node)
        raise
    finally:
        docker("rm", "-fv", node)


def workload(client, group, pool, info, size, count):
    # Negative indices select the four extra warmup objects.
    rng = random.Random(size)
    payloads = [rng.randbytes(size) for _ in range(count + 4)]
    digests = [hashlib.sha256(payload).digest() for payload in payloads]

    def transfer(i, op):
        key = f"{size}/{i}"
        start = time.perf_counter()
        if op == "PUT":
            client.put_object(
                Bucket=BUCKET, Key=key, Body=payloads[i], Metadata={"id": key}
            )
        else:
            result = client.get_object(Bucket=BUCKET, Key=key)
            received = hashlib.sha256()
            with result["Body"] as body:
                while block := body.read(256 * 1024):
                    received.update(block)
            if received.digest() != digests[i] or result["Metadata"]["id"] != key:
                raise ValueError(f"Incorrect data or metadata for {key}")
        return (time.perf_counter() - start) * 1000

    for op in ("PUT", "GET"):
        list(pool.map(transfer, range(-4, 0), [op] * 4))
    for op in ("PUT", "GET"):

        def work(op=op):
            return list(pool.map(transfer, range(count), [op] * count))

        timings, metrics = measure([group], work)
        timings.sort()
        row = dict(info, op=op, bytes=size, count=count, **metrics)
        row["ops_s"] = count / metrics["seconds"]
        row["mib_s"] = size * row["ops_s"] / MIB
        for p in (50, 95, 99):
            row[f"p{p}_ms"] = timings[math.ceil(count * p / 100) - 1]
        print(json.dumps(row), flush=True)


def mixed(client, group, pool, info):
    # Disjoint key ranges keep each reader's expected generation unambiguous.
    def worker(index):
        rng = random.Random(index)
        timings = []
        values = {}
        for i in range(144):
            key = f"mixed/{index}/{i % 16}"
            put = i < 16 or rng.randrange(4) == 0
            if put:
                values[key] = rng.randbytes(rng.choice((4096, 65536, MIB)))
            start = time.perf_counter()
            if put:
                client.put_object(Bucket=BUCKET, Key=key, Body=values[key])
            else:
                with client.get_object(Bucket=BUCKET, Key=key)["Body"] as body:
                    assert body.read() == values[key]
            if i >= 16:
                timings.append(
                    ("PUT" if put else "GET", (time.perf_counter() - start) * 1000)
                )
        return timings

    # Include initial writes in elapsed time and count, but separate their latency.
    def work():
        return [t for batch in pool.map(worker, range(4)) for t in batch]

    times, metrics = measure([group], work)
    row = dict(info, **metrics, ops_s=576 / metrics["seconds"], initial_puts=64)
    for op in ("PUT", "GET"):
        values = sorted(ms for name, ms in times if name == op)
        row[op] = {
            "count": len(values),
            "p95_ms": values[math.ceil(len(values) * 0.95) - 1],
        }
    print(json.dumps(row), flush=True)


def small_puts(baseline, serial):
    for trial in range(6):
        for threads in [1] if serial else [4, 8, 1]:
            images = [baseline, "kooler:local"]
            if trial % 2:
                images.reverse()
            for image in images:
                IMAGES["kooler"] = image
                with (
                    tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp,
                    store("kooler", Path(tmp)) as (client, group),
                    ThreadPoolExecutor(threads) as pool,
                ):
                    info = {
                        "store": image.removeprefix("kooler:"),
                        "trial": trial + 1,
                        "concurrency": threads,
                        "image": docker("image", "inspect", "-f", "{{.Id}}", image),
                    }
                    count = 512 if serial else (128 if threads == 1 else 384)
                    workload(client, group, pool, info, 4096, count)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--smoke", action="store_true")
    mode.add_argument("--mixed", action="store_true")
    mode.add_argument("--small-put", metavar="BASELINE_IMAGE")
    mode.add_argument("--serial-put", metavar="BASELINE_IMAGE")
    args = parser.parse_args()
    if args.small_put or args.serial_put:
        return small_puts(args.small_put or args.serial_put, bool(args.serial_put))
    names = list(IMAGES)
    for trial in range(1 if args.smoke else 3):
        for name in names[trial:] + names[:trial]:
            with (
                tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp,
                store(name, Path(tmp)) as (client, group),
                ThreadPoolExecutor(4) as pool,
            ):
                info = {
                    "store": name,
                    "trial": trial + 1,
                    "concurrency": 4,
                    "image": docker("image", "inspect", "-f", "{{.Id}}", IMAGES[name]),
                    "idle_anon_mib": sample([group])[2],
                }
                if args.mixed:
                    mixed(client, group, pool, info)
                    continue
                for size, count in [(4096, 256), (MIB, 64), (8 * MIB, 24)]:
                    workload(
                        client, group, pool, info, size, 4 if args.smoke else count
                    )


if __name__ == "__main__":
    main()
