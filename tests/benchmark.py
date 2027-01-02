"""Benchmark the local Linux Docker image with disposable cgroup v2 stores."""

import argparse
import hashlib
import json
import math
import os
import platform
import random
import secrets
import subprocess
import tempfile
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from itertools import pairwise, permutations
from pathlib import Path
from threading import Event

import boto3
from botocore.config import Config

MIB = 1024 * 1024
BUCKET = "stream-benchmark"


def run(*args, env=None):
    return subprocess.check_output(args, text=True, env=env, timeout=90).strip()


def docker(*args, **kwargs):
    return run("docker", *args, **kwargs)


def ready(url):
    end = time.monotonic() + 45
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(url + "/.kooler/ready", timeout=3) as response:
                return response.headers.get("X-Kooler-Leader")
        except OSError:
            time.sleep(0.25)
    raise RuntimeError(f"Kooler did not become ready at {url}")


def profile_summary(nodes):
    timings = defaultdict(list)
    for node in nodes:
        logs = subprocess.check_output(
            ["docker", "logs", node], stderr=subprocess.STDOUT, text=True, timeout=30
        )
        for line in logs.splitlines():
            pair = line.startswith("ha_us pair_")
            if not pair and not line.startswith("ha_ms "):
                continue
            _, section, *fields = line.split()
            for field in fields:
                name, value = field.split("=")
                if name != "bytes":
                    timings[f"{section}.{name}"].append(
                        int(value) / 1000 if pair else int(value)
                    )
    if (
        not {"put.lock", "peer.rpc", "follower.receive", "state.file_sync"}
        <= timings.keys()
    ):
        raise RuntimeError("Incomplete HA profile; check image and Docker logging")
    return {
        key: {
            "n": len(values),
            "mean_ms": round(sum(values) / len(values), 3),
            "p95_ms": sorted(values)[math.ceil(0.95 * len(values)) - 1],
        }
        for key, values in sorted(timings.items())
    }


@contextmanager
def deployment(
    image,
    ha,
    workers,
    profile,
    volumes=None,
    encryption=None,
    backup=None,
    kms=None,
    restore_seconds=0,
    settings=None,
    cold=None,
    bootstrap_empty=False,
    restore=None,
    rolling=False,
    tmpfs=False,
):
    if tmpfs and volumes:
        raise ValueError("Choose either tmpfs or persistent volumes")
    if rolling and not volumes:
        raise ValueError("Rolling restarts require persistent volumes")
    group = "bench-" + secrets.token_hex(6)
    secret = secrets.token_hex(32)
    env = dict(os.environ, KOOLER_SECRET_KEY=secret)
    with ExitStack() as stack:
        docker("network", "create", group)
        stack.callback(docker, "network", "rm", group)
        if ha:
            # Keep the host parent private. Only its peer subdirectory is mounted.
            peer = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "peer"
            peer.mkdir()
            run(
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=kooler-peer",
                "-addext",
                "subjectAltName=DNS:kooler-peer",
                "-keyout",
                peer / "tls.key",
                "-out",
                peer / "tls.crt",
            )
            peer.chmod(0o755)
            for file in peer.iterdir():
                file.chmod(0o644)
        nodes, commands = [], []
        for i in range(3 if ha else 1):
            name = f"{group}-{i}"
            options = []
            if cold:
                options += ["-v", f"{cold[i]}:/cold", "-e", "KOOLER_COLD_DIR=/cold"]
            for key, value in (settings or {}).items():
                options += ["-e", f"{key}={value}"]
            if restore_seconds:
                options += ["-e", f"KOOLER_RESTORE_SECONDS={restore_seconds}"]
            if volumes and (bootstrap_empty or restore) and any(volumes[i].iterdir()):
                raise ValueError("Expected a fresh voter volume")
            if volumes and (volumes[i] / ".raft").is_dir():
                volumes[i].joinpath(".raft/state").write_text(
                    json.dumps(
                        {"member": name, "term": 1, "base": 1, "last": 1, "commit": 1}
                    )
                )
            if volumes:
                options += ["--user", f"{os.getuid()}:{os.getgid()}"]
            if tmpfs:
                options += ["--tmpfs", "/data:rw,nosuid,nodev,noexec,mode=1777"]
            else:
                options += ["-v", f"{volumes[i]}:/data" if volumes else "/data"]
            if encryption:
                options += [
                    "-v",
                    f"{encryption}:/key:ro",
                    "-e",
                    "KOOLER_SSE_KEY_FILE=/key",
                ]
            if backup:
                options += ["-v", f"{backup}:/backup" + (":ro" if restore else "")]
            if ha:
                if restore:
                    options += ["-e", f"KOOLER_RESTORE={restore}"]
                if kms:
                    options += ["-v", f"{kms}:/kms:ro", "-e", "KOOLER_KMS_KEY_DIR=/kms"]
                options += [
                    "--network-alias",
                    f"{name}.{group}-headless",
                    "-e",
                    f"KOOLER_GROUP={group}",
                    "-e",
                    "KOOLER_BOOTSTRAP=1",
                    "-e",
                    f"KOOLER_HA_PROFILE={int(profile)}",
                    "-e",
                    "KOOLER_HA_CHUNKS",
                    "-v",
                    f"{peer}:/peer:ro",
                ]
            command = (
                "run",
                "-d",
                "--network",
                group,
                "--hostname",
                name,
                "--no-healthcheck",
                "-p",
                "127.0.0.1::9000",
                "-e",
                f"KOOLER_WORKERS={workers}",
                "-e",
                "KOOLER_ACCESS_KEY=bench",
                "-e",
                "KOOLER_SECRET_KEY",
                *options,
            )
            commands.append(command)
            node = docker(*command, image, "cluster" if ha else "serve", env=env)
            nodes.append(node)
            stack.callback(
                lambda index=i: (
                    docker("rm", "-fv", nodes[index]) if nodes[index] else None
                )
            )

        def replace(index, target):
            docker("stop", "-t", "60", nodes[index])
            docker("rm", "-v", nodes[index])
            nodes[index] = None
            nodes[index] = docker(
                *commands[index], target, "cluster" if ha else "serve", env=env
            )

        def connect():
            groups, clients = [], []
            for node in nodes:
                url = "http://" + docker("port", node, "9000/tcp")
                pid = docker("inspect", "-f", "{{.State.Pid}}", node)
                path = (
                    Path(f"/proc/{pid}/cgroup").read_text().strip().removeprefix("0::/")
                )
                cg = Path("/sys/fs/cgroup") / path
                if not path or node not in path or not (cg / "memory.stat").exists():
                    raise RuntimeError(
                        "Requires local Linux Docker with readable per-container cgroup v2"
                    )
                groups.append(cg)
                clients.append(
                    stack.enter_context(
                        closing(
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
                                    max_pool_connections=workers,
                                    proxies={},
                                ),
                            )
                        )
                    )
                )
            return clients, groups

        if rolling:
            yield connect, nodes, replace
            return
        if volumes:
            yield connect, nodes
            return
        clients, groups = connect()
        urls = [client.meta.endpoint_url for client in clients]
        leaders = {ready(url) for url in urls}
        if ha and (None in leaders or len(leaders) != 1):
            raise RuntimeError(f"Unstable election: {leaders}")
        yield clients, groups, nodes
        if ha:
            for _ in range(30):
                states = [
                    json.loads(docker("exec", n, "/kooler", "cluster-status"))
                    for n in nodes
                ]
                if len({s["commit"] for s in states}) == 1 and all(
                    s["commit"] == s["last"] for s in states
                ):
                    break
                time.sleep(0.2)
            else:
                raise RuntimeError(f"Voters did not converge: {states}")
            if {ready(url) for url in urls} != leaders:
                raise RuntimeError("Leader changed during benchmark")
            print("Converged HA commit", states[0]["commit"], flush=True)


