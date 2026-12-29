"""Signed ListBuckets pages shared by standalone and three-voter tests."""

import tempfile
from pathlib import Path

from botocore.exceptions import ClientError
from s3 import server

PREFIX = "pages-"
NAMES = ["pages-alpha", "pages-beta", "pages-delta", "pages-zulu"]


def names(page):
    return [row["Name"] for row in page["Buckets"]]


def first_page(client):
    for name in reversed(NAMES):
        client.create_bucket(Bucket=name)
    page = client.list_buckets(Prefix=PREFIX, MaxBuckets=2)
    assert page["Prefix"] == PREFIX and names(page) == NAMES[:2]
    assert page["Owner"]["ID"]
    assert all(
        row["BucketRegion"] == "us-east-1" and row["CreationDate"]
        for row in page["Buckets"]
    )
    token = page["ContinuationToken"]
    assert token not in NAMES and 0 < len(token) <= 1024
    return token


def resume(client, token):
    page = client.list_buckets(Prefix=PREFIX, ContinuationToken=token, MaxBuckets=1)
    assert names(page) == NAMES[2:3]
    last = client.list_buckets(
        Prefix=PREFIX, ContinuationToken=page["ContinuationToken"]
    )
    assert names(last) == NAMES[3:] and "ContinuationToken" not in last
    pages = client.get_paginator("list_buckets").paginate(
        Prefix=PREFIX, BucketRegion="us-east-1", PaginationConfig={"PageSize": 2}
    )
    assert [names(p) for p in pages] == [NAMES[:2], NAMES[2:]]


def invalid(client, **params):
    try:
        client.list_buckets(**params)
    except ClientError as exc:
        assert exc.response["ResponseMetadata"]["HTTPStatusCode"] == 400
        assert exc.response["Error"]["Code"] == "InvalidArgument"
    else:
        raise AssertionError(params)


def standalone():
    with tempfile.TemporaryDirectory() as data:
        with server(data) as (client, _):
            assert names(client.list_buckets(MaxBuckets=1)) == []
            client.create_bucket(Bucket="another-bucket")
            token = first_page(client)
            # An unfinished bucket must never cause a spurious next page.
            Path(data, "pages-zzzz").mkdir()
            plain = client.list_buckets()
            assert names(plain) == ["another-bucket", *NAMES]
            assert "BucketRegion" not in plain["Buckets"][0]
            assert names(client.list_buckets(MaxBuckets=10000)) == names(plain)
            assert names(client.list_buckets(Prefix="pages-d")) == NAMES[2:3]
            prefix = "unmatched&<test>"
            empty = client.list_buckets(Prefix=prefix)
            assert empty["Prefix"] == prefix and names(empty) == []
            assert "ContinuationToken" not in empty
            invalid(client, MaxBuckets=10001)
            invalid(client, BucketRegion="us-west-2")
            invalid(client, Prefix="pages-b", ContinuationToken=token)
            for bad in ["!", "a" * 1025, ("A" if token[0] != "A" else "B") + token[1:]]:
                invalid(client, Prefix=PREFIX, ContinuationToken=bad)
        with server(data) as (client, _):
            resume(client, token)
            client.delete_bucket(Bucket=NAMES[1])
            client.create_bucket(Bucket="pages-aardvark")
            assert (
                names(client.list_buckets(Prefix=PREFIX, ContinuationToken=token))
                == NAMES[2:]
            )
    print(
        "ListBuckets: signed pages, filters, invalid tokens, restart and deleted boundary passed"
    )


if __name__ == "__main__":
    standalone()
