"""Decode real SelectObjectContent events through botocore on both deployments."""

import gzip
import json
import os
import sys
import tempfile
from itertools import chain
from pathlib import Path

from benchmark import deployment, docker, ready
from botocore.exceptions import EventStreamError
from keys_test import command, scoped
from public_access_test import expect
from recovery_bench import seed
from s3 import bucket, obj, server

CSV = {"CSV": {"FileHeaderInfo": "USE", "AllowQuotedRecordDelimiter": True}}
LINES = {"JSON": {"Type": "LINES"}}
QUERY = "SELECT s.name, CAST(s.qty AS INT) AS amount FROM S3Object s WHERE CAST(s.qty AS INT) >= 2"


def request(sql, source, output="JSON"):
    return {
        **obj,
        "Expression": sql,
        "ExpressionType": "SQL",
        "InputSerialization": source,
        "OutputSerialization": {output: {}},
        "RequestProgress": {"Enabled": True},
    }


def events(client, **args):
    result = client.select_object_content(**args)
    headers = result["ResponseMetadata"]["HTTPHeaders"]
    assert headers["content-type"] == "application/vnd.amazon.eventstream"
    assert headers["transfer-encoding"] == "chunked"
    assert "content-length" not in headers and headers["x-amz-request-id"]
    return iter(result["Payload"])


def verify(stream, expected, size, processed=None):
    result = bytearray()
    details = None
    stats = None
    ended = False
    for event in stream:
        assert not ended
        if "Records" in event:
            assert stats is None
            result.extend(event["Records"]["Payload"])
        elif "Progress" in event:
            details = event["Progress"]["Details"]
        elif "Stats" in event:
            assert stats is None
            stats = event["Stats"]["Details"]
        elif "End" in event:
            assert stats is not None
            ended = True
        else:
            assert "Cont" in event
    assert ended and result == expected
    assert (
        stats
        == details
        == {
            "BytesScanned": size,
            "BytesProcessed": size if processed is None else processed,
            "BytesReturned": len(expected),
        }
    )


def malformed(client, data, source, code):
    client.put_object(**obj, Body=data)
    try:
        list(events(client, **request("SELECT * FROM S3Object", source)))
    except EventStreamError as error:
        assert error.response["Error"]["Code"] == code, error
    else:
        raise AssertionError("Expected a terminal stream error")


def queries(client):
    data = b"name,qty\r\n" + b"x,1\n" * 16380 + '"é,\n""tea""",2\r\n'.encode()
    client.put_object(**obj, Body=data)
    expected = '{"name":"é,\\n\\"tea\\"","amount":2}\n'.encode()
    verify(events(client, **request(QUERY, CSV)), expected, len(data))
    # LIMIT must stop before the invalid second row and the next input block.
    data = b"valid,1\n" + b'"' + b"x" * 1048577
    client.put_object(**obj, Body=data)
    args = request("SELECT _1 FROM S3Object LIMIT 1", {"CSV": {}}, "CSV")
    verify(events(client, **args), b"valid\n", 65536, 8)
    rows = b'{"n":2,"value":"a,b"}\n' + b'{"n":0}\n' * 100000
    compressed = gzip.compress(rows)
    client.put_object(**obj, Body=compressed)
    args = request(
        "SELECT s.value FROM S3Object s WHERE s.n > 0",
        {**LINES, "CompressionType": "GZIP"},
        "CSV",
    )
    verify(events(client, **args), b'"a,b"\n', len(compressed), len(rows))
    malformed(client, compressed[:-5], args["InputSerialization"], "TruncatedInput")
    malformed(client, b'{"bad":', LINES, "JSONParsingError")
    malformed(client, b'x\n"unclosed', CSV, "CSVParsingError")
    malformed(client, b"x" * 1048577, CSV, "OverMaxRecordSize")
    expect(
        400,
        "InvalidExpression",
        client.select_object_content,
        **request("DELETE FROM S3Object", LINES),
    )
    expect(
        400,
        "InvalidRequest",
        client.select_object_content,
        **request("SELECT * FROM S3Object", LINES),
        ScanRange={"Start": 1},
    )
    # Stop consuming after the first event. Another worker must be able to
    # replace the key while the first worker still holds its open descriptor.
    data = (b"a" * 4096 + b"\n") * 2048
    client.put_object(**obj, Body=data)
    stream = events(client, **request("SELECT * FROM S3Object", {"CSV": {}}, "CSV"))
    first = next(stream)
    assert "Records" in first
    new = b'[{"id":2},{"id":3}]'
    client.put_object(**obj, Body=new)
    verify(chain([first], stream), data, len(data))
    return new


def document(client, data):
    args = request(
        "SELECT s.id FROM S3Object[*] s WHERE s.id = 3", {"JSON": {"Type": "DOCUMENT"}}
    )
    verify(events(client, **args), b'{"id":3}\n', len(data))


def deny_reader(client, reader):
    policy = {
        "Version": "2012-10-17",
        "Statement": {
            "Effect": "Deny",
            "Principal": {"AWS": "reader"},
            "Resource": f"arn:aws:s3:::{bucket}/*",
            "Action": "s3:GetObject",
        },
    }
    client.put_bucket_policy(Bucket=bucket, Policy=json.dumps(policy))
    expect(
        403,
        "AccessDenied",
        reader.select_object_content,
        **request("SELECT * FROM S3Object", LINES),
    )


def standalone(root):
    with server(str(root)) as (client, _):
        client.create_bucket(Bucket=bucket)
        args = request("SELECT * FROM S3Object", LINES)
        expect(404, "NoSuchKey", client.select_object_content, **args)
        data = queries(client)
        reader = scoped(client, command(client, "user-add", "reader", bucket, "read"))
        document(reader, data)
        deny_reader(client, reader)
        client.delete_object(**obj)
        expect(404, "NoSuchKey", client.select_object_content, **args)
    print(
        "Select: signed CSV, gzip JSON, terminal errors, progress, stats, pinned overwrite and policy denial passed"
    )


def ha(root):
    key = root / "key"
    key.write_bytes(os.urandom(32))
    with deployment("kooler:local", True, 4, True, seed(root, 0), key) as (
        connect,
        nodes,
    ):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        client = clients[(leader + 1) % 3]
        client.create_bucket(Bucket=bucket)
        data = queries(client)
        reader = scoped(client, command(client, "user-add", "reader", bucket, "read"))
        document(reader, data)
        docker("kill", nodes[leader])
        assert int(ready(client.meta.endpoint_url).split("-")[-1]) != leader
        document(reader, data)
        deny_reader(client, reader)
        print(
            "Select: encrypted CSV and JSON, follower forwarding, concurrent overwrite and query after leader loss passed"
        )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        (ha if "--ha" in sys.argv else standalone)(Path(directory))
