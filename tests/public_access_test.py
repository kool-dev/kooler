"""Signed bucket Public Access Block requests shared with the HA suite."""

import json
import tempfile

from botocore.exceptions import ClientError
from s3 import bucket, server

DEFAULTS = {
    "BlockPublicAcls": True,
    "IgnorePublicAcls": True,
    "BlockPublicPolicy": True,
    "RestrictPublicBuckets": True,
}
BLOCK = {**DEFAULTS, "IgnorePublicAcls": False, "RestrictPublicBuckets": False}


def expect(status, code, call, **args):
    try:
        call(**args)
    except ClientError as exc:
        assert exc.response["ResponseMetadata"]["HTTPStatusCode"] == status, exc
        assert exc.response["Error"]["Code"] == code, exc
    else:
        raise AssertionError(f"{call.__name__} should return {code}")


def configuration(client, name):
    return client.get_public_access_block(Bucket=name)["PublicAccessBlockConfiguration"]


def configure(client, name, flags=BLOCK):
    result = client.put_public_access_block(
        Bucket=name, PublicAccessBlockConfiguration=flags
    )
    assert result["ResponseMetadata"]["HTTPStatusCode"] == 200


def policy(name, effect="Allow", principal="*"):
    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": effect,
                    "Principal": principal,
                    "Action": "s3:GetObject",
                    "Resource": f"arn:aws:s3:::{name}/restricted/*",
                }
            ],
        }
    )


def enforced(client, name):
    assert configuration(client, name) == BLOCK
    expect(
        403, "AccessDenied", client.put_bucket_policy, Bucket=name, Policy=policy(name)
    )
    expect(
        403,
        "AccessDenied",
        client.put_object,
        Bucket=name,
        Key="public-attempt",
        ACL="public-read",
        Body=b"blocked",
    )
    assert client.list_objects_v2(Bucket=name, Prefix="public-attempt")["KeyCount"] == 0


def absent(client, name):
    expect(
        404,
        "NoSuchPublicAccessBlockConfiguration",
        client.get_public_access_block,
        Bucket=name,
    )


def standalone():
    with tempfile.TemporaryDirectory() as data:
        with server(data) as (client, _):
            expect(404, "NoSuchBucket", client.get_public_access_block, Bucket=bucket)
            client.create_bucket(Bucket=bucket)
            assert configuration(client, bucket) == DEFAULTS
            expect(
                403,
                "AccessDenied",
                client.delete_public_access_block,
                Bucket=bucket,
                ExpectedBucketOwner="wrong",
            )
            configure(client, bucket, {"BlockPublicAcls": True})
            assert configuration(client, bucket) == {
                k: k == "BlockPublicAcls" for k in DEFAULTS
            }
            expect(
                400,
                "MalformedPolicy",
                client.put_bucket_policy,
                Bucket=bucket,
                Policy=policy(bucket),
            )
            configure(client, bucket)
            enforced(client, bucket)
            group = "http://acs.amazonaws.com/groups/global/AllUsers"
            expect(
                403,
                "AccessDenied",
                client.put_bucket_acl,
                Bucket=bucket,
                GrantRead=f'uri="{group}"',
            )
            expect(
                403,
                "AccessDenied",
                client.put_bucket_acl,
                Bucket=bucket,
                AccessControlPolicy={
                    "Owner": {"ID": "owner"},
                    "Grants": [
                        {
                            "Grantee": {"Type": "Group", "URI": group},
                            "Permission": "READ",
                        }
                    ],
                },
            )
            expect(
                403,
                "AccessDenied",
                client.create_multipart_upload,
                Bucket=bucket,
                Key="public-attempt",
                ACL="authenticated-read",
            )
            deny = policy(bucket, "Deny")
            client.put_bucket_policy(Bucket=bucket, Policy=deny)
            expect(
                403,
                "AccessDenied",
                client.put_bucket_policy,
                Bucket=bucket,
                Policy=policy(bucket, principal={"AWS": ["app", "*"]}),
            )
            assert client.get_bucket_policy(Bucket=bucket)["Policy"] == deny
            client.put_object(
                Bucket=bucket, Key="restricted/x", Body=b"private", ACL="private"
            )
            expect(
                403,
                "AccessDenied",
                client.get_object,
                Bucket=bucket,
                Key="restricted/x",
            )
        with server(data) as (client, _):
            enforced(client, bucket)
            configure(
                client,
                bucket,
                {"IgnorePublicAcls": True, "RestrictPublicBuckets": True},
            )
            expect(
                400,
                "AccessControlListNotSupported",
                client.put_bucket_acl,
                Bucket=bucket,
                ACL="public-read",
            )
            expect(
                400,
                "MalformedPolicy",
                client.put_bucket_policy,
                Bucket=bucket,
                Policy=policy(bucket),
            )
            client.delete_public_access_block(Bucket=bucket)
            client.delete_public_access_block(Bucket=bucket)
            absent(client, bucket)
            expect(
                400,
                "MalformedPolicy",
                client.put_bucket_policy,
                Bucket=bucket,
                Policy=policy(bucket),
            )
            client.delete_object(Bucket=bucket, Key="restricted/x")
            configure(client, bucket)
            client.delete_bucket(Bucket=bucket)
            client.create_bucket(Bucket=bucket)
            assert configuration(client, bucket) == DEFAULTS
    print(
        "Public Access Block defaults, policy and ACL enforcement, restart and deletion passed"
    )


if __name__ == "__main__":
    standalone()
