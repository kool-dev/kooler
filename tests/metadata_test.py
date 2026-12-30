"""Signed metadata configuration APIs and local reports from recovered data."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from benchmark import deployment, docker, ready
from keys_test import command, scoped
from public_access_test import expect
from recovery_bench import seed
from s3 import bucket, obj, server

ON = {"ConfigurationState": "ENABLED"}
OFF = {"ConfigurationState": "DISABLED"}
LEGACY = {
    "TableName": "changes",
    "TableBucketArn": "arn:aws:s3tables:us-east-1:123456789012:bucket/example",
}


def retention(days):
    return {"RecordExpiration": {"Expiration": "ENABLED", "Days": days}}


def config(client):
    return client.get_bucket_metadata_configuration(Bucket=bucket)[
        "GetBucketMetadataConfigurationResult"
    ]["MetadataConfigurationResult"]


def configure(client):
    client.create_bucket(Bucket=bucket)
    client.put_bucket_versioning(
        Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
    )
    expect(
        404,
        "NoSuchMetadataConfiguration",
        client.get_bucket_metadata_configuration,
        Bucket=bucket,
    )
    writer = command(client, "user-add", "writer", bucket, "write")
    guest = scoped(client, writer)
    body = {
        "JournalTableConfiguration": retention(7),
        "InventoryTableConfiguration": ON,
    }
    expect(
        403,
        "AccessDenied",
        guest.create_bucket_metadata_configuration,
        Bucket=bucket,
        MetadataConfiguration=body,
    )
    client.create_bucket_metadata_configuration(
        Bucket=bucket, MetadataConfiguration=body, ChecksumAlgorithm="SHA256"
    )
    expect(
        409,
        "MetadataConfigurationAlreadyExists",
        client.create_bucket_metadata_configuration,
        Bucket=bucket,
        MetadataConfiguration=body,
    )
    statement = {
        "Effect": "Allow",
        "Action": [
            "s3:GetBucketMetadataTableConfiguration",
            "s3:UpdateBucketMetadataAnnotationTableConfiguration",
        ],
        "Resource": f"arn:aws:s3:::{bucket}",
        "Principal": "writer",
    }
    client.put_bucket_policy(
        Bucket=bucket,
        Policy=json.dumps({"Version": "2012-10-17", "Statement": statement}),
    )
    assert (
        config(guest)["InventoryTableConfigurationResult"]["ConfigurationState"]
        == "ENABLED"
    )
    expect(
        403,
        "AccessDenied",
        guest.update_bucket_metadata_inventory_table_configuration,
        Bucket=bucket,
        InventoryTableConfiguration=OFF,
    )
    guest.update_bucket_metadata_annotation_table_configuration(
        Bucket=bucket, AnnotationTableConfiguration=ON
    )
    client.update_bucket_metadata_inventory_table_configuration(
        Bucket=bucket, InventoryTableConfiguration=OFF
    )
    assert (
        config(client)["InventoryTableConfigurationResult"]["ConfigurationState"]
        == "DISABLED"
    )
    client.update_bucket_metadata_inventory_table_configuration(
        Bucket=bucket, InventoryTableConfiguration=ON
    )
    client.update_bucket_metadata_journal_table_configuration(
        Bucket=bucket, JournalTableConfiguration=retention(30)
    )
    expect(
        400,
        "InvalidRequest",
        client.update_bucket_metadata_journal_table_configuration,
        Bucket=bucket,
        JournalTableConfiguration=retention(6),
    )
    first = client.put_object(**obj, Body=b"first")["VersionId"]
    client.put_object_annotation(
        **obj, AnnotationName="review.α", AnnotationPayload=b"approved"
    )
    client.put_object(**obj, Body=b"second", StorageClass="GLACIER")
    client.delete_object(**obj)
    return writer, first


def check(client, writer):
    guest = scoped(client, writer)
    result = config(guest)
    assert result["DestinationResult"]["TableNamespace"] == bucket
    assert (
        result["JournalTableConfigurationResult"]["RecordExpiration"]
        == retention(30)["RecordExpiration"]
    )
    for kind in ["Inventory", "Annotation"]:
        assert result[kind + "TableConfigurationResult"]["TableStatus"] == "ACTIVE"
    expect(
        403, "AccessDenied", guest.delete_bucket_metadata_configuration, Bucket=bucket
    )


def rows(root, table, key=None):
    env = dict(os.environ, KOOLER_DATA=str(root))
    if key:
        env["KOOLER_SSE_KEY_FILE"] = str(key)
    output = subprocess.check_output(["./kooler", "metadata", bucket, table], env=env)
    return [json.loads(line) for line in output.splitlines()]


def reports(root, first, key=None):
    changes = rows(root, "journal", key)
    assert len(changes) == 3 and len({row["id"] for row in changes}) == 3
    assert {row["key"] for row in changes} == {obj["Key"]}
    assert sorted(row["size"] for row in changes) == [0, 5, 6]
    assert any(row["event"] == "ObjectRemoved:DeleteMarkerCreated" for row in changes)
    objects = rows(root, "inventory", key)
    assert len(objects) == 3 and any(
        row["current"] and row["deleted"] for row in objects
    )
    assert any(row["storage_class"] == "GLACIER" for row in objects)
    (note,) = rows(root, "annotations", key)
    assert (
        note["version"] == first
        and note["annotation"] == "review.α"
        and note["size"] == 8
    )


def standalone(root):
    store = root / "store"
    with server(str(store)) as (client, _):
        writer, first = configure(client)
    reports(store, first)
    # Age one row in a disposable plaintext store. Reporting hides it
    # immediately, while maintenance actually removes the file.
    journal = store / bucket / ".journal"
    path = next(journal.iterdir())
    old = json.loads(path.read_bytes())
    old["modified"] = "2000-01-01T00:00:00Z"
    old["key"] = "946684800000000000-" + path.name.split("-")[1]
    (journal / old["key"]).write_text(json.dumps(old) + "\n")
    assert len(rows(store, "journal")) == 3 and len(list(journal.iterdir())) == 4
    subprocess.run(
        ["./kooler", "maintain", "--once"],
        env=dict(os.environ, KOOLER_DATA=str(store)),
        check=True,
    )
    assert len(list(journal.iterdir())) == 3
    key = root / "key"
    key.write_bytes(os.urandom(32))
    settings = {"KOOLER_SSE_KEY_FILE": str(key)}
    for cmd in ["encrypt", "verify"]:
        subprocess.run(
            ["./kooler", cmd],
            env=dict(os.environ, KOOLER_DATA=str(store), **settings),
            check=True,
        )
    reports(store, first, key)
    with server(str(store), **settings) as (client, _):
        check(client, writer)
        client.delete_bucket_metadata_configuration(Bucket=bucket)
        assert not (store / bucket / ".journal").exists()
        client.create_bucket_metadata_table_configuration(
            Bucket=bucket, MetadataTableConfiguration={"S3TablesDestination": LEGACY}
        )
        client.put_object(**obj, Body=b"legacy")
    assert len(rows(store, "journal", key)) == 1
    with server(str(store), **settings) as (client, _):
        result = client.get_bucket_metadata_table_configuration(Bucket=bucket)[
            "GetBucketMetadataTableConfigurationResult"
        ]
        assert result["Status"] == "ACTIVE"
        target = result["MetadataTableConfigurationResult"]["S3TablesDestinationResult"]
        assert LEGACY.items() <= target.items()
        client.delete_bucket_metadata_table_configuration(Bucket=bucket)
        expect(
            404,
            "NoSuchMetadataConfiguration",
            client.get_bucket_metadata_configuration,
            Bucket=bucket,
        )
    print(
        "Metadata: nine signed operations, scoped access, version reports, migration and restart passed"
    )


def ha(root):
    key = root / "key"
    key.write_bytes(os.urandom(32))
    volumes = seed(root, 0)
    backup = root / "backup"
    backup.mkdir()
    with deployment("kooler:local", True, 4, True, volumes, key, backup) as (
        connect,
        nodes,
    ):
        clients, _ = connect()
        leader = int(ready(clients[0].meta.endpoint_url).split("-")[-1])
        other = (leader + 1) % 3
        writer, first = configure(clients[other])
        docker("kill", nodes[leader])
        successor = int(ready(clients[other].meta.endpoint_url).split("-")[-1])
        assert successor != leader
        check(clients[other], writer)
        legacy_bucket = "legacy-metadata"
        clients[other].create_bucket(Bucket=legacy_bucket)
        clients[other].create_bucket_metadata_table_configuration(
            Bucket=legacy_bucket,
            MetadataTableConfiguration={"S3TablesDestination": LEGACY},
        )
        clients[other].put_object(Bucket=legacy_bucket, Key="old", Body=b"kept")
        clients[other].delete_bucket_metadata_table_configuration(Bucket=legacy_bucket)
        docker("start", nodes[leader])
        clients, _ = connect()
        ready(clients[leader].meta.endpoint_url)
        docker("kill", nodes[successor])
        final = int(ready(clients[leader].meta.endpoint_url).split("-")[-1])
        check(clients[leader], writer)
        expect(
            404,
            "NoSuchMetadataConfiguration",
            clients[leader].get_bucket_metadata_configuration,
            Bucket=legacy_bucket,
        )
        assert (
            clients[leader].get_object(Bucket=legacy_bucket, Key="old")["Body"].read()
            == b"kept"
        )
        result = docker("exec", nodes[final], "/kooler", "cluster-backup", "tables")
        digest = result.split("sha256=")[1].strip()
        docker("exec", nodes[final], "/kooler", "cluster-verify", "tables", digest)
        work = backup / "tables"
        assert not (work / legacy_bucket / ".journal").exists()
        assert all(
            p.stat().st_size == 16384 for p in (work / bucket / ".journal").iterdir()
        )
        reports(work, first, key)
    print(
        "Metadata: encrypted journal, inventory, annotations and grants survived two HA leader failures"
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        (ha if "--ha" in sys.argv else standalone)(Path(tmp))
