"""Disposable QEMU guest power-loss test."""

import json
import os
import re
import signal
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from urllib.parse import unquote_plus

import boto3
import pexpect
from botocore.config import Config
from botocore.exceptions import ClientError, ConnectionClosedError, HTTPClientError

BUCKET = "power-test"
ITEM = {"Bucket": BUCKET, "Key": "history"}


@contextmanager
def boot(first=False, rtc=None):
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
    if rtc:
        args += ["-rtc", f"base={rtc:%Y-%m-%dT%H:%M:%S}"]
    for i in range(4):
        args += ["-drive", f"file={i}.raw,format=raw,if=virtio,cache=none"]
    vm = pexpect.spawn(
        "qemu-system-x86_64", args, encoding="utf-8", timeout=60, echo=False
    )
    try:
        # Software emulation on shared runners can take over a minute.
        # Keep the longer deadline confined to boot, before starting Kooler.
        vm.expect_exact("GUEST_READY", timeout=120)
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
    assert result[-len(rows) - 3 :] == ["ok", f"{usage}|{len(rows)}", "0", *rows], (
        result
    )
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


def prepare_checkpoint(vm, leader, before, current, prefix, body):
    # Each setup PUT must add exactly one entry. Never retry an ambiguous
    # publication: a failed response can still leave a committed version.
    s3 = client(leader)
    target = before["base"] + 128
    expected = before["commit"]
    assert before["last"] == expected < target
    retried = False
    paused = set()
    inject = os.getenv("KOOLER_POWER_STALL") == "1"
    while expected < target - 1:
        key = f"{prefix}/{expected + 1}"
        stall = inject and expected - before["commit"] in (5, 10) and key not in paused
        if stall:
            paused.add(key)
            command(vm, "stall", leader)
        try:
            current[key] = put(s3, key, body)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ServiceUnavailable":
                raise
            disks = [state(vm, i) for i in range(3)]
            positions = [(d["term"], d["last"], d["commit"]) for d in disks]
            print(
                f"Setup 503 on {key}: leader {leader}, expected {expected}, "
                f"retry used={retried}, (term,last,commit) {positions}"
            )
            if retried or (inject and not stall):
                raise
            if any(d["term"] != before["term"] or d["last"] > expected for d in disks):
                raise
            if ready(leader) != leader:
                raise
            disk = state(vm, leader)
            if disk != dict(before, last=expected, commit=expected):
                raise
            print(f"Quorum restored without an append; retrying {key} once")
            retried = True
            continue
        if stall:
            print(f"Follower pause on {key}: PUT acknowledged without client retry")
        expected += 1
    assert state(vm, leader) == dict(before, last=target - 1, commit=target - 1)
    return target


def exhaust_checkpoint(vm, leader, current):
    s3 = client(leader)
    states = [state(vm, i) for i in range(3)]
    before = states[leader]
    target = prepare_checkpoint(vm, leader, before, current, "checkpoint", b"c")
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


AGED = "aged-cleanup"


class GuestTime(datetime):
    @classmethod
    def utcnow(cls):
        return super().utcnow() + timedelta(days=3)


def inventory(s3):
    versions = s3.list_object_versions(Bucket=AGED)
    uploads = s3.list_multipart_uploads(Bucket=AGED)
    assert not versions["IsTruncated"] and not uploads["IsTruncated"]
    assert not versions.get("DeleteMarkers")
    return (
        {(v["Key"], v["VersionId"], v["IsLatest"]) for v in versions["Versions"]},
        {(u["Key"], u["UploadId"]) for u in uploads.get("Uploads", [])},
    )


def check_archives(s3):
    short = {"Bucket": "archive-expiry", "Key": "short"}
    assert "Restore" not in s3.head_object(**short)
    try:
        s3.get_object(**short)
    except ClientError as exc:
        assert exc.response["Error"]["Code"] == "InvalidObjectState", exc
    else:
        raise AssertionError("Expired archive remained readable")
    long = s3.get_object(Bucket="archive-expiry", Key="long")
    assert long["ServerSideEncryption"] == "AES256"
    assert (
        long["Body"].read() == b"long" and 'ongoing-request="false"' in long["Restore"]
    )


