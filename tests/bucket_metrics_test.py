"""SigV4 bucket metrics rules and local Prometheus counters."""

import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from public_access_test import expect
from s3 import server

RULE = {"Id": "images", "Filter": {"Prefix": "photos/"}}
ALL = {"Id": "all"}


def put(client, bucket, rule=RULE):
    result = client.put_bucket_metrics_configuration(
        Bucket=bucket, Id=rule["Id"], MetricsConfiguration=rule
    )
    assert result["ResponseMetadata"]["HTTPStatusCode"] == 200


def check(client, bucket, rule=RULE):
    assert (
        client.get_bucket_metrics_configuration(Bucket=bucket, Id=rule["Id"])[
            "MetricsConfiguration"
        ]
        == rule
    )
    page = client.list_bucket_metrics_configurations(Bucket=bucket)
    assert not page["IsTruncated"] and rule in page["MetricsConfigurationList"]


def remove(client, bucket):
    result = client.delete_bucket_metrics_configuration(Bucket=bucket, Id=RULE["Id"])
    assert result["ResponseMetadata"]["HTTPStatusCode"] == 204
    expect(
        404,
        "NoSuchConfiguration",
        client.get_bucket_metrics_configuration,
        Bucket=bucket,
        Id=RULE["Id"],
    )


