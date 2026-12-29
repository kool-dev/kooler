"""Signed request payment configuration and anonymous access enforcement."""

import tempfile
import urllib.request

from public_access_test import expect
from s3 import server

OWNER = "BucketOwner"
REQUESTER = "Requester"


def check(client, bucket, payer=REQUESTER):
    result = client.get_bucket_request_payment(Bucket=bucket)
    assert result["Payer"] == payer, result


def configure(client, bucket, payer=REQUESTER):
    result = client.put_bucket_request_payment(
        Bucket=bucket, RequestPaymentConfiguration={"Payer": payer}
    )
    assert result["ResponseMetadata"]["HTTPStatusCode"] == 200
    check(client, bucket, payer)


def standalone():
    bucket = "payment-test"
    with tempfile.TemporaryDirectory() as data:
        with server(data) as (client, _):
            for call, kwargs in [
                (client.get_bucket_request_payment, {}),
                (
                    client.put_bucket_request_payment,
                    {"RequestPaymentConfiguration": {"Payer": REQUESTER}},
                ),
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
            check(client, bucket, OWNER)
            configure(client, bucket)
            configure(client, bucket)
            expect(
                400,
                "MalformedXML",
                client.put_bucket_request_payment,
                Bucket=bucket,
                RequestPaymentConfiguration={"Payer": "Other"},
            )
            check(client, bucket)
        with server(data) as (client, _):
            check(client, bucket)
            obj = {"Bucket": bucket, "Key": "document"}
            client.put_object(**obj, Body=b"owner")
            for options in [{}, {"RequestPayer": "requester"}]:
                response = client.get_object(**obj, **options)
                assert response["Body"].read() == b"owner"
                assert "RequestCharged" not in response
            url = client.generate_presigned_url("get_object", Params=obj)
            with urllib.request.urlopen(url, timeout=5) as response:
                assert response.read() == b"owner"
            client.delete_object(**obj)
            client.delete_bucket(Bucket=bucket)
            client.create_bucket(Bucket=bucket)
            check(client, bucket, OWNER)
            configure(client, bucket)
            configure(client, bucket, OWNER)
            configure(client, bucket, OWNER)
        with server(data) as (client, _):
            check(client, bucket, OWNER)
    print(
        "Signed request payment: default, validation, restart, owner reads, cleanup and reset passed"
    )


if __name__ == "__main__":
    standalone()
