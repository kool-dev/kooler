"""Compare verified 1 MiB GETs through Docker's published port and bridge."""

import argparse
import hashlib
import http.client
import json
import random
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit

from compare_stores import BUCKET, IMAGES, MIB, docker, measure, store


def reads(client, group, pool, payloads, hashes, info):
    def put(i):
        client.put_object(
            Bucket=BUCKET, Key=str(i), Body=payloads[i], Metadata={"id": str(i)}
        )

    list(pool.map(put, range(len(payloads))))
    urls = [
        urlsplit(
            client.generate_presigned_url(
                "get_object", Params={"Bucket": BUCKET, "Key": str(i)}
            )
        )
        for i in range(len(payloads))
    ]
    state = threading.local()
    with ExitStack() as sockets:

        def get(i, presigned):
            i %= len(payloads)
            start = time.perf_counter()
            if presigned:
                url = urls[i]
                if not hasattr(state, "conn"):
                    state.conn = http.client.HTTPConnection(url.netloc, timeout=10)
                    sockets.callback(state.conn.close)
                state.conn.request("GET", url.path + "?" + url.query)
                body = state.conn.getresponse()
                if body.status != 200 or body.getheader("x-amz-meta-id") != str(i):
                    raise ValueError(f"Invalid response for {i}")
            else:
                result = client.get_object(Bucket=BUCKET, Key=str(i))
                body = result["Body"]
                if result["Metadata"]["id"] != str(i):
                    raise ValueError(f"Invalid metadata for {i}")
            digest = hashlib.sha256()
            with body:
                while block := body.read(256 * 1024):
                    digest.update(block)
            if digest.digest() != hashes[i]:
                raise ValueError(f"Invalid payload for {i}")
            return 1000 * (time.perf_counter() - start)

        for mode in ("boto3", "presigned"):

            def run(count, signed=mode == "presigned"):
                return list(pool.map(get, range(count), [signed] * count))

            run(32)
            count = 1024
            times, stats = measure([group], lambda run=run, count=count: run(count))
            times.sort()
            print(
                json.dumps(
                    dict(
                        **info,
                        mode=mode,
                        count=count,
                        mib_s=count / stats["seconds"],
                        p50_ms=times[511],
                        p95_ms=times[972],
                        **stats,
                    )
                ),
                flush=True,
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", help="Previous Kooler Docker image")
    args = parser.parse_args()
    payloads = [random.Random(i).randbytes(MIB) for i in range(64)]
    hashes = [hashlib.sha256(data).digest() for data in payloads]
    images = [("baseline", args.baseline), *IMAGES.items()]
    for trial in range(len(images)):
        for label, image in images[trial:] + images[:trial]:
            name = "kooler" if label == "baseline" else label
            IMAGES[name] = image
            for direct in (False, True) if trial % 2 == 0 else (True, False):
                with (
                    tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp,
                    store(name, Path(tmp), direct=direct) as (client, group),
                    ThreadPoolExecutor(4) as pool,
                ):
                    info = {
                        "store": label,
                        "trial": trial + 1,
                        "path": "bridge" if direct else "published",
                        "image": docker("image", "inspect", "-f", "{{.Id}}", image),
                    }
                    reads(client, group, pool, payloads, hashes, info)


if __name__ == "__main__":
    main()
