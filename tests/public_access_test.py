"""Signed bucket Public Access Block requests shared with the HA suite."""

import json
import tempfile
from pathlib import Path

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


def private_status(client, name):
    result = client.get_bucket_policy_status(Bucket=name)
    assert result["PolicyStatus"]["IsPublic"] is False


def install_private_policy(client, name):
    expect(404, "NoSuchBucketPolicy", client.get_bucket_policy_status, Bucket=name)
    client.put_bucket_policy(Bucket=name, Policy=policy(name, principal="app"))
    private_status(client, name)
    client.put_bucket_policy(Bucket=name, Policy=policy(name, effect="Deny"))
    private_status(client, name)


def deny_status(client, name):
    document = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Deny",
                "Principal": "*",
                "Action": "s3:GetBucketPolicyStatus",
                "Resource": f"arn:aws:s3:::{name}",
            }
        ],
    }
    client.put_bucket_policy(Bucket=name, Policy=json.dumps(document))
    expect(403, "AccessDenied", client.get_bucket_policy_status, Bucket=name)


def standalone():
    with tempfile.TemporaryDirectory() as data:
        with server(data) as (client, _):
            expect(404, "NoSuchBucket", client.get_public_access_block, Bucket=bucket)
            client.create_bucket(Bucket=bucket)
            assert configuration(client, bucket) == DEFAULTS
            expect(
                404,
                "NoSuchBucket",
                client.get_bucket_policy_status,
                Bucket="missing-bucket",
            )
            install_private_policy(client, bucket)
            expect(
                403,
                "AccessDenied",
                client.get_bucket_policy_status,
                Bucket=bucket,
                ExpectedBucketOwner="wrong",
            )
            deny_status(client, bucket)
            client.delete_bucket_policy(Bucket=bucket)
            expect(
                404,
                "NoSuchBucketPolicy",
                client.get_bucket_policy_status,
                Bucket=bucket,
            )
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
                Bucket=bucket,
                Key="restricted/x",
                Body=b"private",
                ACL="bucket-owner-full-control",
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
        # Simulate a legacy volume offline. The API refuses wildcard grants,
        # but an operator must still be able to diagnose one after a restore.
        document = json.loads(policy(bucket))
        document["Statement"][0]["Condition"] = {
            "Bool": {"aws:SecureTransport": "true"}
        }
        Path(data, bucket, ".policy").write_text(json.dumps(document))
        with server(data) as (client, _):
            assert (
                client.get_bucket_policy_status(Bucket=bucket)["PolicyStatus"][
                    "IsPublic"
                ]
                is True
            )
            expect(403, "AccessDenied", client.list_objects_v2, Bucket=bucket)
            client.delete_bucket_policy(Bucket=bucket)
            assert client.list_objects_v2(Bucket=bucket)["KeyCount"] == 0
    print(
        "Signed policy status: private grants, wildcard denials, missing and restored public policies passed"
    )
    print(
        "Public Access Block defaults, policy and ACL enforcement, restart and deletion passed"
    )


if __name__ == "__main__":
    standalone()
