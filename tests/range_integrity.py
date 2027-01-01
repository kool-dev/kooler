"""Exercise cold and repeated ranges on a single worker, including damage."""

import argparse
import os
import statistics
import tempfile
import time
from pathlib import Path

from benchmark import BUCKET, deployment, ready
from botocore.exceptions import ClientError


def check(image, root, benchmark):
    with deployment(image, False, 1, False, [root]) as (connect, _):
        clients, _ = connect()
        client = clients[0]
        ready(client.meta.endpoint_url)
        client.create_bucket(Bucket=BUCKET)
        item = {"Bucket": BUCKET, "Key": "block"}
        data = os.urandom(16 * 1024**2 + 17)
        client.put_object(**item, Body=data)

        def read(start, size):
            result = client.get_object(
                **item, Range=f"bytes={start}-{start + size - 1}"
            )
            assert result["Body"].read() == data[start : start + size]

        def rejected(**options):
            try:
                client.get_object(**item, **options)
            except ClientError as error:
                assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 500
            else:
                raise AssertionError("served damaged block")

        start = time.monotonic()
        read(262143, 2)
        cold = time.monotonic() - start
        samples = []
        for i in range(48):
            start = time.monotonic()
            read(i * 300001, 65536)
            samples.append(time.monotonic() - start)
        read(len(data) - 17, 17)
        print(
            image,
            "cold ms",
            round(cold * 1000, 2),
            "warm median ms",
            round(statistics.median(samples) * 1000, 2),
        )
        if benchmark:
            return
        path = next((root / BUCKET).glob("*.obj"))
        with path.open("r+b") as file:
            file.seek(-1, 2)
            file.write(bytes([data[-1] ^ 1]))
        read(0, 1)
        rejected(Range="bytes=-1")
        rejected()
        data = os.urandom(len(data))
        client.put_object(**item, Body=data)
        read(0, 1)
        with path.open("r+b") as file:
            file.seek(16384 + 262144)
            file.write(bytes([data[262144] ^ 1]))
        rejected(Range="bytes=262143-262144")
        rejected(Range="bytes=262144-262144")
        assert client.head_object(**item)["ContentLength"] == len(data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="kooler:local")
    parser.add_argument("--benchmark-only", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        check(args.image, Path(directory), args.benchmark_only)
