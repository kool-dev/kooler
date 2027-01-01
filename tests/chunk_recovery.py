"""Interrupt encrypted Raft transfers on isolated local Docker volumes."""

import fcntl
import hashlib
import http.client
import json
import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from urllib.parse import urlsplit

from benchmark import BUCKET, MIB, deployment, docker, ready
from botocore.exceptions import ClientError
from get_part_test import check
from large_ha_bench import log
from recovery_bench import seed


def wait_for(check):
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.005)
    raise AssertionError("timed out waiting for " + str(check))


def manifest(path, name):
    root = hashlib.sha256(
        f"kooler-chunks-v1:{path.stat().st_size}:{len(name)}:{name}".encode()
    )
    with path.open("rb") as stream:
        while chunk := stream.read(4 * MIB):
            root.update(hashlib.sha256(chunk).hexdigest().encode())
    return root.hexdigest()


def corrupt_chunk(path):
    with path.open("r+b") as stream:
        stream.seek(5 * MIB)
        byte = stream.read(1)[0]
        stream.seek(-1, 1)
        stream.write(bytes([byte ^ 1]))


def complete(client, followers, work):
    item = {"Bucket": BUCKET, "Key": "assembled"}
    upload = dict(
        **item,
        UploadId=client.create_multipart_upload(**item, ChecksumAlgorithm="SHA256")[
            "UploadId"
        ],
    )
    client.upload_part(
        **upload, PartNumber=1, Body=b"obsolete", ChecksumAlgorithm="SHA256"
    )
    blocks = [os.urandom(5 * MIB + 7), os.urandom(4 * MIB + 1)]
    parts = []
    for number, block in enumerate(blocks, 1):
        part = client.upload_part(
            **upload, PartNumber=number, Body=block, ChecksumAlgorithm="SHA256"
        )
        parts.append(
            {
                "PartNumber": number,
                "ETag": part["ETag"],
                "ChecksumSHA256": part["ChecksumSHA256"],
            }
        )
    before = [len(log(node)) for node in followers]
    request = dict(**upload, MultipartUpload={"Parts": parts})
    # A shared reader prevents publication. The leader must still finish
    # building the private object, without consuming the upload.
    with ThreadPoolExecutor(1) as pool:
        with (work / ".lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            future = pool.submit(client.complete_multipart_upload, **request)
            size = sum(map(len, blocks))
            wait_for(
                lambda: (
                    future.done()
                    or any(
                        p.stat().st_size >= size
                        for p in (work / ".staging").glob("*.partial")
                    )
                )
            )
            assert not future.done()
            assert (work / BUCKET / f"upload-{upload['UploadId']}" / "info").exists()
        done = future.result(timeout=30)
    sent = 0
    for node, start in zip(followers, before, strict=True):
        lines = log(node)[start:]
        stages = re.findall(r"ha_ms stage bytes=(\d+)", lines)
        assert len(stages) == 1 and int(stages[0]) < 20000, lines
        assert "ha_ms follower bytes=" in lines
        sent += int(stages[0])
    assert client.complete_multipart_upload(**request)["ETag"] == done["ETag"]
    print(
        f"Encrypted completion reused both parts on both followers: {sent} stage bytes"
    )
    return upload, blocks, parts, done["ETag"]


def abort_race(client, block):
    item = {"Bucket": BUCKET, "Key": "race"}
    upload = dict(**item, UploadId=client.create_multipart_upload(**item)["UploadId"])
    part = client.upload_part(**upload, PartNumber=1, Body=block)
    start = Barrier(2, timeout=10)

    def attempt(call, **kwargs):
        start.wait()
        try:
            call(**upload, **kwargs)
            return True
        except ClientError as exc:
            assert exc.response["Error"]["Code"] == "NoSuchUpload", exc
            return False

    with ThreadPoolExecutor(2) as pool:
        abort = pool.submit(attempt, client.abort_multipart_upload)
        done = attempt(
            client.complete_multipart_upload,
            MultipartUpload={"Parts": [{"ETag": part["ETag"], "PartNumber": 1}]},
        )
        assert done != abort.result()
    return done


def main(root):
    key = root / "key"
    key.write_bytes(os.urandom(32))
    os.environ["KOOLER_HA_CHUNKS"] = "1"
    volumes = seed(root, 0)
    raft = [v / ".raft" for v in volumes]
    with deployment("kooler:local", True, 4, True, volumes, key) as (connect, nodes):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        lag = (leader + 1) % 3
        other = (leader + 2) % 3
        item = {"Bucket": BUCKET, "Key": "resume"}
        body = os.urandom(128 * MIB + 17)
        partial = raft[lag] / "incoming"
        client = clients[leader]
        url = urlsplit(client.generate_presigned_url("put_object", Params=item))
        conn = http.client.HTTPConnection(url.netloc, timeout=30)
        try:
            conn.putrequest("PUT", url.path + "?" + url.query)
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders()
            conn.send(body[: 24 * MIB])
            # Leave the request incomplete. Neither the mutable header nor
            # the remaining 104 MiB can have reached a follower yet.
            for voter in (lag, other):
                path = raft[voter] / "incoming"
                wait_for(
                    lambda path=path: path.exists() and path.stat().st_size >= 24 * MIB
                )
                stage = next((volumes[leader] / ".work/.staging").glob("*.partial"))
                with path.open("rb") as f, stage.open("rb") as source:
                    assert f.read(4 * MIB) == bytes(4 * MIB)
                    source.seek(4 * MIB)
                    for _ in range(20):
                        assert f.read(MIB) == source.read(MIB)
            assert client.list_objects_v2(Bucket=BUCKET)["KeyCount"] == 0
            # Damage the surviving peer's early copy too. The final live
            # transfer must repair it before it can form a majority.
            corrupt_chunk(raft[other] / "incoming")
            docker("kill", nodes[lag])
            conn.send(body[24 * MIB :])
            response = conn.getresponse()
            if response.status != 200:
                for i in (leader, other):
                    print(
                        "voter",
                        i,
                        (raft[i] / "state").read_text(),
                        log(nodes[i])[-3000:],
                    )
            assert response.status == 200, response.read()
        finally:
            conn.close()
        saved = partial.stat().st_size
        assert saved == 24 * MIB, saved
        corrupt_chunk(partial)
        index = json.loads((raft[leader] / "state").read_text())["commit"]
        docker("start", nodes[lag])
        wait_for(
            lambda: json.loads((raft[lag] / "state").read_text())["commit"] >= index
        )
        # Replace the header hole and the deliberately damaged extent.
        reused = (saved // (4 * MIB) - 2) * 4 * MIB
        assert f"ha_ms chunks reused={reused}\n" in log(nodes[lag])
        assert "ha_ms batch bytes=" in log(nodes[lag])
        assert not partial.exists()
        roots = set()
        for directory in raft:
            entry = directory / f"e{index}"
            files = json.loads((entry / "entry").read_text())["files"]
            for i, file in enumerate(files):
                if file["name"].endswith(".obj"):
                    assert file["chunks"] == manifest(entry / str(i), file["name"])
                    roots.add(file["chunks"])
                    break
            else:
                raise AssertionError(files)
        assert len(roots) == 1
        original = next(iter(roots))
        print(
            f"Commit {index}: saved {saved}, reused {reused}, repaired damaged chunk; three matching manifests"
        )
        clients, _ = connect()  # Docker may reassign the restarted voter's port.
        try:
            clients[leader].put_object(
                **item, Body=body[: 32 * MIB], ContentMD5="AAAAAAAAAAAAAAAAAAAAAA=="
            )
        except ClientError as exc:
            assert exc.response["Error"]["Code"] == "BadDigest"
        else:
            raise AssertionError("accepted invalid digest")
        assert json.loads((raft[leader] / "state").read_text())["commit"] == index
        assert clients[other].get_object(**item)["Body"].read() == body
        print("Rejected overwrite left the committed generation intact")
        upload, blocks, parts, tag = complete(
            clients[leader], [nodes[lag], nodes[other]], volumes[leader] / ".work"
        )
        note = dict(**item, AnnotationName="review")
        text = "checkpoint: проверено".encode()
        saved_note = clients[leader].put_object_annotation(
            **note, AnnotationPayload=text, ChecksumAlgorithm="SHA256"
        )
        assert saved_note["ServerSideEncryption"] == "AES256"
        docker("kill", nodes[lag])
        writer = clients[leader]
        versioned = {"Bucket": "versioned-notes", "Key": "photo"}
        writer.create_bucket(Bucket=versioned["Bucket"])
        writer.put_bucket_versioning(
            Bucket=versioned["Bucket"], VersioningConfiguration={"Status": "Enabled"}
        )
        versions = {}
        for value in (b"original note", b"new note"):
            version = writer.put_object(**versioned, Body=b"same")["VersionId"]
            versions[version] = value
            writer.put_object_annotation(
                **versioned, AnnotationName="review", AnnotationPayload=value
            )
        for n in range(128):
            clients[leader].put_object(
                Bucket=BUCKET, Key="padding", Body=str(n).encode()
            )
        state = json.loads((raft[leader] / "state").read_text())
        assert state["base"] >= index
        checkpoint = raft[leader] / f"s{state['base']}"
        files = json.loads((checkpoint / "entry").read_text())["files"]
        roots = {f["chunks"] for f in files if f.get("chunks")}
        assert original in roots and len(roots) == 2
        notes = [
            i
            for i, f in enumerate(files)
            if f["name"].startswith(f"{BUCKET}/.annotations/")
        ]
        assert len(notes) == 1
        stored = (checkpoint / str(notes[0])).read_bytes()
        assert stored.startswith(b"!") and text not in stored
        print(f"Checkpoint {state['base']} preserved the manifest")
        before = len(log(nodes[lag]))
        docker("start", nodes[lag])
        wait_for(
            lambda: (
                (raft[lag] / "assembling").exists()
                and partial.exists()
                and partial.stat().st_size >= 12 * MIB
            )
        )
        docker("kill", nodes[lag])
        assert json.loads((raft[lag] / "state").read_text())["base"] < state["base"]
        docker("start", nodes[lag])
        wait_for(
            lambda: (
                json.loads((raft[lag] / "state").read_text())["commit"]
                >= state["commit"]
            )
        )
        received = raft[lag] / checkpoint.name
        assert (received / "entry").read_bytes() == (checkpoint / "entry").read_bytes()
        for i, file in enumerate(files):
            if file.get("chunks"):
                assert manifest(received / str(i), file["name"]) == file["chunks"]
        lines = log(nodes[lag])[before:]
        assert "ha_ms batch bytes=" in lines
        assert not re.search(r"ha_ms follower bytes=[1-9]\d{7,}", lines)
        clients, _ = connect()
        print(
            "Interrupted checkpoint recovered through worker; both manifests verified"
        )
        completed = abort_race(clients[leader], blocks[0])
        docker("kill", nodes[leader])
        successor = int(ready(clients[other].meta.endpoint_url).split("-")[-1])
        assert successor != leader
        try:
            result = clients[lag].get_object(Bucket=BUCKET, Key="race")
            assert completed and result["Body"].read() == blocks[0]
        except ClientError as exc:
            assert not completed and exc.response["Error"]["Code"] == "NoSuchKey"
        print("Abort and completion race: sole winner verified after leader loss")
        restored = clients[lag].get_object_annotation(**note)
        assert restored["AnnotationPayload"].read() == text
        assert restored["ChecksumSHA256"] == saved_note["ChecksumSHA256"]
        for version, value in versions.items():
            restored = clients[lag].get_object_annotation(
                **versioned, VersionId=version, AnnotationName="review"
            )
            assert restored["ObjectVersionId"] == version
            assert restored["AnnotationPayload"].read() == value
        print(
            "Distinct annotations on identical versions survived checkpoint and leader loss"
        )
        clients[successor].delete_object(
            **versioned, VersionId=next(reversed(versions))
        )
        clients[successor].delete_object_annotation(**note)
        assert clients[lag].get_object(**item)["Body"].read() == body
        for number, part in enumerate(parts, 1):
            read = check(
                clients[lag],
                upload,
                number,
                part["ETag"],
                blocks[number - 1],
                "COMPLETED",
            )
            assert read["ChecksumSHA256"] == part["ChecksumSHA256"]
        print("Leader lost: encrypted payload verified through recovered voter")
        survivor = other if successor == lag else lag
        partial = raft[survivor] / "incoming"
        with ThreadPoolExecutor(1) as pool:
            write = pool.submit(clients[successor].put_object, **item, Body=body[::-1])
            wait_for(lambda: partial.exists() and partial.stat().st_size >= 4 * MIB)
            docker("kill", nodes[successor])
            assert write.exception(timeout=30) is not None
        assert partial.stat().st_size < len(body)
        docker("start", nodes[leader])
        ready(clients[survivor].meta.endpoint_url)
        assert clients[survivor].get_object(**item)["Body"].read() == body
        result = clients[survivor].get_object(Bucket=BUCKET, Key=upload["Key"])
        assert result["ETag"] == tag and result["Body"].read() == b"".join(blocks)
        assert clients[survivor].list_object_annotations(**item)["AnnotationCount"] == 0
        promoted = clients[survivor].get_object_annotation(
            **versioned, AnnotationName="review"
        )
        assert promoted["AnnotationPayload"].read() == b"original note"
        print(
            "Encrypted annotation survived checkpoint and failover; deletion survived second leader loss"
        )
        print("Leader lost during overwrite: previous committed payload survived")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        main(Path(tmp))
