"""Signed retained completion retries with a concurrent reader on Linux Docker."""

import argparse
import json
import math
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from benchmark import deployment, docker, measure, ready, sample
from completion_retry_test import BUCKET, OBJ, prepare
from public_access_test import expect
from recovery_bench import seed

PROBE = {"Bucket": BUCKET, "Key": "unrelated"}


def summary(values):
    values = sorted(values)
    return {
        f"p{p}": round(values[math.ceil(len(values) * p / 100) - 1], 3)
        for p in (50, 95, 100)
    }


def trial(client, groups, saved, count):
    request, result = saved
    wrong = {
        **request,
        "MultipartUpload": {"Parts": [{"PartNumber": 1, "ETag": '"changed"'}]},
    }
    stop = Event()
    started = Event()

    def read():
        start = time.perf_counter()
        assert client.get_object(**PROBE)["Body"].read() == b"x"
        return 1000 * (time.perf_counter() - start)

    def reader():
        values = [read()]
        started.set()
        while not stop.is_set():
            values.append(read())
        return values

    def workload():
        hits, misses = [], []
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(reader)
            try:
                assert started.wait(10)
                for _ in range(count):
                    start = time.perf_counter()
                    retry = client.complete_multipart_upload(**request)
                    hits.append(1000 * (time.perf_counter() - start))
                    assert (
                        retry["VersionId"] == result["VersionId"]
                        and retry["ETag"] == result["ETag"]
                    )
                    start = time.perf_counter()
                    expect(
                        404, "NoSuchUpload", client.complete_multipart_upload, **wrong
                    )
                    misses.append(1000 * (time.perf_counter() - start))
            finally:
                stop.set()
            return hits, misses, future.result()

    idle = [read() for _ in range(count)]
    before = sample(groups)[2]
    (hits, misses, reads), stats = measure(groups, workload)
    assert client.get_object(**OBJ)["Body"].read() == b"live"
    return {
        "hit_ms": summary(hits),
        "miss_ms": summary(misses),
        "idle_get_ms": summary(idle),
        "busy_get_ms": summary(reads),
        "gets": len(reads),
        "gets_s": round(len(reads) / stats["seconds"]),
        "start_anon_mib": round(before, 2),
        "peak_anon_mib": round(stats["peak_anon_mib"], 2),
        "samples": stats["samples"],
    }


def run(args, ha, root):
    key = root / "key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o644)
    with deployment(
        args.image, ha, 4, False, seed(root, 0) if ha else None, key if ha else None
    ) as setup:
        if ha:
            connect, nodes = setup
            clients, groups = connect()
            leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        else:
            clients, groups, nodes = setup
            leader = 0
        client = clients[leader]
        saved = prepare(client)
        if ha:
            assert saved[1]["ServerSideEncryption"] == "AES256"
        client.put_object(**PROBE, Body=b"x")
        previous = 0
        for depth in args.depths:
            for _ in range(previous, depth):
                client.put_object(**OBJ, Body=b"live")
            previous = depth
            info = {"image": args.image, "ha": ha, "depth": depth, "pairs": args.pairs}
            print(
                json.dumps({**info, **trial(client, groups, saved, args.pairs)}),
                flush=True,
            )
        if ha:
            start = time.perf_counter()
            docker("kill", nodes[leader])
            successor = int(
                ready(clients[(leader + 1) % 3].meta.endpoint_url).split("-")[-1]
            )
            assert successor != leader
            elapsed = round(time.perf_counter() - start, 3)
            groups.pop(leader)
            print(
                json.dumps(
                    {
                        **info,
                        "failover_s": elapsed,
                        **trial(clients[successor], groups, saved, args.pairs),
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default="kooler:local")
    parser.add_argument("--depths", type=int, nargs="+", default=[16, 1024])
    parser.add_argument("--pairs", type=int, default=50)
    parser.add_argument("--mode", choices=["single", "ha", "both"], default="both")
    args = parser.parse_args()
    if (
        args.pairs < 1
        or min(args.depths) < 1
        or sorted(set(args.depths)) != args.depths
    ):
        parser.error("Use positive pair count and increasing positive depths")
    for ha in (False, True):
        if args.mode in ("both", "ha" if ha else "single"):
            with tempfile.TemporaryDirectory() as tmp:
                run(args, ha, Path(tmp))
