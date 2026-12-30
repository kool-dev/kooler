"""Decode real SelectObjectContent events through botocore on both deployments."""

import bz2
import gzip
import json
import os
import random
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
    if isinstance(size, range):
        assert stats["BytesScanned"] in size, stats
        size = stats["BytesScanned"]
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


def ranges(client):
    # Place the first byte of a multibyte character at the end of a GCM
    # block. Its row spans three blocks and must belong to exactly one scan.
    header = b"# notes\r\n\r\nname,qty\r\n"
    prefix = header + b"#" + b"x" * (65535 - len(header) - 2) + b"\n"
    row = "é".encode() + b"z" * 65536 + b",2\r\n"
    tail = b"last,3"
    data = prefix + row + tail
    client.put_object(**obj, Body=data)
    assert client.head_object(**obj)["ServerSideEncryption"] == "AES256"
    csv = {"CSV": {"FileHeaderInfo": "USE"}}
    args = request("SELECT s.qty FROM S3Object s", csv, "CSV")
    start = len(prefix)
    last = start + len(row)
    for bounds, expected, processed in [
        ({"Start": 0, "End": start - 1}, b"", start),
        ({"Start": start, "End": start}, b"2\n", len(row)),
        ({"Start": start + 1}, b"3\n", len(tail)),
        ({"Start": last - 1, "End": last - 1}, b"", 0),
        ({"Start": last}, b"3\n", len(tail)),
        ({"End": len(tail)}, b"3\n", len(tail)),
        ({"End": len(tail) - 1}, b"", 0),
        ({"Start": len(data)}, b"", 0),
        ({"End": 0}, b"", 0),
    ]:
        verify(
            events(client, **args, ScanRange=bounds),
            expected,
            range(processed, len(data) + 65537),
            processed,
        )
    ignored = request(
        "SELECT _2 FROM S3Object", {"CSV": {"FileHeaderInfo": "IGNORE"}}, "CSV"
    )
    verify(
        events(client, **ignored, ScanRange={"Start": last}),
        b"3\n",
        65536 + len(tail) + 1,
        len(tail),
    )
    # Seek past malformed input and stop before another malformed record.
    prefix = b"x" * 200000 + b"\n"
    row = b'{"id":7}\r\n'
    args = request("SELECT s.id FROM S3Object s", LINES, "CSV")
    args["Key"] = "partition.jsonl"
    client.put_object(Bucket=bucket, Key=args["Key"], Body=prefix + row + b"{bad}\n")
    args["ScanRange"] = {"Start": len(prefix), "End": len(prefix)}
    verify(events(client, **args), b"7\n", len(row) + 7, len(row))
    count = request("SELECT COUNT(*) FROM S3Object", LINES, "CSV")
    count["Key"] = args["Key"]
    verify(
        events(client, **count, ScanRange={"Start": 5, "End": 6}),
        b"0\n",
        range(1, 65537),
        0,
    )
    for source, bounds in [
        (LINES, {}),
        (LINES, {"Start": 2, "End": 1}),
        (CSV, {"Start": 0}),
        ({"JSON": {"Type": "DOCUMENT"}}, {"Start": 0}),
        ({**LINES, "CompressionType": "GZIP"}, {"Start": 0}),
        ({**LINES, "CompressionType": "BZIP2"}, {"Start": 0}),
    ]:
        expect(
            400,
            "InvalidRequest",
            client.select_object_content,
            **request("SELECT * FROM S3Object", source),
            ScanRange=bounds,
        )
    print(
        "Encrypted ScanRange: inclusive CSV, suffix, CRLF, split UTF-8, headers, JSON Lines and stats passed"
    )
    return args


