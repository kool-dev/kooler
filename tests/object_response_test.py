"""Signed local GET handoff and real boto3 WriteGetObjectResponse calls."""

import base64
import hashlib
import http.client
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import boto3
from benchmark import deployment, docker, ready
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.exceptions import ClientError
from keys_test import command, scoped
from public_access_test import expect
from recovery_bench import seed
from s3 import bucket, server

KEY = "reports/item"
ITEM = {"Bucket": bucket, "Key": KEY}
DATA = os.urandom(5 * 1024 * 1024 + 7)
SHA = base64.b64encode(hashlib.sha256(DATA).digest()).decode()


def handoff(client, route=None, status=200, wait=0):
    method = "POST" if route is None else "GET"
    url = f"{client.meta.endpoint_url}/{bucket}/{KEY}?kooler-response={route or ''}"
    if wait:
        url += f"&wait={wait}"
    req = AWSRequest(method, url, data=b"")
    S3SigV4Auth(client._request_signer._credentials, "s3", "us-east-1").add_auth(req)
    try:
        result = urlopen(
            Request(url, headers=dict(req.headers), method=method), timeout=20
        )
    except HTTPError as exc:
        if exc.code != status:
            raise
        result = exc
    with result:
        assert result.status == status, (result.status, status)
        return result.headers, result.read()


def issue(client):
    headers, body = handoff(client)
    assert headers["Cache-Control"] == "no-store"
    token = json.loads(body)
    assert token.pop("Expires") > 0
    return token


def writer(client, credentials):
    return boto3.client(
        "s3",
        endpoint_url=client.meta.endpoint_url,
        aws_access_key_id=credentials["access"],
        aws_secret_access_key=credentials["secret"],
        region_name="us-east-1",
        config=Config(inject_host_prefix=False, retries={"max_attempts": 0}),
    )


def prepare(client):
    client.create_bucket(Bucket=bucket)
    client.put_object(**ITEM, Body=b"original")
    reader = command(client, "user-add", "reader", bucket, "read")
    worker = command(client, "user-add", "worker", "other-bucket", "write")
    handoff(scoped(client, reader), status=403)
    ticket = issue(client)
    write = writer(client, worker).write_get_object_response
    expect(403, "AccessDenied", write, **ticket, Body=b"forbidden")
    statements = [
        {
            "Effect": "Allow",
            "Principal": who,
            "Action": action,
            "Resource": f"arn:aws:s3:::{bucket}/{KEY}",
        }
        for who, action in [
            ("reader", "s3:CreateObjectResponse"),
            ("worker", "s3-object-lambda:WriteGetObjectResponse"),
        ]
    ]
    client.put_bucket_policy(
        Bucket=bucket,
        Policy=json.dumps({"Version": "2012-10-17", "Statement": statements}),
    )
    w = scoped(client, worker)
    expect(403, "AccessDenied", w.get_object, **ITEM)
    client.put_bucket_policy(
        Bucket=bucket,
        Policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [*statements, dict(statements[1], Effect="Deny")],
            }
        ),
    )
    expect(403, "AccessDenied", write, **ticket, Body=b"denied")
    client.put_bucket_policy(
        Bucket=bucket,
        Policy=json.dumps({"Version": "2012-10-17", "Statement": statements}),
    )
    read = scoped(client, reader)
    ticket = issue(read)
    handoff(read, ticket["RequestRoute"], 202)
    handoff(client, ticket["RequestRoute"], 403)
    expect(
        403, "AccessDenied", write, **dict(ticket, RequestRoute="a" * 32), Body=b"wrong"
    )
    expect(
        403,
        "AccessDenied",
        write,
        **dict(ticket, RequestToken=f"{bucket}:" + "a" * 64),
        Body=b"wrong",
    )
    expect(400, "BadDigest", write, **ticket, Body=b"wrong", ChecksumSHA256=SHA)
    expect(400, "InvalidRequest", write, **ticket, Body=b"wrong", AcceptRanges="bytes")
    handoff(read, ticket["RequestRoute"], 202)
    return reader, worker, ticket


def check(client, saved):
    reader, worker, ticket = saved
    expect(
        403,
        "AccessDenied",
        writer(client, worker).write_get_object_response,
        **ticket,
        Body=b"replay",
    )
    headers, body = handoff(scoped(client, reader), ticket["RequestRoute"])
    assert body == DATA and headers["x-amz-checksum-sha256"] == SHA
    assert (
        headers["Content-Type"] == "application/pdf"
        and headers["x-amz-meta-transform"] == "test"
    )
    assert int(headers["Content-Length"]) == len(DATA)
    assert client.get_object(**ITEM)["Body"].read() == b"original"
    assert [
        row["Key"] for row in client.list_objects_v2(Bucket=bucket)["Contents"]
    ] == [KEY]


