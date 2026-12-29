"""Signed bucket storage class defaults for standalone and Raft."""

import tempfile
import urllib.request

from public_access_test import expect
from s3 import server

TIER = "INTELLIGENT_TIERING"
STANDARD = "STANDARD"


def check(client, bucket, name=TIER):
    reply = client.get_bucket_default_storage_class(Bucket=bucket)
    assert reply["DefaultStorageClassConfiguration"] == {"DefaultStorageClass": name}


def configure(client, bucket, name=TIER):
    reply = client.put_bucket_default_storage_class(
        Bucket=bucket, DefaultStorageClassConfiguration={"DefaultStorageClass": name}
    )
    assert reply["ResponseMetadata"]["HTTPStatusCode"] == 200
    check(client, bucket, name)


def verify(client, bucket, key, name=TIER):
    obj = {"Bucket": bucket, "Key": key}
    assert client.head_object(**obj).get("StorageClass", STANDARD) == name
    result = client.get_object_attributes(**obj, ObjectAttributes=["StorageClass"])
    assert result["StorageClass"] == name
    page = client.list_objects_v2(Bucket=bucket, Prefix=key)
    assert page["Contents"][0]["StorageClass"] == name


def standalone():
    bucket = "storage-default"
    with tempfile.TemporaryDirectory() as root:
        with server(root) as (client, _):
            for call, args in [
                (client.get_bucket_default_storage_class, {}),
                (
                    client.put_bucket_default_storage_class,
                    {"DefaultStorageClassConfiguration": {"DefaultStorageClass": TIER}},
                ),
            ]:
                expect(404, "NoSuchBucket", call, Bucket=bucket, **args)
                expect(
                    403,
                    "AccessDenied",
                    call,
                    Bucket=bucket,
                    ExpectedBucketOwner="wrong",
                    **args,
                )
            client.create_bucket(Bucket=bucket)
            check(client, bucket, STANDARD)
            configure(client, bucket)
            client.delete_bucket(Bucket=bucket)
            client.create_bucket(Bucket=bucket)
            check(client, bucket, STANDARD)
            client.put_object(Bucket=bucket, Key="before", Body=b"before")
            configure(client, bucket)
            for invalid in ["STANDARD_IA", "GLACIER", "unknown"]:
                expect(
                    400,
                    "InvalidStorageClass",
                    client.put_bucket_default_storage_class,
                    Bucket=bucket,
                    DefaultStorageClassConfiguration={"DefaultStorageClass": invalid},
                )
            url = client.generate_presigned_url(
                "get_bucket_default_storage_class",
                Params={"Bucket": bucket},
                HttpMethod="PUT",
            )
            for body in [
                b"<Wrong/>",
                b"<DefaultStorageClassConfiguration><DefaultStorageClass>STANDARD</DefaultStorageClass><Extra/></DefaultStorageClassConfiguration>",
            ]:
                try:
                    urllib.request.urlopen(
                        urllib.request.Request(url, data=body, method="PUT"), timeout=5
                    )
                except urllib.error.HTTPError as exc:
                    assert exc.code == 400 and b"MalformedXML" in exc.read()
                else:
                    raise AssertionError("malformed configuration accepted")
            check(client, bucket)
        with server(root) as (client, _):
            check(client, bucket)
            verify(client, bucket, "before", STANDARD)
            client.put_object(Bucket=bucket, Key="inherited", Body=b"test")
            verify(client, bucket, "inherited")
            client.put_object(
                Bucket=bucket, Key="explicit", Body=b"test", StorageClass=STANDARD
            )
            verify(client, bucket, "explicit", STANDARD)
            client.copy_object(Bucket=bucket, Key="copy", CopySource=f"{bucket}/before")
            verify(client, bucket, "copy")
            obj = {"Bucket": bucket, "Key": "multi"}
            upload = dict(
                **obj, UploadId=client.create_multipart_upload(**obj)["UploadId"]
            )
            configure(client, bucket, STANDARD)
            part = client.upload_part(**upload, PartNumber=1, Body=b"data")
            client.complete_multipart_upload(
                **upload,
                MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
            )
            verify(client, bucket, "multi")
            client.copy_object(
                Bucket=bucket, Key="reset", CopySource=f"{bucket}/inherited"
            )
            verify(client, bucket, "reset", STANDARD)
            verify(client, bucket, "inherited")
    print(
        "Signed bucket default storage class: validation, restart, overrides, copy, multipart and reset passed"
    )


if __name__ == "__main__":
    standalone()
