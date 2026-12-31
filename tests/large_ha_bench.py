"""Measure the HA publication path, independently of multipart staging."""

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, get_ident
from unittest.mock import patch

from benchmark import BUCKET, MIB, deployment, measure, ready
from botocore.awsrequest import AWSHTTPConnection


def log(node):
    return subprocess.check_output(
        ["docker", "logs", node], stderr=subprocess.STDOUT, text=True, timeout=30
    )


def run(size, trials):
    assert size >= 16 and size % 16 == 0
    body = os.urandom(size * MIB)
    expected = hashlib.sha256(body).digest()
    image = os.environ.get("KOOLER_BENCH_IMAGE", "kooler:local")
    with deployment(image, True, 4, True) as (clients, groups, nodes):
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        client = clients[leader]
        small = {"Bucket": BUCKET, "Key": "small"}
        client.create_bucket(Bucket=BUCKET)
        client.put_object(**small, Body=b"x")
        for trial in range(trials):
            for op in ("put", "complete"):
                item = {"Bucket": BUCKET, "Key": f"{op}-{trial}"}
                upload, parts = "", []
                if op == "complete":
                    upload = client.create_multipart_upload(**item)["UploadId"]
                    for offset in range(0, len(body), 16 * MIB):
                        number = len(parts) + 1
                        part = client.upload_part(
                            **item,
                            UploadId=upload,
                            PartNumber=number,
                            Body=body[offset : offset + 16 * MIB],
                        )
                        parts.append({"PartNumber": number, "ETag": part["ETag"]})
                before = [len(log(node)) for node in nodes]
                stop = Event()
                probes = []
                owner = get_ident()
                last = []
                send = AWSHTTPConnection.send

                def timed(conn, data, send=send, last=last, owner=owner):
                    send(conn, data)
                    if get_ident() == owner:
                        last[:] = [time.perf_counter()]

                def probe(stop=stop, probes=probes):
                    while not stop.is_set():
                        start = time.perf_counter()
                        assert client.head_object(**small)["ContentLength"] == 1
                        probes.append((time.perf_counter() - start) * 1000)

                def work(
                    probe=probe,
                    stop=stop,
                    last=last,
                    item=item,
                    op=op,
                    upload=upload,
                    parts=parts,
                ):
                    with ThreadPoolExecutor(1) as pool:
                        future = pool.submit(probe)
                        try:
                            start = time.perf_counter()
                            if op == "put":
                                client.put_object(**item, Body=body)
                            else:
                                client.complete_multipart_upload(
                                    **item,
                                    UploadId=upload,
                                    MultipartUpload={"Parts": parts},
                                )
                            end = time.perf_counter()
                        finally:
                            stop.set()
                            future.result()
                    return (end - start) * 1000, (end - last[0]) * 1000

                with patch.object(AWSHTTPConnection, "send", timed):
                    (elapsed, tail), usage = measure(groups, work)
                # A quorum can reply before Docker exposes the second log.
                deadline = time.monotonic() + 5
                while True:
                    lines = "\n".join(
                        log(n)[i:] for n, i in zip(nodes, before, strict=True)
                    )
                    if lines.count("ha_ms follower bytes=") >= 2:
                        break
                    if time.monotonic() >= deadline:
                        raise AssertionError(lines[-4000:])
                    time.sleep(0.05)
                assert "ha_ms batch bytes=" not in lines, lines[-4000:]
                sizes = list(map(int, re.findall(r"ha_ms follower bytes=(\d+)", lines)))
                stages = list(map(int, re.findall(r"ha_ms stage bytes=(\d+)", lines)))
                prefill = sum(map(int, re.findall(r"ha_ms prefill bytes=(\d+)", lines)))
                early = sum(map(int, re.findall(r"ha_ms stream bytes=(\d+)", lines)))
                assembled = re.findall(r"ha_ms assembled ms=(\d+)", lines)
                gaps = list(map(int, re.findall(r"ha_ms contact gap=(\d+)", lines)))
                phases = re.findall(
                    rf"ha_ms {op} .*?lock=(\d+) check=(\d+) apply=(\d+) publish=(\d+)",
                    lines,
                )
                assert len(phases) == 1, phases
                wait, check, apply, publish = map(int, phases[0])
                assert len(sizes) == 2, sizes
                if os.environ.get("KOOLER_HA_CHUNKS") == "1":
                    assert len(stages) == 2 and sum(sizes) < MIB, (stages, sizes)
                with clients[(leader + 1) % 3].get_object(**item)["Body"] as stream:
                    digest = hashlib.sha256()
                    while chunk := stream.read(MIB):
                        digest.update(chunk)
                    assert digest.digest() == expected
                print(
                    json.dumps(
                        {
                            "image": image,
                            "lock_wait_ms": wait,
                            "lock_held_ms": check + apply + publish,
                            "assembly_before_lock_ms": int(assembled[0])
                            if assembled
                            else 0,
                            "publish_ms": publish,
                            "chunks": os.environ.get("KOOLER_HA_CHUNKS") == "1",
                            "op": op,
                            "trial": trial,
                            "mib": size,
                            "elapsed_ms": round(elapsed, 2),
                            "tail_ms": round(tail, 2),
                            "peer_bytes": sum(sizes) + sum(stages) + early + prefill,
                            "prefill_bytes": prefill,
                            "prefilled_peers": lines.count("prefilled=true"),
                            "stream_bytes": early,
                            "raft_bytes": sum(sizes),
                            "stage_bytes": sum(stages),
                            "max_gap_ms": max(gaps),
                            "peak_anon_mib": round(usage["peak_anon_mib"], 2),
                            "heads": len(probes),
                            "head_p99_ms": round(
                                sorted(probes)[math.ceil(len(probes) * 0.99) - 1], 2
                            ),
                            "head_max_ms": round(max(probes), 2),
                        }
                    ),
                    flush=True,
                )


if __name__ == "__main__":
    run(*map(int, sys.argv[1:]))
