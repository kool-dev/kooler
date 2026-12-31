"""One failed journal call must move leadership, not stop S3 traffic.

The leader creates .work/.changes before a write and removes it afterwards.
Fail each of those calls once with strace, then require a normal failover.
"""

import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from benchmark import BUCKET, deployment, docker, ready
from botocore.exceptions import BotoCoreError, ClientError
from recovery_bench import seed

IMAGE = os.getenv("KOOLER_IMAGE", "kooler:local")
FAULTS = {
    # begin_publication() has created the journal when its folder sync fails.
    "create": ("/data/.work", "fsync"),
    # The write has committed when removing the journal fails.
    "remove": ("/data/.work/.changes", "unlink,unlinkat"),
}


def attempt(call, **kwargs):
    try:
        return call(**kwargs)["ResponseMetadata"]["HTTPStatusCode"]
    except ClientError as exc:
        return exc.response["ResponseMetadata"]["HTTPStatusCode"]
    except BotoCoreError as exc:
        return type(exc).__name__


def logs(node):
    return subprocess.check_output(
        ["docker", "logs", node], stderr=subprocess.STDOUT, text=True, timeout=30
    )


def trace(node, path, calls):
    """Fail the next matching call in each storage process of one voter."""
    tracer = docker(
        "run",
        "-d",
        f"--pid=container:{node}",
        f"--volumes-from={node}",
        "--cap-add=SYS_PTRACE",
        "kooler:strace",
        "sh",
        "-c",
        f"exec strace $(pgrep kooler | sed 's/^/-p /') -P {path}"
        f" -e trace={calls} -e inject={calls}:error=EIO:when=1",
    )
    deadline = time.monotonic() + 20
    while "attached" not in logs(tracer):
        assert time.monotonic() < deadline, logs(tracer)
        time.sleep(0.1)
    return tracer


def recover(name, clients, nodes, volumes, saved):
    leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
    item = {"Bucket": BUCKET, "Key": name}
    tracer = trace(nodes[leader], *FAULTS[name])
    try:
        status = attempt(clients[leader].put_object, **item, Body=name.encode())
        docker("kill", tracer)
        assert "(INJECTED)" in logs(tracer), logs(tracer)
    finally:
        docker("rm", "-f", tracer)
    assert status != 200, status

    # The fault is over. Every gateway must serve writes and reads again.
    start = time.monotonic()
    for i, client in enumerate(clients):
        key = {"Bucket": BUCKET, "Key": f"after-{name}-{i}"}
        while (status := attempt(client.put_object, **key, Body=b"after")) != 200:
            assert time.monotonic() - start < 30, f"{name}: PUT still returns {status}"
            time.sleep(0.2)
        saved[key["Key"]] = b"after"
    took = time.monotonic() - start
    # A 503 can follow a committed write, but only the failed removal commits.
    if name == "remove":
        saved[name] = name.encode()
    else:
        assert attempt(clients[0].head_object, **item) == 404
    for client in clients:
        for key, body in saved.items():
            assert client.get_object(Bucket=BUCKET, Key=key)["Body"].read() == body
    assert not any((v / ".work/.changes").exists() for v in volumes)
    for node in nodes:
        assert (
            docker("inspect", "-f", "{{.RestartCount}} {{.State.Running}}", node)
            == "0 true"
        )
    print(f"Failed journal {name}: every gateway served writes after {took:.1f}s")


def main(root):
    subprocess.run(
        ["docker", "build", "-q", "-t", "kooler:strace", "-"],
        input=b"FROM alpine:3.23\nRUN apk add --no-cache strace\n",
        check=True,
    )
    volumes = seed(root, 0)
    with deployment(IMAGE, True, 4, False, volumes) as (connect, nodes):
        clients, _ = connect()
        for client in clients:
            ready(client.meta.endpoint_url)
        saved = {"before": b"acknowledged"}
        clients[0].put_object(Bucket=BUCKET, Key="before", Body=saved["before"])
        for name in sys.argv[1:] or FAULTS:
            recover(name, clients, nodes, volumes, saved)
        # Simulate a worker disappearing before it sends the abort RPC.
        url = clients[0].meta.endpoint_url
        leader = ready(url)
        index = int(leader.split("-")[-1])
        (volumes[index] / ".work/.changes").touch()
        try:
            urllib.request.urlopen(url + "/.kooler/ready", timeout=5).close()
            raise AssertionError("abandoned journal reported ready")
        except urllib.error.HTTPError as error:
            assert error.code == 503
        assert ready(url) != leader
        assert (
            clients[0].get_object(Bucket=BUCKET, Key="before")["Body"].read()
            == saved["before"]
        )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        main(Path(folder))