def counter(path, name):
    for line in path.read_text().splitlines():
        field, value = line.split()
        if field == name:
            return int(value)
    raise ValueError(f"Missing {name} in {path}")


def sample(groups):
    cpu = sum(counter(g / "cpu.stat", "usage_usec") for g in groups)
    anon = sum(counter(g / "memory.stat", "anon") for g in groups)
    total = sum(int((g / "memory.current").read_text()) for g in groups)
    return time.perf_counter(), cpu, anon / MIB, total / MIB


def measure(groups, work):
    stop = Event()
    samples = []

    def monitor():
        while not stop.wait(0.02):
            samples.append(sample(groups))

    with ThreadPoolExecutor(1) as thread:
        samples.append(sample(groups))
        future = thread.submit(monitor)
        start = time.perf_counter()
        try:
            timings = work()
            elapsed = time.perf_counter() - start
        finally:
            stop.set()
            future.result()
        samples.append(sample(groups))

    def cores(a, b):
        return (b[1] - a[1]) / 1e6 / (b[0] - a[0])

    # Exclude the short final interval from peak CPU to avoid tiny denominators.
    peaks = [cores(a, b) for a, b in pairwise(samples) if b[0] - a[0] >= 0.018]
    return timings, {
        "seconds": elapsed,
        "samples": len(samples),
        "avg_cores": cores(samples[0], samples[-1]),
        "peak_cores": max(peaks, default=cores(samples[0], samples[-1])),
        "avg_anon_mib": sum(s[2] for s in samples) / len(samples),
        "peak_anon_mib": max(s[2] for s in samples),
        "avg_total_mib": sum(s[3] for s in samples) / len(samples),
        "peak_total_mib": max(s[3] for s in samples),
    }