def scrape(client, token):
    req = urllib.request.Request(
        client.meta.endpoint_url + "/.kooler/metrics",
        headers={"Authorization": "Bearer " + token},
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        return response.read().decode().splitlines()


def usage(client, token, bucket, size, objects):
    lines = scrape(client, token)
    for name, value in (("bytes", size), ("objects", objects)):
        prefix = f'kooler_bucket_live_{name}{{bucket="{bucket}"}} '
        assert [line for line in lines if line.startswith(prefix)] == [
            prefix + str(value)
        ]
    return lines


def counts(client, bucket, token):
    lines = scrape(client, token)
    prefix = f'kooler_bucket_requests_total{{bucket="{bucket}",id="'
    return {
        line[len(prefix) :].split('"')[0]: int(line.split()[-1])
        for line in lines
        if line.startswith(prefix)
    }


def traffic(client, bucket, token, rule, expected):
    # Download counters publish after the final send, which can race a scrape.
    labels = f'{{bucket="{bucket}",id="{rule}"}}'
    deadline = time.monotonic() + 5
    while True:
        values = {
            line.split("{")[0]: float(line.split()[-1])
            for line in scrape(client, token)
            if labels in line
        }
        actual = tuple(
            values.get(f"kooler_bucket_{field}_total")
            for field in ("requests", "received_bytes", "sent_object_bytes")
        )
        if actual == expected:
            assert values["kooler_bucket_processing_seconds_total"] >= 0
            return
        assert time.monotonic() < deadline, (values, expected)
        time.sleep(0.05)


def storage():
    settings = {
        "KOOLER_METRICS_TOKEN": "scrape",
        "KOOLER_BUCKET_QUOTA": "100",
        "KOOLER_MIN_FREE_BYTES": "512",
    }
    bucket = "tenant-assets"
    item = {"Bucket": bucket, "Key": "private-customer-key"}
    with tempfile.TemporaryDirectory() as root:
        with server(root, **settings) as (s3, _):
            s3.create_bucket(Bucket=bucket)
            s3.put_bucket_versioning(
                Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
            )
            s3.put_object(**item, Body=b"original")
            lines = scrape(s3, "scrape")
            assert "kooler_storage_live_objects 1" in lines
            assert "kooler_storage_live_bytes 8" in lines
            assert not any(bucket in line for line in lines)
            try:
                scrape(s3, "wrong")
            except urllib.error.HTTPError as exc:
                assert exc.code == 403
            else:
                raise AssertionError("invalid metrics token accepted")
        settings["KOOLER_METRICS_BUCKETS"] = "1"
        with server(root, **settings) as (s3, _):
            s3.create_bucket(Bucket="empty-tenant")
            usage(s3, "scrape", "empty-tenant", 0, 0)
            s3.put_object(**item, Body=b"new")
            s3.put_object(Bucket=bucket, Key="zero", Body=b"")
            upload = s3.create_multipart_upload(**item)["UploadId"]
            s3.upload_part(**item, UploadId=upload, PartNumber=1, Body=b"incomplete")
            lines = usage(s3, "scrape", bucket, 3, 2)
            assert "kooler_storage_live_bytes 3" in lines
            assert "kooler_storage_live_objects 2" in lines
            assert "kooler_bucket_quota_bytes 100" in lines
            assert "kooler_storage_min_free_bytes 512" in lines
            assert not any(item["Key"] in line or upload in line for line in lines)
            assert any(
                line.startswith("kooler_storage_available_bytes ")
                and int(line.split()[1]) > 0
                for line in lines
            )
            s3.delete_bucket(Bucket="empty-tenant")
            marker = s3.delete_object(**item)["VersionId"]
            lines = usage(s3, "scrape", bucket, 0, 1)
            assert not any("empty-tenant" in line for line in lines)
            s3.delete_object(**item, VersionId=marker)
        with server(root, **settings) as (s3, _):
            usage(s3, "scrape", bucket, 3, 2)
    print("Prometheus storage, quota, empty objects, versions and restart passed")


def standalone():
    bucket = "metrics-test"
    # Eight pooled HEAD connections can all stay open. Give the separate
    # scrape connection a worker so it doesn't race their idle timeouts.
    settings = {"KOOLER_METRICS_TOKEN": "scrape", "KOOLER_WORKERS": "9"}
    with tempfile.TemporaryDirectory() as root:
        with server(root, **settings) as (client, _):
            for call, kwargs in [
                (client.get_bucket_metrics_configuration, {"Id": "images"}),
                (client.list_bucket_metrics_configurations, {}),
                (
                    client.put_bucket_metrics_configuration,
                    {"Id": "images", "MetricsConfiguration": RULE},
                ),
                (client.delete_bucket_metrics_configuration, {"Id": "images"}),
            ]:
                expect(404, "NoSuchBucket", call, Bucket=bucket, **kwargs)
                expect(
                    403,
                    "AccessDenied",
                    call,
                    Bucket=bucket,
                    ExpectedBucketOwner="wrong",
                    **kwargs,
                )
            client.create_bucket(Bucket=bucket)
            put(client, bucket)
            put(client, bucket, ALL)
            for bad in [
                {"Id": "different"},
                {"Id": "images", "Filter": {"Tag": {"Key": "x", "Value": "y"}}},
            ]:
                expect(
                    400,
                    "MalformedXML",
                    client.put_bucket_metrics_configuration,
                    Bucket=bucket,
                    Id="images",
                    MetricsConfiguration=bad,
                )
            expect(
                400,
                "InvalidArgument",
                client.put_bucket_metrics_configuration,
                Bucket=bucket,
                Id="bad/name",
                MetricsConfiguration={"Id": "bad/name"},
            )
            check(client, bucket)
            obj = {"Bucket": bucket, "Key": "photos/a + ü"}
            client.put_object(**obj, Body=b"photo")
            client.put_object(Bucket=bucket, Key="other", Body=b"other")
            with ThreadPoolExecutor(8) as pool:
                list(pool.map(lambda _: client.head_object(**obj), range(24)))
            assert counts(client, bucket, "scrape") == {"images": 25, "all": 26}
            assert client.get_object(**obj, Range="bytes=1-3")["Body"].read() == b"hot"
            assert client.get_object(**obj)["Body"].read() == b"photo"
            traffic(client, bucket, "scrape", "images", (27, 5, 8))
            traffic(client, bucket, "scrape", "all", (28, 10, 8))
            put(client, bucket, {"Id": "images", "Filter": {"Prefix": "other"}})
            client.head_object(**obj)
            traffic(client, bucket, "scrape", "images", (0, 0, 0))
            traffic(client, bucket, "scrape", "all", (29, 10, 8))
            put(client, bucket)
            for n in range(99):
                put(client, bucket, {"Id": f"rule-{n:03}"})
            first = client.list_bucket_metrics_configurations(Bucket=bucket)
            assert (
                first["IsTruncated"] and len(first["MetricsConfigurationList"]) == 100
            )
            token = first["NextContinuationToken"]
            expect(
                400,
                "InvalidArgument",
                client.list_bucket_metrics_configurations,
                Bucket=bucket,
                ContinuationToken=token + "x",
            )
        with server(root, **settings) as (client, _):
            check_page = client.list_bucket_metrics_configurations(
                Bucket=bucket, ContinuationToken=token
            )
            assert not check_page["IsTruncated"] and check_page[
                "MetricsConfigurationList"
            ] == [{"Id": "rule-098"}]
            assert counts(client, bucket, "scrape") == {}
            remove(client, bucket)
            remove(client, bucket)
            for key in ["photos/a + ü", "other"]:
                client.delete_object(Bucket=bucket, Key=key)
            client.delete_bucket(Bucket=bucket)
            client.create_bucket(Bucket=bucket)
            assert not client.list_bucket_metrics_configurations(Bucket=bucket).get(
                "MetricsConfigurationList"
            )
    print(
        "Signed metrics CRUD, pagination, restart, filters and concurrent Prometheus counts passed"
    )


if __name__ == "__main__":
    storage()
    standalone()
