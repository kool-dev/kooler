"""Walk a recovered HA bucket with ListObjectsV2 on local Linux Docker."""

import argparse
import json
import math
import os
import shutil
import sys
import tempfile
import time
from contextlib import redirect_stdout
from pathlib import Path

from benchmark import BUCKET, deployment, docker, measure
from recovery_bench import recover, seed, wait_prefix

PAGE = 1000


def walk(client, count):
    request = {"Bucket": BUCKET, "MaxKeys": PAGE}
    times = []
    seen = 0
    while seen < count:
        start = time.perf_counter()
        page = client.list_objects_v2(**request)
        times.append((time.perf_counter() - start) * 1000)
        objects = page.get("Contents", [])
        if len(objects) != min(PAGE, count - seen) or page["KeyCount"] != len(objects):
            raise ValueError(f"Unexpected page size after {seen} keys: {len(objects)}")
        for obj in objects:
            seen += 1
            if obj["Key"] != f"k{seen:08}" or obj["Size"] != 0:
                raise ValueError(f"Unexpected object at {seen}: {obj}")
        token = page.get("NextContinuationToken")
        if page["IsTruncated"] != (seen < count) or bool(token) != (seen < count):
            raise ValueError(f"Invalid pagination after {seen} keys")
        request["ContinuationToken"] = token
    return times


def main(count):
    if not 2 <= count <= 99_999_999:
        raise ValueError("Expected 2 to 99,999,999 keys")
    if shutil.disk_usage(".").free < 10 * 1024**3 + count * 20000:
        raise RuntimeError("Insufficient free space")
    tag = os.environ.get("KOOLER_BENCH_IMAGE", "kooler:local")
    image = docker("image", "inspect", "--format", "{{.Id}}", tag)
    with tempfile.TemporaryDirectory(dir=".") as tmp:
        volumes = seed(Path(tmp).resolve(), count)
        print("Seeded", count, file=sys.stderr)
        with deployment(image, True, 2, False, volumes) as (connect, _):
            clients, groups = connect()
            with redirect_stdout(sys.stderr):
                leader = recover(
                    clients, groups, volumes, range(3), count, time.monotonic(), 2
                )
            for volume in volumes:
                wait_prefix(volume, 2)
            # Check the synthetic headers through the verified read path too.
            for index in (1, count):
                obj = clients[leader].get_object(Bucket=BUCKET, Key=f"k{index:08}")
                assert obj["ETag"] == '"d41d8cd98f00b204e9800998ecf8427e"'
                assert obj["Body"].read() == b""
            times, usage = measure(groups, lambda: walk(clients[leader], count))
            for volume in volumes:
                if json.loads((volume / ".raft/state").read_text())["commit"] != 2:
                    raise RuntimeError("Cluster changed during listing")
            ordered = sorted(times)
            print(
                json.dumps(
                    {
                        "image": image,
                        "op": "list_objects_v2",
                        "keys": count,
                        "pages": len(times),
                        "max_keys": PAGE,
                        "keys_per_second": count / usage["seconds"],
                        "first_ms": times[0],
                        "last_ms": times[-1],
                        "p50_ms": ordered[math.ceil(len(times) * 0.50) - 1],
                        "p95_ms": ordered[math.ceil(len(times) * 0.95) - 1],
                        "max_ms": ordered[-1],
                        **usage,
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("count", type=int, nargs="?", default=1_000_000)
    main(parser.parse_args().count)
