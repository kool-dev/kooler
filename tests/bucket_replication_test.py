"""Signed replication configuration and allowlisted standalone transfers."""

import json
import os
import subprocess
import tempfile

from public_access_test import expect
from s3 import server

SOURCE = "copy-source"
TARGET = "copy-archive"
ROLE = "arn:kooler:iam::local:role/mirror"
RULE = {
    "ID": "docs & images",
    "Filter": {"Prefix": "docs/"},
    "Priority": 1,
    "Status": "Enabled",
    "DeleteMarkerReplication": {"Status": "Enabled"},
    "Destination": {"Bucket": "arn:aws:s3:::" + TARGET},
}
KEEP = {
    **RULE,
    "ID": "preserve",
    "Priority": 2,
    "Filter": {"Prefix": "docs/keep/"},
    "DeleteMarkerReplication": {"Status": "Disabled"},
}
CONFIG = {"Role": ROLE, "Rules": [RULE, KEEP]}
OFF = {"Role": ROLE, "Rules": [{**RULE, "Status": "Disabled"}]}
LEGACY = {
    "Role": ROLE,
    "Rules": [
        {"Prefix": "legacy/", "Status": "Enabled", "Destination": RULE["Destination"]}
    ],
}


def check(client, config=CONFIG):
    result = client.get_bucket_replication(Bucket=SOURCE)["ReplicationConfiguration"]
    assert result == config, result


def configure(client, config=CONFIG):
    result = client.put_bucket_replication(
        Bucket=SOURCE, ReplicationConfiguration=config
    )
    assert result["ResponseMetadata"]["HTTPStatusCode"] == 200
    check(client, config)


def absent(client):
    expect(
        404,
        "ReplicationConfigurationNotFoundError",
        client.get_bucket_replication,
        Bucket=SOURCE,
    )


def remove(client):
    result = client.delete_bucket_replication(Bucket=SOURCE)
    assert result["ResponseMetadata"]["HTTPStatusCode"] == 204
    absent(client)


def start(client):
    client.create_bucket(Bucket=SOURCE)
    absent(client)
    expect(
        400,
        "InvalidRequest",
        client.put_bucket_replication,
        Bucket=SOURCE,
        ReplicationConfiguration=CONFIG,
    )
    client.put_bucket_versioning(
        Bucket=SOURCE, VersioningConfiguration={"Status": "Enabled"}
    )
    configure(client)
    expect(
        409,
        "InvalidBucketState",
        client.put_bucket_versioning,
        Bucket=SOURCE,
        VersioningConfiguration={"Status": "Suspended"},
    )


def validation(client):
    for call, kwargs in [
        (client.get_bucket_replication, {}),
        (client.delete_bucket_replication, {}),
        (client.put_bucket_replication, {"ReplicationConfiguration": CONFIG}),
    ]:
        expect(404, "NoSuchBucket", call, Bucket="missing-source", **kwargs)
        expect(
            403,
            "AccessDenied",
            call,
            Bucket=SOURCE,
            ExpectedBucketOwner="wrong",
            **kwargs,
        )
    for rules in [
        [{**RULE, "Filter": {"Tag": {"Key": "type", "Value": "photo"}}}],
        [{**RULE, "Destination": {"Bucket": "https://example.org"}}],
        [{**RULE, "Prefix": "unfiltered/"}],
        [{**RULE, "Status": "Maybe"}],
        [{**RULE, "Destination": {**RULE["Destination"], "StorageClass": "GLACIER"}}],
        [RULE, {**KEEP, "Priority": 1}],
        [RULE, {**KEEP, "ID": RULE["ID"]}],
        [{k: v for k, v in RULE.items() if k != "DeleteMarkerReplication"}],
    ]:
        expect(
            400,
            "MalformedXML",
            client.put_bucket_replication,
            Bucket=SOURCE,
            ReplicationConfiguration={"Role": ROLE, "Rules": rules},
        )
    check(client)
    configure(client, LEGACY)
    configure(client)
    remove(client)
    remove(client)
    client.put_bucket_versioning(
        Bucket=SOURCE, VersioningConfiguration={"Status": "Suspended"}
    )
    client.put_bucket_versioning(
        Bucket=SOURCE, VersioningConfiguration={"Status": "Enabled"}
    )
    configure(client)
    client.delete_bucket(Bucket=SOURCE)
    start(client)


