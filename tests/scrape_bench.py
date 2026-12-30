"""Measure standalone PUTs under continuous Prometheus scrapes on Linux."""

import json
import os
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from s3 import server


def p95(samples):
    return round(sorted(samples)[(95 * len(samples) - 1) // 100] * 1000, 3)


def anonymous(pid):
    children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
    return sum(
        int(line.split()[1])
        for proc in [pid, *children]
        for line in Path(f"/proc/{proc}/status").read_text().splitlines()
        if line.startswith("RssAnon:")
    )


def trial(data, count, mode):
    processes = []
    with server(
        data,
        processes=processes,
        KOOLER_WORKERS="4",
        KOOLER_METRICS_TOKEN="bench",
        KOOLER_METRICS_BUCKETS=str(int(mode == "labels")),
    ) as (client, url):
        pid = processes[0].pid
        request = urllib.request.Request(
            url + "/.kooler/metrics", headers={"Authorization": "Bearer bench"}
        )
        stop = Event()
        reads, writes, memory = [], [], []

        def scrape():
            while not stop.is_set():
                start = time.monotonic()
                with urllib.request.urlopen(request, timeout=10) as response:
                    body = response.read()
                reads.append(time.monotonic() - start)
                assert f"kooler_storage_live_objects {count}\n".encode() in body
                assert f"kooler_storage_live_bytes {count}\n".encode() in body
                labels = count if mode == "labels" else 0
                assert body.count(b"kooler_bucket_live_bytes{") == labels

        def sample():
            while not stop.wait(0.005):
                memory.append(anonymous(pid))

        def write():
            client.put_object(Bucket="bench-0", Key="key", Body=b"x")

        for _ in range(10):
            write()
        memory.append(anonymous(pid))
        with ThreadPoolExecutor(2) as pool:
            monitor = pool.submit(sample)
            if mode != "idle":
                reader = pool.submit(scrape)
            try:
                while len(writes) < 300 or (mode != "idle" and len(reads) < 30):
                    if mode != "idle" and reader.done():
                        reader.result()
                    start = time.monotonic()
                    write()
                    writes.append(time.monotonic() - start)
            finally:
                stop.set()
            monitor.result()
            if mode != "idle":
                reader.result()
        print(
            json.dumps(
                {
                    "binary": Path("kooler").resolve().name,
                    "buckets": count,
                    "mode": mode,
                    "puts": len(writes),
                    "put_p95_ms": p95(writes),
                    "scrapes": len(reads),
                    "scrape_p95_ms": p95(reads) if reads else None,
                    "peak_anon_kib": max(memory),
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    binaries = [Path(name).resolve() for name in sys.argv[1:] or ["./kooler"]]
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        data = Path(tmp) / "data"
        previous = 0
        for count in (100, 5000):
            Path("kooler").symlink_to(binaries[0])
            with server(data, KOOLER_WORKERS="4") as (s3, _):
                for n in range(previous, count):
                    s3.create_bucket(Bucket=f"bench-{n}")
                    s3.put_object(Bucket=f"bench-{n}", Key="key", Body=b"x")
            Path("kooler").unlink()
            previous = count
            for turn in range(3):
                for binary in binaries[:: (-1) ** turn]:
                    Path("kooler").symlink_to(binary)
                    for mode in ("idle", "totals", "labels"):
                        trial(data, count, mode)
                    Path("kooler").unlink()
