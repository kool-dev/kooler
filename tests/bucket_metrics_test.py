"""SigV4 bucket metrics rules and local Prometheus counters."""

import tempfile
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


def counts(client, bucket, token):
    req = urllib.request.Request(
        client.meta.endpoint_url + "/.kooler/metrics",
        headers={"Authorization": "Bearer " + token},
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        lines = response.read().decode().splitlines()
    prefix = f'kooler_bucket_requests_total{{bucket="{bucket}",id="'
    return {
        line[len(prefix) :].split('"')[0]: int(line.split()[-1])
        for line in lines
        if line.startswith(prefix)
    }


def standalone():
    bucket = "metrics-test"
    settings = {"KOOLER_METRICS_TOKEN": "scrape", "KOOLER_WORKERS": "4"}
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
            put(client, bucket, {"Id": "images", "Filter": {"Prefix": "other"}})
            client.head_object(**obj)
            assert counts(client, bucket, "scrape") == {"images": 0, "all": 27}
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
    standalone()
