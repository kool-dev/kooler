"""Separate successful HA retry phases using the server's opt-in timings."""

import argparse
import json
import os
import shutil
import statistics
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Event

from benchmark import deployment, ready
from completion_bench import PROBE, summary
from completion_retry_test import OBJ, prepare
from recovery_bench import seed


def timings(node):
    log = subprocess.check_output(
        ["docker", "logs", node], stderr=subprocess.STDOUT, text=True, timeout=30
    )
    rows = []
    check = None
    publication = None
    gateway = setup = None
    for line in log.splitlines():
        if not line.startswith(("ha_us ", "ha_ms complete ")):
            continue
        _, op, *fields = line.split()
        values = {
            key: int(value) for key, value in (field.split("=") for field in fields)
        }
        # The exclusive store lock prevents another request's check between
        # this writer's check and publish. A GET only runs a check.
        if op == "post":
            gateway = values["gateway"] / 1000
        elif op == "command":
            setup = values["setup"] / 1000
        elif op == "check":
            check = {"check_majority": values["majority"] / 1000}
            if setup is not None:
                check["check_setup"] = setup
        elif op in ("publish", "publish-chunks"):
            if check is not None:
                publication = {
                    **check,
                    "publish_majority": values["majority"] / 1000,
                    "save_prefix": values["prefix"] / 1000,
                }
                if setup is not None:
                    publication["publish_setup"] = setup
            check = None
        elif op == "replay":
            assert check is not None
            publication = {
                **check,
                "publish_majority": 0,
                "publish_setup": 0,
                "save_prefix": 0,
            }
            check = None
        elif op == "complete":
            if gateway is not None:
                values["gateway"] = gateway
                gateway = None
            if publication:
                values.update(publication)
            rows.append(values)
            publication = None
    return rows


def stats(values):
    return {**summary(values), "mean": round(statistics.mean(values), 3)}


def phase(client, node, saved, count, concurrent):
    req, original = saved
    started, stop = Event(), Event()
    reads, retries = [], []

    def reader():
        while not stop.is_set():
            start = time.perf_counter()
            assert client.get_object(**PROBE)["Body"].read() == b"x"
            reads.append(1000 * (time.perf_counter() - start))
            started.set()

    offset = len(timings(node))
    with ThreadPoolExecutor(1) as pool:
        if concurrent:
            future = pool.submit(reader)
        try:
            if concurrent:
                assert started.wait(10)
            for _ in range(count):
                start = time.perf_counter()
                retry = client.complete_multipart_upload(**req)
                retries.append(1000 * (time.perf_counter() - start))
                assert retry["VersionId"] == original["VersionId"]
                assert retry["ETag"] == original["ETag"]
        finally:
            stop.set()
        if concurrent:
            future.result()
    rows = timings(node)[offset:]
    assert len(rows) == count, (len(rows), count)
    stages = ("stage", "lock", "check", "apply", "publish")
    detail = tuple(
        k
        for k in (
            "gateway",
            "check_setup",
            "check_majority",
            "publish_setup",
            "publish_majority",
            "save_prefix",
        )
        if k in rows[0]
    )
    slow = sorted(range(count), key=retries.__getitem__, reverse=True)[
        : (count + 19) // 20
    ]
    # preflush is already in stage. Match serial responses to log order.
    outside = [
        ms - sum(row[k] for k in stages) for ms, row in zip(retries, rows, strict=True)
    ]
    return {
        "concurrent": concurrent,
        "requests": count,
        "get_count": len(reads),
        "get": stats(reads) if reads else None,
        "retry": stats(retries),
        "outside": stats(outside),
        "slowest_5pct_mean": {
            k: round(statistics.mean(rows[i][k] for i in slow), 3)
            for k in stages + detail
        },
        **{k: stats([row[k] for row in rows]) for k in stages + detail},
    }


def run(image, root, count, trial, disks):
    key = root / "key"
    key.write_bytes(os.urandom(32))
    volumes = seed(root, 0)
    if disks:
        volumes = [
            shutil.copytree(source, dest / "store")
            for source, dest in zip(volumes, disks, strict=True)
        ]
    with deployment(image, True, 4, True, volumes, key) as (connect, nodes):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        client = clients[leader]
        saved = prepare(client)
        assert saved[1]["ServerSideEncryption"] == "AES256"
        client.put_object(**PROBE, Body=b"x")
        for _ in range(16):
            client.put_object(**OBJ, Body=b"live")
        state = volumes[leader] / ".raft/state"
        for concurrent in (False, True) if trial % 2 else (True, False):
            phase(client, nodes[leader], saved, 10, concurrent)
            before = json.loads(state.read_text())
            result = phase(client, nodes[leader], saved, count, concurrent)
            assert before == json.loads(state.read_text())
            assert ready(client.meta.endpoint_url).endswith(f"-{leader}")
            assert client.get_object(**OBJ)["Body"].read() == b"live"
            print(
                json.dumps(
                    {
                        "image": image,
                        "trial": trial,
                        "devices": [v.stat().st_dev for v in volumes],
                        **result,
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("images", nargs="+")
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--trials", type=int, default=4)
    parser.add_argument(
        "--volumes",
        type=Path,
        nargs=3,
        help="Three distinct mounted filesystems for disposable voter stores",
    )
    args = parser.parse_args()
    if args.volumes and len({v.stat().st_dev for v in args.volumes}) != 3:
        parser.error("Each voter needs a distinct filesystem")
    if min(args.requests, args.trials) < 1:
        parser.error("Use positive request and trial counts")
    for trial in range(1, args.trials + 1):
        for image in args.images if trial % 2 else reversed(args.images):
            with ExitStack() as stack:
                tmp = stack.enter_context(tempfile.TemporaryDirectory())
                disks = [
                    Path(
                        stack.enter_context(tempfile.TemporaryDirectory(dir=v))
                    ).resolve()
                    for v in args.volumes or []
                ]
                run(image, Path(tmp), args.requests, trial, disks)
