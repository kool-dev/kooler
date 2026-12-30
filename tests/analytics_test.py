"""Signed analytics configuration and daily CSV delivery in both deployments."""

import csv
import io
import os
import sys
import tempfile
import time
from pathlib import Path

from benchmark import deployment, docker, ready
from inventory_test import ARGS, SOURCE, TARGET
from keys_test import command, scoped
from public_access_test import expect
from recovery_bench import seed
from s3 import server

RULE = {
    "Id": ARGS["Id"],
    "Filter": {
        "And": {
            "Prefix": "docs/",
            "Tags": [{"Key": "team", "Value": "a&b"}, {"Key": "env", "Value": "prod"}],
        }
    },
    "StorageClassAnalysis": {
        "DataExport": {
            "OutputSchemaVersion": "V_1",
            "Destination": {
                "S3BucketDestination": {
                    "Format": "CSV",
                    "Bucket": f"arn:aws:s3:::{TARGET}",
                    "Prefix": "a&b/",
                }
            },
        }
    },
}


def configure(client):
    client.create_bucket(Bucket=SOURCE)
    client.create_bucket(Bucket=TARGET)
    client.put_bucket_versioning(
        Bucket=SOURCE, VersioningConfiguration={"Status": "Enabled"}
    )
    for key, size, tier in [
        ("docs/a", 42, "STANDARD"),
        ("docs/a", 131072, "STANDARD"),
        ("docs/b", 3, "STANDARD"),
        ("docs/c", 5, "STANDARD_IA"),
        ("docs/deleted", 99, "STANDARD"),
        ("other", 33, "STANDARD"),
        ("docs/mismatch", 56, "STANDARD"),
    ]:
        client.put_object(
            Bucket=SOURCE,
            Key=key,
            Body=b"x" * size,
            StorageClass=tier,
            Tagging="team=a%26b&env=" + ("dev" if key.endswith("mismatch") else "prod"),
        )
    client.delete_object(Bucket=SOURCE, Key="docs/deleted")
    client.put_bucket_analytics_configuration(**ARGS, AnalyticsConfiguration=RULE)
    expect(
        400,
        "MalformedXML",
        client.put_bucket_analytics_configuration,
        **ARGS,
        AnalyticsConfiguration=dict(RULE, Id="other"),
    )
    user = scoped(client, command(client, "user-add", "app", SOURCE, "write"))
    expect(403, "AccessDenied", user.get_bucket_analytics_configuration, **ARGS)
    expect(
        403, "AccessDenied", user.list_bucket_analytics_configurations, Bucket=SOURCE
    )
    expect(403, "AccessDenied", user.delete_bucket_analytics_configuration, **ARGS)
    expect(
        403,
        "AccessDenied",
        user.put_bucket_analytics_configuration,
        **ARGS,
        AnalyticsConfiguration=RULE,
    )


def verify(client, encrypted=False):
    assert (
        client.get_bucket_analytics_configuration(**ARGS)["AnalyticsConfiguration"]
        == RULE
    )
    deadline = time.monotonic() + 35
    while True:
        keys = client.list_objects_v2(Bucket=TARGET).get("Contents", [])
        if keys:
            break
        assert time.monotonic() < deadline, "analytics export missing"
        time.sleep(0.2)
    (item,) = keys
    key = item["Key"]
    assert key.startswith("a&b/photos/daily/analytics/") and key.endswith(".csv")
    obj = client.get_object(Bucket=TARGET, Key=key)
    assert obj["ContentType"] == "text/csv"
    if encrypted:
        assert obj["ServerSideEncryption"] == "AES256"
    data = obj["Body"].read()
    rows = list(csv.DictReader(io.StringIO(data.decode())))
    assert [
        (r["StorageClass"], r["ObjectAge"], r["ObjectCount"], r["Storage_MB"])
        for r in rows
    ] == [
        ("STANDARD", "0-14", "", "0.131072"),
        ("STANDARD", "ALL", "2", "0.131075"),
        ("STANDARD_IA", "ALL", "1", "0.000005"),
    ], rows
    assert all(
        len(r) == 13 and r["ConfigId"] == "daily" and r["GetRequestCount"] == ""
        for r in rows
    )
    return key, data, obj["LastModified"]


def remove(client):
    client.delete_bucket_analytics_configuration(**ARGS)
    expect(
        404, "NoSuchConfiguration", client.get_bucket_analytics_configuration, **ARGS
    )
    client.delete_bucket_analytics_configuration(**ARGS)
    assert client.list_objects_v2(Bucket=TARGET)["KeyCount"] == 1


def standalone(root):
    with server(str(root)) as (client, _):
        configure(client)
        for i in range(100):
            rule = {"Id": f"rule-{i:03}", "StorageClassAnalysis": {}}
            client.put_bucket_analytics_configuration(
                Bucket=SOURCE, Id=rule["Id"], AnalyticsConfiguration=rule
            )
        page = client.list_bucket_analytics_configurations(Bucket=SOURCE)
        assert page["IsTruncated"] and len(page["AnalyticsConfigurationList"]) == 100
        assert page["AnalyticsConfigurationList"][0] == RULE
        saved = verify(client)
    with server(str(root)) as (client, _):
        token = page["NextContinuationToken"]
        tail = client.list_bucket_analytics_configurations(
            Bucket=SOURCE, ContinuationToken=token
        )
        assert not tail["IsTruncated"] and tail["AnalyticsConfigurationList"] == [rule]
        expect(
            400,
            "InvalidArgument",
            client.list_bucket_inventory_configurations,
            Bucket=SOURCE,
            ContinuationToken=token,
        )
        assert verify(client) == saved
        remove(client)
    print(
        "Analytics: 100+1 across restart, filtered live CSV, permissions and deletion passed"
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
        other = (leader + 1) % 3
        configure(clients[other])
        docker("kill", nodes[leader])
        successor = int(ready(clients[other].meta.endpoint_url).split("-")[-1])
        assert successor != leader
        saved = verify(clients[other], True)
        docker("start", nodes[leader])
        clients, _ = connect()
        ready(clients[leader].meta.endpoint_url)
        docker("kill", nodes[successor])
        ready(clients[leader].meta.endpoint_url)
        assert verify(clients[leader], True) == saved
        remove(clients[leader])
    print("Analytics: encrypted report and configuration survived two leader failures")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        (ha if "--ha" in sys.argv else standalone)(Path(directory))