def aged_cleanup(first_boot=False):
    versions = {}
    uploads = {}
    expired = set()
    stale = set()
    queue = "aged-events"

    def check_events(s3):
        wanted = {("LifecycleExpiration:Delete", k, v) for k, v, _ in expired}
        wanted.update(
            ("LifecycleTransition", k, v) for k, v, _ in versions if k == "outside"
        )
        deadline = time.monotonic() + 60
        while True:
            found = []
            for item in s3.list_objects_v2(Bucket=queue).get("Contents", []):
                msg = s3.get_object(Bucket=queue, Key=item["Key"])
                assert msg["ServerSideEncryption"] == "AES256"
                rows = json.load(msg["Body"])["Records"]
                assert 1 <= len(rows) <= 16
                for row in rows:
                    assert row["eventVersion"] == "2.3"
                    assert row["s3"]["bucket"]["name"] == AGED
                    obj = row["s3"]["object"]
                    if row["eventName"] == "LifecycleTransition":
                        detail = row["lifecycleEventData"]["transitionEventData"]
                        assert detail["destinationStorageClass"] == "GLACIER_IR"
                    found.append(
                        (row["eventName"], unquote_plus(obj["key"]), obj["versionId"])
                    )
            assert len(set(found)) == len(found) and set(found) <= wanted, found
            if set(found) == wanted:
                return
            assert time.monotonic() < deadline, wanted - set(found)
            time.sleep(0.3)

    locks = {
        "due/held": {"ObjectLockLegalHoldStatus": "ON"},
        "due/retained": {
            "ObjectLockMode": "COMPLIANCE",
            "ObjectLockRetainUntilDate": datetime.now(UTC).replace(microsecond=0)
            + timedelta(days=7),
        },
    }

    def write(key, latest, **options):
        body = os.urandom(4097)
        obj = s3.put_object(Bucket=AGED, Key=key, Body=body, **options)
        assert obj["ServerSideEncryption"] == "AES256"
        versions[key, obj["VersionId"], latest] = body

    def upload(key, **options):
        obj = s3.create_multipart_upload(Bucket=AGED, Key=key, **options)
        uid = obj["UploadId"]
        body = os.urandom(8193)
        part = s3.upload_part(
            Bucket=AGED, Key=key, UploadId=uid, PartNumber=1, Body=body
        )
        uploads[key, uid] = (part["ETag"], body)

    with boot(first_boot) as vm:
        for i in range(3):
            command(vm, "start", i)
        s3 = client(ready())
        s3.create_bucket(Bucket="archive-expiry")
        s3.create_bucket(Bucket=queue)
        # Bookworm's botocore serializes the boolean header as "True".
        s3.meta.events.register(
            "before-sign.s3.CreateBucket",
            lambda request, **_: request.headers.replace_header(
                "x-amz-bucket-object-lock-enabled", "true"
            ),
        )
        s3.create_bucket(Bucket=AGED, ObjectLockEnabledForBucket=True)
        s3.put_bucket_notification_configuration(
            Bucket=AGED,
            NotificationConfiguration={
                "QueueConfigurations": [
                    {
                        "QueueArn": f"arn:kooler:sqs:us-east-1:local:{queue}",
                        "Events": [
                            "s3:LifecycleExpiration:*",
                            "s3:LifecycleTransition",
                        ],
                    }
                ]
            },
        )
        # Leave every message pending through the first leader loss.
        s3.put_bucket_policy(
            Bucket=queue,
            Policy=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Deny",
                            "Principal": "*",
                            "Action": "s3:PutObject",
                            "Resource": f"arn:aws:s3:::{queue}/*",
                        }
                    ],
                }
            ),
        )
        # Each kind alone exceeds the 16-name batch, regardless of directory order.
        due = [f"due/{i}" for i in range(20)]
        for key in due:
            write(key, False)
            upload(key)
        expired.update(versions)
        stale.update(uploads)
        for key in [*locks, "outside"]:
            write(key, False, **locks.get(key, {}))
            upload(key, **locks.get(key, {}))
        write("due/recent", False)
        for key in [*due, *locks, "outside"]:
            write(key, True)
        for key, days in [("short", 1), ("long", 7)]:
            item = {"Bucket": "archive-expiry", "Key": key}
            s3.put_object(**item, StorageClass="DEEP_ARCHIVE", Body=key.encode())
            s3.restore_object(**item, RestoreRequest={"Days": days})
            assert s3.get_object(**item)["Body"].read() == key.encode()

    # Debian's botocore signs with datetime.utcnow(). Keep the offset local
    # to the disposable driver and the two guest boots that use this RTC.
    with patch("botocore.auth.datetime.datetime", GuestTime):
        with boot(rtc=GuestTime.utcnow()) as vm:
            for i in range(3):
                command(vm, "scan", i)
            leader = ready()
            s3 = client(leader)
            check_archives(s3)
            # An old object only becomes noncurrent today.
            write("due/recent", True)
            upload("due/recent")
            assert inventory(s3) == (versions.keys(), uploads.keys())
            rule = {
                "ID": "aged",
                "Filter": {"Prefix": "due/"},
                "Status": "Enabled",
                "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
                "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1},
            }
            transition = {
                "ID": "cooler",
                "Status": "Enabled",
                "Filter": {"And": {"Prefix": "outside", "ObjectSizeGreaterThan": 1}},
                "Transitions": [{"Days": 0, "StorageClass": "GLACIER_IR"}],
                "NoncurrentVersionTransitions": [
                    {"NoncurrentDays": 1, "StorageClass": "GLACIER_IR"}
                ],
            }
            before = state(vm, leader)["commit"]
            s3.put_bucket_lifecycle_configuration(
                Bucket=AGED, LifecycleConfiguration={"Rules": [rule, transition]}
            )
            vm.expect(r"lifecycle_expired=(\d+) ")
            first = int(vm.match.group(1))
            command(vm, "pause", leader)
            cut = state(vm, leader)["commit"]
            # One rule write and exactly one committed batch before failover.
            assert cut == before + 2, (before, cut)
            assert 0 < first < len(expired) + len(stale)
            successor = ready((leader + 1) % 3)
            assert successor != leader
            s3 = client(successor)
            check_archives(s3)
            assert not s3.list_objects_v2(Bucket=queue)["KeyCount"]
            s3.delete_bucket_policy(Bucket=queue)
            expected = (versions.keys() - expired, uploads.keys() - stale)
            deadline = time.monotonic() + 60
            while (found := inventory(s3)) != expected:
                assert time.monotonic() < deadline, found
                time.sleep(0.2)
            check_events(s3)
            commit = state(vm, successor)["commit"]
            assert commit > cut
            print(
                f"Paused store-{leader} after {first} expirations at {cut}; "
                f"store-{successor} finished at {commit}"
            )

        # Leave the rule in place but disable scans so replay alone must
        # preserve the removals, including on the previously paused voter.
        with boot(rtc=GuestTime.utcnow()) as vm:
            for i in range(3):
                command(vm, "start", i)
            s3 = client(ready())
            assert inventory(s3) == expected
            check_archives(s3)
            check_events(s3)
            print(
                "Encrypted HA: exactly 20 lifecycle deletes and 2 version transitions after denied writes, failover and reboot"
            )
            print(
                "Encrypted HA archives after 3 days, failover and reboot: 1-day expired, 7-day readable"
            )
            for i in range(3):
                deadline = time.monotonic() + 45
                while state(vm, i, "cursor").get("index", 0) < commit:
                    assert time.monotonic() < deadline, i
                    time.sleep(0.25)
            for key, version, latest in expected[0]:
                obj = s3.get_object(Bucket=AGED, Key=key, VersionId=version)
                if key == "outside":
                    assert obj["StorageClass"] == "GLACIER_IR"
                assert obj["Body"].read() == versions[key, version, latest]
                if not latest:
                    assert locks.get(key, {}).items() <= obj.items()
            for key, uid in stale:
                try:
                    s3.list_parts(Bucket=AGED, Key=key, UploadId=uid)
                except ClientError as exc:
                    assert exc.response["Error"]["Code"] == "NoSuchUpload", exc
                else:
                    raise AssertionError(uid)
            for key, uid in expected[1]:
                etag, body = uploads[key, uid]
                s3.complete_multipart_upload(
                    Bucket=AGED,
                    Key=key,
                    UploadId=uid,
                    MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": etag}]},
                )
                obj = s3.get_object(Bucket=AGED, Key=key)
                assert obj["Body"].read() == body
                assert locks.get(key, {}).items() <= obj.items()
            print(
                f"Scans off: expired {len(expired)} versions and {len(stale)} uploads; "
                f"verified {len(expected[0])} versions and {len(expected[1])} completed uploads"
            )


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
        prepare_checkpoint(vm, leader, before, current, "padding", b"p")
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