def trial(args, image, mode, repeat, emit, encryption=None):
    with (
        deployment(
            image,
            mode == "ha",
            args.workers,
            args.profile,
            encryption=encryption,
            tmpfs=args.tmpfs,
        ) as (
            clients,
            groups,
            nodes,
        ),
        ThreadPoolExecutor(args.concurrency) as pool,
        tempfile.TemporaryDirectory() as tmp,
    ):

        def report(op, size, metrics):
            emit({"mode": mode, "trial": repeat, "op": op, "size_mib": size, **metrics})

        _, idle = measure(groups, lambda: time.sleep(3))
        report("idle", 0, idle)
        clients[0].create_bucket(Bucket=BUCKET)
        for size in args.sizes:
            path = Path(tmp, "payload")
            digest = hashlib.sha256()
            rng = random.Random(size)
            with path.open("wb") as out:
                for _ in range(size):
                    block = rng.randbytes(MIB)
                    digest.update(block)
                    out.write(block)

            expected = digest.digest()

            def transfer(i, op, size=size, path=path, expected=expected):
                key = f"{size}/{i}"
                client = clients[(i + int(op == "GET")) % len(clients)]
                start = time.perf_counter()
                if op == "PUT":
                    with path.open("rb") as body:
                        client.put_object(
                            Bucket=BUCKET, Key=key, Body=body, Metadata={"id": key}
                        )
                else:
                    result = client.get_object(Bucket=BUCKET, Key=key)
                    received = hashlib.sha256()
                    with result["Body"] as body:
                        while block := body.read(256 * 1024):
                            received.update(block)
                    if received.digest() != expected or result["Metadata"]["id"] != key:
                        raise ValueError(f"Incorrect response for {key}")
                    if result.get("ServerSideEncryption") != (
                        "AES256" if encryption else None
                    ):
                        raise ValueError(f"Unexpected storage encryption for {key}")
                return (time.perf_counter() - start) * 1000

            transfer(-1, "PUT")
            transfer(-1, "GET")
            for op in ("PUT", "GET"):

                def workload(op=op):
                    return list(
                        pool.map(transfer, range(args.requests), [op] * args.requests)
                    )

                latencies, metrics = measure(groups, workload)
                latencies.sort()
                for p in (50, 95, 99):
                    metrics[f"p{p}_ms"] = latencies[
                        math.ceil(len(latencies) * p / 100) - 1
                    ]
                metrics["mib_s"] = size * args.requests / metrics["seconds"]
                metrics["ops_s"] = args.requests / metrics["seconds"]
                report(op, size, metrics)
        if args.profile and mode == "ha":
            emit({"trial": repeat, "profile": profile_summary(nodes)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["both", "single", "ha"], default="both")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--requests", type=int, default=40)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1, 16])
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument(
        "--tmpfs",
        action="store_true",
        help="Use volatile /data mounts to isolate disk latency. No durability.",
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--compare",
        nargs="+",
        metavar="IMAGE",
        help="Alternate kooler:local with one or two existing Docker images",
    )
    parser.add_argument(
        "--encrypted",
        action="store_true",
        help="Use a disposable storage key in both modes",
    )
    parser.add_argument(
        "--profile",
        action="store_true",
        help="Summarize Blood HA timings, including warm-ups",
    )
    args = parser.parse_args()
    if (
        min(args.workers, args.concurrency, args.requests, args.trials, *args.sizes) < 1
        or args.requests < args.concurrency
        or args.workers > 128
    ):
        parser.error("Use positive values, workers <= 128 and requests >= concurrency")
    image = json.loads(docker("image", "inspect", "kooler:local"))[0]
    images = {"kooler:local": image["Id"]}
    if args.compare:
        if len(args.compare) > 2:
            parser.error("Compare at most two baselines")
        for name in args.compare:
            identity = json.loads(docker("image", "inspect", name))[0]["Id"]
            if identity in images.values():
                parser.error(f"Duplicate image: {name}")
            images[name] = identity
    orders = list(permutations(images))
    with ExitStack() as stack:
        output = stack.enter_context(args.output.open("x")) if args.output else None
        key = None
        if args.encrypted:
            # Private host directory; the unprivileged container sees only the file.
            key = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "key"
            key.write_bytes(secrets.token_bytes(32))
            key.chmod(0o644)

        def emit(row):
            line = json.dumps(row, default=str)
            print(line, flush=True)
            if output:
                print(line, file=output, flush=True)

        emit(
            {
                "settings": vars(args),
                "git": run("git", "rev-parse", "HEAD"),
                "kernel": platform.release(),
                "cpu": next(
                    line.split(":")[1].strip()
                    for line in Path("/proc/cpuinfo").read_text().splitlines()
                    if line.startswith("model name")
                ),
                "docker": docker(
                    "info",
                    "--format",
                    "{{.ServerVersion}} {{.NCPU}} CPUs {{.MemTotal}} bytes",
                ),
                "boto3": boto3.__version__,
                "image": image["Id"],
                **({"images": images} if args.compare else {}),
                "image_bytes": image["Size"],
                "sse": args.encrypted,
                "peer_mtls": True,
            }
        )
        modes = ["single", "ha"] if args.mode == "both" else [args.mode]
        for repeat in range(1, args.trials + 1):
            for mode in modes:
                for name in orders[(repeat - 1) % len(orders)]:

                    def report(row, name=name):
                        emit({**row, "image": name} if args.compare else row)

                    trial(args, images[name], mode, repeat, report, key)


if __name__ == "__main__":
    main()
