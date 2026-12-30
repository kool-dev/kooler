"""Exercise real leader loss, follower routing and quorum loss in disposable kind workers."""

import base64
import fcntl
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
import bucket_encryption_test as defaults
import bucket_metrics_test as metrics
import bucket_replication_test as replicas
import default_class_test as classes
import get_part_test as parts
import keys_test as keys
import logging_test as logs
import notifications_test as events
import ownership_test as ownership
import public_access_test as access_block
import request_payment_test as payment
import site_test as site
import transitions_test as tiers
import visibility_test as assets
import website_test as website
from botocore.config import Config
from botocore.exceptions import ClientError, ConnectionClosedError, ReadTimeoutError
from buckets_test import first_page, resume
from cors_test import RULES, missing, preflight


def run(*args):
    return subprocess.check_output(args, env=env, text=True, timeout=300).strip()


def kube(*args):
    return run("kubectl", *args)


def state(pod):
    return json.loads(kube("exec", pod, "--", "/kooler", "cluster-status"))


def gateway_continue(s3):
    item = {"Bucket": "empty-bucket", "Key": "gateway/a + b"}
    url = urllib.parse.urlsplit(s3.generate_presigned_url("put_object", Params=item))
    body = os.urandom(4 * 1024 * 1024 + 17)
    with (
        socket.create_connection((url.hostname, url.port), timeout=10) as conn,
        conn.makefile("rb") as reply,
    ):
        conn.sendall(
            f"PUT {url.path}?{url.query} HTTP/1.1\r\nHost: {url.netloc}\r\n"
            f"Expect: 100-continue\r\nContent-Length: {len(body)}\r\n\r\n".encode()
        )
        assert reply.readline() == b"HTTP/1.1 100 Continue\r\n"
        assert reply.readline() == b"\r\n"
        conn.sendall(body)
        assert reply.readline().startswith(b"HTTP/1.1 200 ")
    # A fully flushed stage must still pass the conditional write check.
    try:
        s3.put_object(**item, Body=body[:-17], IfNoneMatch="*")
        raise AssertionError("conditional overwrite replaced the original")
    except ClientError as error:
        assert error.response["Error"]["Code"] == "PreconditionFailed", error
    assert s3.get_object(**item)["Body"].read() == body
    s3.delete_object(**item)
    print("Signed 4 MiB + 17 byte PUT, 100 Continue and conditional refusal passed")


@contextmanager
def connect(pod):
    with subprocess.Popen(
        ["kubectl", "port-forward", "--address=127.0.0.1", f"pod/{pod}", ":9000"],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            line = proc.stdout.readline()
            assert line.startswith("Forwarding from 127.0.0.1:"), line
            with closing(
                boto3.client(
                    "s3",
                    endpoint_url=f"http://{line.split()[2]}",
                    aws_access_key_id="test",
                    aws_secret_access_key=secret,
                    region_name="us-east-1",
                    config=Config(
                        signature_version="s3v4",
                        # The standalone mirror closes idle keep-alive sockets.
                        # Never retry a voter request across an election.
                        retries={"max_attempts": 3 if pod == "mirror" else 0},
                        read_timeout=15,
                    ),
                )
            ) as client:
                yield client
        finally:
            proc.terminate()


def ready(client, exclude=None):
    end = time.monotonic() + 45
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(
                client.meta.endpoint_url + "/.kooler/ready", timeout=3
            ) as resp:
                leader = resp.headers["X-Kooler-Leader"]
                if leader and leader != exclude:
                    return leader
        except OSError:
            pass
        time.sleep(0.25)
    raise AssertionError(f"no quorum-ready leader via {client.meta.endpoint_url}")


SECONDARY = "copy-secondary"
OUTBOUND = {
    **replicas.CONFIG,
    "Rules": [
        *replicas.CONFIG["Rules"],
        {
            **replicas.RULE,
            "ID": "second",
            "Priority": 3,
            "Filter": {"Prefix": "docs/both"},
            "Destination": {"Bucket": "arn:aws:s3:::" + SECONDARY},
        },
    ],
}


def external_server():
    # Keep the external S3 destination reachable while any two voters pause.
    spec = {
        "spec": {
            "nodeName": cluster + "-control-plane",
            "securityContext": {"fsGroup": 65532},
            "volumes": [{"name": "data", "emptyDir": {}}],
            "containers": [
                {
                    "name": "mirror",
                    "image": "kooler:local",
                    "imagePullPolicy": "Never",
                    "env": [
                        {"name": "KOOLER_ACCESS_KEY", "value": "test"},
                        {"name": "KOOLER_SECRET_KEY", "value": secret},
                    ],
                    "volumeMounts": [{"name": "data", "mountPath": "/data"}],
                }
            ],
        }
    }
    kube(
        "run",
        "mirror",
        "--image=kooler:local",
        "--restart=Never",
        "--overrides",
        json.dumps(spec),
    )
    kube("wait", "--for=condition=Ready", "pod/mirror", "--timeout=90s")
    ip = kube("get", "pod/mirror", "-o", "jsonpath={.status.podIP}")
    return json.dumps(
        [
            {
                "url": f"http://{ip}:9000",
                "access": "test",
                "secret": secret,
                "role": replicas.ROLE,
                "source": replicas.SOURCE,
                "destination": dest,
                "delete_markers": True,
            }
            for dest in [replicas.TARGET, SECONDARY]
        ]
    )


def backlog(client):
    req = urllib.request.Request(
        client.meta.endpoint_url + "/.kooler/metrics",
        headers={"Authorization": "Bearer " + secret},
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        return int(
            re.search(rb"kooler_ha_replication_pending (-?\d+)", response.read())[1]
        )


def wait_for_copy(check, description):
    end = time.monotonic() + 40
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.25)
    raise AssertionError(description)


def versioned_target(remote, bucket):
    remote.create_bucket(Bucket=bucket)
    remote.put_bucket_versioning(
        Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
    )


def block_delivery(remote, blocked):
    if blocked:
        remote.put_bucket_policy(
            Bucket=replicas.TARGET,
            Policy=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Deny",
                            "Principal": "*",
                            "Action": "s3:PutObject",
                            "Resource": f"arn:aws:s3:::{replicas.TARGET}/*",
                        }
                    ],
                }
            ),
        )
    else:
        remote.delete_bucket_policy(Bucket=replicas.TARGET)


def remote_versions(remote, bucket):
    return remote.list_object_versions(Bucket=bucket).get("Versions", [])


@contextmanager
def pause(*pods):
    with ExitStack() as stack:
        for pod in pods:
            node = workers[pod]
            assert node.startswith(cluster + "-worker")
            run("docker", "pause", node)
            stack.callback(run, "docker", "unpause", node)
        yield


def peer_secret(name):
    run(
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-nodes",
        "-days",
        "1",
        "-subj",
        "/CN=kooler-peer",
        "-addext",
        "subjectAltName=DNS:kooler-peer",
        "-keyout",
        key,
        "-out",
        crt,
    )
    kube("create", "secret", "tls", name, f"--cert={crt}", f"--key={key}")


def scale(count):
    kube("scale", "statefulset/storage", f"--replicas={count}")
    if not count:
        kube(
            "wait",
            "--for=delete",
            "pod",
            "-l",
            "app.kubernetes.io/name=kooler",
            "--timeout=120s",
        )


