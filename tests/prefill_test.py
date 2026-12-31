"""Damage a speculative multipart copy before the final header arrives."""

import fcntl
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from benchmark import BUCKET, MIB, deployment, ready
from chunk_recovery import corrupt_chunk, wait_for
from large_ha_bench import log
from recovery_bench import seed


def run(root):
    os.environ["KOOLER_HA_CHUNKS"] = "1"
    volumes = seed(root, 0)
    with deployment("kooler:local", True, 4, True, volumes) as (connect, nodes):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        client = clients[leader]
        item = {"Bucket": BUCKET, "Key": "assembled"}
        upload = client.create_multipart_upload(**item)["UploadId"]
        body = os.urandom(16 * MIB + 7)
        part = client.upload_part(**item, UploadId=upload, PartNumber=1, Body=body)
        followers = [i for i in range(3) if i != leader]
        caches = [volumes[i] / ".raft/prefill" for i in followers]
        with ThreadPoolExecutor(1) as pool:
            with (volumes[leader] / ".work/.lock").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH)
                done = pool.submit(
                    client.complete_multipart_upload,
                    **item,
                    UploadId=upload,
                    MultipartUpload={
                        "Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]
                    },
                )
                wait_for(lambda: all(any(d.glob("?" * 64)) for d in caches))
                assert not done.done()
                assert client.list_objects_v2(Bucket=BUCKET)["KeyCount"] == 0
                corrupt_chunk(next(caches[0].glob("?" * 64)))
            done.result(timeout=45)
        for i, cached in zip(followers, ["false", "true"], strict=True):
            assert f"prefilled={cached}" in log(nodes[i])
            assert clients[i].get_object(**item)["Body"].read() == body
        print("Private follower copies: damaged copy rebuilt, intact copy verified")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp))
