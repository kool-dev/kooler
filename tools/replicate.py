"""One-way, asynchronous replication of committed S3 objects between Kooler nodes."""

import argparse
import hashlib
import os
import sys
import time
from urllib.parse import urlparse

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


def client(role):
    env = f"KOOLER_{role}_"
    url = os.environ[env + "URL"]
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username:
        raise ValueError(f"invalid {role} endpoint")
    return boto3.client(
        "s3",
        endpoint_url=url,
        region_name="us-east-1",
        aws_access_key_id=os.environ[env + "ACCESS_KEY"],
        aws_secret_access_key=os.environ[env + "SECRET_KEY"],
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


def inventory(node, bucket):
    pages = node.get_paginator("list_objects_v2").paginate(Bucket=bucket)
    for page in pages:
        yield from page.get("Contents", [])


def properties(response):
    return {
        k: response[k]
        for k in (
            "ContentType",
            "Metadata",
            "ContentDisposition",
            "ContentEncoding",
            "ContentLanguage",
            "CacheControl",
            "Expires",
        )
        if k in response
    }


def checksum(response):
    return response["ResponseMetadata"]["HTTPHeaders"].get("x-kooler-sha256")


def copy(source, target, bucket, item):
    obj = {"Bucket": bucket, "Key": item["Key"]}
    head = source.head_object(**obj, IfMatch=item["ETag"])
    try:
        old = target.head_object(**obj)
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
    else:
        if (
            checksum(head)
            and checksum(head) == checksum(old)
            and properties(head) == properties(old)
            and head["ContentLength"] == old["ContentLength"]
        ):
            return False
    data = source.get_object(**obj, IfMatch=head["ETag"])
    digest = hashlib.sha256()
    size = data["ContentLength"]
    part_size = max(8 * 1024**2, (size + 9999) // 10000)
    upload = None
    parts = []
    try:
        if size > part_size:
            upload = target.create_multipart_upload(**obj, **properties(data))[
                "UploadId"
            ]
        remaining = size
        while True:
            block = data["Body"].read(min(part_size, remaining))
            if len(block) != min(part_size, remaining):
                raise OSError("short source read")
            digest.update(block)
            remaining -= len(block)
            if (
                not remaining
                and checksum(data)
                and digest.hexdigest() != checksum(data)
            ):
                raise OSError("source checksum mismatch")
            if upload is None:
                target.put_object(**obj, **properties(data), Body=block)
                break
            n = len(parts) + 1
            part = target.upload_part(**obj, UploadId=upload, PartNumber=n, Body=block)
            parts.append({"PartNumber": n, "ETag": part["ETag"]})
            if not remaining:
                target.complete_multipart_upload(
                    **obj, UploadId=upload, MultipartUpload={"Parts": parts}
                )
                upload = None
                break
    finally:
        data["Body"].close()
        if upload:
            target.abort_multipart_upload(**obj, UploadId=upload)
    saved = target.head_object(**obj)
    if checksum(saved) != digest.hexdigest() or properties(saved) != properties(data):
        raise OSError("replica validation failed")
    return True


def sync(source, target, bucket, mirror=False):
    source.head_bucket(Bucket=bucket)
    try:
        target.head_bucket(Bucket=bucket)
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        target.create_bucket(Bucket=bucket)
    copied = deleted = 0
    for item in inventory(source, bucket):
        copied += copy(source, target, bucket, item)
    if mirror:
        for item in inventory(target, bucket):
            obj = {"Bucket": bucket, "Key": item["Key"]}
            try:
                source.head_object(**obj)
            except ClientError as error:
                if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                    raise
                # A vanished source bucket must never trigger mass deletion.
                source.head_bucket(Bucket=bucket)
                target.delete_object(**obj, IfMatch=item["ETag"])
                deleted += 1
    return copied, deleted


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bucket")
    parser.add_argument(
        "--interval", type=int, default=0, help="seconds between passes; default once"
    )
    parser.add_argument(
        "--mirror", action="store_true", help="delete destination-only keys"
    )
    args = parser.parse_args()
    if os.environ["KOOLER_SOURCE_URL"].rstrip("/") == os.environ[
        "KOOLER_TARGET_URL"
    ].rstrip("/"):
        parser.error("source and target must be different nodes")
    source, target = client("SOURCE"), client("TARGET")
    while True:
        try:
            copied, deleted = sync(source, target, args.bucket, args.mirror)
            print(f"copied={copied} deleted={deleted}", flush=True)
        except Exception as exc:
            if args.interval <= 0:
                raise
            print(f"replication failed: {exc}", file=sys.stderr)
        if args.interval <= 0:
            break
        time.sleep(args.interval)