def pending_identity(pod):
    end = time.monotonic() + 90
    while time.monotonic() < end:
        logs = subprocess.run(
            ["kubectl", "logs", pod, "--pod-running-timeout=5s"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=12,
        )
        match = re.search(r"pending=(2-[0-9a-f]{32})", logs.stdout)
        if match:
            return match[1]
        time.sleep(1)
    raise AssertionError("missing replacement identity")


@contextmanager
def isolated_volume(plan):
    # No Service selector or StatefulSet owner: mount the offline ordinal's
    # volume with production settings but keep it out of discovery.
    spec = json.loads(kube("get", "sts", "storage", "-o", "json"))["spec"]["template"][
        "spec"
    ]
    spec["hostname"] = "storage-2"
    spec["restartPolicy"] = "Never"
    spec["volumes"].append(
        {"name": "data", "persistentVolumeClaim": {"claimName": "data-storage-2"}}
    )
    for volume in spec["volumes"]:
        if volume["name"] == "peer":
            volume["secret"]["secretName"] = "new-peer"
    container = spec["containers"][0]
    container.pop("readinessProbe")
    for field in container["env"]:
        if field["name"] == "KOOLER_REPLACEMENT":
            field["value"] = plan
    pod = "isolated-volume"
    manifest = Path(tmp, "isolated.json")
    manifest.write_text(
        json.dumps(
            {"kind": "Pod", "apiVersion": "v1", "metadata": {"name": pod}, "spec": spec}
        )
    )
    kube("create", "-f", manifest)
    try:
        yield pod
    finally:
        kube("delete", "pod", pod, "--timeout=90s")


def check_learner(pod, identity):
    kube("wait", "--for=condition=Ready", "pod/" + pod, "--timeout=90s")
    ctx = ssl.create_default_context(cafile=str(crt))
    ctx.load_cert_chain(crt, key)
    with subprocess.Popen(
        ["kubectl", "port-forward", "--address=127.0.0.1", "pod/" + pod, ":9001"],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            port = int(proc.stdout.readline().split()[2].split(":")[1])

            def rpc(op, generation=identity):
                request = json.dumps(
                    {
                        "op": op,
                        "term": 1,
                        "id": 0,
                        "index": 42,
                        "epoch": 1,
                        "commit": 42,
                        "generation": generation,
                        "count": 1,
                    }
                ).encode()
                with (
                    socket.create_connection(("127.0.0.1", port), timeout=5) as raw,
                    ctx.wrap_socket(raw, server_hostname="kooler-peer") as conn,
                    conn.makefile("rb") as stream,
                ):
                    conn.sendall(len(request).to_bytes(4, "big") + request)
                    size = int.from_bytes(stream.read(4), "big")
                    assert 0 < size <= 4096
                    reply = json.loads(stream.read(size))
                    if not reply["want"]:
                        assert stream.read(1) == b""
                    return reply

            assert not rpc("snapshot", "initial")["want"]
            assert not rpc("vote")["ok"]
            assert rpc("append")["checkpoint"]
            # Disconnect between accepting the snapshot and receiving its files.
            assert rpc("snapshot")["want"] == 42
            assert not rpc("vote")["ok"]
            learner = state(pod)
            assert learner["learner"] and learner["last"] == 0 and learner["vote"] == 3
            print(
                "Learner refused votes before and after interrupted checkpoint",
                flush=True,
            )
        finally:
            proc.terminate()


def interrupt_replication():
    """Observe both real PVCs receiving an append before pausing the leader."""
    item = {"Bucket": bucket, "Key": "interrupted-append"}
    with connect("storage-0") as client:
        leader = ready(client)
        saved = client.put_object(**item, Body=b"committed")
    followers = [p for p in workers if p != leader]
    paths = {}
    for pod in followers:
        pv = kube("get", "pvc", f"data-{pod}", "-o", "jsonpath={.spec.volumeName}")
        spec = json.loads(kube("get", "pv", pv, "-o", "json"))["spec"]
        paths[pod] = (spec.get("hostPath") or spec["local"])["path"] + "/.raft/tmp"
    payload = b"x" * (128 * 1024 * 1024)
    with (
        connect(leader) as writer,
        connect(followers[0]) as reader,
        ThreadPoolExecutor(3) as pool,
    ):
        assert ready(reader) == leader

        # A local-path PVC lives in its kind worker. Watch the staging file
        # from outside the voter, without adding fault switches to Kooler.
        def observe(pod):
            # The archive of the old version is also sent in this entry.
            # Only the new object is large enough to cross this threshold.
            return run(
                "docker",
                "exec",
                workers[pod],
                "timeout",
                "25",
                "sh",
                "-c",
                'while :; do for f in "$1"/[0-9]*; do '
                '[ -s "$f" ] && [ "$(stat -c %s "$f")" -ge 1048576 ] && '
                '{ echo "$f"; exit; }; done; sleep 0.005; done',
                "watch",
                paths[pod],
            )

        watchers = [pool.submit(observe, pod) for pod in followers]
        upload = pool.submit(writer.put_object, **item, Body=payload)
        files = [watch.result() for watch in watchers]
        with pause(leader):
            assert not upload.done()
            received = [
                int(run("docker", "exec", workers[pod], "stat", "-c", "%s", file))
                for pod, file in zip(followers, files, strict=True)
            ]
            assert all(1048576 <= n < len(payload) for n in received), received
            successor = ready(reader, leader)
            assert reader.get_object(**item)["Body"].read() == b"committed"
            assert reader.head_object(**item)["VersionId"] == saved["VersionId"]
            recovered = reader.put_object(**item, Body=b"recovered")
        try:
            upload.result()
            raise AssertionError("old leader acknowledged an interrupted append")
        except ClientError as error:
            assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 503
        except (ConnectionClosedError, ReadTimeoutError):
            pass
    for pod in workers:
        with connect(pod) as client:
            ready(client, leader)
            assert client.get_object(**item)["Body"].read() == b"recovered"
            versions = client.list_object_versions(Bucket=bucket, Prefix=item["Key"])[
                "Versions"
            ]
            assert {v["VersionId"] for v in versions} == {
                saved["VersionId"],
                recovered["VersionId"],
            }
    print(
        f"Interrupted concurrent append ({received} bytes observed) {leader} -> {successor}; committed history recovered on all routes",
        flush=True,
    )


def lifecycle_failover():
    locked = "ha-expiry"
    plain = "ha-expiry-plain"
    keys = {f"due/{i}" for i in range(50)}
    rule = {
        "ID": "past",
        "Filter": {"Prefix": "due/"},
        "Status": "Enabled",
        "Expiration": {"Date": datetime(2000, 1, 1, tzinfo=UTC)},
    }

    def markers(s3):
        rows = s3.list_object_versions(Bucket=locked).get("DeleteMarkers", [])
        result = {r["Key"]: r["VersionId"] for r in rows}
        assert len(rows) == len(result) and result.keys() <= keys
        assert all(r["IsLatest"] for r in rows)
        return result

    def wait_for_batch(s3, *, partial=False):
        end = time.monotonic() + 40
        while time.monotonic() < end:
            found = markers(s3)
            if partial and found:
                assert len(found) < len(keys)
                return found
            if (
                not partial
                and found.keys() == keys
                and not s3.list_objects_v2(Bucket=plain)["KeyCount"]
            ):
                return found
            time.sleep(0.05)
        raise AssertionError(("incomplete expiry", len(found)))

    with connect("storage-0") as s3:
        leader = ready(s3)
    with connect(next(p for p in workers if p != leader)) as s3:
        s3.create_bucket(Bucket=plain)
        tier_before, tier_rule = tiers.prepare(s3)
        tiers.prepare_mode(s3)
        s3.put_object(Bucket=plain, Key="due/erase", Body=b"erase")
        s3.create_bucket(Bucket=locked, ObjectLockEnabledForBucket=True)
        versions = {
            k: s3.put_object(Bucket=locked, Key=k, Body=k.encode())["VersionId"]
            for k in sorted(keys)
        }
        s3.put_object(
            Bucket=locked, Key="due/hold", Body=b"held", ObjectLockLegalHoldStatus="ON"
        )
        s3.put_object(
            Bucket=locked,
            Key="due/retain",
            Body=b"retained",
            ObjectLockMode="COMPLIANCE",
            ObjectLockRetainUntilDate=datetime.now(UTC) + timedelta(days=2),
        )
        s3.put_object(Bucket=locked, Key="keep", Body=b"outside")
        for name in (plain, locked):
            s3.put_bucket_lifecycle_configuration(
                Bucket=name, LifecycleConfiguration={"Rules": [rule]}
            )
        before = wait_for_batch(s3, partial=True)
        with pause(leader):
            successor = ready(s3, leader)
            tiers.check_mode(s3)
            new_archive = {"Bucket": tiers.MODE_BUCKET, "Key": "cold/after-election"}
            s3.put_object(**new_archive, Body=b"x")
            after = wait_for_batch(s3)
            tiers.check(s3, [tier_rule])
            for _ in range(100):
                if s3.head_object(**tiers.OBJ).get("StorageClass") == "STANDARD_IA":
                    break
                time.sleep(0.2)
            tiers.verify(s3, tier_before)
            for _ in range(100):
                if s3.head_object(**new_archive).get("StorageClass") == "GLACIER":
                    break
                time.sleep(0.2)
            else:
                raise AssertionError("successor skipped small archive transition")
            tiers.verify_mode(s3)
            print(
                "Encrypted varies_by_storage_class survived failover; successor archived one byte",
                flush=True,
            )
            assert s3.head_object(**tiers.OBJ)["Expiration"].endswith(
                f'rule-id="{tier_rule["ID"]}"'
            )
            print(
                "Encrypted lifecycle And transition and generated ID survived failover",
                flush=True,
            )
            tiers.configure(s3, [tiers.AUTO_RULE])
            for _ in range(100):
                if s3.head_object(**tiers.OBJ).get("StorageClass") == tiers.INTELLIGENT:
                    break
                time.sleep(0.2)
            tiers.verify(s3, tier_before, tiers.INTELLIGENT)
            print(
                "Successor moved encrypted STANDARD_IA to INTELLIGENT_TIERING with version, checksum, tags and legal hold intact",
                flush=True,
            )
            s3.delete_bucket_lifecycle(Bucket=tiers.BUCKET)
            assert before.items() <= after.items()
            # Disable further cleanup so a lost deletion cannot be repaired
            # by a later scan and mistaken for successful log recovery.
            for name in (plain, locked):
                s3.delete_bucket_lifecycle(Bucket=name)
            committed = state(successor)["commit"]
        print(
            f"HA expiry {leader} -> {successor}: {len(before)} markers before failover, {len(after)} after; commit {committed}",
            flush=True,
        )
    for _ in range(60):
        if all(state(p)["commit"] >= committed for p in workers):
            break
        time.sleep(0.25)
    else:
        raise AssertionError("expiry commit did not reach all voters")
    scale(0)
    scale(3)
    kube("rollout", "status", "statefulset/storage", "--timeout=180s")
    for pod in workers:
        assert state(pod)["commit"] >= committed
        with connect(pod) as s3:
            ready(s3)
            missing(s3, bucket)
            access_block.absent(s3, bucket)
            ownership.missing(s3, bucket)
            assert "LoggingEnabled" not in s3.get_bucket_logging(Bucket=logs.SOURCE)
            defaults.check(s3, bucket, defaults.DEFAULT)
            preflight(s3, bucket, 403)
            assert markers(s3) == after
            tiers.verify(s3, tier_before, tiers.INTELLIGENT)
            tiers.verify_mode(s3)
            assert s3.head_object(**new_archive)["StorageClass"] == "GLACIER"
            access_block.expect(
                404,
                "NoSuchLifecycleConfiguration",
                s3.get_bucket_lifecycle_configuration,
                Bucket=tiers.BUCKET,
            )
            assert not s3.list_objects_v2(Bucket=plain)["KeyCount"]
            assert s3.get_object(Bucket=locked, Key="keep")["Body"].read() == b"outside"
            held = s3.get_object(Bucket=locked, Key="due/hold")
            assert (
                held["ObjectLockLegalHoldStatus"] == "ON"
                and held["Body"].read() == b"held"
            )
            retained = s3.get_object(Bucket=locked, Key="due/retain")
            assert (
                retained["ObjectLockMode"] == "COMPLIANCE"
                and retained["Body"].read() == b"retained"
            )
            versions_now = s3.list_object_versions(Bucket=locked)["Versions"]
            assert {
                v["Key"]: v["VersionId"] for v in versions_now if not v["IsLatest"]
            } == versions
            assert (
                s3.get_object(Bucket=locked, Key="due/0", VersionId=versions["due/0"])[
                    "Body"
                ].read()
                == b"due/0"
            )
    print(
        "HA expiry survived full restart: all three voters, unique markers, archived bytes, legal hold and COMPLIANCE passed",
        flush=True,
    )


@contextmanager
def partition(pod):
    # Filter only inter-voter packets inside the disposable kind worker.
    # The isolated process, DNS and kubectl client tunnels stay live.
    group = pod.rsplit("-", 1)[0]
    ips = {
        p: kube("get", "pod", p, "-o", "jsonpath={.status.podIP}")
        for p in (f"{group}-{i}" for i in range(3))
    }
    node = kube("get", "pod", pod, "-o", "jsonpath={.spec.nodeName}")
    assert node.startswith(cluster + "-worker")
    cmd = ("docker", "exec", node, "iptables", "-w", "5")
    with ExitStack() as cleanup:
        for peer in ips:
            if peer == pod:
                continue
            for src, dst in [(pod, peer), (peer, pod)]:
                rule = ("FORWARD", "-s", ips[src], "-d", ips[dst], "-j", "DROP")
                run(*cmd, "-I", *rule)
                cleanup.callback(run, *cmd, "-D", *rule)
        yield


def check_history(client, item, acknowledged):
    history = client.list_object_versions(Bucket=item["Bucket"], Prefix=item["Key"])
    assert not history["IsTruncated"] and not history.get("DeleteMarkers"), history
    assert [v["VersionId"] for v in history["Versions"]] == list(reversed(acknowledged))
    for version, body in acknowledged.items():
        result = client.get_object(**item, VersionId=version)
        assert result["Body"].read() == body


def disk_full():
    # Give each test voter its own hard limit. A local-path PVC's requested
    # capacity is advisory; never try to fill the worker's backing disk.
    peer_secret("full-peer")
    manifest = Path(tmp, "full.yaml")
    manifest.write_text(
        run(
            "helm",
            "template",
            "full",
            "deploy/kooler",
            "-f",
            "deploy/kooler/values-ha.yaml",
            "--set",
            "bootstrap=true,encryptionSecret=test-sse,peerSecret=full-peer",
        )
    )
    stream = kube("create", "--dry-run=client", "-f", manifest, "-o", "json")
    resources = []
    while stream:
        resource, end = json.JSONDecoder().raw_decode(stream)
        resources.append(resource)
        stream = stream[end:].lstrip()
    (sts,) = [r for r in resources if r["kind"] == "StatefulSet"]
    spec = sts["spec"]
    del spec["volumeClaimTemplates"]
    spec["template"]["spec"]["volumes"].append(
        {"name": "data", "emptyDir": {"medium": "Memory", "sizeLimit": "8Mi"}}
    )
    manifest.write_text(
        json.dumps({"apiVersion": "v1", "kind": "List", "items": resources})
    )
    kube("create", "-f", manifest)
    kube("rollout", "status", "statefulset/full", "--timeout=150s")
    item = {"Bucket": "full-test", "Key": "protected"}
    with connect("full-0") as client:
        leader = ready(client)
        client.create_bucket(Bucket=item["Bucket"])
        client.put_bucket_versioning(
            Bucket=item["Bucket"], VersioningConfiguration={"Status": "Enabled"}
        )
        body = os.urandom(3 * 1024 * 1024)
        initial = client.put_object(**item, Body=body)["VersionId"]
        metrics.usage(client, secret, item["Bucket"], len(body), 1)
        cut = state(leader)["commit"]
        # Header and encryption overhead leave less than 5 MiB for staging.
        access_block.expect(
            500, "InternalError", client.put_object, **item, Body=bytes(5 * 1024 * 1024)
        )
        assert state(leader)["commit"] == cut
    # Rejecting a body mid-upload can reset the TCP connection and make
    # kubectl exit. Verify recovery over a fresh tunnel to the same pod.
    with connect("full-0") as client:
        check_history(client, item, {initial: body})
        saved = client.put_object(**item, Body=b"recovered")["VersionId"]
        check_history(client, item, {initial: body, saved: b"recovered"})
    with (
        partition(leader),
        connect("full-1" if leader == "full-0" else "full-0") as client,
    ):
        ready(client, leader)
        check_history(client, item, {initial: body, saved: b"recovered"})
        metrics.usage(client, secret, item["Bucket"], len(b"recovered"), 1)
    print(
        "HA disk full: overwrite refused, both acknowledged versions survived leader loss",
        flush=True,
    )


def partition_usage(client):
    prefix = f'kooler_bucket_live_bytes{{bucket="{bucket}"}} '
    (line,) = (
        line for line in metrics.scrape(client, secret) if line.startswith(prefix)
    )
    return int(line.removeprefix(prefix))


@contextmanager
def pending_scrape(client):
    # Make demotion hit an established relay even on fast workers. Hold
    # back the final CRLF so the healthy leader cannot answer before the cut.
    url = urllib.parse.urlsplit(client.meta.endpoint_url)
    with socket.create_connection((url.hostname, url.port), timeout=15) as conn:
        conn.sendall(
            f"GET /.kooler/metrics HTTP/1.1\r\nHost: {url.netloc}\r\n"
            f"Authorization: Bearer {secret}\r\n".encode()
        )
        assert partition_usage(client) > 0
        yield conn


@contextmanager
def minority_upload(client, item, *, expect_continue):
    url = urllib.parse.urlsplit(
        client.generate_presigned_url("put_object", Params=item)
    )
    size = 128 * 1024
    with socket.create_connection((url.hostname, url.port), timeout=20) as conn:
        head = (
            f"PUT {url.path}?{url.query} HTTP/1.1\r\nHost: {url.netloc}\r\n"
            f"Content-Length: {size}\r\n"
        )
        if expect_continue:
            # Hold a real upload across demotion. Reading the interim reply
            # proves the old leader accepted the headers before isolation.
            conn.sendall((head + "Expect: 100-continue\r\n\r\n").encode())
            with conn.makefile("rb", buffering=0) as reply:
                assert reply.readline() == b"HTTP/1.1 100 Continue\r\n"
                assert reply.readline() == b"\r\n"
            conn.sendall(b"partial")
        else:
            # More than one gateway buffer. A reset can also kill kubectl's
            # port-forward process and break subsequent requests.
            conn.sendall((head + "\r\n").encode() + bytes(size))
        yield conn


def check_unavailable(conn):
    with http.client.HTTPResponse(conn) as response:
        response.begin()
        assert response.status == 503, response.status
        assert b"<Code>ServiceUnavailable</Code>" in response.read()
    assert conn.recv(1) == b""


def sustained_partition(round_id):
    item = {"Bucket": bucket, "Key": f"partition-history-{round_id:03}"}
    acknowledged = {}

    def write(client):
        body = os.urandom(65539)
        version = client.put_object(**item, Body=body)["VersionId"]
        assert version not in acknowledged
        acknowledged[version] = body

    with connect("storage-0") as client:
        isolated = ready(client)
        write(client)
    other = next(p for p in workers if p != isolated)
    with (
        connect(isolated) as minority,
        connect(other) as majority,
        pending_scrape(minority) as pending,
        minority_upload(minority, item, expect_continue=True) as upload,
        partition(isolated),
    ):
        cut = state(isolated)["commit"]
        successor = ready(majority, isolated)
        pending.sendall(b"\r\n")
        with http.client.HTTPResponse(pending) as response:
            response.begin()
            assert response.status == 503, response.status
            assert b"kooler_storage_" not in response.read()
        check_unavailable(upload)
        with minority_upload(minority, item, expect_continue=False) as eager:
            check_unavailable(eager)
        try:
            metrics.scrape(minority, secret)
        except urllib.error.HTTPError as exc:
            assert exc.code == 503
        else:
            raise AssertionError("isolated voter exported storage usage")
        end = time.monotonic() + 30
        rejected = 0
        while time.monotonic() < end:
            access_block.expect(
                503,
                "ServiceUnavailable",
                minority.put_object,
                **item,
                Body=b"forbidden",
            )
            access_block.expect(
                503, "ServiceUnavailable", minority.delete_object, **item
            )
            rejected += 1
            write(majority)
            time.sleep(1)
        assert len(acknowledged) >= 10
        assert state(isolated)["commit"] == cut
        check_history(majority, item, acknowledged)
        usage = partition_usage(majority)
        assert usage > 0
        committed = state(successor)["commit"]
    wait_for_copy(
        lambda: state(isolated)["commit"] >= committed,
        "isolated voter failed to catch up",
    )
    with connect(isolated) as healed:
        ready(healed)
        write(healed)
        check_history(healed, item, acknowledged)
        # The last overwrite has the same size, so both routes must agree.
        assert partition_usage(healed) == usage
    print(
        f"30s partition {isolated} -> {successor}: pending and eager PUTs, {rejected} SDK PUTs, "
        f"{rejected} DELETEs and both minority scrapes returned 503; "
        f"minority stayed at commit {cut}; {len(acknowledged)} acknowledged versions and metrics verified after healing",
        flush=True,
    )
    return item, acknowledged


def replace_voter():
    target = "storage-2"
    claim = "data-" + target
    old_uid = kube("get", "pvc", claim, "-o", "jsonpath={.metadata.uid}")
    scale(2)
    kube("wait", "--for=delete", "pod/" + target, "--timeout=90s")
    peer_secret("new-peer")
    with isolated_volume(f"2-{secrets.token_hex(16)}:initial") as pod:
        kube(
            "wait",
            "--for=jsonpath={.status.phase}=Failed",
            "pod/" + pod,
            "--timeout=90s",
        )
        assert "rejected stale volume" in kube("logs", pod)
        print(
            "Retired PVC refused the replacement identity with fresh TLS credentials",
            flush=True,
        )
    kube("delete", "pvc", claim, "--timeout=90s")
    acknowledged = os.urandom(65539)
    key_args = {"Bucket": bucket, "Key": "during-loss"}
    with connect("storage-0") as s3:
        leader = ready(s3, target)
        saved = s3.put_object(**key_args, Body=acknowledged)
        before = state(leader)
    scale(3)
    identity = pending_identity(target)
    assert kube("get", "pvc", claim, "-o", "jsonpath={.metadata.uid}") != old_uid
    assert (
        kube(
            "get", "pod", target, "-o", "jsonpath={.status.containerStatuses[0].ready}"
        )
        == "false"
    )
    print("Fresh PVC refused bootstrap; pending", identity, flush=True)
    scale(0)
    with isolated_volume(f"{identity}:{before['generation']}") as pod:
        check_learner(pod, identity)
    run(
        "helm",
        "upgrade",
        "storage",
        "deploy/kooler",
        "--reuse-values",
        "--set-string",
        f"peerSecret=new-peer,replacement={identity}:{before['generation']}",
    )
    scale(3)
    kube("rollout", "status", "statefulset/storage", "--timeout=180s")
    recovered = state(target)
    assert recovered["base"] > before["commit"], (before, recovered)
    for pod in workers:
        disk = state(pod)
        assert disk["generation"] == identity and not disk["learner"]
        assert disk["peer"] != before["peer"]
        workers[pod] = kube("get", "pod", pod, "-o", "jsonpath={.spec.nodeName}")
    print(
        f"Replacement installed checkpoint {recovered['base']} after acknowledged commit {before['commit']}",
        flush=True,
    )
    # Only the new member and leader get the next write. Stop the leader
    # before resuming the stale survivor, forcing the replacement to lead.
    with connect(target) as s3, ExitStack() as isolated:
        current = ready(s3)
        assert current != target
        follower = next(p for p in workers if p not in (target, current))
        with pause(follower):
            s3.put_object(Bucket=bucket, Key="after-replacement", Body=b"durable")
            isolated.enter_context(pause(current))
        assert ready(s3, current) == target
        assert (
            s3.get_object(**key_args, VersionId=saved["VersionId"])["Body"].read()
            == acknowledged
        )
        assert (
            s3.get_object(Bucket=bucket, Key="after-replacement")["Body"].read()
            == b"durable"
        )
        assert s3.get_object(**obj, VersionId=version)["Body"].read() == body
        assert len(s3.list_object_versions(Bucket=bucket)["DeleteMarkers"]) == 1
    print(
        "Fresh PVC elected leader; acknowledged writes before, during and after voter loss survived",
        flush=True,
    )
    rounds = int(os.environ.get("KOOLER_PARTITION_ROUNDS", "1"))
    assert 1 <= rounds <= 10
    histories = [sustained_partition(i) for i in range(rounds)]
    scale(0)
    scale(3)
    kube("rollout", "status", "statefulset/storage", "--timeout=180s")
    with connect(target) as s3:
        ready(s3)
        for history in histories:
            check_history(s3, *history)
        assert s3.get_object(**key_args)["Body"].read() == acknowledged
        assert (
            s3.get_object(Bucket=bucket, Key="after-replacement")["Body"].read()
            == b"durable"
        )
    assert all(state(p)["generation"] == identity for p in workers)
    print(
        "Replacement identity, partition history and encrypted writes survived full cluster restart",
        flush=True,
    )


def backup_volume():
    # All kind workers mount the same disposable host directory to emulate
    # an existing RWX claim. The three Raft data claims remain independent.
    manifest = Path(tmp, "backup.json")
    capacity = {"storage": "1Gi"}
    common = {"accessModes": ["ReadWriteMany"], "storageClassName": ""}
    pv = {
        "kind": "PersistentVolume",
        "apiVersion": "v1",
        "metadata": {"name": "vault"},
        "spec": {**common, "capacity": capacity, "hostPath": {"path": "/test-vault"}},
    }
    pvc = {
        "kind": "PersistentVolumeClaim",
        "apiVersion": "v1",
        "metadata": {"name": "vault"},
        "spec": {**common, "volumeName": "vault", "resources": {"requests": capacity}},
    }
    manifest.write_text(
        json.dumps({"apiVersion": "v1", "kind": "List", "items": [pv, pvc]})
    )
    kube("create", "-f", manifest)


def rejected(pod, *args):
    result = subprocess.run(
        ["kubectl", "exec", pod, "--", "/kooler", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode and "IoError" in result.stderr, result


@contextmanager
def busy_destination():
    # Hold the shared export lock across the election to make the overlap
    # deterministic even on fast tmpfs. No timing assumptions about hashing.
    with (vault / ".export-lock").open("w") as lock:
        os.fchmod(lock.fileno(), 0o666)
        fcntl.flock(lock, fcntl.LOCK_EX)
        fcntl.lockf(lock, fcntl.LOCK_EX)
        yield lock


def online_backup():
    with connect("storage-0") as s3:
        leader = ready(s3)
    follower = next(p for p in workers if p != leader)
    rejected(follower, "cluster-backup", "not-leader")
    live = {"Bucket": bucket, "Key": "concurrent"}
    pending = {"Bucket": bucket, "Key": "incomplete"}
    with connect(follower) as s3:
        ready(s3)
        s3.create_bucket(Bucket="empty-bucket", ObjectOwnership=ownership.WRITER)
        gateway_continue(s3)
        logs.configure(s3)
        keys.command(s3, "user-add", "backup-excluded", "*", "read")
        events.configure(s3)
        website.absent(s3)
        replicas.absent(s3)
        replicas.configure(s3)
        website.configure(s3)
        archived_event = events.put(s3)
        saved_log = logs.read(s3)
        defaults.configure(s3, "empty-bucket")
        classes.configure(s3, "empty-bucket")
        payment.configure(s3, "empty-bucket")
        metrics.put(s3, "empty-bucket")
        assets.private(s3)
        s3.put_object_acl(**assets.OBJ, ACL="public-read")
        assets.visible(s3)
        access_block.configure(s3, "empty-bucket")
        s3.put_bucket_cors(
            Bucket="empty-bucket", CORSConfiguration={"CORSRules": RULES}
        )
        locked = {"Bucket": "locked-bucket", "Key": "archive"}
        s3.create_bucket(Bucket=locked["Bucket"], ObjectLockEnabledForBucket=True)
        lock_config = {
            "ObjectLockEnabled": "Enabled",
            "Rule": {"DefaultRetention": {"Mode": "COMPLIANCE", "Days": 3}},
        }
        s3.put_object_lock_configuration(
            Bucket=locked["Bucket"], ObjectLockConfiguration=lock_config
        )
        lifecycle = [
            tiers.RULE,
            {
                "ID": "history",
                "Filter": {"Prefix": "old/"},
                "Status": "Enabled",
                "NoncurrentVersionExpiration": {"NoncurrentDays": 30},
            },
        ]
        s3.put_bucket_lifecycle_configuration(
            Bucket=locked["Bucket"], LifecycleConfiguration={"Rules": lifecycle}
        )
        protected = s3.put_object(**locked, Body=b"retained")["VersionId"]
        before = s3.put_object(**live, Body=b"before")["VersionId"]
        payload = os.urandom(8 * 1024 * 1024)
        # Complete before the snapshot and archive it. Restoration must carry
        # the original layout even though no upload directory survives.
        indexed = {"Bucket": bucket, "Key": "completed"}
        upload = s3.create_multipart_upload(**indexed, ChecksumAlgorithm="SHA256")
        chunks = [payload[:5242883], payload[5242883:]]
        manifest = []
        for n, chunk in enumerate(chunks, 1):
            saved = s3.upload_part(
                **indexed,
                UploadId=upload["UploadId"],
                PartNumber=n,
                Body=chunk,
                ChecksumAlgorithm="SHA256",
            )
            manifest.append(
                {
                    "PartNumber": n,
                    "ETag": saved["ETag"],
                    "ChecksumSHA256": base64.b64encode(
                        hashlib.sha256(chunk).digest()
                    ).decode(),
                }
            )
        completed = s3.complete_multipart_upload(
            **indexed, UploadId=upload["UploadId"], MultipartUpload={"Parts": manifest}
        )
        s3.put_object(**indexed, Body=b"replacement")
        indexed["VersionId"] = completed["VersionId"]
        for i in range(4):
            s3.put_object(Bucket=bucket, Key=f"payload-{i}", Body=payload)
        pending["UploadId"] = s3.create_multipart_upload(
            **pending, ChecksumAlgorithm="SHA256", ChecksumType="COMPOSITE"
        )["UploadId"]
        uploaded = s3.upload_part(
            **pending, PartNumber=1, Body=b"pending", ChecksumAlgorithm="SHA256"
        )
        digest = hashlib.sha256(b"pending").digest()
        expected = base64.b64encode(hashlib.sha256(digest).digest()).decode() + "-1"
        part = {
            "PartNumber": 1,
            "ETag": uploaded["ETag"],
            "ChecksumSHA256": base64.b64encode(digest).decode(),
        }
        cut = state(leader)["commit"]
        with (
            busy_destination() as lock,
            subprocess.Popen(
                [
                    "kubectl",
                    "exec",
                    leader,
                    "--",
                    "/kooler",
                    "cluster-backup",
                    "nightly",
                ],
                env=env,
                stdout=subprocess.PIPE,
                text=True,
            ) as export,
            closing(lock),
        ):
            pinned = export.stdout.readline().strip()
            print(pinned, flush=True)
            assert f"commit={cut} " in pinned
            s3.put_object(**live, Body=b"after")
            assert export.poll() is None, "expected write to overlap export"
            with pause(leader):
                new = ready(s3, leader)
                assert export.poll() is None
                s3.abort_multipart_upload(**pending)
                s3.put_object(Bucket=bucket, Key="later", Body=b"after failover")
                assert s3.get_object(**live)["Body"].read() == b"after"
            lock.close()
            output = export.communicate(timeout=90)[0]
            assert export.returncode == 0, output
            print(output.strip(), flush=True)
            digest = re.search(r"sha256=([0-9a-f]{64})", output)[1]
    print(
        f"Concurrent overwrite and failover {leader} -> {new} during backup", flush=True
    )
    verify = ("cluster-verify", "nightly", digest)
    kube("exec", new, "--", "/kooler", *verify)
    rejected(new, "cluster-backup", "nightly")
    rejected(new, "cluster-verify", "nightly", "0" * 64)
    # Remove a bucket setting from the independent copy, then put it back.
    path = f"/test-vault/nightly/{bucket}/.versioning"
    run("docker", "exec", workers[new], "mv", path, "/test-vault/held")
    rejected(new, *verify)
    run("docker", "exec", workers[new], "mv", "/test-vault/held", path)
    kube("exec", new, "--", "/kooler", *verify)
    print("Wrong digest and missing bucket metadata rejected", flush=True)
    peer_secret("recovery-peer")
    run(
        "helm",
        "install",
        "recovery",
        "deploy/kooler",
        "-f",
        "deploy/kooler/values-ha.yaml",
        "--set",
        "storage=2Gi,bootstrap=true,encryptionSecret=test-sse,peerSecret=recovery-peer,"
        f"backupClaim=vault,restore=nightly:{digest}",
        "--wait",
        "--timeout",
        "180s",
    )
    for i in range(3):
        assert state(f"recovery-{i}")["generation"] == "restore-" + digest
    run(
        "helm",
        "upgrade",
        "recovery",
        "deploy/kooler",
        "--reuse-values",
        "--set",
        "bootstrap=false,restore=,backupClaim=",
        "--wait",
        "--timeout",
        "220s",
    )
    kube("rollout", "status", "statefulset/recovery", "--timeout=180s")
    with connect("recovery-0") as s3:
        ready(s3)
        s3.head_bucket(Bucket="empty-bucket")
        assert keys.command(s3) == []
        tiers.verify(
            s3, s3.head_object(**tiers.OBJ, ChecksumMode="ENABLED"), tiers.INTELLIGENT
        )
        tiers.verify_mode(s3)
        print(
            "Restored transition minimum mode and encrypted archives passed", flush=True
        )
        website.check(s3)
        replicas.check(s3)
        print("Restored bucket replication rules passed", flush=True)
        site.verify(s3)
        site.check_redirects(s3)
        print(
            "Restored encrypted object redirects and original payloads passed",
            flush=True,
        )
        print("Restored website documents and routing rules passed", flush=True)
        events.check(s3)
        events.receive(s3, archived_event, encrypted=True)
        events.receive(s3, events.put(s3), encrypted=True)
        print(
            "Restored event rule, encrypted queue and new delivery passed", flush=True
        )
        assert (
            s3.get_bucket_logging(Bucket=logs.SOURCE)["LoggingEnabled"] == logs.CONFIG
        )
        logs.record(s3, saved_log, "GET.OBJECT", 200, encrypted=True)
        logs.record(s3, logs.read(s3), "GET.OBJECT", 200, encrypted=True)
        print(
            "Restored logging settings, encrypted records and new delivery passed",
            flush=True,
        )
        defaults.check(s3, "empty-bucket")
        classes.check(s3, "empty-bucket")
        payment.check(s3, "empty-bucket")
        metrics.check(s3, "empty-bucket")
        assets.visible(s3)
        print("Restored encrypted public asset and ACL passed", flush=True)
        print("Restored bucket metrics configuration passed", flush=True)
        print("Restored request payment configuration passed", flush=True)
        print("Restored bucket default storage class passed", flush=True)
        defaults.blocked(s3, "empty-bucket")
        print("Restored bucket encryption rule and SSE-C blocking passed", flush=True)
        ownership.check(s3, "empty-bucket", ownership.WRITER)
        print("Restored ObjectWriter bucket ownership passed", flush=True)
        access_block.enforced(s3, "empty-bucket")
        print(
            "Restored Public Access Block settings and enforcement passed", flush=True
        )
        assert s3.get_bucket_cors(Bucket="empty-bucket")["CORSRules"] == RULES
        preflight(s3, "empty-bucket")
        print("Restored bucket CORS and preflight passed", flush=True)
        assert (
            s3.get_object_lock_configuration(Bucket=locked["Bucket"])[
                "ObjectLockConfiguration"
            ]
            == lock_config
        )
        assert (
            s3.get_bucket_lifecycle_configuration(Bucket=locked["Bucket"])["Rules"]
            == lifecycle
        )
        assert (
            s3.head_object(**locked, VersionId=protected)["ObjectLockMode"]
            == "COMPLIANCE"
        )
        try:
            s3.delete_object(
                **locked, VersionId=protected, BypassGovernanceRetention=True
            )
            raise AssertionError("deleted restored COMPLIANCE version")
        except ClientError as error:
            assert error.response["Error"]["Code"] == "AccessDenied"
        print(
            "Restored lifecycle configuration and enforced default COMPLIANCE retention",
            flush=True,
        )
        restored = s3.get_object(**live)
        assert restored["VersionId"] == before and restored["Body"].read() == b"before"
        assert restored["ServerSideEncryption"] == "AES256"
        assert s3.get_object(Bucket=bucket, Key="payload-3")["Body"].read() == payload
        assert s3.get_object(**obj, VersionId=version)["Body"].read() == body
        assert s3.get_object_tagging(**obj, VersionId=version)["TagSet"] == [
            {"Key": "color", "Value": "red"}
        ]
        history = s3.list_object_versions(Bucket=bucket)
        assert (
            len(history["DeleteMarkers"]) == 1
            and history["DeleteMarkers"][0]["IsLatest"]
        )
        assert not any(v["Key"] == "later" for v in history["Versions"])
        attrs = s3.get_object_attributes(
            **indexed, ObjectAttributes=["ObjectSize", "Checksum", "ObjectParts"]
        )
        assert attrs["ObjectSize"] == len(payload)
        assert attrs["Checksum"]["ChecksumSHA256"] == completed["ChecksumSHA256"]
        assert len(attrs["ObjectParts"]["Parts"]) == 2
        for n, chunk in enumerate(chunks, 1):
            row = attrs["ObjectParts"]["Parts"][n - 1]
            assert row["PartNumber"] == n and row["Size"] == len(chunk)
            assert row["ChecksumSHA256"] == manifest[n - 1]["ChecksumSHA256"]
            restored_part = s3.get_object(
                **indexed, PartNumber=n, ChecksumMode="ENABLED"
            )
            assert restored_part["ChecksumSHA256"] == row["ChecksumSHA256"]
            assert restored_part["Body"].read() == chunk
            by_id = parts.check(
                s3,
                {
                    "Bucket": bucket,
                    "Key": indexed["Key"],
                    "UploadId": upload["UploadId"],
                },
                n,
                manifest[n - 1]["ETag"],
                chunk,
                "COMPLETED",
            )
            assert by_id["ChecksumSHA256"] == row["ChecksumSHA256"]
            assert by_id["ServerSideEncryption"] == "AES256"
        print("Restored encrypted GetPart by upload ID passed", flush=True)
        print(
            "Restored archived part boundaries, bytes and SHA256 checksums passed",
            flush=True,
        )
        result = s3.complete_multipart_upload(
            **pending, MultipartUpload={"Parts": [part]}, ChecksumSHA256=expected
        )
        assert result["ChecksumSHA256"] == expected
        restored = s3.get_object(
            Bucket=bucket, Key="incomplete", ChecksumMode="ENABLED"
        )
        assert restored["ChecksumSHA256"] == expected
        assert restored["Body"].read() == b"pending"
        print("Restored multipart SHA256 composite checksum passed", flush=True)
    print(
        f"Restored commit {cut} on three fresh PVCs: encrypted history, tags, delete marker, multipart and point-in-time isolation passed",
        flush=True,
    )


with tempfile.TemporaryDirectory() as tmp:
    env = dict(os.environ, KUBECONFIG=str(Path(tmp, "config")))
    cluster = f"kooler-ha-{secrets.token_hex(4)}"
    secret = secrets.token_hex(32)
    config = Path(tmp, "nodes.yaml")
    vault = Path(tmp, "vault")
    vault.mkdir()
    vault.chmod(0o777)
    config.write_text(
        "kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\nnodes:\n- role: control-plane\n"
        + f"- role: worker\n  extraMounts:\n  - hostPath: {vault}\n    containerPath: /test-vault\n"
        * 3
    )
    key, crt = Path(tmp, "tls.key"), Path(tmp, "tls.crt")
    try:
        run(
            "kind",
            "create",
            "cluster",
            "--name",
            cluster,
            "--config",
            config,
            "--image",
            "kindest/node:v1.34.0",
        )
        run("kind", "load", "docker-image", "--name", cluster, "kooler:local")
        peer_secret("kooler-peer")
        backup_volume()
        encryption = Path(tmp, "key")
        encryption.write_bytes(os.urandom(32))
        kube("create", "secret", "generic", "test-sse", f"--from-file=key={encryption}")
        external = external_server()
        kube(
            "create",
            "secret",
            "generic",
            "kooler-credentials",
            "--from-literal=KOOLER_ACCESS_KEY=test",
            f"--from-literal=KOOLER_WEBSITE={site.ENDPOINT}",
            f"--from-literal=KOOLER_HA_PEERS={external}",
            f"--from-literal=KOOLER_METRICS_TOKEN={secret}",
            "--from-literal=KOOLER_METRICS_BUCKETS=1",
            f"--from-literal=KOOLER_SECRET_KEY={secret}",
        )
        run(
            "helm",
            "install",
            "storage",
            "deploy/kooler",
            "-f",
            "deploy/kooler/values-ha.yaml",
            "--set",
            "storage=2Gi,bootstrap=true,encryptionSecret=test-sse,backupClaim=vault,haExpirySeconds=1",
            "--wait",
            "--timeout",
            "150s",
        )
        workers = {
            p["metadata"]["name"]: p["spec"]["nodeName"]
            for p in json.loads(kube("get", "pods", "-o", "json"))["items"]
            if p["metadata"]["name"].startswith("storage-")
        }
        assert len(set(workers.values())) == 3
        assert len(json.loads(kube("get", "pvc", "-o", "json"))["items"]) == 4
        with ExitStack() as stack:
            clients = {pod: stack.enter_context(connect(pod)) for pod in workers}
            leader = ready(next(iter(clients.values())))
            a, b = [pod for pod in clients if pod != leader]
            s3 = clients[a]
            bucket = "ha-test"
            obj = {"Bucket": bucket, "Key": "test/ü +%.txt"}
            s3.create_bucket(Bucket=bucket, ObjectOwnership=ownership.PREFERRED)
            defaults.configure(s3, bucket)
            access_block.configure(s3, bucket)
            s3.put_bucket_cors(Bucket=bucket, CORSConfiguration={"CORSRules": RULES})
            preflight(clients[b], bucket)
            # Take a follower offline immediately before the first checkpoint.
            # It must install the checkpoint to rejoin, because its next log
            # entry has already been compacted away on both live members.
            for i in range(121):
                s3.put_object(Bucket=bucket, Key="checkpoint", Body=str(i).encode())
            assert state(leader)["base"] == 0
            with pause(b):
                for i in range(121, 129):
                    s3.put_object(Bucket=bucket, Key="checkpoint", Body=str(i).encode())
                committed = state(leader)
                assert committed["base"] >= 128
            ready(clients[b])
            for _ in range(60):
                recovered = state(b)
                if recovered["base"] and recovered["commit"] >= committed["commit"]:
                    break
                time.sleep(0.25)
            else:
                raise AssertionError(
                    ("checkpoint recovery failed", recovered, committed)
                )
            print("Checkpoint installed on returning voter", b, flush=True)
            ownership.check(clients[b], bucket, ownership.PREFERRED)
            defaults.check(clients[b], bucket)
            ownership.configure(s3, bucket, ownership.ENFORCED)
            leader = ready(s3)
            a, b = [pod for pod in clients if pod != leader]
            s3 = clients[a]
            s3.put_bucket_versioning(
                Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
            )
            body = os.urandom(1100000)
            saved = s3.put_object(
                **obj, Body=body, Metadata={"first": "value"}, Tagging="color=red"
            )
            assert saved["ServerSideEncryption"] == "AES256"
            version = saved["VersionId"]
            url = s3.generate_presigned_url("get_object", Params=obj)
            upload = dict(
                **obj, UploadId=clients[b].create_multipart_upload(**obj)["UploadId"]
            )
            etag = s3.upload_part(**upload, PartNumber=1, Body=b"after")["ETag"]
            parts.check(s3, upload, 1, etag, b"after", "IN_PROGRESS")
            bucket_token = first_page(s3)
            access_block.install_private_policy(s3, bucket)
            first_log = logs.start(s3)
            first_event = events.start(s3)
            website.start(s3)
            replicas.start(s3)
            classes.check(s3, replicas.SOURCE, classes.STANDARD)
            classes.configure(s3, replicas.SOURCE)
            metrics.put(s3, replicas.SOURCE)
            assets.start(s3)
            replicas.configure(s3, OUTBOUND)
            remote = stack.enter_context(connect("mirror"))
            versioned_target(remote, SECONDARY)
            mirror_key = "docs/both + ü.txt"
            mirrored = {"Bucket": replicas.SOURCE, "Key": mirror_key}
            destination = {"Bucket": replicas.TARGET, "Key": mirror_key}
            s3.put_object(Bucket=replicas.SOURCE, Key="drafts/local", Body=b"private")
            payload = os.urandom(200000)
            s3.put_object(
                **mirrored,
                Body=payload,
                Metadata={"test": "mirror"},
                Tagging="color=green",
            )
            wait_for_copy(
                lambda: len(remote_versions(remote, SECONDARY)) == 1,
                "healthy peer stalled",
            )
            wait_for_copy(
                lambda: "HA external replication failures=" in kube("logs", leader),
                "missing peer was not retried",
            )
            assert backlog(s3) == 1
            assert all(
                "HA external sender started" not in kube("logs", pod) for pod in [a, b]
            )
            site.publish(s3)
            redirect_upload = site.begin_redirects(s3)
            payment.check(s3, site.BUCKET, payment.OWNER)
            payment.configure(s3, site.BUCKET)
            site.request(s3, status=403)
            viewer = keys.command(s3, "user-add", "viewer", logs.SOURCE, "read")
            print("Pausing leader", leader, flush=True)
            with pause(leader):
                new = ready(s3, leader)
                print("New leader", new, flush=True)
                events.check(s3)
                website.check(clients[b])
                replicas.check(clients[b], OUTBOUND)
                classes.check(clients[b], replicas.SOURCE)
                metrics.check(clients[b], replicas.SOURCE)
                assets.visible(clients[b])
                s3.put_object_acl(**assets.OBJ, ACL="private")
                assets.private(clients[b])
                s3.put_object(Bucket=replicas.SOURCE, Key="photos/cover", Body=b"cover")
                assert metrics.counts(s3, replicas.SOURCE, secret) == {"images": 1}
                cover = s3.get_object(Bucket=replicas.SOURCE, Key="photos/cover")
                assert cover["Body"].read() == b"cover"
                metrics.traffic(s3, replicas.SOURCE, secret, "images", (2, 5, 5))
                classes.verify(s3, replicas.SOURCE, "drafts/local")
                versioned_target(remote, replicas.TARGET)
                wait_for_copy(
                    lambda: backlog(s3) == 0, "successor did not drain delivery"
                )
                delivered = remote.get_object(**destination)
                assert delivered["Body"].read() == payload and delivered[
                    "Metadata"
                ] == {"test": "mirror"}
                assert remote.get_object_tagging(**destination)["TagSet"] == [
                    {"Key": "color", "Value": "green"}
                ]
                assert len(remote_versions(remote, SECONDARY)) == 1
                assert len(remote_versions(remote, replicas.TARGET)) == 1
                print(
                    "HA sender recovered encrypted pending data after failover without replaying the healthy destination",
                    flush=True,
                )
                payment.check(clients[b], site.BUCKET)
                site.request(clients[b], status=403)
                payment.configure(s3, site.BUCKET, payment.OWNER)
                site.verify(clients[b])
                site.check_redirects(clients[b], complete=False)
                s3.complete_multipart_upload(**redirect_upload)
                site.check_redirects(clients[b])
                print(
                    "HA object redirects: PUT and COPY survived failover, multipart completed on successor",
                    flush=True,
                )
                website.configure(s3, website.REDIRECT)
                site.redirect(s3)
                events.receive(clients[b], first_event, encrypted=True)
                next_event = events.put(s3)
                events.receive(clients[b], next_event, encrypted=True)
                assert [
                    b["Name"] for b in keys.scoped(s3, viewer).list_buckets()["Buckets"]
                ] == [logs.SOURCE]
                logs.record(clients[b], first_log, "PUT.OBJECT", 200, encrypted=True)
                second_log = logs.read(s3)
                logs.record(clients[b], second_log, "GET.OBJECT", 200, encrypted=True)
                defaults.check(clients[b], bucket)
                defaults.blocked(s3, bucket)
                ownership.enforced(clients[b], bucket)
                access_block.private_status(clients[b], bucket)
                access_block.deny_status(s3, bucket)
                access_block.enforced(s3, bucket)
                resume(clients[b], bucket_token)
                print(
                    "Signed ListBuckets pagination across leader change passed",
                    flush=True,
                )
                assert s3.get_bucket_cors(Bucket=bucket)["CORSRules"] == RULES
                preflight(s3, bucket)
                with urllib.request.urlopen(url, timeout=15) as response:
                    assert response.read() == body
                assert s3.get_object(**obj)["Body"].read() == body
                assert (
                    s3.get_object(Bucket=bucket, Key="checkpoint")["Body"].read()
                    == b"128"
                )
                parts.check(clients[b], upload, 1, etag, b"after", "IN_PROGRESS")
                clients[b].complete_multipart_upload(
                    **upload,
                    MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": etag}]},
                )
                assert s3.get_object(**obj)["Body"].read() == b"after"
                parts.check(s3, upload, 1, etag, b"after", "COMPLETED")
                print(
                    "HA GetPart: pending and completed reads across leader loss passed",
                    flush=True,
                )
            # A TCP reset during demotion terminates kubectl port-forward.
            # Wait for the old backend to be fenced before opening a new
            # tunnel; still require the resumed voter to forward a real GET.
            term = state(new)["term"]
            for _ in range(60):
                if state(leader)["term"] >= term:
                    break
                time.sleep(0.25)
            else:
                raise AssertionError(f"{leader} did not observe term {term}")
            clients[leader] = stack.enter_context(connect(leader))
            assert ready(clients[leader], leader) == new
            assert (
                clients[leader].get_object(**obj, VersionId=version)["Body"].read()
                == body
            )
            block_delivery(remote, True)
            pending = {"Bucket": replicas.SOURCE, "Key": "docs/minority"}
            s3.put_object(**pending, Body=b"earlier")
            s3.put_object(**pending, Body=b"latest")
            assert backlog(s3) == 1
            with pause(*(p for p in clients if p != new)):
                keys.command(clients[new], "user-remove", "viewer", status=503)
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].put_object_acl,
                    **assets.OBJ,
                    ACL="public-read",
                )
                assets.read(clients[new], 503)
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].delete_bucket_metrics_configuration,
                    Bucket=replicas.SOURCE,
                    Id="images",
                )
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].put_bucket_request_payment,
                    Bucket=site.BUCKET,
                    RequestPaymentConfiguration={"Payer": payment.REQUESTER},
                )
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].put_bucket_default_storage_class,
                    Bucket=replicas.SOURCE,
                    DefaultStorageClassConfiguration={
                        "DefaultStorageClass": classes.STANDARD
                    },
                )
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].get_part,
                    **upload,
                    PartNumber=1,
                )
                block_delivery(remote, False)
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].put_object,
                    **pending,
                    Body=b"rejected",
                )
                # Keep the destination writable for longer than a full retry interval.
                end = time.monotonic() + 6
                while time.monotonic() < end:
                    assert len(remote_versions(remote, replicas.TARGET)) == 1
                    time.sleep(0.5)
                site.request(clients[new], status=503)
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].delete_bucket_replication,
                    Bucket=replicas.SOURCE,
                )
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].delete_bucket_website,
                    Bucket=website.BUCKET,
                )
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].put_bucket_notification_configuration,
                    Bucket=events.SOURCE,
                    NotificationConfiguration={},
                )
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].put_bucket_logging,
                    Bucket=logs.SOURCE,
                    BucketLoggingStatus={},
                )
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].delete_bucket_encryption,
                    Bucket=bucket,
                )
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].delete_bucket_ownership_controls,
                    Bucket=bucket,
                )
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].get_bucket_policy_status,
                    Bucket=bucket,
                )
                access_block.expect(
                    503,
                    "ServiceUnavailable",
                    clients[new].delete_public_access_block,
                    Bucket=bucket,
                )
                preflight(clients[new], bucket, 503)
                try:
                    clients[new].put_object(**obj, Body=b"minority")
                    raise AssertionError("accepted minority write")
                except ClientError as exc:
                    assert exc.response["ResponseMetadata"]["HTTPStatusCode"] == 503
                try:
                    clients[new].get_object(**obj)
                    raise AssertionError("served a minority read")
                except ClientError as exc:
                    assert exc.response["ResponseMetadata"]["HTTPStatusCode"] == 503
            ready(s3)
            wait_for_copy(
                lambda: backlog(s3) == 0,
                "pending work did not resume after quorum returned",
            )
            assert (
                remote.get_object(Bucket=replicas.TARGET, Key=pending["Key"])[
                    "Body"
                ].read()
                == b"latest"
            )
            assert len(remote_versions(remote, replicas.TARGET)) == 2
            s3.delete_object(**mirrored)
            wait_for_copy(lambda: backlog(s3) == 0, "marker still pending")
            assert (
                remote.list_object_versions(Bucket=replicas.TARGET)["DeleteMarkers"][0][
                    "Key"
                ]
                == mirror_key
            )
            block_delivery(remote, True)
            s3.put_object(Bucket=replicas.SOURCE, Key="docs/revoke", Body=b"blocked")
            assert backlog(s3) == 1
            replicas.configure(s3, replicas.OFF)
            wait_for_copy(lambda: backlog(s3) == 0, "disabled rule retained work")
            block_delivery(remote, False)
            assert len(remote_versions(remote, replicas.TARGET)) == 2
            print(
                "HA external replication: minority refusal, overwrite coalescing, delete marker and revocation passed",
                flush=True,
            )
            assert s3.get_object(**obj)["Body"].read() == b"after"
            s3.delete_object(**obj)
            assert len(s3.list_object_versions(Bucket=bucket)["DeleteMarkers"]) == 1
        run(
            "helm",
            "upgrade",
            "storage",
            "deploy/kooler",
            "--reuse-values",
            "--set",
            "bootstrap=false",
            "--wait",
            "--timeout",
            "220s",
        )
        kube("rollout", "status", "statefulset/storage", "--timeout=200s")
        with connect("storage-0") as s3:
            ready(s3)
            preflight(s3, bucket)
            access_block.expect(
                403, "AccessDenied", s3.get_bucket_policy_status, Bucket=bucket
            )
            s3.delete_bucket_policy(Bucket=bucket)
            access_block.expect(
                404, "NoSuchBucketPolicy", s3.get_bucket_policy_status, Bucket=bucket
            )
            print(
                "HA policy status: private grant, wildcard deny, failover, restart and deletion passed",
                flush=True,
            )
            access_block.enforced(s3, bucket)
            ownership.enforced(s3, bucket)
            assert (
                s3.get_bucket_logging(Bucket=logs.SOURCE)["LoggingEnabled"]
                == logs.CONFIG
            )
            logs.record(s3, second_log, "GET.OBJECT", 200, encrypted=True)
            logs.disable(s3)
            website.check(s3, website.REDIRECT)
            payment.check(s3, site.BUCKET, payment.OWNER)
            print(
                "HA request payment: website denial, leader loss, reset, minority refusal and restart passed",
                flush=True,
            )
            site.redirect(s3)
            site.check_redirects(s3, website=False)
            website.remove(s3)
            replicas.check(s3, replicas.OFF)
            classes.check(s3, replicas.SOURCE)
            metrics.check(s3, replicas.SOURCE)
            metrics.remove(s3, replicas.SOURCE)
            assets.private(s3)
            print(
                "HA public assets: leader loss, revocation, minority refusal and restart passed",
                flush=True,
            )
            print(
                "HA bucket metrics: failover, filtered counter, minority refusal, restart and removal passed",
                flush=True,
            )
            classes.configure(s3, replicas.SOURCE, classes.STANDARD)
            classes.verify(s3, replicas.SOURCE, "drafts/local")
            print(
                "HA default storage class: leader loss, minority refusal, restart and reset passed",
                flush=True,
            )
            with connect("mirror") as remote:
                assert backlog(s3) == 0
                assert len(remote_versions(remote, SECONDARY)) == 1
                assert len(remote_versions(remote, replicas.TARGET)) == 2
            replicas.remove(s3)
            print(
                "HA bucket replication configuration: leader loss, minority refusal, restart and deletion passed",
                flush=True,
            )
            site.request(s3, status=403)
            print(
                "Encrypted website serving, leader loss, minority refusal, restart and revocation passed",
                flush=True,
            )
            print(
                "HA website configuration: failover, minority refusal, restart and deletion passed",
                flush=True,
            )
            events.check(s3)
            events.receive(s3, next_event, encrypted=True)
            events.disable(s3)
            print(
                "HA notifications: leader loss, minority refusal, restart and disable passed",
                flush=True,
            )
            reader = keys.scoped(s3, viewer)
            assert reader.list_buckets()["Buckets"][0]["Name"] == logs.SOURCE
            keys.command(s3, "user-remove", "viewer")
            access_block.expect(403, "SignatureDoesNotMatch", reader.list_buckets)
            print(
                "HA scoped credentials: failover, quorum, restart and revocation passed",
                flush=True,
            )
            print(
                "HA access logs: leader loss, minority refusal, restart and disable passed",
                flush=True,
            )
            defaults.check(s3, bucket)
            s3.delete_bucket_encryption(Bucket=bucket)
            defaults.check(s3, bucket, defaults.DEFAULT)
            assert (
                s3.put_object(
                    Bucket=bucket, Key="after-encryption-reset", Body=b"still encrypted"
                )["ServerSideEncryption"]
                == "AES256"
            )
            print(
                "HA bucket encryption: failover, minority refusal, restart and encrypted fallback passed",
                flush=True,
            )
            s3.delete_bucket_ownership_controls(Bucket=bucket)
            ownership.missing(s3, bucket)
            print(
                "HA ownership controls: failover, ACL enforcement, minority refusal and deletion passed",
                flush=True,
            )
            s3.delete_public_access_block(Bucket=bucket)
            access_block.absent(s3, bucket)
            print(
                "HA Public Access Block failover, minority refusal and deletion passed",
                flush=True,
            )
            s3.delete_bucket_cors(Bucket=bucket)
            missing(s3, bucket)
            preflight(s3, bucket, 403)
            print(
                "HA CORS checkpoint, failover, minority refusal and deletion passed",
                flush=True,
            )
            assert len(s3.list_object_versions(Bucket=bucket)["DeleteMarkers"]) == 1
            assert s3.get_object(**obj, VersionId=version)["Body"].read() == body
            assert s3.head_object(**obj, VersionId=version)["Metadata"] == {
                "first": "value"
            }
            assert s3.get_object_tagging(**obj, VersionId=version)["TagSet"] == [
                {"Key": "color", "Value": "red"}
            ]
            assert (
                s3.get_object(Bucket=bucket, Key="checkpoint")["Body"].read() == b"128"
            )
        print(
            "HA leader failover, multipart recovery, minority refusal and rolling restart passed"
        )
        interrupt_replication()
        lifecycle_failover()
        replace_voter()
        online_backup()
        disk_full()
    except Exception:
        subprocess.run(
            ["kubectl", "get", "pods,pvc", "-o", "wide"],
            env=env,
            timeout=20,
            check=False,
        )
        subprocess.run(
            [
                "kubectl",
                "logs",
                "-l",
                "app.kubernetes.io/name=kooler",
                "--prefix",
                "--tail=15",
            ],
            env=env,
            timeout=25,
            check=False,
        )
        raise
    finally:
        if any(vault.iterdir()):
            run(
                "docker",
                "exec",
                cluster + "-worker",
                "chmod",
                "-R",
                "a+rwX",
                "/test-vault",
            )
        run("kind", "delete", "cluster", "--name", cluster)