def aged_tiering(first=False):
    bucket = "tiering-test"
    queue = "tiering-events"
    body = os.urandom(131072)
    cold = {"Bucket": bucket, "Key": "photos/cold"}
    warm = {**cold, "Key": "photos/warm"}
    versioned = {**cold, "Key": "photos/version"}
    older = []
    temporary = {"Bucket": bucket, "Key": "temporary"}
    restored = []

    def restore_events(s3, version, after_restore=False):
        deadline = time.monotonic() + 30
        expected = 4 if after_restore else 3
        while True:
            keys = s3.list_objects_v2(Bucket=queue, Prefix="events/")["Contents"]
            if len(keys) >= expected:
                break
            assert time.monotonic() < deadline, keys
            time.sleep(0.2)
        assert len(keys) == expected, keys
        names = []
        for key in keys:
            msg = s3.get_object(Bucket=queue, Key=key["Key"])
            assert msg["ServerSideEncryption"] == "AES256"
            for row in json.load(msg["Body"])["Records"]:
                item = row["s3"]["object"]
                if item["key"] == "expires":
                    [marker] = s3.list_object_versions(Bucket=bucket, Prefix="expires")[
                        "DeleteMarkers"
                    ]
                    assert (
                        marker["IsLatest"] and item["versionId"] == marker["VersionId"]
                    )
                    names.append(row["eventName"])
                elif item["versionId"] == version:
                    assert item["key"] == "temporary"
                    names.append(row["eventName"])
                else:
                    assert after_restore and "glacierEventData" not in row
                    assert item["versionId"] == s3.head_object(**cold)["VersionId"]
                    names.append("tier:" + row["eventName"])
        wanted = [
            "LifecycleExpiration:DeleteMarkerCreated",
            "ObjectRestore:Post",
            "ObjectRestore:Completed",
            "ObjectRestore:Delete",
        ]
        if after_restore:
            wanted += ["tier:ObjectRestore:Post", "tier:ObjectRestore:Completed"]
        assert sorted(names) == sorted(wanted), names

    rule = {
        "Id": "cold",
        "Status": "Enabled",
        "Filter": {"And": {"Prefix": "photos/", "Tags": [{"Key": "a", "Value": "b"}]}},
        "Tierings": [
            {"Days": 90, "AccessTier": "ARCHIVE_ACCESS"},
            {"Days": 180, "AccessTier": "DEEP_ARCHIVE_ACCESS"},
        ],
    }

    def status(s3, key):
        head = s3.head_object(**key)
        assert head["StorageClass"] == "INTELLIGENT_TIERING"
        assert head["ServerSideEncryption"] == "AES256"
        return head.get("ArchiveStatus")

    def wait_for(s3, key, tier):
        end = time.monotonic() + 30
        while (found := status(s3, key)) != tier:
            assert time.monotonic() < end, (key, found, tier)
            time.sleep(0.2)

    with boot(first) as vm:
        command(vm, "single", 3)
        for i in range(3):
            command(vm, "start", i)
        for s3 in (client(ready(3)), client(ready())):
            s3.create_bucket(Bucket=bucket)
            s3.create_bucket(Bucket=queue)
            s3.put_bucket_notification_configuration(
                Bucket=bucket,
                NotificationConfiguration={
                    "QueueConfigurations": [
                        {
                            "QueueArn": f"arn:kooler:sqs:us-east-1:local:{queue}",
                            "Events": [
                                "s3:ObjectRestore:*",
                                "s3:LifecycleExpiration:DeleteMarkerCreated",
                                "s3:LifecycleTransition",
                            ],
                        }
                    ]
                },
            )
            s3.put_bucket_versioning(
                Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
            )
            s3.put_object(Bucket=bucket, Key="expires", Body=b"expire")
            s3.put_bucket_lifecycle_configuration(
                Bucket=bucket,
                LifecycleConfiguration={
                    "Rules": [
                        {
                            "ID": "expire",
                            "Status": "Enabled",
                            "Filter": {"Prefix": "expires"},
                            "Expiration": {"Days": 1},
                        }
                    ]
                },
            )
            archived = s3.put_object(**temporary, StorageClass="GLACIER", Body=b"old")
            restored.append(archived["VersionId"])
            s3.restore_object(**temporary, RestoreRequest={"Days": 1})
            s3.restore_object(**temporary, RestoreRequest={"Days": 2})
            s3.put_object(**temporary, Body=b"replacement")
            saved = s3.put_object(
                **versioned,
                StorageClass="INTELLIGENT_TIERING",
                Body=body,
                Tagging="a=b",
            )
            older.append({**versioned, "VersionId": saved["VersionId"]})
            s3.put_bucket_intelligent_tiering_configuration(
                Bucket=bucket, Id="cold", IntelligentTieringConfiguration=rule
            )
            for name in (
                "photos/cold",
                "photos/warm",
                "photos/small",
                "photos/skip",
                "other",
            ):
                s3.put_object(
                    Bucket=bucket,
                    Key=name,
                    StorageClass="INTELLIGENT_TIERING",
                    Body=body[:-1] if name.endswith("small") else body,
                    Tagging="a=c" if name.endswith("skip") else "a=b",
                )

    for days in (60, 91, 181):

        class Future(datetime):
            @classmethod
            def utcnow(cls, offset=days):
                return super().utcnow() + timedelta(days=offset)

        with (
            patch("botocore.auth.datetime.datetime", Future),
            boot(rtc=Future.utcnow()) as vm,
        ):
            command(vm, "single", 3)
            for i in range(3):
                command(vm, "scan", i)
            leader = ready()
            single = client(ready(3))
            assert "lifecycle_transitioned=" in command(vm, "maintain", 3)
            restore_events(single, restored[0])
            restore_events(client(leader), restored[1])
            for s3, prior in zip((single, client(leader)), older, strict=True):
                if days == 60:
                    assert status(s3, cold) is None
                    s3.put_object(
                        **versioned,
                        StorageClass="INTELLIGENT_TIERING",
                        Body=body,
                        Tagging="a=b",
                    )
                    assert (
                        s3.get_object(**warm, Range="bytes=0-3")["Body"].read()
                        == body[:4]
                    )
                    continue
                tier = "ARCHIVE_ACCESS" if days == 91 else "DEEP_ARCHIVE_ACCESS"
                wait_for(s3, cold, tier)
                wait_for(s3, prior, tier)
                if days == 91:
                    assert status(s3, warm) is None
                    assert status(s3, versioned) is None
                else:
                    wait_for(s3, warm, "ARCHIVE_ACCESS")
                    wait_for(s3, versioned, "ARCHIVE_ACCESS")
                for key in ("photos/skip", "photos/small", "other"):
                    assert status(s3, {**cold, "Key": key}) is None
                try:
                    s3.get_object(**cold)
                except ClientError as exc:
                    assert exc.response["Error"]["Code"] == "InvalidObjectState"
                else:
                    raise AssertionError("archived payload was readable")
                if days == 181:
                    s3.restore_object(**cold, RestoreRequest={})
            command(vm, "pause", leader)
            successor = ready((leader + 1) % 3)
            assert successor != leader
            restore_events(client(successor), restored[1], days == 181)
            print(
                f"Day {days}: one encrypted restore expiry and one lifecycle marker event after failover"
            )
            if days == 91:
                assert status(client(successor), cold) == "ARCHIVE_ACCESS"
            if days == 181:
                restore_events(single, restored[0], True)
                for s3 in (single, client(successor)):
                    assert status(s3, cold) is None
                    assert s3.get_object(**cold)["Body"].read() == body
                print(
                    "Intelligent-Tiering completion events survived failover without an expiry"
                )
            print(
                f"Encrypted standalone and HA tiering day {days}: store-{leader} -> store-{successor} passed"
            )


if __name__ == "__main__":
    main()
    aged_cleanup()
    aged_tiering()
