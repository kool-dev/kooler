"""Disposable QEMU guest power-loss test."""

import json
import os
import re
import signal
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import boto3
import pexpect
from botocore.config import Config
from botocore.exceptions import ClientError, ConnectionClosedError, HTTPClientError

BUCKET = "power-test"
ITEM = {"Bucket": BUCKET, "Key": "history"}


@contextmanager
def boot(first=False):
    args = [
        "-accel",
        "tcg",
        "-cpu",
        "max",
        "-smp",
        "3",
        "-m",
        "768",
        "-display",
        "none",
        "-serial",
        "stdio",
        "-monitor",
        "none",
        "-no-reboot",
        "-kernel",
        "kernel",
        "-initrd",
        "initrd",
    ]
    args += [
        "-append",
        f"console=ttyS0 quiet panic=1 KOOLER_BOOTSTRAP={int(first)}",
        "-nic",
        "user,model=virtio-net-pci,"
        + ",".join(f"hostfwd=tcp:127.0.0.1:{9000 + i}-:{9000 + i}" for i in range(4)),
    ]
    for i in range(4):
        args += ["-drive", f"file={i}.raw,format=raw,if=virtio,cache=none"]
    vm = pexpect.spawn(
        "qemu-system-x86_64", args, encoding="utf-8", timeout=60, echo=False
    )
    try:
        vm.expect_exact("GUEST_READY")
        yield vm
    except Exception:
        print("Guest serial output:", vm.before[-4096:])
        raise
    finally:
        if vm.isalive():
            vm.kill(signal.SIGKILL)
            vm.wait()
        vm.close()


def command(vm, op, i):
    vm.sendline(f"{op} {i}")
    vm.expect_exact("DONE")
    return vm.before.strip().replace("\r", "")


def client(i):
    return boto3.client(
        "s3",
        endpoint_url=f"http://127.0.0.1:{9000 + i}",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="secret",
        config=Config(
            signature_version="s3v4", retries={"max_attempts": 0}, read_timeout=12
        ),
    )


def ready(i=0):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{9000 + i}/.kooler/ready", timeout=3
            ) as r:
                return i if i == 3 else int(r.headers["X-Kooler-Leader"][-1])
        except OSError:
            time.sleep(0.3)
    raise TimeoutError("no quorum")


def state(vm, i, op="state"):
    text = command(vm, op, i)
    if op == "cursor" and "{" not in text:
        return {}
    return json.loads(text[text.index("{") : text.rindex("}") + 1])


def check_catalog(vm, i, current):
    rows = [
        f"{key}|{version}|{len(body)}|1"
        for key, (version, body) in sorted(current.items())
    ]
    usage = sum(len(body) for _, body in current.values())
    result = command(vm, "sql", i).splitlines()
    assert result[-len(rows) - 3 :] == ["ok", str(usage), "0", *rows], result
    print(
        f"Volume {i}: SQLite integrity ok, {len(rows)} encrypted keys, {usage} bytes, no pending writes"
    )


def create(s3):
    s3.create_bucket(Bucket=BUCKET)
    s3.put_bucket_versioning(
        Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
    )


def put(s3, key, body):
    result = s3.put_object(Bucket=BUCKET, Key=key, Body=body)
    assert result["ServerSideEncryption"] == "AES256"
    return result["VersionId"], body


def verify(vm, leader, versions, marker, current):
    s3 = client(leader)
    history = s3.list_object_versions(Bucket=BUCKET)
    assert not history["IsTruncated"]
    assert [(v["Key"], v["VersionId"]) for v in history["DeleteMarkers"]] == [
        ("history", marker)
    ]
    expected = {("history", v): body for v, body in versions}
    expected.update({(k, v): body for k, (v, body) in current.items()})
    for row in history["Versions"]:
        key, version = row["Key"], row["VersionId"]
        if key in ("trigger", "checkpoint-full") and key not in current:
            # The checkpoint trigger committed before the caller lost its reply.
            current[key] = (version, b"x")
            expected[key, version] = b"x"
        assert row["IsLatest"] == (current[key][0] == version)
        assert s3.get_object(Bucket=BUCKET, Key=key, VersionId=version)[
            "Body"
        ].read() == expected.pop((key, version))
    assert not expected and "trigger" in current
    commit = state(vm, leader)["commit"]
    for i in range(3):
        deadline = time.monotonic() + 45
        while state(vm, i, "cursor").get("index") != commit:
            if time.monotonic() > deadline:
                raise TimeoutError(f"voter {i} did not apply {commit}")
            time.sleep(0.25)
        disk = state(vm, i)
        assert disk["base"] >= 128 and disk["commit"] == disk["last"] == commit, disk
        check_catalog(vm, i, current)
    print(
        f"All {len(history['Versions'])} versions and delete marker verified at commit {commit}"
    )


def failed_write(error):
    if isinstance(error, ClientError):
        assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 503, error
        return "HTTP 503"
    assert isinstance(error, ConnectionClosedError), error
    return "connection closed"


