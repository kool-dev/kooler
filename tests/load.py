"""Run against an isolated local store, with an independent paginated inventory check."""

import argparse
import json
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median, quantiles

from s3 import bucket, server

parser = argparse.ArgumentParser()
parser.add_argument("--objects", type=int, default=10000)
parser.add_argument("--threads", type=int, default=8)
parser.add_argument("--size", type=int, default=4096)
args = parser.parse_args()
payload = bytes(args.size)
keys = [f"bench/{i:012}" for i in range(args.objects)]

processes = []
with (
    tempfile.TemporaryDirectory() as data,
    server(data, processes=processes) as (client, _),
):
    client.create_bucket(Bucket=bucket)

    def put(key):
        client.put_object(Bucket=bucket, Key=key, Body=payload)

    def get(key):
        assert client.get_object(Bucket=bucket, Key=key)["Body"].read() == payload

    def timed(key):
        start = time.perf_counter()
        operation(key)
        return (time.perf_counter() - start) * 1000

    with ThreadPoolExecutor(args.threads) as pool:
        for operation in (put, get):
            start = time.perf_counter()
            timings = list(pool.map(timed, keys))
            elapsed = time.perf_counter() - start
            print(
                json.dumps(
                    {
                        "op": operation.__name__,
                        "ops_per_second": len(keys) / elapsed,
                        "p50_ms": median(timings),
                        "p99_ms": quantiles(timings, n=100)[98],
                    }
                )
            )
    start = time.perf_counter()
    pages = client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix="bench/"
    )
    assert [item["Key"] for page in pages for item in page["Contents"]] == keys
    print(json.dumps({"listed": len(keys), "seconds": time.perf_counter() - start}))
    pid = processes[0].pid
    workers = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
    pss = sum(
        int(line.split()[1])
        for proc in [pid, *workers]
        for line in Path(f"/proc/{proc}/smaps_rollup").read_text().splitlines()
        if line.startswith("Pss:")
    )
    print(json.dumps({"workers": len(workers), "server_pss_kib": pss}))