def bzip_queries(client):
    # Small transform blocks, multiple encrypted input records, and a CSV
    # line that crosses both the transform and Select buffer boundaries.
    source = {"CSV": {}, "CompressionType": "BZIP2"}
    random_hex = random.Random(1).randbytes(530000).hex().encode()
    rows = b"".join(
        random_hex[i : i + 106] + b"\n" for i in range(0, len(random_hex), 106)
    )
    data = bz2.compress(rows, compresslevel=1)
    assert len(data) > 8 * 65536
    client.put_object(**obj, Body=data)
    assert client.head_object(**obj)["ServerSideEncryption"] == "AES256"
    args = request("SELECT * FROM S3Object", source, "CSV")
    verify(events(client, **args), rows, len(data), len(rows))
    limited = request("SELECT * FROM S3Object LIMIT 1", source, "CSV")
    verify(events(client, **limited), rows[:107], 65536, 107)
    malformed(client, data[:-1], source, "TruncatedInput")
    malformed(
        client, data[:10] + bytes([data[10] ^ 1]) + data[11:], source, "TruncatedInput"
    )
    malformed(client, bz2.compress(b"x" * 1048577), source, "OverMaxRecordSize")
    document = b'[{"id":2},{"id":3}]'
    data = bz2.compress(document)
    client.put_object(**obj, Body=data)
    args = request(
        "SELECT s.id FROM S3Object[*] s WHERE s.id = 3",
        {"JSON": {"Type": "DOCUMENT"}, "CompressionType": "BZIP2"},
    )
    verify(events(client, **args), b'{"id":3}\n', len(data), len(document))
    # A member boundary can even split a UTF-8 character inside a JSON row.
    rows = '{"v":"é"}\n'.encode() + b'{"v":"abc"}\n' * 100000
    data = bz2.compress(rows[:7]) + bz2.compress(b"") + bz2.compress(rows[7:])
    args = request(
        "SELECT COUNT(*) FROM S3Object", {**LINES, "CompressionType": "BZIP2"}, "CSV"
    )
    args["Key"] = "counts.jsonl.bz2"
    client.put_object(Bucket=bucket, Key=args["Key"], Body=data)
    verify(events(client, **args), b"100001\n", len(data), len(rows))
    print(
        "Encrypted BZIP2: multi-block CSV, early LIMIT, malformed input, JSON documents and concatenated JSON Lines passed"
    )
    return args, len(data), len(rows)


def repeat_bzip(client, saved):
    args, size, processed = saved
    verify(events(client, **args), b"100001\n", size, processed)


def predicates(client, upload=False):
    item = {"Bucket": bucket, "Key": "orders.csv"}
    rows = b"name,qty,active\ntea,1,no\ntea,12,yes\ncoffee,11,yes\nwater,0,yes\ncoffee,10,no\n"
    if upload:
        client.put_object(**item, Body=rows)
        assert client.head_object(**item)["ServerSideEncryption"] == "AES256"
    source = {"CSV": {"FileHeaderInfo": "USE"}}
    query = "SELECT s.name FROM S3Object s WHERE "
    for condition, expected in [
        (
            "s.name='tea' OR CAST(s.qty AS INT)>=10 AND s.active='yes'",
            b"tea\ntea\ncoffee\n",
        ),
        (
            "(s.name='tea' OR CAST(s.qty AS INT)>=10) AND s.active='yes'",
            b"tea\ncoffee\n",
        ),
        (
            "(s.active='yes' AND (s.qty=0 OR s.qty=11)) OR s.qty=1 LIMIT 2",
            b"tea\ncoffee\n",
        ),
    ]:
        args = request(query + condition, source, "CSV")
        args.update(item)
        verify(
            events(client, **args),
            expected,
            len(rows),
            rows.index(b"water") if "LIMIT" in condition else len(rows),
        )
    for condition in ["s.qty=1 OR", "(s.qty=1 OR s.qty=2", "s.qty=1 AND ()"]:
        args = request(query + condition, source)
        args.update(item)
        expect(400, "InvalidExpression", client.select_object_content, **args)
    print(
        "Encrypted Select: AND precedence, grouped OR, nested LIMIT and invalid expressions passed"
    )
    item = {"Bucket": bucket, "Key": "nullable.jsonl"}
    rows = (
        b'{"id":1,"x":null}\n{"id":2,"pad":"'
        + b"x" * 65536
        + b'"}\n{"id":3,"x":0}\n{"id":4,"x":1}\n{"id":5,"x":2}'
    )
    if upload:
        client.put_object(**item, Body=rows)
        assert client.head_object(**item)["ServerSideEncryption"] == "AES256"
    query = "SELECT s.id FROM S3Object s WHERE "
    for condition, expected in [
        ("s.x IS NULL", b"1\n2\n"),
        ("s.x IS NOT NULL", b"3\n4\n5\n"),
        ("NOT s.x=1", b"3\n5\n"),
        ("NOT s.x=1 AND s.id=3 OR s.id=1", b"1\n3\n"),
        ("NOT (s.x=1 AND s.id=3 OR s.id=1)", b"2\n3\n4\n5\n"),
        ("NOT (s.x=1 OR s.id=3)", b"5\n"),
        ("NOT s.x IS NULL AND s.x <> NULL", b""),
    ]:
        args = request(query + condition, LINES, "CSV")
        args.update(item)
        verify(events(client, **args), expected, len(rows))
    for condition in ["NOT", "s.x IS NOT", "s.x IS NOT NULL NOT"]:
        args = request(query + condition, LINES)
        args.update(item)
        expect(400, "InvalidExpression", client.select_object_content, **args)
    print(
        "Encrypted Select: NOT precedence, null, missing and unknown comparisons passed"
    )


