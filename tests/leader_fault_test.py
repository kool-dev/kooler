"""Linux Docker: uv run --with boto3 python tests/leader_fault_test.py"""

import json
import os
import secrets
import subprocess
import tempfile
import time
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event

from benchmark import BUCKET, deployment, docker, ready
from botocore.exceptions import ClientError, HTTPClientError

IMAGE = os.getenv("KOOLER_IMAGE", "kooler:local")

# Interpose only in disposable voters. Consume real replies before discarding
# them so TLS negotiation, outgoing heartbeats and follower timers still work.
FAULTS = r"""
#include <arpa/inet.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

typedef struct ssl_st SSL;
extern int SSL_get_fd(const SSL *);

static int fail(const char *marker, int error) {
    close(open(marker, O_CREAT | O_WRONLY, 0600));
    errno = error;
    return -1;
}

int SSL_read(SSL *ssl, void *buf, int len) {
    int (*real_read)(SSL *, void *, int) = dlsym(RTLD_NEXT, "SSL_read");
    int n = real_read(ssl, buf, len);
    struct sockaddr_in peer;
    if (n > 0 && !access("/data/slow-net", F_OK)) {
        close(open("/data/delayed-net", O_CREAT | O_WRONLY, 0600));
        usleep(10000);
    }
    socklen_t size = sizeof(peer);
    if (n > 0 && !access("/data/drop", F_OK) &&
        !getpeername(SSL_get_fd(ssl), (void *)&peer, &size) &&
        peer.sin_port == htons(9001) && peer.sin_addr.s_addr != htonl(INADDR_LOOPBACK))
        return fail("/data/dropped", ETIMEDOUT);
    return n;
}

int fsync(int fd) {
    int (*real_sync)(int) = dlsym(RTLD_NEXT, "fsync");
    if (!access("/data/fail-payload", F_OK)) {
        struct stat st;
        char link[64], path[256] = {0};
        snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
        if (!fstat(fd, &st) && st.st_size >= 1048576 &&
            readlink(link, path, sizeof(path)-1) > 0 &&
            !strncmp(path, "/data/.raft/tmp/", sizeof("/data/.raft/tmp/")-1))
            return fail("/data/payload-failed", EIO);
    }
    if (!access("/data/stall-append", F_OK)) {
        char link[64], path[256] = {0};
        snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
        if (readlink(link, path, sizeof(path)-1) > 0 &&
            !strcmp(path, "/data/.raft/tmp/entry") &&
            !rename("/data/stall-append", "/data/stalled"))
            usleep(800000);
    }
    if (!access("/data/slow-disk", F_OK)) {
        close(open("/data/delayed-disk", O_CREAT | O_WRONLY, 0600));
        usleep(20000);
    }
    if (!access("/data/inject", F_OK)) {
        char link[64], path[256] = {0};
        snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
        if (readlink(link, path, sizeof(path)-1) > 0 &&
            !strcmp(path, "/data/.work/.resume.tmp"))
            return fail("/data/failed", EIO);
    }
    return real_sync(fd);
}
"""


@contextmanager
def injected():
    with tempfile.TemporaryDirectory() as root:
        volumes = [Path(root) / str(i) for i in range(3)]
        lib = Path(root) / "lib" / "fault.so"
        lib.parent.mkdir()
        subprocess.run(
            ["cc", "-shared", "-fPIC", "-x", "c", "-", "-o", lib, "-ldl"],
            input=FAULTS,
            text=True,
            check=True,
        )
        for volume in volumes:
            volume.mkdir()
        with deployment(
            IMAGE,
            True,
            8,
            False,
            volumes,
            backup=lib.parent,
            settings={"LD_PRELOAD": "/backup/fault.so"},
        ) as (connect, nodes):
            yield connect, nodes, volumes


def term(volume):
    return json.loads((volume / ".raft/state").read_text())["term"]


def seed(connect):
    clients, _ = connect()
    leader = ready(clients[0].meta.endpoint_url)
    for client in clients[1:]:
        assert ready(client.meta.endpoint_url) == leader
    clients[0].create_bucket(Bucket=BUCKET)
    clients[0].put_object(Bucket=BUCKET, Key="before", Body=b"original")
    return clients, int(leader.rsplit("-", 1)[1])


def recover(clients, faulty, extra=None):
    healthy = [c for i, c in enumerate(clients) if i != faulty]
    expected = {"before": b"original", "after": b"recovered", **(extra or {})}
    end = time.monotonic() + 20
    last = None
    while time.monotonic() < end:
        try:
            healthy[0].put_object(Bucket=BUCKET, Key="after", Body=expected["after"])
            with urllib.request.urlopen(
                healthy[1].meta.endpoint_url + "/.kooler/ready", timeout=2
            ) as reply:
                last = reply.headers["X-Kooler-Leader"]
            if last and int(last.rsplit("-", 1)[1]) != faulty:
                for key, body in expected.items():
                    obj = healthy[1].get_object(Bucket=BUCKET, Key=key)
                    assert obj["Body"].read() == body, key
                assert time.monotonic() <= end, "late recovery"
                return
        except (ClientError, HTTPClientError, OSError) as error:
            if (
                isinstance(error, ClientError)
                and error.response["ResponseMetadata"]["HTTPStatusCode"] < 500
            ):
                raise
            last = error
        time.sleep(0.15)
    raise AssertionError(f"no healthy leader within 20s; faulty={faulty}, last={last}")


