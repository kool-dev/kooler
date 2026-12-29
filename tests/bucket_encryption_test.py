"""Signed default encryption checks shared by standalone and HA."""

from public_access_test import expect

DEFAULT = {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}
RULE = {
    **DEFAULT,
    "BucketKeyEnabled": False,
    "BlockedEncryptionTypes": {"EncryptionType": ["SSE-C"]},
}


def configure(client, name, rule=RULE):
    response = client.put_bucket_encryption(
        Bucket=name, ServerSideEncryptionConfiguration={"Rules": [rule]}
    )
    assert response["ResponseMetadata"]["HTTPStatusCode"] == 200


def check(client, name, rule=RULE):
    response = client.get_bucket_encryption(Bucket=name)
    assert response["ServerSideEncryptionConfiguration"] == {"Rules": [rule]}, response


def blocked(client, name, status=403):
    target = {"Bucket": name, "Key": "blocked-sse-c"}
    error = "AccessDenied" if status == 403 else "NotImplemented"
    for call, extra in [
        (client.put_object, {"Body": b"no"}),
        (client.copy_object, {"CopySource": {"Bucket": name, "Key": "unused"}}),
        (client.create_multipart_upload, {}),
    ]:
        expect(
            status,
            error,
            call,
            **target,
            **extra,
            SSECustomerAlgorithm="AES256",
            SSECustomerKey=b"x" * 32,
        )
    assert client.list_objects_v2(Bucket=name, Prefix=target["Key"])["KeyCount"] == 0


def rejected(client, name):
    for invalid in [
        {
            "ApplyServerSideEncryptionByDefault": {
                "SSEAlgorithm": "aws:kms",
                "KMSMasterKeyID": "unsupported",
            }
        },
        {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "aws:kms:dsse"}},
        {**DEFAULT, "BucketKeyEnabled": True},
        {
            "ApplyServerSideEncryptionByDefault": {
                "SSEAlgorithm": "AES256",
                "KMSMasterKeyID": "unsupported",
            }
        },
    ]:
        expect(
            501,
            "NotImplemented",
            client.put_bucket_encryption,
            Bucket=name,
            ServerSideEncryptionConfiguration={"Rules": [invalid]},
        )
    expect(
        400,
        "MalformedXML",
        client.put_bucket_encryption,
        Bucket=name,
        ServerSideEncryptionConfiguration={"Rules": [DEFAULT, DEFAULT]},
    )
    expect(
        403,
        "AccessDenied",
        client.delete_bucket_encryption,
        Bucket=name,
        ExpectedBucketOwner="wrong",
    )
    check(client, name)