def aggregates(client, upload=False):
    item = {"Bucket": bucket, "Key": "totals.csv"}
    block = b"keep,-3\nskip,bad\nkeep,10\n"
    body = b"flag,qty\n" + block * 32768 + b"keep,2"
    source = {"CSV": {"FileHeaderInfo": "USE"}}
    if upload:
        client.put_object(**item, Body=body)
        assert client.head_object(**item)["ServerSideEncryption"] == "AES256"
    sql = (
        "SELECT COUNT(*) AS rows, SUM(CAST(s.qty AS INT)) AS total, "
        "AVG(s.qty) AS mean, MIN(s.qty) AS low, MAX(s.qty) AS high "
        "FROM S3Object s WHERE s.flag='keep' LIMIT 1"
    )
    args = request(sql, source)
    args.update(item)
    # Include the final unterminated record and consume every input block
    # before returning the single aggregate row.
    total = 7 * 32768 + 2
    expected = {
        "rows": 65537,
        "total": total,
        "mean": total / 65537,
        "low": -3,
        "high": 10,
    }
    verify(
        events(client, **args),
        (json.dumps(expected, separators=(",", ":")) + "\n").encode(),
        len(body),
    )
    args["Expression"] = sql.replace("'keep'", "'absent'")
    verify(
        events(client, **args),
        b'{"rows":0,"total":null,"mean":null,"low":null,"high":null}\n',
        len(body),
    )
    args["Expression"] = sql.replace("s.flag='keep'", "s.flag='skip'")
    try:
        for event in events(client, **args):
            assert "Records" not in event and "End" not in event
    except EventStreamError as error:
        assert error.response["Error"]["Code"] == "CastFailed"
    else:
        raise AssertionError("Expected a terminal aggregate error")
    print(
        "Encrypted Select: SUM, AVG, MIN, MAX and COUNT across 65,537 matches, empty input and cast failure passed"
    )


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
    key = root / "range-key"
    key.write_bytes(os.urandom(32))
    with server(str(root / "encrypted"), KOOLER_SSE_KEY_FILE=str(key)) as (client, _):
        client.create_bucket(Bucket=bucket)
        saved = ranges(client)
        compressed = bzip_queries(client)
        predicates(client, upload=True)
        aggregates(client, upload=True)
    with server(str(root / "encrypted"), KOOLER_SSE_KEY_FILE=str(key)) as (client, _):
        verify(events(client, **saved), b"7\n", 17, 10)
        repeat_bzip(client, compressed)
        predicates(client)
        aggregates(client)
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
        leader_name = ready(clients[0].meta.endpoint_url)
        leader = int(leader_name.split("-")[-1])
        client = clients[(leader + 1) % 3]
        assert ready(client.meta.endpoint_url) == leader_name
        client.create_bucket(Bucket=bucket)
        saved = ranges(client)
        compressed = bzip_queries(client)
        predicates(client, upload=True)
        aggregates(client, upload=True)
        data = queries(client)
        reader = scoped(client, command(client, "user-add", "reader", bucket, "read"))
        document(reader, data)
        docker("kill", nodes[leader])
        assert int(ready(client.meta.endpoint_url).split("-")[-1]) != leader
        document(reader, data)
        verify(events(reader, **saved), b"7\n", 17, 10)
        repeat_bzip(reader, compressed)
        predicates(reader)
        aggregates(reader)
        deny_reader(client, reader)
        expect(403, "AccessDenied", reader.select_object_content, **saved)
        print(
            "Select: encrypted CSV and JSON, follower forwarding, concurrent overwrite and query after leader loss passed"
        )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        (ha if "--ha" in sys.argv else standalone)(Path(directory))
