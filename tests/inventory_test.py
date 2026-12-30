"""Signed S3 inventory reports on standalone storage and encrypted Raft voters."""

import csv
import gzip
import hashlib
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote

from benchmark import deployment, docker, ready
from keys_test import command, scoped
from public_access_test import expect
from recovery_bench import seed
from s3 import server

SOURCE = "photos"
TARGET = "reports"
KEY = "docs/α + ,&"
ARGS = {"Bucket": SOURCE, "Id": "daily"}


def configure(client, encrypted=False):
    client.create_bucket(Bucket=SOURCE)
    client.create_bucket(Bucket=TARGET)
    client.put_bucket_versioning(
        Bucket=SOURCE, VersioningConfiguration={"Status": "Enabled"}
    )
    obj = {"Bucket": SOURCE, "Key": KEY}
    original = client.put_object(**obj, Body=b"abc")
    marker = client.delete_object(**obj)
    client.put_object(Bucket=SOURCE, Key="ignore", Body=b"other")
    dest = {"Bucket": f"arn:aws:s3:::{TARGET}", "Format": "CSV", "Prefix": "a&b/"}
    if encrypted:
        dest["Encryption"] = {"SSES3": {}}
    rule = {
        "Id": "daily",
        "IsEnabled": True,
        "IncludedObjectVersions": "All",
        "Schedule": {"Frequency": "Daily"},
        "Filter": {"Prefix": "docs/"},
        "OptionalFields": ["Size", "ETag", "EncryptionStatus"],
        "Destination": {"S3BucketDestination": dest},
    }
    client.put_bucket_inventory_configuration(**ARGS, InventoryConfiguration=rule)
    return rule, original, marker


def verify(client, expected, encrypted=False):
    rule, original, marker = expected
    assert (
        client.get_bucket_inventory_configuration(**ARGS)["InventoryConfiguration"]
        == rule
    )
    deadline = time.monotonic() + 35
    while True:
        keys = [
            row["Key"]
            for row in client.list_objects_v2(Bucket=TARGET).get("Contents", [])
        ]
        if len(keys) >= 3:
            break
        assert time.monotonic() < deadline, keys
        time.sleep(0.2)
    assert len(keys) == 3 and all(k.startswith("a&b/photos/daily/") for k in keys)

    def read(key):
        obj = client.get_object(Bucket=TARGET, Key=key)
        if encrypted:
            assert obj["ServerSideEncryption"] == "AES256"
        return obj["Body"].read()

    manifest = next(k for k in keys if k.endswith("/manifest.json"))
    data = read(manifest)
    assert hashlib.md5(data).hexdigest().encode() == read(
        manifest.removesuffix("json") + "checksum"
    )
    report = json.loads(data)
    assert (
        report["fileSchema"]
        == "Bucket, Key, VersionId, IsLatest, DeleteMarker, Size, ETag, EncryptionStatus"
    )
    (part,) = report["files"]
    content = read(part["key"])
    assert (
        len(content) == part["size"]
        and hashlib.md5(content).hexdigest() == part["MD5checksum"]
    )
    rows = list(csv.reader(io.StringIO(gzip.decompress(content).decode())))
    assert len(rows) == 2 and all(r[0] == SOURCE and unquote(r[1]) == KEY for r in rows)
    assert rows[0][2:] == [marker["VersionId"], "true", "true", "", "", ""]
    assert rows[1][2:] == [
        original["VersionId"],
        "false",
        "false",
        "3",
        original["ETag"].strip('"'),
        "SSE-S3" if encrypted else "NOT-SSE",
    ]
    return keys


def standalone(root):
    with server(str(root)) as (client, _):
        expected = configure(client)
        user = scoped(client, command(client, "user-add", "app", SOURCE, "write"))
        expect(403, "AccessDenied", user.get_bucket_inventory_configuration, **ARGS)
        expect(
            403,
            "AccessDenied",
            user.list_bucket_inventory_configurations,
            Bucket=SOURCE,
        )
        expect(
            403,
            "AccessDenied",
            user.put_bucket_inventory_configuration,
            **ARGS,
            InventoryConfiguration=expected[0],
        )
        expect(403, "AccessDenied", user.delete_bucket_inventory_configuration, **ARGS)
        for i in range(100):
            rule = dict(expected[0], Id=f"rule-{i:03}", IsEnabled=False)
            client.put_bucket_inventory_configuration(
                Bucket=SOURCE, Id=rule["Id"], InventoryConfiguration=rule
            )
        page = client.list_bucket_inventory_configurations(Bucket=SOURCE)
        assert page["IsTruncated"] and len(page["InventoryConfigurationList"]) == 100
    with server(str(root)) as (client, _):
        tail = client.list_bucket_inventory_configurations(
            Bucket=SOURCE, ContinuationToken=page["NextContinuationToken"]
        )
        assert not tail["IsTruncated"] and tail["InventoryConfigurationList"] == [rule]
        verify(client, expected)
        client.delete_bucket_inventory_configuration(**ARGS)
        expect(
            404,
            "NoSuchConfiguration",
            client.get_bucket_inventory_configuration,
            **ARGS,
        )
    print(
        "Inventory: scoped denial, 100+1 across restart, versioned CSV and both MD5 checks passed"
    )


def ha(root):
    key = root / "key"
    key.write_bytes(os.urandom(32))
    volumes = seed(root, 0)
    with deployment("kooler:local", True, 4, True, volumes, key) as (connect, nodes):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        expected = configure(clients[leader], True)
        docker("kill", nodes[leader])
        other = (leader + 1) % 3
        successor = int(ready(clients[other].meta.endpoint_url).split("-")[-1])
        assert successor != leader
        keys = verify(clients[other], expected, True)
        docker("start", nodes[leader])
        clients, _ = connect()
        ready(clients[leader].meta.endpoint_url)
        assert verify(clients[leader], expected, True) == keys
        docker("kill", nodes[successor])
        ready(clients[leader].meta.endpoint_url)
        assert verify(clients[leader], expected, True) == keys
        clients[leader].delete_bucket_inventory_configuration(**ARGS)
        print(
            "Inventory: encrypted CSV, persisted configuration and unchanged output after two leader losses passed"
        )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        (ha if "--ha" in sys.argv else standalone)(Path(directory))