def exhaust_log(vm, leader):
    followers = [i for i in range(3) if i != leader]
    cut = state(vm, leader)["commit"]
    for i in followers:
        assert "LOG_LIMIT" in command(vm, "limit", i)
    try:
        client(leader).put_object(**ITEM, Body=os.urandom(2 * 1024 * 1024))
    except (ClientError, ConnectionClosedError) as exc:
        outcome = failed_write(exc)
    else:
        raise AssertionError("acknowledged overwrite without durable majority")
    disk = state(vm, leader)
    assert disk["last"] == cut + 1 and disk["commit"] == cut, disk
    for i in followers:
        disk = state(vm, i)
        assert disk["last"] == disk["commit"] == cut, disk
        partial = command(vm, "partial", i)
        assert "No space left on device" in partial, partial
        size = max(map(int, re.findall(r"PARTIAL (\d+)", partial)))
        assert 131072 <= size < 2 * 1024 * 1024, partial
        print(f"Full follower {i}: partial Raft file {size} bytes, commit {cut}")
    print(f"No acknowledgement for overwrite at {cut + 1}: {outcome}")
    return followers


def exhaust_checkpoint(vm, leader, current):
    s3 = client(leader)
    states = [state(vm, i) for i in range(3)]
    before = states[leader]
    target = before["base"] + 128
    for n in range(before["commit"] + 1, target):
        key = f"checkpoint/{n}"
        current[key] = put(s3, key, b"c")
    assert state(vm, leader)["commit"] == target - 1
    with ThreadPoolExecutor(1) as pool:
        vm.sendline(f"exhaust {leader}")
        pending = pool.submit(put, s3, "checkpoint-full", b"x")
        vm.expect_exact("CHECKPOINT_IN_PROGRESS", timeout=15)
        vm.expect_exact("No space left on device")
        vm.expect_exact("CHECKPOINT_FAILED")
        vm.expect_exact("DONE")
        outcome = failed_write(pending.exception(timeout=15))
    disk = state(vm, leader)
    assert disk["base"] == before["base"] and disk["commit"] == target, disk
    print(
        f"Full checkpoint at commit {target}: previous base {disk['base']} intact, {outcome}"
    )
    return [disk["base"] for disk in states]


def main():
    versions = []
    current = {}
    with ThreadPoolExecutor(1) as pool, boot(True) as vm:
        command(vm, "single", 3)
        for i in range(3):
            command(vm, "start", i)
        leader = ready()
        s3 = client(leader)
        create(s3)
        single = client(ready(3))
        create(single)
        standalone = [put(single, "history", os.urandom(8193))]
        for n in range(4):
            body = os.urandom(4097 + n)
            versions.append(put(s3, "history", body))
            if n == 1:
                marker = s3.delete_object(**ITEM)["VersionId"]
        current["history"] = versions[-1]
        before = state(vm, leader)
        assert before["base"] == 0
        for n in range(127 - before["commit"]):
            key = f"padding/{n}"
            current[key] = put(s3, key, b"p")
        assert state(vm, leader)["commit"] == 127
        standalone.append(put(single, "history", os.urandom(8195)))
        vm.sendline(f"arm {leader}")
        pending = pool.submit(s3.put_object, Bucket=BUCKET, Key="trigger", Body=b"x")
        vm.expect_exact("CHECKPOINT_IN_PROGRESS", timeout=15)
        assert not pending.done()
        print(f"Cutting guest power during checkpoint 128 on store-{leader}")
    assert isinstance(pending.exception(), HTTPClientError)

    with boot() as vm:
        command(vm, "single", 3)
        single = client(ready(3))
        for version, body in standalone:
            assert single.get_object(**ITEM, VersionId=version)["Body"].read() == body
        check_catalog(vm, 3, {"history": standalone[-1]})
        previous = state(vm, leader)
        assert previous["commit"] == 128 and previous["base"] == 0
        print("Recovered committed entry 128 with the previous checkpoint still active")
        command(vm, "start", leader)
        time.sleep(5)
        minority = client(leader)
        for call in [minority.get_object, minority.delete_object, minority.put_object]:
            try:
                call(**ITEM)
            except ClientError as e:
                assert e.response["ResponseMetadata"]["HTTPStatusCode"] == 503
            else:
                raise AssertionError("isolated voter served request")
        assert state(vm, leader)["commit"] == 128
        print("Isolated voter refused GET, DELETE and PUT at commit 128")
        for i in range(3):
            if i != leader:
                command(vm, "start", i)
        leader = ready()
        verify(vm, leader, versions, marker, current)
        versions.append(put(client(leader), "history", os.urandom(65539)))
    current["history"] = versions[-1]
    print("Cut guest power immediately after acknowledged overwrite")
    with boot() as vm:
        for i in range(3):
            command(vm, "start", i)
        leader = ready()
        verify(vm, leader, versions, marker, current)
        followers = exhaust_log(vm, leader)

    with boot() as vm:
        # Elect from the two matching prefixes before the old leader can
        # replicate its longer, uncommitted suffix.
        for i in followers:
            command(vm, "release", i)
            command(vm, "start", i)
        winner = ready(followers[0])
        command(vm, "start", leader)
        verify(vm, winner, versions, marker, current)
        bases = exhaust_checkpoint(vm, winner, current)

    with boot() as vm:
        command(vm, "release", winner)
        for i in range(3):
            command(vm, "start", i)
        leader = ready()
        versions.append(put(client(leader), "history", os.urandom(8197)))
        current["history"] = versions[-1]
        verify(vm, leader, versions, marker, current)
        # Each follower compacts after local replay, so the bases can differ.
        for i, base in enumerate(bases):
            disk = state(vm, i)
            assert base + 128 <= disk["base"] <= disk["commit"], disk
            print(f"Voter {i}: checkpoint {base} -> {disk['base']}")
        assert "checkpoint-full" in current
        print("Recovered checkpoint on all voters and verified a new overwrite")


if __name__ == "__main__":
    main()
