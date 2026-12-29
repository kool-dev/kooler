import json
import os
import subprocess
import tempfile

import boto3
import bucket_replication_test as replicas
import requests
from botocore.config import Config
from botocore.exceptions import ClientError
from s3 import bucket, server


def denied(call, code="AccessDenied"):
    try:
        call()
    except ClientError as error:
        assert error.response["Error"]["Code"] == code, error
    else:
        raise AssertionError(f"expected {code}")


with tempfile.TemporaryDirectory() as data:
    with server(data) as (admin, url):
        admin.create_bucket(Bucket=bucket)
        admin.create_bucket(Bucket="other-bucket")
        env = dict(os.environ, KOOLER_DATA=data)
        identity = json.loads(
            subprocess.check_output(
                ["./kooler", "user-add", "app", "other-bucket", "write"], env=env
            )
        )
        app = boto3.client(
            "s3",
            endpoint_url=url,
            region_name="us-east-1",
            aws_access_key_id="app",
            aws_secret_access_key=identity["secret"],
            config=Config(signature_version="s3v4"),
        )
        open_obj = {"Bucket": bucket, "Key": "docs/read"}
        locked = {"Bucket": bucket, "Key": "docs/private/file"}
        admin.put_object(**open_obj, Body=b"allowed")
        admin.put_object(**locked, Body=b"private")
        denied(lambda: app.get_object(**open_obj))
        denied(lambda: app.get_bucket_cors(Bucket="other-bucket"))
        denied(lambda: app.get_bucket_replication(Bucket="other-bucket"))
        denied(lambda: app.delete_bucket_replication(Bucket="other-bucket"))
        denied(
            lambda: app.put_bucket_replication(
                Bucket="other-bucket", ReplicationConfiguration=replicas.CONFIG
            )
        )
        site = {"IndexDocument": {"Suffix": "index.html"}}
        denied(lambda: app.get_bucket_website(Bucket="other-bucket"))
        denied(
            lambda: app.put_bucket_website(
                Bucket="other-bucket", WebsiteConfiguration=site
            )
        )
        denied(lambda: app.delete_bucket_website(Bucket="other-bucket"))
        denied(lambda: app.get_public_access_block(Bucket="other-bucket"))
        denied(lambda: app.get_bucket_logging(Bucket="other-bucket"))
        denied(lambda: app.get_bucket_notification_configuration(Bucket="other-bucket"))
        denied(
            lambda: app.put_bucket_notification_configuration(
                Bucket="other-bucket", NotificationConfiguration={}
            )
        )
        denied(
            lambda: app.put_bucket_logging(
                Bucket="other-bucket", BucketLoggingStatus={}
            )
        )
        denied(lambda: app.get_bucket_encryption(Bucket="other-bucket"))
        denied(lambda: app.delete_bucket_encryption(Bucket="other-bucket"))
        denied(
            lambda: app.put_bucket_encryption(
                Bucket="other-bucket",
                ServerSideEncryptionConfiguration={
                    "Rules": [
                        {
                            "ApplyServerSideEncryptionByDefault": {
                                "SSEAlgorithm": "AES256"
                            }
                        }
                    ]
                },
            )
        )
        denied(lambda: app.get_bucket_ownership_controls(Bucket="other-bucket"))
        denied(lambda: app.delete_bucket_ownership_controls(Bucket="other-bucket"))
        denied(
            lambda: app.put_bucket_ownership_controls(
                Bucket="other-bucket",
                OwnershipControls={"Rules": [{"ObjectOwnership": "ObjectWriter"}]},
            )
        )
        denied(lambda: app.delete_public_access_block(Bucket="other-bucket"))
        denied(
            lambda: app.put_public_access_block(
                Bucket="other-bucket",
                PublicAccessBlockConfiguration={"BlockPublicAcls": False},
            )
        )
        denied(lambda: app.delete_bucket_cors(Bucket="other-bucket"))
        denied(
            lambda: app.put_bucket_cors(
                Bucket="other-bucket",
                CORSConfiguration={
                    "CORSRules": [{"AllowedMethods": ["GET"], "AllowedOrigins": ["*"]}]
                },
            )
        )
        signed = admin.generate_presigned_url("get_object", Params=locked)
        form = admin.generate_presigned_post(bucket, "docs/private/${filename}")
        arn = "arn:aws:s3:::" + bucket
        allow = {
            "Effect": "Allow",
            "Principal": {"AWS": ["app"]},
            "Resource": arn + "/docs/*",
            "Action": ["s3:GetObject", "s3:PutObject"],
        }
        deny = {
            "Effect": "Deny",
            "Principal": "*",
            "Resource": [arn + "/docs/private/*"],
            "Action": "s3:*",
        }
        secure = {
            "Effect": "Deny",
            "Principal": "*",
            "Action": "s3:PutObject",
            "Resource": arn + "/secure/*",
            "Condition": {"Bool": {"aws:SecureTransport": "false"}},
        }
        policy = {"Version": "2012-10-17", "Statement": [allow, deny, secure]}
        payment = {
            **allow,
            "Resource": arn,
            "Action": ["s3:GetBucketRequestPayment", "s3:PutBucketRequestPayment"],
        }
        admin.put_bucket_policy(
            Bucket=bucket, Policy=json.dumps({**policy, "Statement": [payment]})
        )
        denied(lambda: app.get_bucket_request_payment(Bucket=bucket))
        denied(
            lambda: app.put_bucket_request_payment(
                Bucket=bucket, RequestPaymentConfiguration={"Payer": "Requester"}
            )
        )
        upload = dict(
            **open_obj, UploadId=admin.create_multipart_upload(**open_obj)["UploadId"]
        )
        admin.upload_part(**upload, PartNumber=1, Body=b"pending")
        for actions in [
            ["s3:GetObject"],
            ["s3:GetIncompleteUpload"],
            ["s3:ListMultipartUploadParts"],
            ["s3:GetObject", "s3:GetIncompleteUpload"],
        ]:
            grant = {**allow, "Action": actions}
            admin.put_bucket_policy(
                Bucket=bucket, Policy=json.dumps({**policy, "Statement": [grant]})
            )
            if len(actions) == 1:
                denied(lambda: app.get_part(**upload, PartNumber=1))
            else:
                assert app.get_part(**upload, PartNumber=1)["Body"].read() == b"pending"
        admin.abort_multipart_upload(**upload)
        for action in ("Get", "Put"):
            grant = {
                **allow,
                "Resource": arn,
                "Action": f"s3:{action}MetricsConfiguration",
            }
            admin.put_bucket_policy(
                Bucket=bucket, Policy=json.dumps({**policy, "Statement": [grant]})
            )
            if action == "Get":
                app.list_bucket_metrics_configurations(Bucket=bucket)
                denied(
                    lambda: app.delete_bucket_metrics_configuration(
                        Bucket=bucket, Id="all"
                    )
                )
            else:
                denied(lambda: app.list_bucket_metrics_configurations(Bucket=bucket))
                app.put_bucket_metrics_configuration(
                    Bucket=bucket, Id="all", MetricsConfiguration={"Id": "all"}
                )
                app.delete_bucket_metrics_configuration(Bucket=bucket, Id="all")
            grant = {
                **allow,
                "Resource": arn,
                "Action": f"s3:{action}BucketDefaultStorageClass",
            }
            admin.put_bucket_policy(
                Bucket=bucket, Policy=json.dumps({**policy, "Statement": [grant]})
            )
            args = {
                "Bucket": bucket,
                "DefaultStorageClassConfiguration": {"DefaultStorageClass": "STANDARD"},
            }
            if action == "Get":
                app.get_bucket_default_storage_class(Bucket=bucket)
                denied(lambda args=args: app.put_bucket_default_storage_class(**args))
            else:
                denied(lambda: app.get_bucket_default_storage_class(Bucket=bucket))
                app.put_bucket_default_storage_class(**args)
            grant = {
                **allow,
                "Resource": arn,
                "Action": f"s3:{action}ReplicationConfiguration",
            }
            admin.put_bucket_policy(
                Bucket=bucket, Policy=json.dumps({**policy, "Statement": [grant]})
            )
            if action == "Get":
                denied(
                    lambda: app.get_bucket_replication(Bucket=bucket),
                    "ReplicationConfigurationNotFoundError",
                )
                denied(lambda: app.delete_bucket_replication(Bucket=bucket))
            else:
                denied(lambda: app.get_bucket_replication(Bucket=bucket))
                app.delete_bucket_replication(Bucket=bucket)
        for action in ("Put", "Get", "Delete"):
            grant = {**allow, "Resource": arn, "Action": f"s3:{action}BucketWebsite"}
            admin.put_bucket_policy(
                Bucket=bucket, Policy=json.dumps({**policy, "Statement": [grant]})
            )
            if action == "Put":
                app.put_bucket_website(Bucket=bucket, WebsiteConfiguration=site)
                denied(lambda: app.get_bucket_website(Bucket=bucket))
                denied(lambda: app.delete_bucket_website(Bucket=bucket))
            elif action == "Get":
                assert (
                    app.get_bucket_website(Bucket=bucket)["IndexDocument"]
                    == site["IndexDocument"]
                )
                denied(lambda: app.delete_bucket_website(Bucket=bucket))
            else:
                app.delete_bucket_website(Bucket=bucket)
                denied(
                    lambda: app.put_bucket_website(
                        Bucket=bucket, WebsiteConfiguration=site
                    )
                )
        read_encryption = {
            **allow,
            "Action": "s3:GetEncryptionConfiguration",
            "Resource": arn,
        }
        admin.put_bucket_policy(
            Bucket=bucket, Policy=json.dumps({**policy, "Statement": [read_encryption]})
        )
        denied(
            lambda: app.get_bucket_encryption(Bucket=bucket),
            "ServerSideEncryptionConfigurationNotFoundError",
        )
        denied(lambda: app.delete_bucket_encryption(Bucket=bucket))
        denied(lambda: app.get_bucket_policy_status(Bucket=bucket))
        status_grant = {**allow, "Action": "s3:GetBucketPolicyStatus", "Resource": arn}
        admin.put_bucket_policy(
            Bucket=bucket, Policy=json.dumps({**policy, "Statement": [status_grant]})
        )
        assert (
            app.get_bucket_policy_status(Bucket=bucket)["PolicyStatus"]["IsPublic"]
            is False
        )
        denied(lambda: app.get_bucket_policy(Bucket=bucket))
        admin.put_bucket_policy(Bucket=bucket, Policy=json.dumps(policy))
        denied(lambda: app.get_bucket_policy_status(Bucket=bucket))
        assert (
            admin.get_bucket_policy_status(Bucket=bucket)["PolicyStatus"]["IsPublic"]
            is False
        )
        assert json.loads(admin.get_bucket_policy(Bucket=bucket)["Policy"]) == policy
        assert app.get_object(**open_obj)["Body"].read() == b"allowed"
        denied(lambda: app.get_object_attributes(**open_obj, ObjectAttributes=["ETag"]))
        denied(lambda: app.get_object(**locked, PartNumber=1))
        app.put_object(**open_obj, Body=b"changed")
        scoped = app.generate_presigned_post(bucket, "docs/${filename}")
        for filename, expected in [("uploaded", 204), ("private", 204)]:
            response = requests.post(
                scoped["url"],
                data=scoped["fields"],
                files={"file": (filename, b"allowed")},
                timeout=5,
            )
            assert response.status_code == expected
        restricted = app.generate_presigned_post(bucket, "docs/private/${filename}")
        assert (
            requests.post(
                restricted["url"],
                data=restricted["fields"],
                files={"file": ("file", b"no")},
                timeout=5,
            ).status_code
            == 403
        )
        denied(lambda: app.delete_object(**open_obj))
        denied(lambda: app.delete_bucket_policy(Bucket=bucket))
        denied(lambda: app.get_object(**locked))
        denied(lambda: admin.get_object(**locked))
        denied(lambda: admin.put_object(Bucket=bucket, Key="secure/x", Body=b"bad"))
        denied(
            lambda: app.copy_object(
                Bucket="other-bucket", Key="dest", CopySource=locked
            )
        )
        denied(
            lambda: admin.delete_objects(
                Bucket=bucket,
                Delete={
                    "Objects": [{"Key": item["Key"]} for item in (open_obj, locked)]
                },
            )
        )
        assert admin.get_object(**open_obj)["Body"].read() == b"changed"
        assert requests.get(signed, timeout=5).status_code == 403
        assert (
            requests.post(
                form["url"],
                data=form["fields"],
                files={"file": ("file", b"bad")},
                timeout=5,
            ).status_code
            == 403
        )
        for bad in (
            {"Condition": {"StringLike": {}}},
            {"NotPrincipal": "app"},
            {"Resource": "arn:aws:s3:::another/*"},
            {"Action": "s3:*Object"},
        ):
            invalid = {**policy, "Statement": [{**allow, **bad}]}
            denied(
                lambda invalid=invalid: admin.put_bucket_policy(
                    Bucket=bucket, Policy=json.dumps(invalid)
                ),
                "MalformedPolicy",
            )
        denied(lambda: admin.get_object(**locked))
    with server(data) as (admin, _):
        denied(lambda: admin.get_object(**locked))
        admin.delete_bucket_policy(Bucket=bucket)
        assert admin.get_object(**locked)["Body"].read() == b"private"
        denied(lambda: admin.get_bucket_policy(Bucket=bucket), "NoSuchBucketPolicy")
print(
    "Bucket policy persistence, grants, explicit denies, TLS condition and request paths passed"
)