class LeaderFaults(unittest.TestCase):
    def test_parallel_payload_sync_failure(self):
        with injected() as (connect, _, volumes):
            clients, leader = seed(connect)
            followers = [v for i, v in enumerate(volumes) if i != leader]
            before = json.loads((volumes[leader] / ".raft/state").read_text())
            for volume in followers:
                (volume / "fail-payload").touch()
            with self.assertRaises(ClientError) as error:
                clients[leader].put_object(
                    Bucket=BUCKET, Key="unsynced", Body=os.urandom(1048576)
                )
            self.assertEqual(
                error.exception.response["ResponseMetadata"]["HTTPStatusCode"], 503
            )
            for volume in followers:
                self.assertTrue((volume / "payload-failed").exists())
                state = json.loads((volume / ".raft/state").read_text())
                self.assertEqual(state["last"], before["commit"])
            after = json.loads((volumes[leader] / ".raft/state").read_text())
            self.assertEqual(after["commit"], before["commit"])

    def test_late_append(self):
        with injected() as (connect, nodes, volumes):
            clients, leader = seed(connect)
            followers = [v for i, v in enumerate(volumes) if i != leader]
            for volume in followers:
                (volume / "stall-append").touch()
            item = {"Bucket": BUCKET, "Key": "late"}
            body = os.urandom(65537)
            clients[leader].put_object(**item, Body=body)
            self.assertTrue(all((v / "stalled").exists() for v in followers))
            logs = subprocess.check_output(
                ["docker", "logs", nodes[leader]], stderr=subprocess.STDOUT
            )
            self.assertIn(b"probing timed out append", logs)
            docker("kill", nodes[leader])
            survivor = clients[(leader + 1) % 3]
            ready(survivor.meta.endpoint_url)
            self.assertEqual(survivor.get_object(**item)["Body"].read(), body)

    def test_delayed_io(self):
        with injected() as (connect, _, volumes):
            clients, leader = seed(connect)
            follower = (leader + 1) % 3
            (volumes[leader] / "slow-disk").touch()
            (volumes[follower] / "slow-net").touch()
            for i in range(4):
                item = {"Bucket": BUCKET, "Key": f"delayed-{i}"}
                body = os.urandom(65537)
                clients[leader].put_object(**item, Body=body)
                self.assertEqual(
                    clients[follower].get_object(**item)["Body"].read(), body
                )
            self.assertTrue((volumes[leader] / "delayed-disk").exists())
            self.assertTrue((volumes[follower] / "delayed-net").exists())

    def test_lost_replies(self):
        with injected() as (connect, _, volumes):
            clients, leader = seed(connect)
            initial = term(volumes[leader])
            stop = Event()

            def traffic(client):
                while not stop.wait(0.04):
                    try:
                        obj = client.get_object(Bucket=BUCKET, Key="before")
                        self.assertEqual(obj["Body"].read(), b"original")
                    except (ClientError, HTTPClientError):
                        pass

            with ThreadPoolExecutor(6) as pool:
                jobs = [pool.submit(traffic, c) for c in clients * 2]
                try:
                    (volumes[leader] / "drop").touch()
                    recover(clients, leader)
                    for i, volume in enumerate(volumes):
                        if i != leader:
                            self.assertGreater(term(volume), initial)
                finally:
                    stop.set()
                    for job in jobs:
                        job.result()
                    self.assertTrue((volumes[leader] / "dropped").exists())

    def test_full_disk(self):
        volumes = [Path("fault-" + secrets.token_hex(6)) for _ in range(3)]
        self.addCleanup(docker, "volume", "rm", *volumes)
        for name in volumes:
            docker(
                "volume",
                "create",
                "--opt",
                "type=tmpfs",
                "--opt",
                "device=tmpfs",
                "--opt",
                f"o=size=64m,uid={os.getuid()}",
                name,
            )
        with deployment(IMAGE, True, 8, False, volumes) as (connect, nodes):
            clients, leader = seed(connect)
            docker(
                "run",
                "--rm",
                "--volumes-from",
                nodes[leader],
                "debian:trixie-slim",
                "sh",
                "-ec",
                "test $(stat -f -c %T /data) = tmpfs; "
                "dd if=/dev/zero of=/data/fill bs=1M count=65 2>/dev/null || true; "
                "test $(stat -f -c %a /data) = 0",
            )
            recover(clients, leader)

    def test_resume_sync(self):
        with injected() as (connect, nodes, volumes):
            clients, leader = seed(connect)
            faulty, stale = (leader + 1) % 3, (leader + 2) % 3
            # Only the faulty voter can win against the stale voter.
            docker("kill", nodes[stale])
            clients[leader].put_object(Bucket=BUCKET, Key="latest", Body=b"quorum")
            route = volumes[stale] / ".raft/route"
            docker("kill", nodes[leader], nodes[faulty])
            (volumes[faulty] / "inject").touch()
            docker("start", nodes[faulty], nodes[stale])
            end = time.monotonic() + 15
            while (
                not (volumes[faulty] / "failed").exists()
                or not route.exists()
                or not route.read_text().split(".")[0].endswith(f"-{faulty}")
            ):
                self.assertLess(
                    time.monotonic(), end, "no leader with failed resume sync"
                )
                time.sleep(0.1)
            docker("start", nodes[leader])
            recover(connect()[0], faulty, {"latest": b"quorum"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