def submit(client, saved):
    reader, worker, ticket = saved
    read = scoped(client, reader)
    write = writer(client, worker).write_get_object_response

    def send():
        try:
            return write(
                **ticket,
                Body=io.BytesIO(DATA),
                ChecksumSHA256=SHA,
                ContentType="application/pdf",
                Metadata={"transform": "test"},
                StatusCode=200,
            )["ResponseMetadata"]["HTTPStatusCode"]
        except ClientError as exc:
            assert exc.response["Error"]["Code"] == "AccessDenied", exc
            return exc.response["ResponseMetadata"]["HTTPStatusCode"]

    with ThreadPoolExecutor(3) as pool:
        waiting = pool.submit(handoff, read, ticket["RequestRoute"], 200, 10)
        writes = [pool.submit(send) for _ in range(2)]
        assert sorted(item.result() for item in writes) == [200, 403]
        assert waiting.result()[1] == DATA
    check(client, saved)


def interrupted(client, saved):
    reader, worker, ticket = saved
    url = client.meta.endpoint_url + "/WriteGetObjectResponse"
    endpoint = urlsplit(url)
    for service, size, body, status in [
        ("s3", 5, b"valid", 403),
        ("s3-object-lambda", 5, b"wrong", 400),
        ("s3-object-lambda", 65536, b"short", 400),
        ("s3-object-lambda", 67108865, b"", 413),
    ]:
        headers = {
            "x-amz-request-token": ticket["RequestToken"],
            "x-amz-request-route": ticket["RequestRoute"],
            "Content-Length": str(size),
        }
        req = AWSRequest("POST", url, data=b"valid", headers=headers)
        S3SigV4Auth(
            scoped(client, worker)._request_signer._credentials, service, "us-east-1"
        ).add_auth(req)
        with closing(
            http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=10)
        ) as conn:
            conn.request("POST", endpoint.path, body, dict(req.headers))
            # Only the truncated upload needs EOF. Early rejection can
            # close the socket before shutdown on the other requests.
            if body == b"short":
                conn.sock.shutdown(socket.SHUT_WR)
            assert conn.getresponse().status == status
        handoff(scoped(client, reader), ticket["RequestRoute"], 202)


def standalone(root):
    store = root / "store"
    with server(str(store)) as (client, _):
        saved = prepare(client)
        interrupted(client, saved)
    with server(str(store)) as (client, _):
        submit(client, saved)
        reader, worker, ticket = saved
        path = store / bucket / ".responses" / ticket["RequestRoute"]
        original = path.read_bytes()
        assert ticket["RequestToken"].encode() not in original
        for offset in [original.index(b"application/pdf"), -1]:
            bad = bytearray(original)
            bad[offset] ^= 1
            path.write_bytes(bad)
            handoff(scoped(client, reader), ticket["RequestRoute"], 500)
            path.write_bytes(original)
        problem = issue(client)
        writer(client, worker).write_get_object_response(
            **problem, StatusCode=403, ErrorCode="Denied", ErrorMessage="a < b & c"
        )
        assert b"a &lt; b &amp; c" in handoff(client, problem["RequestRoute"], 403)[1]
    key = root / "key"
    key.write_bytes(os.urandom(32))
    settings = {"KOOLER_SSE_KEY_FILE": str(key)}
    for cmd in [["encrypt"], ["verify"], ["backup", str(root / "backup")]]:
        subprocess.run(
            ["./kooler", *cmd],
            env=dict(os.environ, KOOLER_DATA=str(store), **settings),
            check=True,
        )
    assert not (root / "backup" / bucket / ".responses").exists()
    assert path.read_bytes().startswith(b"!") and DATA[:128] not in path.read_bytes()
    with server(str(store), **settings) as (client, _):
        check(client, saved)
        stale = issue(client)
        client.put_object(**ITEM, Body=b"original")
        expect(
            403,
            "AccessDenied",
            writer(client, worker).write_get_object_response,
            **stale,
            Body=b"stale",
        )
        handoff(client, stale["RequestRoute"], 404)
        handoff(scoped(client, reader), ticket["RequestRoute"], 404)
    print(
        "Object responses: scoped handoff, race, corruption, encrypted migration, replay and replacement checks passed"
    )


def ha(root):
    key = root / "key"
    key.write_bytes(os.urandom(32))
    backup = root / "backup"
    backup.mkdir()
    with deployment("kooler:local", True, 4, True, seed(root, 0), key, backup) as (
        connect,
        nodes,
    ):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        client = clients[(leader + 1) % 3]
        saved = prepare(client)
        docker("kill", nodes[leader])
        successor = int(ready(client.meta.endpoint_url).split("-")[-1])
        submit(client, saved)
        docker("start", nodes[leader])
        clients, _ = connect()
        ready(clients[leader].meta.endpoint_url)
        docker("kill", nodes[successor])
        final = int(ready(clients[leader].meta.endpoint_url).split("-")[-1])
        check(clients[leader], saved)
        result = docker("exec", nodes[final], "/kooler", "cluster-backup", "responses")
        docker(
            "exec",
            nodes[final],
            "/kooler",
            "cluster-verify",
            "responses",
            result.split("sha256=")[1].strip(),
        )
        assert not list(backup.rglob(".responses"))
    print(
        "Object responses: pending token and consumed 5 MiB response survived separate encrypted HA leader losses; backup excluded transient state"
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        (ha if "--ha" in sys.argv else standalone)(Path(d))