def standalone():
    with (
        tempfile.TemporaryDirectory() as src,
        tempfile.TemporaryDirectory() as dst,
        server(dst) as (remote, url),
    ):
        peer = {
            "url": url,
            "access": "local",
            "secret": "test-secret",
            "source": SOURCE,
            "destination": TARGET,
            "role": ROLE,
            "delete_markers": True,
        }
        settings = {"KOOLER_PEERS": json.dumps([peer])}

        def send(success=True, **options):
            env = dict(
                os.environ,
                KOOLER_DATA=src,
                KOOLER_PEERS=json.dumps([{**peer, **options}]),
            )
            run = subprocess.run(
                ["./kooler", "replicate", "--once"], env=env, timeout=30, check=False
            )
            assert (run.returncode == 0) == success

        def keys():
            return {
                row["Key"]
                for row in remote.list_objects_v2(Bucket=TARGET).get("Contents", [])
            }

        with server(src, **settings) as (client, _):
            start(client)
            validation(client)
            client.create_bucket(Bucket="other-source")
            client.put_object(Bucket="other-source", Key="docs/private", Body=b"other")
            for key in ["docs/report", "docs/keep/report", "outside", "docs/archive"]:
                client.put_object(
                    Bucket=SOURCE,
                    Key=key,
                    Body=b"v1",
                    Metadata={"name": "original"},
                    Tagging="x=y",
                )
            send(False)
            assert not remote.list_buckets()["Buckets"]
            send(False, role="")
        with server(src, **settings) as (client, _):
            check(client)
            remote.create_bucket(Bucket=TARGET)
            remote.put_bucket_versioning(
                Bucket=TARGET, VersioningConfiguration={"Status": "Enabled"}
            )
            send()
            send()
            assert keys() == {"docs/report", "docs/keep/report", "docs/archive"}
            assert len(remote.list_object_versions(Bucket=TARGET)["Versions"]) == 3
            obj = {"Bucket": TARGET, "Key": "docs/report"}
            assert remote.get_object(**obj)["Metadata"] == {"name": "original"}
            assert remote.get_object_tagging(**obj)["TagSet"] == [
                {"Key": "x", "Value": "y"}
            ]
            for key in ["docs/report", "docs/keep/report"]:
                client.delete_object(Bucket=SOURCE, Key=key)
            send()
            assert keys() == {"docs/keep/report", "docs/archive"}
            assert (
                remote.list_object_versions(Bucket=TARGET)["DeleteMarkers"][0]["Key"]
                == "docs/report"
            )
            client.delete_object(Bucket=SOURCE, Key="docs/archive")
            send(delete_markers=False)
            assert "docs/archive" in keys()
            for config in [
                OFF,
                {**CONFIG, "Role": ROLE + "-different"},
                {
                    "Role": ROLE,
                    "Rules": [
                        {**RULE, "Destination": {"Bucket": "arn:aws:s3:::not-allowed"}}
                    ],
                },
            ]:
                configure(client, config)
                client.put_object(Bucket=SOURCE, Key="docs/blocked", Body=b"secret")
                send()
                assert "docs/blocked" not in keys()
            assert [row["Name"] for row in remote.list_buckets()["Buckets"]] == [TARGET]
            configure(client)
            client.put_object(Bucket=SOURCE, Key="docs/revoked", Body=b"secret")
            remove(client)
            send()
            assert "docs/revoked" not in keys()
            configure(client, LEGACY)
            client.put_object(Bucket=SOURCE, Key="legacy/test", Body=b"legacy")
            send()
            assert (
                remote.get_object(Bucket=TARGET, Key="legacy/test")["Body"].read()
                == b"legacy"
            )
    print(
        "Signed replication rules, destination restrictions, retries, priorities, marker controls and deletion passed"
    )


if __name__ == "__main__":
    standalone()
